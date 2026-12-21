"""Seed contribution counters and UTC activity days one page at a time."""

from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import case, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import Account, AccountRepo
from app.github.client import MAX_PAGES, GitHubClient
from app.utils.logger import get_logger
from app.workflows.counters import (
    contributor_id,
    record_activity_day,
    record_merge,
    record_review,
)

log = get_logger("contributions.backfill")
PULLS_PER_PAGE = 25
REVIEWS_PER_PAGE = 100
ACTIVITY_EVENTS_PER_PAGE = 100
EVENTS_API_MAX_PAGES = 3


async def backfill_contribution_counts(
    gh: GitHubClient, sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with sessions() as db:
        targets = (await db.execute(
            select(
                AccountRepo.id,
                Account.org_login,
                AccountRepo.repo_name,
                AccountRepo.created_at,
                Account.github_installation_id,
                Account.installed_at,
                AccountRepo.contribution_backfill_page,
                AccountRepo.activity_backfill_page,
            )
            .join(Account)
            .where(Account.suspended_at.is_(None))
            .where(
                (AccountRepo.contribution_backfill_page > 0)
                | (AccountRepo.activity_backfill_page > 0)
            )
            .order_by(AccountRepo.id)
        )).all()

    for (
        repo_id,
        owner,
        repo,
        repo_tracking_since,
        installation_id,
        installed_at,
        contribution_page,
        activity_page,
    ) in targets:
        activity_since = max(
            _utc_datetime(installed_at),
            _utc_datetime(repo_tracking_since),
        )
        if contribution_page > 0:
            try:
                await _backfill_page(
                    gh,
                    sessions,
                    repo_id,
                    owner,
                    repo,
                    installation_id,
                    contribution_page,
                    activity_since,
                )
            except Exception:
                log.exception(
                    "Could not backfill contributions for %s/%s page %d",
                    owner,
                    repo,
                    contribution_page,
                )

        if activity_page > 0 and activity_page != contribution_page:
            try:
                await _backfill_activity_page(
                    gh,
                    sessions,
                    repo_id,
                    owner,
                    repo,
                    installation_id,
                    activity_page,
                    activity_since,
                )
            except Exception:
                log.exception(
                    "Could not backfill activity days for %s/%s page %d",
                    owner,
                    repo,
                    activity_page,
                )


def _parse_utc_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (AttributeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


_BRANCH_QUERY = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    refs(
      refPrefix: "refs/heads/"
      first: 1
      after: $after
      orderBy: {field: ALPHABETICAL, direction: ASC}
    ) {
      nodes {
        name
      }
      pageInfo {
        endCursor
        hasNextPage
      }
    }
  }
}
"""


_BRANCH_EXISTS_QUERY = """
query($owner: String!, $name: String!, $qualifiedName: String!) {
  repository(owner: $owner, name: $name) {
    ref(qualifiedName: $qualifiedName) {
      name
    }
  }
}
"""


async def _fetch_next_branch(
    gh: GitHubClient,
    owner: str,
    repo: str,
    installation_id: int,
    cursor: str | None,
) -> tuple[str | None, str | None]:
    response = await gh.post(
        "/graphql",
        installation_id,
        json={
            "query": _BRANCH_QUERY,
            "variables": {
                "owner": owner,
                "name": repo,
                "after": cursor,
            },
        },
    )

    errors = response.get("errors")
    if errors:
        raise RuntimeError(f"GitHub GraphQL branch query failed: {errors}")

    repository = (response.get("data") or {}).get("repository")
    if not isinstance(repository, dict):
        raise TypeError("Unexpected GitHub GraphQL repository response")

    refs = repository.get("refs")
    if not isinstance(refs, dict):
        raise TypeError("Unexpected GitHub GraphQL refs response")

    nodes = refs.get("nodes")
    page_info = refs.get("pageInfo")
    if not isinstance(nodes, list) or not isinstance(page_info, dict):
        raise TypeError("Unexpected GitHub GraphQL branch page")

    has_next_page = page_info.get("hasNextPage")
    next_cursor = page_info.get("endCursor")
    if not isinstance(has_next_page, bool):
        raise TypeError("Missing GitHub GraphQL branch pagination state")

    if not nodes:
        if has_next_page:
            raise TypeError("GitHub GraphQL returned an empty non-final branch page")
        return None, None

    branch_name = nodes[0].get("name")
    if not isinstance(branch_name, str) or not branch_name:
        raise TypeError("Unexpected GitHub GraphQL branch name")

    if not isinstance(next_cursor, str) or not next_cursor:
        raise TypeError("Missing GitHub GraphQL branch cursor")

    return branch_name, next_cursor


async def _fetch_branch_exists(
    gh: GitHubClient,
    owner: str,
    repo: str,
    installation_id: int,
    branch: str,
) -> bool:
    response = await gh.post(
        "/graphql",
        installation_id,
        json={
            "query": _BRANCH_EXISTS_QUERY,
            "variables": {
                "owner": owner,
                "name": repo,
                "qualifiedName": f"refs/heads/{branch}",
            },
        },
    )

    errors = response.get("errors")
    if errors:
        raise RuntimeError(f"GitHub GraphQL branch lookup failed: {errors}")

    data = response.get("data")
    repository = data.get("repository") if isinstance(data, dict) else None
    if not isinstance(repository, dict):
        raise TypeError("Unexpected GitHub GraphQL repository response")

    ref = repository.get("ref")
    if ref is None:
        return False
    if not isinstance(ref, dict):
        raise TypeError("Unexpected GitHub GraphQL branch ref response")

    return True


async def reconcile_recent_activity(
    gh: GitHubClient,
    sessions: async_sessionmaker[AsyncSession],
    lookback_days: int = 7,
) -> None:
    """Reconcile supported repository activity, persisting progress between runs.

    This is bounded best-effort recovery, not a guarantee of complete
    reconciliation:

    - Issue/comment/review activity is recovered from GitHub's Events API,
      which only returns up to ~300 recent events per repository. If a
      repository is busier than that within the lookback window, older
      issue/comment/review activity inside the window can fall outside what
      the Events API returns before we hit that cap; once hit, we move on to
      the branch commit scan rather than retrying for that history, so such
      activity is not recovered by either path.
    - Push activity is intentionally skipped by the Events API scan (it
      double-counts with webhook delivery) and is instead recovered by
      enumerating commits across branches, which itself depends on the
      author attribution policy documented at the commit-attribution site
      below (commits with no GitHub-linked author are not counted).

    Callers must not treat a completed run of this function as proof that
    every qualifying activity day was recorded; it is the best recovery this
    job can offer within GitHub's API limits.
    """
    if lookback_days < 1:
        raise ValueError("lookback_days must be at least 1")

    since = datetime.now(UTC) - timedelta(days=lookback_days)
    async with sessions() as db:
        targets = (
            await db.execute(
                select(
                    Account.github_installation_id,
                    Account.installed_at,
                    AccountRepo.id,
                    Account.org_login,
                    AccountRepo.repo_name,
                    AccountRepo.created_at,
                    AccountRepo.activity_reconcile_source,
                    AccountRepo.activity_reconcile_page,
                    AccountRepo.activity_reconcile_since,
                    AccountRepo.activity_reconcile_branch,
                    AccountRepo.activity_reconcile_branch_cursor,
                    AccountRepo.activity_reconcile_branch_page,
                    AccountRepo.activity_reconcile_branch_index,
                )
                .join(AccountRepo, AccountRepo.account_id == Account.id)
                .where(Account.suspended_at.is_(None))
                .order_by(AccountRepo.id)
            )
        ).all()

    for (
        installation_id,
        installed_at,
        repo_id,
        owner,
        repo,
        repo_tracking_since,
        source,
        page,
        reconcile_since,
        branch,
        branch_cursor,
        branch_page,
        branch_index,
    ) in targets:
        try:
            async with sessions() as db:
                await _reconcile_repo_activity(
                    gh,
                    db,
                    repo_id,
                    owner,
                    repo,
                    installation_id,
                    max(
                        since,
                        _utc_datetime(installed_at),
                        _utc_datetime(repo_tracking_since),
                    ),
                    source,
                    page,
                    reconcile_since,
                    branch,
                    branch_cursor,
                    branch_page,
                    branch_index,
                )
        except Exception:
            log.exception(
                "Could not reconcile recent activity for %s/%s",
                owner,
                repo,
            )


async def _reconcile_repo_activity(
    gh: GitHubClient,
    db: AsyncSession,
    repo_id: int,
    owner: str,
    repo: str,
    installation_id: int,
    since: datetime,
    source: str | None,
    page: int,
    reconcile_since: datetime | None,
    branch: str | None,
    branch_cursor: str | None,
    branch_page: int,
    branch_index: int,
) -> None:
    # The cursor snapshot above is read by the caller outside of any lock
    # (`reconcile_recent_activity` batches the initial SELECT for every
    # tracked repo). Two overlapping runs of the reconciliation job (e.g. a
    # slow run still in flight when the schedule fires again, or two
    # processes/deployments) can therefore read the same starting cursor.
    # Every write below is guarded with a WHERE clause that repeats the
    # exact cursor values this call last observed (compare-and-swap), so a
    # concurrent writer that already advanced the row causes our UPDATE to
    # match zero rows; we detect that and stop rather than silently
    # overwriting (or being overwritten by) the other worker's progress.
    #
    # This is NOT an exclusive work lease: the CAS only guards the *stored
    # cursor*, and is only checked right before each write, which happens
    # after the GitHub page for that step has already been fetched. Two
    # workers that read the same starting cursor can both fetch and process
    # the same page before either writes; the first writer's CAS succeeds,
    # the second's fails and backs off. This does not corrupt state —
    # record_activity_day()'s unique (owner, repo, user_id, date) key makes
    # duplicate inserts idempotent, so the second worker's duplicate
    # GitHub-API fetch and insert are wasted work, not a correctness bug.
    # If avoiding that duplicate work (e.g. to reduce GitHub API usage under
    # concurrent schedulers) becomes a goal, that requires a separate,
    # durable claim/lease taken *before* fetching, which this does not
    # provide.
    orig_cursor = (source, page, branch, branch_cursor, branch_page, branch_index)

    async def _cas_update(prev: tuple, values: dict) -> bool:
        (
            prev_source,
            prev_page,
            prev_branch,
            prev_branch_cursor,
            prev_branch_page,
            prev_branch_index,
        ) = prev
        result = await db.execute(
            update(AccountRepo)
            .where(
                AccountRepo.id == repo_id,
                AccountRepo.activity_reconcile_source.is_(prev_source)
                if prev_source is None
                else AccountRepo.activity_reconcile_source == prev_source,
                AccountRepo.activity_reconcile_page == prev_page,
                AccountRepo.activity_reconcile_branch.is_(prev_branch)
                if prev_branch is None
                else AccountRepo.activity_reconcile_branch == prev_branch,
                AccountRepo.activity_reconcile_branch_cursor.is_(prev_branch_cursor)
                if prev_branch_cursor is None
                else AccountRepo.activity_reconcile_branch_cursor
                == prev_branch_cursor,
                AccountRepo.activity_reconcile_branch_page == prev_branch_page,
                AccountRepo.activity_reconcile_branch_index == prev_branch_index,
            )
            .values(**values)
        )
        return bool(result.rowcount)

    if page <= 0 or source is None:
        source = "events"
        page = 1
        reconcile_since = since
        branch = None
        branch_cursor = None
        branch_page = 1
        branch_index = 0
        async with db.begin():
            advanced = await _cas_update(
                orig_cursor,
                {
                    "activity_reconcile_source": source,
                    "activity_reconcile_page": page,
                    "activity_reconcile_since": reconcile_since,
                    "activity_reconcile_branch": branch,
                    "activity_reconcile_branch_page": branch_page,
                    "activity_reconcile_branch_index": branch_index,
                    "activity_reconcile_branch_cursor": branch_cursor,
                }
            )
        if not advanced:
            log.warning(
                "Skipping recent activity reconciliation for %s/%s: cursor "
                "was already advanced by a concurrent worker",
                owner,
                repo,
            )
            return
        current_cursor: tuple[str | None, int, str | None, str | None, int, int] = (
            source,
            page,
            branch,
            branch_cursor,
            branch_page,
            branch_index,
        )
    elif reconcile_since is not None:
        since = max(since, _utc_datetime(reconcile_since))
        current_cursor = orig_cursor
    else:
        current_cursor = orig_cursor

    if source == "commits" and branch is None:
        # Restart legacy default-branch-only cursors at the branch scan.
        restart_prev = current_cursor
        source, page, branch_page, branch_index = "branches", 1, 1, 0
        branch_cursor = None
        async with db.begin():
            advanced = await _cas_update(
                restart_prev,
                {
                    "activity_reconcile_source": source,
                    "activity_reconcile_page": page,
                    "activity_reconcile_since": since,
                    "activity_reconcile_branch": None,
                    "activity_reconcile_branch_page": branch_page,
                    "activity_reconcile_branch_index": branch_index,
                    "activity_reconcile_branch_cursor": branch_cursor,
                }
            )
        if not advanced:
            log.warning(
                "Skipping recent activity reconciliation for %s/%s: cursor "
                "was already advanced by a concurrent worker",
                owner,
                repo,
            )
            return
        current_cursor = (source, page, branch, branch_cursor, branch_page, branch_index)

    pages_read = 0
    while pages_read < MAX_PAGES:
        next_branch_cursor = branch_cursor

        if source == "events":
            path = f"/repos/{owner}/{repo}/events"
            params: dict[str, int | str] = {
                "per_page": ACTIVITY_EVENTS_PER_PAGE,
                "page": page,
            }
            items = await gh.get(path, installation_id, params=params)

        elif source == "branches":
            path = f"/graphql refs for {owner}/{repo}"
            current_branch, next_branch_cursor = await _fetch_next_branch(
                gh,
                owner,
                repo,
                installation_id,
                branch_cursor,
            )
            items = [{"name": current_branch}] if current_branch else []

        elif source == "commits":
            path = f"/repos/{owner}/{repo}/commits"
            params = {
                "since": since.isoformat(),
                "per_page": ACTIVITY_EVENTS_PER_PAGE,
                "page": page,
                "sha": branch or "",
            }
            try:
                items = await gh.get(path, installation_id, params=params)
            except httpx.HTTPStatusError as exc:
                if branch is None or exc.response.status_code != 404:
                    raise

                await gh.get(
                    f"/repos/{owner}/{repo}",
                    installation_id,
                )

                if await _fetch_branch_exists(
                    gh,
                    owner,
                    repo,
                    installation_id,
                    branch,
                ):
                    raise

                log.info(
                    "Skipping deleted branch %s while reconciling %s/%s",
                    branch,
                    owner,
                    repo,
                )
                items = []

        else:
            raise ValueError(f"Unknown activity reconciliation source: {source}")

        if not isinstance(items, list):
            raise TypeError(f"Unexpected activity page from {path}")
        pages_read += 1

        reached_boundary = False
        event_api_limit_reached = False
        branch_scan_complete = False
        if source == "branches":
            if items:
                current_branch = items[0].get("name")
                if not isinstance(current_branch, str) or not current_branch:
                    raise TypeError(f"Unexpected branch entry from {path}")
                next_source, next_page = "commits", 1
                next_branch = current_branch
                next_branch_page = 1
                next_branch_index = 0
            else:
                branch_scan_complete = True
                next_source, next_page = None, 0
                next_branch = None
                next_branch_page = 1
                next_branch_index = 0
                next_branch_cursor = None

        async with db.begin():
            if source == "events":
                for event in items:
                    occurred_at = _parse_utc_timestamp(event.get("created_at"))
                    if occurred_at is None:
                        continue
                    if occurred_at < since:
                        reached_boundary = True
                        break
                    event_type = event.get("type")
                    if event_type == "PushEvent":
                        continue
                    if event_type not in {
                        "IssuesEvent",
                        "IssueCommentEvent",
                        "PullRequestEvent",
                        "PullRequestReviewEvent",
                        "PullRequestReviewCommentEvent",
                        "CommitCommentEvent",
                    }:
                        continue
                    user_id = contributor_id(event.get("actor") or {})
                    if user_id is not None:
                        await record_activity_day(
                            db, owner, repo, user_id, occurred_at
                        )

            elif source == "commits":
                for commit in items:
                    details = commit.get("commit") or {}
                    timestamp = (
                        (details.get("author") or {}).get("date")
                        or (details.get("committer") or {}).get("date")
                    )
                    occurred_at = _parse_utc_timestamp(timestamp)
                    if occurred_at is None or occurred_at < since:
                        continue

                    # Attribution policy note (see the matching note on the
                    # push-webhook path in
                    # app.github.webhooks.WebhookRouter.handle, which
                    # recovers the same activity when a webhook delivery
                    # arrives): credit the commit's GitHub-linked *author*
                    # only. GitHub sets this field to null when it cannot
                    # associate the git author identity (name/email) with
                    # an account, even though the raw author/committer
                    # identity is present on `commit["commit"]`. We
                    # deliberately do NOT fall back to `commit["committer"]`
                    # (the GitHub account that pushed/rebased/merged the
                    # commit) to fill that gap: for merges, squashes, and
                    # rebases the committer is frequently a different human
                    # (or a bot such as GitHub's web-flow merge account)
                    # than whoever wrote the change, and crediting them
                    # would misattribute someone else's contribution.
                    #
                    # This is a best-effort recovery *limitation*, not
                    # parity with the push-webhook path: that path can
                    # additionally resolve a username candidate that
                    # GitHub's push payload exposes on commit.author even
                    # when no linked account is set, by looking that
                    # username up directly. The commits-list API used here
                    # exposes no such per-commit username candidate, only
                    # the same (possibly null) top-level author object, so
                    # there is nothing for this path to look up. A commit
                    # that was credited via a delivered push webhook can
                    # therefore go uncredited if that webhook is missed and
                    # this path recovers it instead — it is intentionally
                    # left uncounted here rather than guessed at.
                    user_id = contributor_id(commit.get("author") or {})
                    if user_id is not None:
                        await record_activity_day(
                            db, owner, repo, user_id, occurred_at
                        )

                stream_complete = (
                    not items
                    or len(items) < ACTIVITY_EVENTS_PER_PAGE
                )
                if stream_complete:
                    next_source, next_page = "branches", 1
                    next_branch = None
                    next_branch_page = branch_page
                    next_branch_index = branch_index + 1
                else:
                    next_source, next_page = "commits", page + 1
                    next_branch = branch
                    next_branch_page = branch_page
                    next_branch_index = branch_index

            event_api_limit_reached = (
                source == "events"
                and page >= EVENTS_API_MAX_PAGES
                and len(items) >= ACTIVITY_EVENTS_PER_PAGE
                and not reached_boundary
            )
            if event_api_limit_reached:
                log.error(
                    "Recent activity reconciliation for %s/%s reached GitHub's "
                    "300-event history limit before the tracking boundary; "
                    "continuing with the branch commit scan",
                    owner,
                    repo,
                )

            if source == "events" and (
                not items
                or reached_boundary
                or len(items) < ACTIVITY_EVENTS_PER_PAGE
                or event_api_limit_reached
            ):
                next_source, next_page = "branches", 1
                next_branch = None
                next_branch_page = 1
                next_branch_index = 0
                next_branch_cursor = None
            elif source == "events":
                next_source, next_page = "events", page + 1
                next_branch = None
                next_branch_page = 1
                next_branch_index = 0
                next_branch_cursor = None

            if branch_scan_complete:
                next_source, next_page = None, 0
                next_branch = None
                next_branch_page = 1
                next_branch_index = 0
                next_branch_cursor = None

            next_since = since if next_source is not None else None
            source, page = next_source, next_page
            branch, branch_page, branch_index = (
                next_branch,
                next_branch_page,
                next_branch_index,
            )
            branch_cursor = (
                next_branch_cursor if next_source is not None else None
            )
            advanced = await _cas_update(
                current_cursor,
                {
                    "activity_reconcile_source": source,
                    "activity_reconcile_page": page,
                    "activity_reconcile_since": next_since,
                    "activity_reconcile_branch": branch,
                    "activity_reconcile_branch_page": branch_page,
                    "activity_reconcile_branch_index": branch_index,
                    "activity_reconcile_branch_cursor": branch_cursor,
                },
            )

        if not advanced:
            log.warning(
                "Stopping recent activity reconciliation for %s/%s: cursor "
                "was advanced by a concurrent worker mid-run",
                owner,
                repo,
            )
            return

        current_cursor = (source, page, branch, branch_cursor, branch_page, branch_index)

        if source is None:
            return

    log.warning(
        "Recent activity reconciliation for %s/%s paused at %s page %d after "
        "%d pages; the next run will resume from this cursor",
        owner,
        repo,
        source,
        page,
        MAX_PAGES,
    )


async def _fetch_page(
    gh: GitHubClient,
    owner: str,
    repo: str,
    installation_id: int,
    page: int,
) -> list[tuple[int, int | None, datetime | None, list[tuple[int, datetime]]]]:
    pulls_path = f"/repos/{owner}/{repo}/pulls"
    pulls = await gh.get(
        pulls_path,
        installation_id,
        params={
            "state": "all",
            "sort": "created",
            "direction": "asc",
            "per_page": PULLS_PER_PAGE,
            "page": page,
        },
    )

    contributions = []

    for pr in pulls:
        number = pr["number"]
        author_id = contributor_id(pr.get("user") or {})
        merged_at = None

        if author_id is not None and pr.get("state") == "closed":
            merged = pr
            if "merged_at" not in pr:
                merged = await gh.get(
                    f"{pulls_path}/{number}",
                    installation_id,
                )
            if merged.get("merged_at"):
                merged_at = datetime.fromisoformat(merged["merged_at"])

        reviewers: list[tuple[int, datetime]] = []
        review_page = 1

        while True:
            reviews = await gh.get(
                f"{pulls_path}/{number}/reviews",
                installation_id,
                params={
                    "per_page": REVIEWS_PER_PAGE,
                    "page": review_page,
                },
            )

            for review in reviews:
                reviewer_id = contributor_id(review.get("user") or {})
                submitted_at = review.get("submitted_at")

                if reviewer_id is not None and submitted_at:
                    reviewers.append(
                        (reviewer_id, datetime.fromisoformat(submitted_at))
                    )

            if len(reviews) < REVIEWS_PER_PAGE:
                break

            review_page += 1

        contributions.append(
            (number, author_id, merged_at, reviewers)
        )

    return contributions


async def _backfill_page(
    gh: GitHubClient,
    sessions: async_sessionmaker[AsyncSession],
    repo_id: int,
    owner: str,
    repo: str,
    installation_id: int,
    page: int,
    installed_at: datetime,
) -> None:
    contributions = await _fetch_page(
        gh, owner, repo, installation_id, page
    )

    next_page = page + 1 if len(contributions) == PULLS_PER_PAGE else 0

    async with sessions.begin() as db:
        advanced = await db.execute(
            update(AccountRepo)
            .where(
                AccountRepo.id == repo_id,
                AccountRepo.contribution_backfill_page == page,
            )
            .values(
                contribution_backfill_page=next_page,
                activity_backfill_page=case(
                    (
                        AccountRepo.activity_backfill_page == page,
                        next_page,
                    ),
                    else_=AccountRepo.activity_backfill_page,
                ),
            )
        )

        if not advanced.rowcount:
            return

        for number, author_id, merged_at, reviewers in contributions:
            if author_id is not None and merged_at is not None:
                await record_merge(
                    db,
                    owner,
                    repo,
                    number,
                    author_id,
                    merged_at,
                    activity_since=installed_at,
                )

            for reviewer_id, submitted_at in reviewers:
                await record_review(
                    db,
                    owner,
                    repo,
                    number,
                    reviewer_id,
                    submitted_at,
                    activity_since=installed_at,
                )


async def _backfill_activity_page(
    gh: GitHubClient,
    sessions: async_sessionmaker[AsyncSession],
    repo_id: int,
    owner: str,
    repo: str,
    installation_id: int,
    page: int,
    installed_at: datetime,
) -> None:
    contributions = await _fetch_page(
        gh, owner, repo, installation_id, page
    )

    next_page = page + 1 if len(contributions) == PULLS_PER_PAGE else 0

    async with sessions.begin() as db:
        advanced = await db.execute(
            update(AccountRepo)
            .where(
                AccountRepo.id == repo_id,
                AccountRepo.activity_backfill_page == page,
            )
            .values(activity_backfill_page=next_page)
        )

        if not advanced.rowcount:
            return

        for _, author_id, merged_at, reviewers in contributions:
            if (
                author_id is not None
                and merged_at is not None
                and _utc_datetime(merged_at) >= _utc_datetime(installed_at)
            ):
                await record_activity_day(
                    db, owner, repo, author_id, merged_at
                )

            for reviewer_id, submitted_at in reviewers:
                if _utc_datetime(submitted_at) >= _utc_datetime(installed_at):
                    await record_activity_day(
                        db, owner, repo, reviewer_id, submitted_at
                    )
