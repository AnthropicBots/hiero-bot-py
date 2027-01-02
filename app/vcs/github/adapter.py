"""Normalized VCS adapter for GitHub, built on the GitHub transport client."""

from __future__ import annotations

import asyncio
import time
import urllib.parse
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

import httpx
import jwt

from app.vcs.auth import AuthContext
from app.vcs.capabilities import VcsCapability
from app.vcs.constants import MAX_PAGES
from app.vcs.errors import (
    VcsAuthenticationError,
    VcsError,
    VcsNotFoundError,
    VcsPermissionError,
    VcsProviderError,
    VcsRateLimitError,
    VcsResponseError,
    VcsTransportError,
    require_operation_capability,
)
from app.vcs.github import mapping
from app.vcs.github.client import GitHubClient, GitHubPrivateKeyError
from app.vcs.models import (
    CiCheck,
    CiCheckSuite,
    CombinedCiStatus,
    Commit,
    Contributor,
    Issue,
    IssueComment,
    Label,
    PullRequest,
    PullRequestFile,
    RepositoryPermission,
    Review,
    TimelineEvent,
)
from app.vcs.types import RepositoryRef, TeamRef

_NEW_LABEL_COLOR = "ededed"

# How long a looked-up installation is trusted before asking GitHub again.
_INSTALLATION_TTL_SECONDS = 300.0

# GitHub cuts these pull request collections off without saying so.
_MAX_PR_COMMITS = 250
_MAX_PR_FILES = 3000

_CAPABILITIES = frozenset(
    {
        VcsCapability.ISSUES_READ,
        VcsCapability.ISSUES_WRITE,
        VcsCapability.PULL_REQUESTS_READ,
        VcsCapability.REVIEWS_READ,
        VcsCapability.REVIEWS_WRITE,
        VcsCapability.COMMITS_READ,
        VcsCapability.CONTRIBUTORS_READ,
        VcsCapability.REPOSITORY_PERMISSIONS_READ,
        VcsCapability.TEAMS_READ,
        VcsCapability.CHECKS_READ,
        VcsCapability.REPOSITORY_FILES_READ,
    }
)


def _segment(value: str, name: str) -> str:
    """Reject values that would change which URL a request reaches."""
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    if value in {"", ".", ".."} or any(c.isspace() or c in "/\\?#%" for c in value):
        raise ValueError(f"{name} is not a valid path segment")
    return value


def _path(value: str, name: str) -> str:
    """Validate a slash-separated path or revision and URL-encode it."""
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    if any(part in {"", ".", ".."} for part in value.split("/")):
        raise ValueError(f"{name} contains an empty or traversal segment")
    return urllib.parse.quote(value, safe="/")


def _text(value: str, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    if not value.strip():
        raise ValueError(f"{name} must not be blank")
    return value


def _label(value: str) -> str:
    # "." and "" collapse the label URL into the one that removes every label.
    if _text(value, "label") in {".", ".."}:
        raise ValueError("label must not be a dot segment")
    return value


def _names(values: list[str], name: str) -> list[str]:
    if not isinstance(values, (list, tuple)):
        raise TypeError(f"{name} must be a list of names")
    return [_text(value, name) for value in values]


def _positive(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _status_error(exc: httpx.HTTPStatusError, forge: str) -> VcsProviderError:
    response = exc.response
    status = response.status_code
    error: type[VcsProviderError] = VcsProviderError
    if status == 429 or (
        status == 403
        and (
            "Retry-After" in response.headers
            or response.headers.get("X-RateLimit-Remaining") == "0"
            or "secondary rate limit" in response.text.lower()
        )
    ):
        error = VcsRateLimitError
    elif status == 401:
        error = VcsAuthenticationError
    elif status == 403:
        error = VcsPermissionError
    elif status == 404:
        error = VcsNotFoundError
    return error(
        f"GitHub request failed with status {status}",
        forge=forge,
        status_code=status,
    )


class GitHubAdapter:
    """Implements the VCS capability protocols for github.com.

    The installation is taken from the ``github_installation_id`` credential
    when present. Otherwise it is looked up from the repository or team and
    cached for five minutes, or until GitHub refuses a request for it. ``get_user`` has no scope to look up, so ``contributors.read`` is
    advertised only when the credential is present.
    """

    forge = "github.com"

    def __init__(
        self,
        auth: AuthContext | None = None,
        *,
        client: GitHubClient | None = None,
    ) -> None:
        if auth is not None and client is not None:
            raise ValueError("provide auth or client, not both")
        self._client = client if client is not None else GitHubClient(auth)
        # Looked-up installations only: scope path -> (id, expiry).
        self._installation_ids: dict[str, tuple[int, float]] = {}
        self._installation_locks: dict[str, asyncio.Lock] = {}

    @property
    def capabilities(self) -> frozenset[str]:
        if self._client.installation_id is None:
            return _CAPABILITIES - {VcsCapability.CONTRIBUTORS_READ}
        return _CAPABILITIES

    @property
    def client(self) -> GitHubClient:
        """The provider-specific transport, for GitHub-only infrastructure."""
        return self._client

    async def close(self) -> None:
        await self._client.close()

    # Internals

    def _require(
        self,
        operation: str,
        *,
        repository: RepositoryRef | None = None,
        team: TeamRef | None = None,
    ) -> None:
        require_operation_capability(
            self.capabilities,
            operation,
            forge=self.forge,
            repository=repository,
            team=team,
        )

    def _repo(self, operation: str, repository: RepositoryRef) -> str:
        """Check capability and scope, then return the repository API path."""
        self._require(operation, repository=repository)
        _segment(repository.owner, "owner")
        return f"/repos/{repository.owner}/{repository.name}"

    @contextmanager
    def _errors(self) -> Iterator[None]:
        """Translate provider failures into the VCS error hierarchy."""
        try:
            yield
        except VcsError:
            raise
        except httpx.HTTPStatusError as exc:
            error = _status_error(exc, self.forge)
            # A refusal can mean the app was reinstalled or the repository
            # moved, so look that installation up again next time.
            if isinstance(
                error,
                (VcsAuthenticationError, VcsPermissionError, VcsNotFoundError),
            ):
                self._forget_installations(exc.request.url.path)
            raise error from exc
        except httpx.RequestError as exc:
            raise VcsTransportError(
                "GitHub could not be reached", forge=self.forge
            ) from exc
        except (jwt.PyJWTError, GitHubPrivateKeyError) as exc:
            raise VcsAuthenticationError(
                "GitHub App credentials are unusable", forge=self.forge
            ) from exc
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise VcsResponseError(
                f"Unexpected or incomplete GitHub response: {exc}",
                forge=self.forge,
            ) from exc

    def _forget_installations(self, request_path: str) -> None:
        """Drop only the cached lookups that a refused request relied on."""
        parts = request_path.casefold().strip("/").split("/")
        if parts[0] == "repos" and len(parts) >= 3:
            self._installation_ids.pop(
                f"/repos/{parts[1]}/{parts[2]}/installation", None
            )
        elif parts[0] == "orgs" and len(parts) >= 2:
            self._installation_ids.pop(f"/orgs/{parts[1]}/installation", None)
        elif parts[:2] == ["app", "installations"] and parts[-1] == "access_tokens":
            # The installation itself is gone, for every scope that used it.
            self._installation_ids = {
                key: value
                for key, value in self._installation_ids.items()
                if str(value[0]) != parts[2]
            }

    def _installation_path(self, scope: RepositoryRef | TeamRef | None) -> str:
        if isinstance(scope, RepositoryRef):
            return f"/repos/{scope.owner}/{scope.name}/installation"
        if isinstance(scope, TeamRef):
            return f"/orgs/{scope.organization}/installation"
        raise VcsAuthenticationError(
            "This operation requires the github_installation_id credential",
            forge=self.forge,
        )

    async def _installation(self, scope: RepositoryRef | TeamRef | None) -> int:
        if self._client.installation_id is not None:
            return self._client.installation_id
        path = self._installation_path(scope)
        key = path.casefold()
        # One lookup per scope, however many callers arrive together.
        async with self._installation_locks.setdefault(key, asyncio.Lock()):
            cached = self._installation_ids.get(key)
            if cached and time.monotonic() < cached[1]:
                return cached[0]
            data = await self._client.request_as_app("GET", path)
            installation_id = int(data["id"])
            self._installation_ids[key] = (
                installation_id,
                time.monotonic() + _INSTALLATION_TTL_SECONDS,
            )
            return installation_id

    async def _refreshed_installation(self, scope: RepositoryRef, used: int) -> int:
        """Look the installation up again after a result that may be stale."""
        if self._client.installation_id is not None:
            return used
        self._installation_ids.pop(self._installation_path(scope).casefold(), None)
        return await self._installation(scope)

    async def _pages(
        self,
        path: str,
        installation_id: int,
        *,
        params: dict[str, Any] | None = None,
        extract: str | None = None,
    ) -> AsyncIterator[tuple[Any, list[dict[str, Any]]]]:
        """Yield each payload and its validated items.

        Raises instead of returning a silently truncated result.
        """
        per_page = 100
        for page in range(1, MAX_PAGES + 1):
            data = await self._client.get(
                path,
                installation_id,
                params={**(params or {}), "per_page": per_page, "page": page},
            )
            batch = data[extract] if extract else data
            if not isinstance(batch, list) or not all(
                isinstance(item, dict) for item in batch
            ):
                raise TypeError(f"expected a list of objects from {path}")
            yield data, batch
            if len(batch) < per_page:
                return
        raise ValueError(f"pagination exceeded the page limit for {path}")

    async def _collect(
        self,
        path: str,
        installation_id: int,
        *,
        params: dict[str, Any] | None = None,
        limit: int | None = None,
        keep: Callable[[dict[str, Any]], bool] = lambda item: True,
    ) -> list[dict[str, Any]]:
        """Collect a list endpoint, stopping at ``limit`` matches."""
        items: list[dict[str, Any]] = []
        async for _, batch in self._pages(path, installation_id, params=params):
            items.extend(item for item in batch if keep(item))
            if limit is not None and len(items) >= limit:
                return items[:limit]
        return items

    async def _require_whole_pull_request(
        self,
        repository: RepositoryRef,
        number: int,
        installation_id: int,
        field: str,
        received: int,
    ) -> None:
        """Compare a capped collection with the pull request's own count."""
        data = await self._client.get_pull_request(
            repository.owner, repository.name, number, installation_id
        )
        if data[field] > received:
            raise ValueError(
                f"GitHub returned {received} of {data[field]} {field.replace('_', ' ')}"
            )

    # IssuesCapability

    async def count_assigned_open_issues(
        self,
        repository: RepositoryRef,
        login: str,
        *,
        max_pages: int = MAX_PAGES,
    ) -> int:
        base = self._repo("issues.count_assigned_open_issues", repository)
        _segment(login, "login")
        _positive(max_pages, "max_pages")
        with self._errors():
            items = await self._client.paginate(
                f"{base}/issues",
                await self._installation(repository),
                params={"assignee": login, "state": "open"},
                max_pages=max_pages,
                require_complete=True,
            )
            return sum(1 for item in items if "pull_request" not in item)

    async def post_comment(
        self, repository: RepositoryRef, issue_number: int, body: str
    ) -> None:
        self._repo("issues.post_comment", repository)
        _positive(issue_number, "issue_number")
        _text(body, "body")
        with self._errors():
            await self._client.post_comment(
                repository.owner,
                repository.name,
                issue_number,
                body,
                await self._installation(repository),
            )

    async def list_issue_comments(
        self,
        repository: RepositoryRef,
        issue_number: int,
        *,
        require_complete: bool = True,
    ) -> list[IssueComment]:
        self._repo("issues.list_issue_comments", repository)
        _positive(issue_number, "issue_number")
        with self._errors():
            items = await self._client.list_issue_comments(
                repository.owner,
                repository.name,
                issue_number,
                await self._installation(repository),
                require_complete=require_complete,
            )
            return [
                mapping.issue_comment(repository, issue_number, item) for item in items
            ]

    async def list_issue_timeline(
        self, repository: RepositoryRef, issue_number: int
    ) -> list[TimelineEvent]:
        base = self._repo("issues.list_issue_timeline", repository)
        _positive(issue_number, "issue_number")
        with self._errors():
            items = await self._collect(
                f"{base}/issues/{issue_number}/timeline",
                await self._installation(repository),
            )
            return [
                mapping.timeline_event(repository, issue_number, item) for item in items
            ]

    async def update_comment(
        self, repository: RepositoryRef, comment_id: str, body: str
    ) -> None:
        self._repo("issues.update_comment", repository)
        if not isinstance(comment_id, str):
            raise TypeError("comment_id must be a string")
        if not (comment_id.isascii() and comment_id.isdigit()):
            raise ValueError("comment_id must be a numeric GitHub identifier")
        _text(body, "body")
        with self._errors():
            await self._client.update_comment(
                repository.owner,
                repository.name,
                int(comment_id),
                body,
                await self._installation(repository),
            )

    async def list_labels(self, repository: RepositoryRef) -> list[Label]:
        base = self._repo("issues.list_labels", repository)
        with self._errors():
            items = await self._collect(
                f"{base}/labels", await self._installation(repository)
            )
            return [mapping.label(repository, item) for item in items]

    async def add_label(
        self,
        repository: RepositoryRef,
        issue_number: int,
        label: str,
        *,
        create_if_missing: bool = False,
    ) -> bool:
        base = self._repo("issues.add_label", repository)
        _positive(issue_number, "issue_number")
        _label(label)
        with self._errors():
            inst = await self._installation(repository)
            args = (repository.owner, repository.name, issue_number, label, inst)
            if await self._client.add_label(*args):
                return True
            if not create_if_missing:
                return False
            try:
                await self._client.post(
                    f"{base}/labels",
                    inst,
                    json={"name": label, "color": _NEW_LABEL_COLOR},
                )
            except httpx.HTTPStatusError as exc:
                # 422 means another caller created it first.
                if exc.response.status_code != 422:
                    raise
            return await self._client.add_label(*args)

    async def remove_label(
        self, repository: RepositoryRef, issue_number: int, label: str
    ) -> None:
        self._repo("issues.remove_label", repository)
        _positive(issue_number, "issue_number")
        _label(label)
        with self._errors():
            await self._client.remove_label(
                repository.owner,
                repository.name,
                issue_number,
                label,
                await self._installation(repository),
            )

    async def add_assignees(
        self, repository: RepositoryRef, issue_number: int, assignees: list[str]
    ) -> None:
        self._repo("issues.add_assignees", repository)
        _positive(issue_number, "issue_number")
        assignees = _names(assignees, "assignees")
        with self._errors():
            await self._client.add_assignees(
                repository.owner,
                repository.name,
                issue_number,
                assignees,
                await self._installation(repository),
            )

    async def remove_assignees(
        self, repository: RepositoryRef, issue_number: int, assignees: list[str]
    ) -> None:
        self._repo("issues.remove_assignees", repository)
        _positive(issue_number, "issue_number")
        assignees = _names(assignees, "assignees")
        with self._errors():
            await self._client.remove_assignees(
                repository.owner,
                repository.name,
                issue_number,
                assignees,
                await self._installation(repository),
            )

    async def get_issue(self, repository: RepositoryRef, issue_number: int) -> Issue:
        self._repo("issues.get_issue", repository)
        _positive(issue_number, "issue_number")
        with self._errors():
            data = await self._client.get_issue(
                repository.owner,
                repository.name,
                issue_number,
                await self._installation(repository),
            )
            return mapping.issue(repository, data)

    async def close_issue(self, repository: RepositoryRef, issue_number: int) -> None:
        self._repo("issues.close_issue", repository)
        _positive(issue_number, "issue_number")
        with self._errors():
            await self._client.close_issue(
                repository.owner,
                repository.name,
                issue_number,
                await self._installation(repository),
            )

    async def list_issues(
        self,
        repository: RepositoryRef,
        *,
        state: str | None = None,
        assignee: str | None = None,
        labels: tuple[str, ...] = (),
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
    ) -> list[Issue]:
        """List issues, excluding pull requests.

        ``since`` and ``until`` bound the last update time, inclusively.
        """
        base = self._repo("issues.list_issues", repository)
        for name, value in (("since", since), ("until", until)):
            if value is not None and value.utcoffset() is None:
                raise ValueError(f"{name} must be timezone-aware")
        if limit is not None:
            _positive(limit, "limit")
        if isinstance(labels, str) or any("," in label for label in labels):
            raise ValueError("labels must be a sequence of names without commas")

        params: dict[str, Any] = {}
        if state is not None:
            params["state"] = state
        if assignee is not None:
            params["assignee"] = assignee
        if labels:
            params["labels"] = ",".join(labels)
        if since is not None:
            params["since"] = since.isoformat()

        def keep(item: dict[str, Any]) -> bool:
            if "pull_request" in item:
                return False
            return until is None or datetime.fromisoformat(item["updated_at"]) <= until

        with self._errors():
            items = await self._collect(
                f"{base}/issues",
                await self._installation(repository),
                params=params,
                limit=limit,
                keep=keep,
            )
            return [mapping.issue(repository, item) for item in items]

    # PullRequestsCapability

    async def get_pull_request(
        self, repository: RepositoryRef, pull_request_number: int
    ) -> PullRequest:
        self._repo("pull_requests.get_pull_request", repository)
        _positive(pull_request_number, "pull_request_number")
        with self._errors():
            data = await self._client.get_pull_request(
                repository.owner,
                repository.name,
                pull_request_number,
                await self._installation(repository),
            )
            return mapping.pull_request(repository, data)

    async def list_open_pull_requests(
        self, repository: RepositoryRef, *, base: str | None = None
    ) -> list[PullRequest]:
        root = self._repo("pull_requests.list_open_pull_requests", repository)
        params = {"state": "open"}
        if base is not None:
            params["base"] = base
        if base is not None:
            _path(base, "base")
        with self._errors():
            items = await self._collect(
                f"{root}/pulls",
                await self._installation(repository),
                params=params,
            )
            return [mapping.pull_request(repository, item) for item in items]

    async def list_pr_files(
        self, repository: RepositoryRef, pull_request_number: int
    ) -> list[PullRequestFile]:
        """List changed files; raises if GitHub cut the list at 3000."""
        base = self._repo("pull_requests.list_pr_files", repository)
        _positive(pull_request_number, "pull_request_number")
        with self._errors():
            inst = await self._installation(repository)
            items = await self._collect(
                f"{base}/pulls/{pull_request_number}/files", inst
            )
            if len(items) >= _MAX_PR_FILES:
                await self._require_whole_pull_request(
                    repository, pull_request_number, inst, "changed_files", len(items)
                )
            return [
                mapping.pull_request_file(repository, pull_request_number, item)
                for item in items
            ]

    async def list_pr_commits(
        self, repository: RepositoryRef, pull_request_number: int
    ) -> list[Commit]:
        """List commits; raises if GitHub cut the list at 250."""
        base = self._repo("pull_requests.list_pr_commits", repository)
        _positive(pull_request_number, "pull_request_number")
        with self._errors():
            inst = await self._installation(repository)
            items = await self._collect(
                f"{base}/pulls/{pull_request_number}/commits", inst
            )
            if len(items) >= _MAX_PR_COMMITS:
                await self._require_whole_pull_request(
                    repository, pull_request_number, inst, "commits", len(items)
                )
            return [mapping.commit(repository, item) for item in items]

    async def list_pull_requests_for_commit(
        self, repository: RepositoryRef, revision: str
    ) -> list[PullRequest]:
        self._repo("pull_requests.list_pull_requests_for_commit", repository)
        encoded = _path(revision, "revision")
        with self._errors():
            items = await self._client.list_pull_requests_for_commit(
                repository.owner,
                repository.name,
                encoded,
                await self._installation(repository),
            )
            return [mapping.pull_request(repository, item) for item in items]

    # ReviewsCapability

    async def request_reviewers(
        self,
        repository: RepositoryRef,
        pull_request_number: int,
        reviewers: list[str],
    ) -> None:
        self._repo("reviews.request_reviewers", repository)
        _positive(pull_request_number, "pull_request_number")
        reviewers = _names(reviewers, "reviewers")
        if not reviewers:
            return
        with self._errors():
            await self._client.request_reviewers(
                repository.owner,
                repository.name,
                pull_request_number,
                reviewers,
                await self._installation(repository),
            )

    async def list_pr_reviews(
        self,
        repository: RepositoryRef,
        pull_request_number: int,
        *,
        max_pages: int = MAX_PAGES,
    ) -> list[Review]:
        base = self._repo("reviews.list_pr_reviews", repository)
        _positive(pull_request_number, "pull_request_number")
        _positive(max_pages, "max_pages")
        with self._errors():
            items = await self._client.paginate(
                f"{base}/pulls/{pull_request_number}/reviews",
                await self._installation(repository),
                max_pages=max_pages,
                require_complete=True,
            )
            return [
                mapping.review(repository, pull_request_number, item) for item in items
            ]

    async def create_pr_review_comment(
        self,
        repository: RepositoryRef,
        pull_request_number: int,
        body: str,
        path: str,
        line: int,
        revision: str,
    ) -> None:
        """Create an inline comment. Unlike the legacy client, failures raise."""
        base = self._repo("reviews.create_pr_review_comment", repository)
        _positive(pull_request_number, "pull_request_number")
        _positive(line, "line")
        _text(body, "body")
        _path(_text(path, "path"), "path")
        _path(_text(revision, "revision"), "revision")
        with self._errors():
            await self._client.post(
                f"{base}/pulls/{pull_request_number}/comments",
                await self._installation(repository),
                json={
                    "body": body,
                    "path": path,
                    "line": line,
                    "side": "RIGHT",
                    "commit_id": revision,
                },
            )

    # CommitsContributorsCapability

    async def list_commits(
        self,
        repository: RepositoryRef,
        *,
        path: str | None = None,
        limit: int = 30,
    ) -> list[Commit]:
        base = self._repo("commits.list_commits", repository)
        _positive(limit, "limit")
        params = {"path": path} if path else None
        if path is not None:
            _path(path, "path")
        with self._errors():
            items = await self._collect(
                f"{base}/commits",
                await self._installation(repository),
                params=params,
                limit=limit,
            )
            return [mapping.commit(repository, item) for item in items]

    async def get_user(self, login: str) -> Contributor:
        """Fetch a user. Requires the ``github_installation_id`` credential."""
        self._require("contributors.get_user")
        _segment(login, "login")
        with self._errors():
            data = await self._client.get_user(login, await self._installation(None))
            user = mapping.contributor(data)
            if user is None:
                raise ValueError("empty user payload")
            return user

    async def get_collaborator_permission(
        self, repository: RepositoryRef, login: str
    ) -> RepositoryPermission:
        base = self._repo(
            "repository_permissions.get_collaborator_permission", repository
        )
        _segment(login, "login")
        with self._errors():
            data = await self._client.get(
                f"{base}/collaborators/{login}/permission",
                await self._installation(repository),
            )
            return RepositoryPermission(
                repository=repository,
                contributor=mapping.contributor(data.get("user"))
                or Contributor(username=login),
                permission=data["permission"],
                role=data.get("role_name"),
            )

    async def get_collaborator_role(
        self, repository: RepositoryRef, login: str
    ) -> str | None:
        self._repo("repository_permissions.get_collaborator_role", repository)
        _segment(login, "login")
        with self._errors():
            return await self._client.get_collaborator_role(
                repository.owner,
                repository.name,
                login,
                await self._installation(repository),
            )

    async def list_team_members(self, team: TeamRef) -> list[Contributor]:
        """List all members. Unlike the legacy client, failures raise."""
        self._require("teams.list_team_members", team=team)
        with self._errors():
            items = await self._collect(
                f"/orgs/{team.organization}/teams/{team.team}/members",
                await self._installation(team),
            )
            return [user for item in items if (user := mapping.contributor(item))]

    # ChecksCapability

    async def list_check_runs(
        self, repository: RepositoryRef, revision: str
    ) -> list[CiCheck]:
        self._repo("checks.list_check_runs", repository)
        encoded = _path(revision, "revision")
        with self._errors():
            items = await self._client.list_check_runs(
                repository.owner,
                repository.name,
                encoded,
                await self._installation(repository),
            )
            return [mapping.check_run(repository, revision, item) for item in items]

    async def list_check_suites(
        self, repository: RepositoryRef, revision: str
    ) -> list[CiCheckSuite]:
        self._repo("checks.list_check_suites", repository)
        encoded = _path(revision, "revision")
        with self._errors():
            items = await self._client.list_check_suites(
                repository.owner,
                repository.name,
                encoded,
                await self._installation(repository),
            )
            return [mapping.check_suite(repository, revision, item) for item in items]

    async def get_combined_status(
        self, repository: RepositoryRef, revision: str
    ) -> CombinedCiStatus:
        base = self._repo("checks.get_combined_status", repository)
        url = f"{base}/commits/{_path(revision, 'revision')}/status"
        with self._errors():
            inst = await self._installation(repository)
            statuses: list[dict[str, Any]] = []
            async for data, batch in self._pages(url, inst, extract="statuses"):
                statuses.extend(batch)
            return CombinedCiStatus(
                repository=repository,
                revision=revision,
                state=data["state"],
                statuses=tuple(
                    mapping.commit_status(repository, revision, item)
                    for item in statuses
                ),
                total_count=data.get("total_count"),
            )

    # RepositoryFilesCapability

    async def get_file_content(
        self,
        repository: RepositoryRef,
        path: str,
        *,
        revision: str | None = None,
    ) -> str | None:
        """Return base64-encoded file content, or None if the file is absent."""
        base = self._repo("repository_files.get_file_content", repository)
        url = f"{base}/contents/{_path(path, 'path')}"
        params = {"ref": revision} if revision else None

        async def fetch(installation_id: int) -> dict[str, Any] | None:
            try:
                return await self._client.get(url, installation_id, params=params)
            except httpx.HTTPStatusError as exc:
                if (
                    exc.response.status_code == 404
                    and "/contents/" in exc.request.url.path
                ):
                    return None
                raise

        with self._errors():
            inst = await self._installation(repository)
            data = await fetch(inst)
            if data is None:
                # A stale installation also answers 404. Confirm before
                # reporting the file as absent.
                current = await self._refreshed_installation(repository, inst)
                if current != inst:
                    inst = current
                    data = await fetch(inst)
                if data is None:
                    return None
            # Over 1 MB the contents API sends no content; the blob API does.
            if data.get("encoding") == "none" and data.get("type") == "file":
                sha = _segment(data["sha"], "sha")
                data = await self._client.get(f"{base}/git/blobs/{sha}", inst)
            # Directories are lists, which have no encoding.
            if data.get("encoding") != "base64":
                raise ValueError(f"{path} is not a readable file")
            return data["content"]

    # Provider-specific contracts. These are GitHub-only infrastructure calls
    # and deliberately return raw payloads and raise transport errors.

    async def list_installations(self) -> list[dict[str, Any]]:
        return await self._client.list_installations()

    async def list_installation_repos(
        self, installation_id: int
    ) -> list[dict[str, Any]]:
        return await self._client.list_installation_repos(installation_id)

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
    ) -> list[dict[str, Any]]:
        return await self._client.paginate(
            path,
            installation_id,
            params=params,
            per_page=per_page,
            max_pages=max_pages,
            extract=extract,
            require_complete=require_complete,
        )

    async def request(
        self, method: str, path: str, installation_id: int, **kwargs: Any
    ) -> Any:
        return await self._client.request(method, path, installation_id, **kwargs)

    async def get(self, path: str, installation_id: int, **kwargs: Any) -> Any:
        return await self._client.get(path, installation_id, **kwargs)

    async def post(self, path: str, installation_id: int, **kwargs: Any) -> Any:
        return await self._client.post(path, installation_id, **kwargs)
