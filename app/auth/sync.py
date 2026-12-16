# app/auth/sync.py — Sync user authorized accounts with TTL caching

from __future__ import annotations

import time

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.session import decrypt_token
from app.db.models import Account, AccountRepo, AccountUser, User, UserOAuthToken
from app.utils.logger import get_logger

log = get_logger("auth.sync")

# In-memory cache for authorized account list per user: { user_id: (timestamp, list[dict]) }
_SYNC_CACHE: dict[int, tuple[float, list[dict]]] = {}
CACHE_TTL_SECONDS = 300  # 5 minutes

INSTALLATIONS_URL = "https://api.github.com/user/installations"
INSTALLATIONS_PER_PAGE = 100
# Revoking access needs the complete list. Past this many pages the list is
# treated as incomplete and nothing is revoked.
MAX_INSTALLATION_PAGES = 10
REPOSITORIES_PER_PAGE = 100
MAX_REPOSITORY_PAGES = 100


def _prune_expired_cache(now: float) -> None:
    expired_keys = [uid for uid, (t, _) in _SYNC_CACHE.items() if now - t > CACHE_TTL_SECONDS * 2]
    for uid in expired_keys:
        _SYNC_CACHE.pop(uid, None)


def clear_sync_cache() -> None:
    _SYNC_CACHE.clear()


async def _fetch_installations(
    client: httpx.AsyncClient, token: str
) -> tuple[dict[int, dict], bool]:
    """
    Return the installations the user can access as a dict of {inst_id: inst_data}
    and whether that list is complete. It is incomplete when a page fails or the page cap
    is reached, and callers must not revoke access based on an incomplete list.
    """
    installations: dict[int, dict] = {}
    for page in range(1, MAX_INSTALLATION_PAGES + 1):
        res = await client.get(
            INSTALLATIONS_URL,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github.v3+json",
                "User-Agent": "Hiero-Bot-Py",
            },
            params={"per_page": INSTALLATIONS_PER_PAGE, "page": page},
        )
        if res.status_code != 200:
            return installations, False

        batch = res.json().get("installations", [])
        for inst in batch:
            if isinstance(inst, dict) and "id" in inst:
                installations[inst["id"]] = inst
        if len(batch) < INSTALLATIONS_PER_PAGE:
            return installations, True

    log.warning(
        "User installation list exceeded %d pages; skipping revocation",
        MAX_INSTALLATION_PAGES,
    )
    return installations, False


async def _fetch_installation_ids(
    client: httpx.AsyncClient, token: str
) -> tuple[set[int], bool]:
    installations, complete = await _fetch_installations(client, token)
    return set(installations.keys()), complete


def _installation_insert(table, dialect: str):
    if dialect == "sqlite":
        return sqlite_insert(table)

    if dialect == "postgresql":
        return postgresql_insert(table)

    raise RuntimeError(
        f"Unsupported database dialect for installation sync: {dialect}"
    )


async def _fetch_installation_repositories(
    client: httpx.AsyncClient,
    token: str,
    installation_id: int,
) -> tuple[list[str], bool]:
    """Fetch all repositories for an installation using bounded pagination."""
    repos_url = (
        f"https://api.github.com/user/installations/{installation_id}/repositories"
    )
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "Hiero-Bot-Py",
    }
    repo_names: set[str] = set()

    for page in range(1, MAX_REPOSITORY_PAGES + 1):
        response = await client.get(
            repos_url,
            headers=headers,
            params={"per_page": REPOSITORIES_PER_PAGE, "page": page},
        )

        if response.status_code != 200:
            log.warning(
                "Failed fetching repositories for installation %s: HTTP %s",
                installation_id,
                response.status_code,
            )
            return sorted(repo_names), False

        try:
            payload = response.json()
        except ValueError:
            log.warning(
                "Invalid repository response for installation %s",
                installation_id,
            )
            return sorted(repo_names), False

        if not isinstance(payload, dict):
            log.warning(
                "Invalid repository response for installation %s",
                installation_id,
            )
            return sorted(repo_names), False

        batch = payload.get("repositories", [])
        if not isinstance(batch, list):
            log.warning(
                "Invalid repository response for installation %s",
                installation_id,
            )
            return sorted(repo_names), False

        for repo in batch:
            if isinstance(repo, dict):
                name = repo.get("name")
                if isinstance(name, str) and name.strip():
                    repo_names.add(name.strip())

        if len(batch) < REPOSITORIES_PER_PAGE:
            return sorted(repo_names), True

    log.warning(
        "Repository list for installation %s exceeded %d pages",
        installation_id,
        MAX_REPOSITORY_PAGES,
    )
    return sorted(repo_names), False


async def get_user_authorized_accounts(
    user: User,
    db: AsyncSession,
    force_sync: bool = False,
) -> list[dict]:
    now = time.time()
    _prune_expired_cache(now)
    if not force_sync and user.id in _SYNC_CACHE:
        cached_time, cached_accounts = _SYNC_CACHE[user.id]
        if now - cached_time < CACHE_TTL_SECONDS:
            return cached_accounts

    # Attempt to sync with GitHub API if user has an encrypted OAuth token
    token_stmt = select(UserOAuthToken).where(UserOAuthToken.user_id == user.id)
    token_res = await db.execute(token_stmt)
    user_token = token_res.scalar_one_or_none()

    if user_token and user_token.encrypted_access_token:
        try:
            token = decrypt_token(user_token.encrypted_access_token)
            if token:
                pending_installations: dict[int, dict] = {}
                pending_repositories: dict[int, list[str]] = {}

                async with httpx.AsyncClient() as client:
                    inst_map, complete = await _fetch_installations(client, token)
                    inst_ids = set(inst_map.keys())

                    if inst_ids:
                        acc_stmt = select(Account).where(
                            Account.github_installation_id.in_(inst_ids)
                        )
                        acc_res = await db.execute(acc_stmt)
                        existing_inst_ids = {
                            acc.github_installation_id
                            for acc in acc_res.scalars().all()
                        }

                        missing_inst_ids = inst_ids - existing_inst_ids

                        for missing_id in sorted(missing_inst_ids):
                            inst_payload = inst_map.get(missing_id, {})
                            account_data = inst_payload.get("account")

                            if (
                                not isinstance(account_data, dict)
                                or not account_data.get("login")
                            ):
                                continue

                            pending_installations[missing_id] = {
                                "github_account_id": (
                                    account_data.get("id")
                                    if isinstance(account_data.get("id"), int)
                                    else None
                                ),
                                "org_login": account_data["login"],
                                "account_type": (
                                    account_data.get("type") or "Organization"
                                ),
                            }

                            try:
                                repo_names, repos_complete = (
                                    await _fetch_installation_repositories(
                                        client,
                                        token,
                                        missing_id,
                                    )
                                )
                                if repos_complete:
                                    pending_repositories[missing_id] = repo_names
                            except Exception as err:
                                log.warning(
                                    "Failed fetching repositories for installation %s: %s",
                                    missing_id,
                                    err,
                                )

                # Load existing links once, for both authorization and revocation.
                links_stmt = (
                    select(AccountUser, Account.github_installation_id)
                    .join(Account, Account.id == AccountUser.account_id)
                    .where(AccountUser.user_id == user.id)
                )
                links = {
                    au.account_id: (au, installation_id)
                    for au, installation_id in (await db.execute(links_stmt)).all()
                }

                if inst_ids:
                    dialect = db.get_bind().dialect.name

                    # Upsert missing installations. A concurrent sync may have
                    # inserted the same installation after our initial lookup.
                    for missing_id, account_data in pending_installations.items():
                        account_stmt = (
                            _installation_insert(Account, dialect)
                            .values(
                                github_installation_id=missing_id,
                                github_account_id=account_data["github_account_id"],
                                org_login=account_data["org_login"],
                                account_type=account_data["account_type"],
                                plan_tier="free",
                                suspended_at=None,
                            )
                            .on_conflict_do_update(
                                index_elements=[Account.github_installation_id],
                                set_={
                                    "github_account_id": account_data["github_account_id"],
                                    "org_login": account_data["org_login"],
                                    "account_type": account_data["account_type"],
                                },
                            )
                        )
                        await db.execute(account_stmt)

                    # Re-query after upserts so this session has the actual
                    # account IDs, including accounts created by concurrent syncs.
                    acc_stmt = select(Account).where(
                        Account.github_installation_id.in_(inst_ids)
                    )
                    acc_res = await db.execute(acc_stmt)
                    accounts = list(acc_res.scalars().all())

                    # Insert repositories only after a complete fetch. The
                    # unique constraint makes repeated syncs safe.
                    for acc in accounts:
                        repo_names = pending_repositories.get(
                            acc.github_installation_id, []
                        )
                        if not repo_names:
                            continue

                        repo_values = [
                            {
                                "account_id": acc.id,
                                "repo_name": repo_name,
                            }
                            for repo_name in repo_names
                        ]

                        repo_stmt = (
                            _installation_insert(AccountRepo, dialect)
                            .values(repo_values)
                            .on_conflict_do_nothing(
                                index_elements=[
                                    AccountRepo.account_id,
                                    AccountRepo.repo_name,
                                ]
                            )
                        )
                        await db.execute(repo_stmt)

                    # Upsert links to handle concurrent authorization syncs.
                    if accounts:
                        link_values = [
                            {
                                "account_id": acc.id,
                                "user_id": user.id,
                                "authorized": True,
                            }
                            for acc in accounts
                        ]

                        link_stmt = (
                            _installation_insert(AccountUser, dialect)
                            .values(link_values)
                            .on_conflict_do_update(
                                index_elements=[
                                    AccountUser.account_id,
                                    AccountUser.user_id,
                                ],
                                set_={"authorized": True},
                            )
                        )
                        await db.execute(link_stmt)
                        for acc in accounts:
                            existing_link = links.get(acc.id)
                            if existing_link is not None:
                                existing_link[0].authorized = True

                # Never revoke access based on a failed or truncated
                # installation listing.
                if complete:
                    for au, installation_id in links.values():
                        if au.authorized and installation_id not in inst_ids:
                            au.authorized = False
                            log.info(
                                "Revoked user %s access to installation %s",
                                user.id,
                                installation_id,
                            )

                await db.commit()
        except Exception as e:
            log.warning("Error syncing user installations from GitHub API: %s", e)

    # Query DB for authorized accounts
    stmt = (
        select(Account)
        .join(AccountUser, Account.id == AccountUser.account_id)
        .where(AccountUser.user_id == user.id, AccountUser.authorized == True)
    )
    db_res = await db.execute(stmt)
    accounts = list(db_res.scalars().all())

    if not accounts:
        _SYNC_CACHE[user.id] = (now, [])
        return []

    account_ids = [acc.id for acc in accounts]
    repo_stmt = select(AccountRepo).where(AccountRepo.account_id.in_(account_ids))
    repo_res = await db.execute(repo_stmt)
    repo_rows = repo_res.scalars().all()

    repos_by_account: dict[int, list[str]] = {acc_id: [] for acc_id in account_ids}
    for r in repo_rows:
        repos_by_account[r.account_id].append(r.repo_name)

    formatted = [
        {
            "id": acc.id,
            "github_installation_id": acc.github_installation_id,
            "org_login": acc.org_login,
            "plan_tier": acc.plan_tier,
            "repos": repos_by_account.get(acc.id, []),
        }
        for acc in accounts
    ]

    _SYNC_CACHE[user.id] = (now, formatted)
    return formatted
