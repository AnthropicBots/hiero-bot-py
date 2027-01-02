# app/vcs/github/client.py — Async GitHub API client (provider transport)
from __future__ import annotations

import asyncio
import math
import time
import urllib.parse
from collections.abc import Awaitable, Callable
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any, Literal

import httpx
import jwt

from app.utils.logger import get_logger
from app.utils.settings import settings
from app.vcs.auth import AuthContext
from app.vcs.constants import MAX_PAGES
from app.vcs.errors import VcsAuthenticationError

log = get_logger("github.client")

GITHUB_API = "https://api.github.com"

# Safety valve for paginated endpoints: 100 items/page × 50 pages = 5000 items.
# Large enough for any realistic repository, small enough that a runaway loop
# can't burn an installation's whole rate-limit budget.
MAX_RETRY_WAIT_SECONDS = 3600.0
STANDARD_REPOSITORY_ROLES = frozenset(
    {"admin", "maintain", "write", "triage", "read", "none"}
)

_PEM_MARKERS = [
    (
        "-----BEGIN RSA PRIVATE KEY-----",
        "-----END RSA PRIVATE KEY-----",
    ),
    (
        "-----BEGIN PRIVATE KEY-----",
        "-----END PRIVATE KEY-----",
    ),
    (
        "-----BEGIN EC PRIVATE KEY-----",
        "-----END EC PRIVATE KEY-----",
    ),
]


_CREDENTIAL_KEYS = frozenset(
    {"github_app_id", "github_private_key", "github_installation_id"}
)


class GitHubPrivateKeyError(RuntimeError):
    """The configured GitHub App private key is not a usable PEM."""


def _positive_int_credential(value: object, name: str) -> str:
    """Validate an integer-like credential and return it as a string."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise TypeError(f"{name} must be a string or integer")
    text = str(value)
    if not (text.isascii() and text.isdigit() and int(text) > 0):
        raise ValueError(f"{name} must be a positive integer")
    return text


def _normalize_private_key(raw: str) -> str:
    """
    Normalize GITHUB_PRIVATE_KEY into a valid multi-line PEM.

    Supports:
    - Already formatted PEM
    - Escaped \n characters
    - Flattened single-line PEM
    - RSA, PKCS#8 and EC private keys
    """

    key = raw.replace("\\n", "\n").strip()

    # Already a valid multi-line PEM
    if "\n" in key and "BEGIN" in key and "END" in key:
        return key

    if "BEGIN" not in key or "END" not in key:
        raise GitHubPrivateKeyError(
            "Invalid GITHUB_PRIVATE_KEY. Expected a PEM formatted private key."
        )

    for header, footer in _PEM_MARKERS:
        if header in key and footer in key:
            body = key.replace(header, "").replace(footer, "").strip()

            return f"{header}\n{body}\n{footer}"

    raise GitHubPrivateKeyError(
        "Unsupported GITHUB_PRIVATE_KEY format. "
        "Supported PEM types are:\n"
        "- RSA PRIVATE KEY\n"
        "- PRIVATE KEY\n"
        "- EC PRIVATE KEY"
    )


class GitHubClient:
    """Async GitHub App client. Generates installation tokens on demand.

    App credentials come from ``auth`` when it supplies them, otherwise from
    application settings. A context must supply both App credentials or
    neither; they are never mixed with the settings values.
    """

    forge = "github.com"

    def __init__(self, auth: AuthContext | None = None) -> None:
        if auth is not None and not isinstance(auth, AuthContext):
            raise TypeError("auth must be an AuthContext or None")

        self._auth_expires_at = auth.expires_at if auth is not None else None
        self._app_credentials: tuple[str, str] | None = None
        self.installation_id: int | None = None
        if auth is not None:
            self._load_credentials(auth)

        self._installation_tokens: dict[int, tuple[str, float]] = {}
        # Per-installation asyncio locks to prevent thundering herd / race conditions
        self._refresh_locks: dict[int, asyncio.Lock] = {}
        self._http = httpx.AsyncClient(
            base_url=GITHUB_API,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=20.0,
        )

    # Auth

    def _load_credentials(self, auth: AuthContext) -> None:
        credentials = auth.credentials
        unknown = set(credentials) - _CREDENTIAL_KEYS
        if unknown:
            raise ValueError(f"Unknown GitHub credential keys: {sorted(unknown)}")

        if "github_installation_id" in credentials:
            self.installation_id = int(
                _positive_int_credential(
                    credentials["github_installation_id"], "github_installation_id"
                )
            )

        app_keys = {"github_app_id", "github_private_key"} & set(credentials)
        if not app_keys:
            return
        if len(app_keys) != 2:
            raise ValueError(
                "github_app_id and github_private_key must be supplied together"
            )

        app_id = _positive_int_credential(credentials["github_app_id"], "github_app_id")
        private_key = credentials["github_private_key"]
        if not isinstance(private_key, str):
            raise TypeError("github_private_key must be a string")
        self._app_credentials = (app_id, _normalize_private_key(private_key))

    def _require_unexpired_auth(self) -> None:
        if (
            self._auth_expires_at is not None
            and time.time() >= self._auth_expires_at.timestamp()
        ):
            raise VcsAuthenticationError(
                "The GitHub AuthContext has expired", forge=self.forge
            )

    def _make_jwt(self) -> str:
        self._require_unexpired_auth()
        now = int(time.time())
        app_id, private_key = self._app_credentials or (
            str(settings.github_app_id),
            settings.github_private_key,
        )

        payload = {
            "iat": now - 60,
            "exp": now + 600,
            "iss": app_id,
        }

        private_key = _normalize_private_key(private_key)

        return jwt.encode(
            payload,
            private_key,
            algorithm="RS256",
        )

    async def _installation_token(self, installation_id: int) -> str:
        # A cached token must not outlive the context that produced it.
        self._require_unexpired_auth()

        # Initial cache check outside lock
        token, expires_at = self._installation_tokens.get(installation_id, ("", 0.0))
        if token and time.time() < expires_at - 60:
            return token

        # Fetch or create lock for this specific installation
        lock = self._refresh_locks.setdefault(
            installation_id,
            asyncio.Lock(),
        )

        async with lock:
            # Double-check cache inside lock in case another request refreshed it while waiting
            token, expires_at = self._installation_tokens.get(
                installation_id, ("", 0.0)
            )
            if token and time.time() < expires_at - 60:
                return token

            # Execute refresh request only if token is still expired
            resp = await self._http.post(
                f"/app/installations/{installation_id}/access_tokens",
                headers={"Authorization": f"Bearer {self._make_jwt()}"},
            )
            resp.raise_for_status()
            data = resp.json()
            token = data["token"]

            # Parse exact expires_at from GitHub API response
            expires_at_str = data.get("expires_at")
            try:
                if expires_at_str:
                    expiry = datetime.fromisoformat(expires_at_str).timestamp()
                else:
                    expiry = time.time() + 3600
            except (ValueError, TypeError):
                expiry = time.time() + 3600

            self._installation_tokens[installation_id] = (token, expiry)
            return token

    def _app_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._make_jwt()}"}

    async def _inst_headers(self, installation_id: int) -> dict[str, str]:
        token = await self._installation_token(installation_id)
        return {"Authorization": f"Bearer {token}"}

    # Raw request

    @staticmethod
    def _token_from_headers(headers: dict[str, str]) -> str | None:
        _, separator, token = headers.get("Authorization", "").partition(" ")
        return token if separator and token else None

    @staticmethod
    def _rate_limit_wait(
        resp: httpx.Response, *, secondary_limit: bool
    ) -> float | None:
        waits = []
        valid_retry_after = False

        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            try:
                retry_after_seconds = float(retry_after)
                if not math.isfinite(retry_after_seconds) or retry_after_seconds < 0:
                    raise ValueError("Invalid Retry-After value")

                waits.append(retry_after_seconds)
                valid_retry_after = True
            except (ValueError, OverflowError):
                try:
                    retry_at = parsedate_to_datetime(retry_after).timestamp()
                    retry_wait = retry_at - time.time()

                    if math.isfinite(retry_wait):
                        waits.append(max(0.0, retry_wait))
                        valid_retry_after = True
                except (TypeError, ValueError, OverflowError):
                    pass

        reset = resp.headers.get("X-RateLimit-Reset")

        if reset:
            try:
                reset_timestamp = float(reset)

                if (
                    math.isfinite(reset_timestamp)
                    and resp.headers.get("X-RateLimit-Remaining") == "0"
                ):
                    waits.append(max(0.0, reset_timestamp - time.time()))
            except (ValueError, OverflowError):
                pass

        if secondary_limit and not valid_retry_after:
            # GitHub recommends waiting at least 60 seconds when a
            # secondary rate-limit response has no valid Retry-After.
            waits.append(60.0)

        # Never fall back to ordinary transient-error backoff for a
        # recognized rate-limit response with unusable timing headers.
        if resp.status_code in (403, 429) and not waits:
            waits.append(60.0)

        return max(waits) if waits else None

    async def _invalidate_installation_token(
        self, installation_id: int, failed_token: str | None
    ) -> None:
        if not failed_token:
            return

        lock = self._refresh_locks.setdefault(installation_id, asyncio.Lock())
        async with lock:
            cached_token = self._installation_tokens.get(installation_id, ("", 0.0))[0]
            if cached_token == failed_token:
                self._installation_tokens.pop(installation_id, None)

    async def request(
        self,
        method: str,
        path: str,
        installation_id: int,
        **kwargs: Any,
    ) -> Any:
        headers = await self._inst_headers(installation_id)

        async def refresh(failed: dict[str, str]) -> dict[str, str]:
            await self._invalidate_installation_token(
                installation_id, self._token_from_headers(failed)
            )
            return await self._inst_headers(installation_id)

        return await self._send(method, path, headers, refresh, **kwargs)

    async def request_as_app(self, method: str, path: str, **kwargs: Any) -> Any:
        """Call an endpoint as the GitHub App, with the same retry policy."""

        async def refresh(failed: dict[str, str]) -> dict[str, str]:
            # A long rate-limit wait can outlive the previous JWT.
            return self._app_headers()

        return await self._send(method, path, self._app_headers(), refresh, **kwargs)

    async def _send(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        refresh: Callable[[dict[str, str]], Awaitable[dict[str, str]]],
        **kwargs: Any,
    ) -> Any:
        """Send a request, refreshing credentials once and retrying failures."""
        method = method.upper()
        max_retries = 3
        backoff = 1.0
        total_retry_wait = 0.0
        token_refresh_attempted = False
        retryable_method = method in {"GET", "HEAD", "OPTIONS", "PUT", "DELETE"}

        # One extra iteration guarantees a request with a refreshed token,
        # even if the 401 arrives on the final normal retry.
        for attempt in range(max_retries + 2):
            try:
                resp = await self._http.request(method, path, headers=headers, **kwargs)
                if resp.status_code == 404:
                    raise httpx.HTTPStatusError(
                        "Not found", request=resp.request, response=resp
                    )

                if resp.status_code == 401 and not token_refresh_attempted:
                    headers = await refresh(headers)
                    token_refresh_attempted = True
                    continue

                secondary_limit = False
                if resp.status_code == 403:
                    response_text = resp.text.lower()
                    secondary_limit = (
                        "secondary rate limit" in response_text
                        or "secondary-rate-limit" in response_text
                    )
                rate_limited = resp.status_code == 429 or (
                    resp.status_code == 403
                    and (
                        "Retry-After" in resp.headers
                        or secondary_limit
                        or resp.headers.get("X-RateLimit-Remaining") == "0"
                    )
                )
                gateway_error = resp.status_code in (502, 503, 504)
                retryable_response = rate_limited or (
                    retryable_method and gateway_error
                )

                if attempt < max_retries and retryable_response:
                    if rate_limited:
                        wait = self._rate_limit_wait(
                            resp, secondary_limit=secondary_limit
                        )
                        sleep_time = wait if wait is not None else backoff
                    else:
                        sleep_time = backoff

                    if total_retry_wait + sleep_time <= MAX_RETRY_WAIT_SECONDS:
                        log.warning(
                            "GitHub API %s %s returned status %d. Retrying in %.1fs "
                            "(attempt %d/%d)",
                            method,
                            path,
                            resp.status_code,
                            sleep_time,
                            attempt + 1,
                            max_retries,
                        )
                        await asyncio.sleep(sleep_time)
                        total_retry_wait += sleep_time
                        backoff = min(backoff * 2.0, 30.0)
                        continue

                resp.raise_for_status()
                if resp.content:
                    return resp.json()
                return {}

            except httpx.ReadTimeout:
                if (
                    not retryable_method
                    or attempt >= max_retries
                    or total_retry_wait + backoff > MAX_RETRY_WAIT_SECONDS
                ):
                    raise
                await asyncio.sleep(backoff)
                total_retry_wait += backoff
                backoff = min(backoff * 2.0, 30.0)

            except httpx.RequestError as exc:
                if (
                    not retryable_method
                    or attempt >= max_retries
                    or total_retry_wait + backoff > MAX_RETRY_WAIT_SECONDS
                ):
                    raise
                log.warning(
                    "GitHub API request network error on %s %s: %s. Retrying in %.1fs...",
                    method,
                    path,
                    exc,
                    backoff,
                )
                await asyncio.sleep(backoff)
                total_retry_wait += backoff
                backoff = min(backoff * 2.0, 30.0)

    async def get(self, path: str, installation_id: int, **kwargs: Any) -> Any:
        return await self.request("GET", path, installation_id, **kwargs)

    async def post(self, path: str, installation_id: int, **kwargs: Any) -> Any:
        return await self.request("POST", path, installation_id, **kwargs)

    async def patch(self, path: str, installation_id: int, **kwargs: Any) -> Any:
        return await self.request("PATCH", path, installation_id, **kwargs)

    async def delete(self, path: str, installation_id: int, **kwargs: Any) -> Any:
        return await self.request("DELETE", path, installation_id, **kwargs)

    # Pagination

    async def paginate(
        self,
        path: str,
        installation_id: int,
        *,
        params: dict[str, Any] | None = None,
        per_page: int = 100,
        max_pages: int = MAX_PAGES,
        extract: str | None = None,
        require_complete: bool = False,
    ) -> list[dict]:
        """
        Walk a paginated GitHub collection endpoint and return every item
        up to the configured page cap.

        The caller receives all collected items. If the page cap is reached,
        a warning is emitted because the returned collection may be truncated.

        ``extract`` names the key holding the list for endpoints that wrap
        their results in an object.
        """
        items: list[dict] = []
        page = 1

        while page <= max_pages:
            result = await self.get(
                path,
                installation_id,
                params={**(params or {}), "per_page": per_page, "page": page},
            )

            batch = (
                result.get(extract, None if require_complete else [])
                if extract
                else result
            )
            if not isinstance(batch, list):
                if require_complete:
                    raise ValueError(f"Unexpected GitHub page for {path}")
                log.warning(
                    "Unexpected paginated payload for %s (page %d): %s",
                    path,
                    page,
                    type(batch).__name__,
                )
                return items

            items.extend(batch)

            if len(batch) < per_page:
                return items

            page += 1

        if require_complete:
            raise ValueError(f"GitHub pagination exceeded the page limit for {path}")
        log.warning(
            "Pagination for %s reached the %d-page cap; results may be truncated",
            path,
            max_pages,
        )
        return items

    async def count_assigned_open_issues(
        self,
        owner: str,
        repo: str,
        login: str,
        installation_id: int,
        *,
        max_pages: int = MAX_PAGES,
    ) -> int:
        """Count open issues assigned to a user, excluding pull requests."""
        items = await self.paginate(
            f"/repos/{owner}/{repo}/issues",
            installation_id,
            params={
                "assignee": login,
                "state": "open",
            },
            per_page=100,
            max_pages=max_pages,
        )

        return sum(1 for item in items if "pull_request" not in item)

    async def _paginate_app(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        per_page: int = 100,
        max_pages: int = MAX_PAGES,
    ) -> list[dict]:
        """Paginate an endpoint authenticated as the GitHub App."""
        items: list[dict] = []
        page = 1
        max_retries = 3

        while page <= max_pages:
            backoff = 1.0
            total_retry_wait = 0.0

            for attempt in range(max_retries + 1):
                try:
                    resp = await self._http.get(
                        path,
                        headers=self._app_headers(),
                        params={
                            **(params or {}),
                            "per_page": per_page,
                            "page": page,
                        },
                    )

                    secondary_limit = False
                    if resp.status_code == 403:
                        response_text = resp.text.lower()
                        secondary_limit = (
                            "secondary rate limit" in response_text
                            or "secondary-rate-limit" in response_text
                        )
                    rate_limited = resp.status_code == 429 or (
                        resp.status_code == 403
                        and (
                            "Retry-After" in resp.headers
                            or secondary_limit
                            or resp.headers.get("X-RateLimit-Remaining") == "0"
                        )
                    )
                    gateway_error = resp.status_code in (502, 503, 504)
                    if attempt < max_retries and (rate_limited or gateway_error):
                        if rate_limited:
                            wait = self._rate_limit_wait(
                                resp, secondary_limit=secondary_limit
                            )
                            sleep_time = wait if wait is not None else backoff
                        else:
                            sleep_time = backoff

                        if total_retry_wait + sleep_time <= MAX_RETRY_WAIT_SECONDS:
                            log.warning(
                                "GitHub App API %s page %d returned status %d. "
                                "Retrying in %.1fs (attempt %d/%d)",
                                path,
                                page,
                                resp.status_code,
                                sleep_time,
                                attempt + 1,
                                max_retries,
                            )
                            await asyncio.sleep(sleep_time)
                            total_retry_wait += sleep_time
                            backoff = min(backoff * 2.0, 30.0)
                            continue

                    resp.raise_for_status()
                    batch = resp.json()
                    break

                except httpx.RequestError as exc:
                    if (
                        attempt >= max_retries
                        or total_retry_wait + backoff > MAX_RETRY_WAIT_SECONDS
                    ):
                        raise

                    log.warning(
                        "GitHub App API network error on %s page %d: %s. "
                        "Retrying in %.1fs...",
                        path,
                        page,
                        exc,
                        backoff,
                    )
                    await asyncio.sleep(backoff)
                    total_retry_wait += backoff
                    backoff = min(backoff * 2.0, 30.0)
            else:
                raise RuntimeError(
                    f"Unable to fetch paginated GitHub App endpoint: {path}"
                )

            if not isinstance(batch, list):
                log.warning(
                    "Unexpected app-level paginated payload for %s (page %d): %s",
                    path,
                    page,
                    type(batch).__name__,
                )
                return items

            items.extend(batch)

            if len(batch) < per_page:
                return items

            page += 1

        log.warning(
            "App-level pagination for %s reached the %d-page cap; "
            "results may be truncated",
            path,
            max_pages,
        )
        return items

    # High-level helpers

    async def get_file_content(
        self,
        owner: str,
        repo: str,
        path: str,
        installation_id: int = 0,
        ref: str | None = None,
    ) -> str | None:
        """Returns base64-encoded file content or None if not found."""
        try:
            params = {"ref": ref} if ref else None
            if installation_id:
                data = await self.get(
                    f"/repos/{owner}/{repo}/contents/{path}",
                    installation_id,
                    params=params,
                )
            else:
                resp = await self._http.get(
                    f"/repos/{owner}/{repo}/contents/{path}",
                    headers=self._app_headers(),
                    params=params,
                )
                if resp.status_code == 404:
                    return None
                resp.raise_for_status()
                data = resp.json()
            return data.get("content")
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return None
            raise

    async def post_comment(
        self, owner: str, repo: str, number: int, body: str, installation_id: int
    ) -> None:
        await self.post(
            f"/repos/{owner}/{repo}/issues/{number}/comments",
            installation_id,
            json={"body": body},
        )

    async def list_issue_comments(
        self,
        owner: str,
        repo: str,
        number: int,
        installation_id: int,
        *,
        require_complete: bool = False,
    ) -> list[dict]:
        return await self.paginate(
            f"/repos/{owner}/{repo}/issues/{number}/comments",
            installation_id,
            require_complete=require_complete,
        )

    async def list_issue_timeline(
        self,
        owner: str,
        repo: str,
        number: int,
        installation_id: int,
    ) -> list[dict]:
        """Return the timeline events for an issue, including actor attribution."""
        return await self.paginate(
            f"/repos/{owner}/{repo}/issues/{number}/timeline",
            installation_id,
        )

    async def update_comment(
        self,
        owner: str,
        repo: str,
        comment_id: int,
        body: str,
        installation_id: int,
    ) -> None:
        await self.patch(
            f"/repos/{owner}/{repo}/issues/comments/{comment_id}",
            installation_id,
            json={"body": body},
        )

    async def list_labels(
        self, owner: str, repo: str, installation_id: int
    ) -> list[dict]:
        """List all labels in a repository across all pages."""
        return await self.paginate(
            f"/repos/{owner}/{repo}/labels",
            installation_id,
        )

    async def add_label(
        self,
        owner: str,
        repo: str,
        number: int,
        label: str,
        installation_id: int,
        create_if_missing: Literal[False] = False,
    ) -> bool:
        """Apply an existing repository label and report whether it was applied."""
        encoded_label = urllib.parse.quote(label, safe="")
        try:
            await self.get(
                f"/repos/{owner}/{repo}/labels/{encoded_label}", installation_id
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            log.warning(
                "Skipping missing repository label %r on %s/%s", label, owner, repo
            )
            return False
        await self.post(
            f"/repos/{owner}/{repo}/issues/{number}/labels",
            installation_id,
            json={"labels": [label]},
        )
        return True

    async def remove_label(
        self, owner: str, repo: str, number: int, label: str, installation_id: int
    ) -> None:
        """Remove a label from an issue/PR, tolerating it already being absent."""
        try:
            await self.delete(
                f"/repos/{owner}/{repo}/issues/{number}/labels/"
                f"{urllib.parse.quote(label, safe='')}",
                installation_id,
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise

    async def add_assignees(
        self,
        owner: str,
        repo: str,
        number: int,
        assignees: list[str],
        installation_id: int,
    ) -> None:
        await self.post(
            f"/repos/{owner}/{repo}/issues/{number}/assignees",
            installation_id,
            json={"assignees": assignees},
        )

    async def request_reviewers(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        reviewers: list[str],
        installation_id: int,
    ) -> None:
        """Request reviews from one or more reviewers on a pull request."""
        if not reviewers:
            return

        await self.post(
            f"/repos/{owner}/{repo}/pulls/{pr_number}/requested_reviewers",
            installation_id,
            json={"reviewers": reviewers},
        )

    async def remove_assignees(
        self,
        owner: str,
        repo: str,
        number: int,
        assignees: list[str],
        installation_id: int,
    ) -> None:
        await self.delete(
            f"/repos/{owner}/{repo}/issues/{number}/assignees",
            installation_id,
            json={"assignees": assignees},
        )

    async def get_issue(
        self,
        owner: str,
        repo: str,
        number: int,
        installation_id: int,
    ) -> dict:
        """Fetch one issue by number."""
        return await self.get(
            f"/repos/{owner}/{repo}/issues/{number}",
            installation_id,
        )

    async def close_issue(
        self, owner: str, repo: str, number: int, installation_id: int
    ) -> None:
        await self.patch(
            f"/repos/{owner}/{repo}/issues/{number}",
            installation_id,
            json={"state": "closed", "state_reason": "not_planned"},
        )

    async def list_issues(
        self, owner: str, repo: str, installation_id: int, **params: Any
    ) -> list[dict]:
        """List issues across every page — repos with >100 open issues need this."""
        return await self.paginate(
            f"/repos/{owner}/{repo}/issues",
            installation_id,
            params=params,
        )

    async def get_pull_request(
        self, owner: str, repo: str, pr_number: int, installation_id: int
    ) -> dict:
        """Fetch a single pull request payload including mergeability fields."""
        return await self.get(
            f"/repos/{owner}/{repo}/pulls/{pr_number}",
            installation_id,
        )

    async def list_open_pull_requests(
        self,
        owner: str,
        repo: str,
        installation_id: int,
        *,
        base: str | None = None,
    ) -> list[dict]:
        """List open pull requests, optionally filtered by target base branch."""
        params: dict[str, str] = {"state": "open"}
        if base is not None:
            params["base"] = base
        return await self.paginate(
            f"/repos/{owner}/{repo}/pulls",
            installation_id,
            params=params,
        )

    async def list_pr_files(
        self, owner: str, repo: str, pr_number: int, installation_id: int
    ) -> list[dict]:
        return await self.paginate(
            f"/repos/{owner}/{repo}/pulls/{pr_number}/files",
            installation_id,
        )

    async def list_pr_commits(
        self, owner: str, repo: str, pr_number: int, installation_id: int
    ) -> list[dict]:
        return await self.paginate(
            f"/repos/{owner}/{repo}/pulls/{pr_number}/commits",
            installation_id,
        )

    async def list_pr_reviews(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        installation_id: int,
        *,
        max_pages: int = MAX_PAGES,
    ) -> list[dict]:
        return await self.paginate(
            f"/repos/{owner}/{repo}/pulls/{pr_number}/reviews",
            installation_id,
            max_pages=max_pages,
        )

    async def list_pull_requests_for_commit(
        self,
        owner: str,
        repo: str,
        sha: str,
        installation_id: int,
    ) -> list[dict]:
        return await self.paginate(
            f"/repos/{owner}/{repo}/commits/{sha}/pulls",
            installation_id,
            require_complete=True,
        )

    async def list_check_runs(
        self,
        owner: str,
        repo: str,
        sha: str,
        installation_id: int,
    ) -> list[dict]:
        return await self.paginate(
            f"/repos/{owner}/{repo}/commits/{sha}/check-runs",
            installation_id,
            params={"filter": "latest"},
            extract="check_runs",
            require_complete=True,
        )

    async def list_check_suites(
        self,
        owner: str,
        repo: str,
        sha: str,
        installation_id: int,
    ) -> list[dict]:
        return await self.paginate(
            f"/repos/{owner}/{repo}/commits/{sha}/check-suites",
            installation_id,
            extract="check_suites",
            require_complete=True,
        )

    async def get_combined_status(
        self, owner: str, repo: str, sha: str, installation_id: int
    ) -> dict:
        return await self.get(
            f"/repos/{owner}/{repo}/commits/{sha}/status", installation_id
        )

    async def get_user(self, login: str, installation_id: int) -> dict:
        return await self.get(f"/users/{login}", installation_id)

    async def search_issues(
        self,
        query: str,
        installation_id: int,
        *,
        per_page: int = 100,
        page: int = 1,
        sort: str | None = None,
        order: str | None = None,
    ) -> dict:
        """
        Run a GitHub issue/PR search and return one result page.
        """
        params: dict[str, Any] = {
            "q": query,
            "per_page": per_page,
            "page": page,
        }
        if sort:
            params["sort"] = sort
        if order:
            params["order"] = order

        return await self.get("/search/issues", installation_id, params=params)

    async def paginate_search(
        self,
        query: str,
        installation_id: int,
        *,
        per_page: int = 100,
        max_pages: int = MAX_PAGES,
        sort: str | None = None,
        order: str | None = None,
    ) -> list[dict]:
        """
        Return all matching search results up to the configured page cap.
        """
        items: list[dict] = []
        page = 1

        while page <= max_pages:
            result = await self.search_issues(
                query,
                installation_id,
                per_page=per_page,
                page=page,
                sort=sort,
                order=order,
            )

            batch = result.get("items", [])
            if not isinstance(batch, list):
                log.warning(
                    "Unexpected search payload for %s (page %d): %s",
                    query,
                    page,
                    type(batch).__name__,
                )
                return items

            items.extend(batch)

            if len(batch) < per_page:
                return items

            page += 1

        log.warning(
            "Search pagination for %s reached the %d-page cap; "
            "results may be truncated",
            query,
            max_pages,
        )
        return items

    async def get_collaborator_permission(
        self,
        owner: str,
        repo: str,
        login: str,
        installation_id: int,
    ) -> str:
        data = await self._get_collaborator_access(owner, repo, login, installation_id)
        return data.get("permission", "none")

    async def get_collaborator_role(
        self,
        owner: str,
        repo: str,
        login: str,
        installation_id: int,
    ) -> str | None:
        repo_path = f"/repos/{owner}/{repo}"
        try:
            data = await self._get_collaborator_access(
                owner, repo, login, installation_id
            )
        except httpx.HTTPStatusError as exc:
            permission_path = f"{repo_path}/collaborators/{login}/permission"
            if (
                exc.response.status_code != 404
                or exc.request.url.path.casefold() != permission_path.casefold()
            ):
                raise
            # GitHub can also mask an inaccessible repository with a 404.
            await self.get(repo_path, installation_id)
            return "none"
        role = data.get("role_name")
        if isinstance(role, str) and role in STANDARD_REPOSITORY_ROLES:
            return role
        permission = data.get("permission")
        return (
            permission
            if isinstance(permission, str) and permission in STANDARD_REPOSITORY_ROLES
            else None
        )

    async def _get_collaborator_access(
        self,
        owner: str,
        repo: str,
        login: str,
        installation_id: int,
    ) -> dict:
        return await self.get(
            f"/repos/{owner}/{repo}/collaborators/{login}/permission",
            installation_id,
        )

    async def list_team_members(
        self, org: str, team_slug: str, installation_id: int
    ) -> list[dict]:
        try:
            return await self.get(
                f"/orgs/{org}/teams/{team_slug}/members",
                installation_id,
                params={"per_page": 100},
            )
        except Exception:
            return []

    async def list_installations(self) -> list[dict]:
        """Every installation of this app, across all pages."""
        return await self._paginate_app("/app/installations")

    async def list_installation_repos(self, installation_id: int) -> list[dict]:
        """Every repo an installation can see — the response wraps them in an object."""
        return await self.paginate(
            "/installation/repositories",
            installation_id,
            extract="repositories",
        )

    async def create_pr_review_comment(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        body: str,
        path: str,
        line: int,
        commit_sha: str,
        installation_id: int,
    ) -> None:
        try:
            await self.post(
                f"/repos/{owner}/{repo}/pulls/{pr_number}/comments",
                installation_id,
                json={
                    "body": body,
                    "path": path,
                    "line": line,
                    "side": "RIGHT",
                    "commit_id": commit_sha,
                },
            )
        except Exception as exc:
            log.warning("Inline comment failed (path=%s line=%d): %s", path, line, exc)

    async def list_commits(
        self,
        owner: str,
        repo: str,
        installation_id: int,
        *,
        path: str | None = None,
        per_page: int = 30,
    ) -> list[dict]:
        """
        Recent commits on the default branch, optionally scoped to one path.

        Scoping by path is what makes reviewer recommendation cheap: GitHub does
        the history walk server-side and returns only the commits that touched
        that directory, so one request answers "who has worked here lately".
        """
        params: dict[str, Any] = {"per_page": per_page}
        if path:
            params["path"] = path

        result = await self.get(
            f"/repos/{owner}/{repo}/commits", installation_id, params=params
        )
        return result if isinstance(result, list) else []

    async def close(self) -> None:
        await self._http.aclose()
