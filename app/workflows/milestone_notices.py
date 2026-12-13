"""Persist, deliver, and reconcile GitHub contribution milestone comments."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config.loader import ConfigInvalid, ConfigLoader
from app.config.schema import ProgressionConfig
from app.db.models import (
    Account,
    AccountRepo,
    CountedMerge,
    MilestoneAward,
    PendingMilestoneNotice,
)
from app.github.client import GitHubClient
from app.utils.logger import get_logger
from app.workflows.issuemanagement import _is_own_comment

log = get_logger("contributions.milestones")
_CLAIM_DURATION = timedelta(minutes=5)
_ATTEMPT_TIMEOUT = 60
_BATCH_SIZE = 25
MILESTONE_PERMISSIONS = frozenset({"none", "read", "triage", "admin"})

MERGE_MILESTONES = {
    1: "🎊 **First merged PR** in this repo — welcome to the Hiero contributor community!",
    5: "🌟 **5 merged PRs** — you're building real momentum!",
    10: "🚀 **10 merged PRs** — you're officially a regular contributor!",
    25: "💎 **25 merged PRs** — incredible dedication to the Hiero ecosystem!",
    50: "🏆 **50 merged PRs** — one of our most committed contributors ever!",
}


def milestone_body(kind: str, count: int, history_pending: bool, login: str) -> str:
    if history_pending:
        if kind == "review":
            label = "PR review" if count == 1 else "distinct PR reviews"
        else:
            label = "merged PR" if count == 1 else "merged PRs"
        return f"🎉 @{login} — **{count} {label} recorded** so far. Historical contributions are still importing."
    if kind == "review":
        milestone = "First distinct PR reviewed" if count == 1 else f"{count} distinct PRs reviewed"
        return f"🎉 @{login} — **{milestone}** in this repository!"
    message = MERGE_MILESTONES.get(count, f"🎉 **{count} merged PRs** in this repository!")
    return f"@{login} {message}"


def queue_milestone(
    db: AsyncSession, owner: str, repo: str, installation_id: int, number: int,
    kind: str, login: str, count: int, history_pending: bool, *, body: str | None = None,
    author_id: int | None = None,
) -> str:
    notice_id = uuid4().hex
    db.add(PendingMilestoneNotice(
        id=notice_id, owner=owner, repo=repo, installation_id=installation_id,
        pr_number=number, kind=kind, login=login, author_id=author_id, count=count, history_pending=history_pending,
        body=body, available_at=datetime.now(UTC),
    ))
    return notice_id


async def _claim_thresholds(
    db: AsyncSession, notice: PendingMilestoneNotice, thresholds: list[int],
) -> set[int]:
    if not thresholds:
        return set()
    dialect = db.get_bind().dialect.name
    if dialect not in {"postgresql", "sqlite"}:
        raise ValueError(f"Unsupported milestone database: {dialect}")
    insert = postgresql_insert if dialect == "postgresql" else sqlite_insert
    claim = insert(MilestoneAward).values([
        {"owner": notice.owner.lower(), "repo": notice.repo.lower(), "author_id": notice.author_id, "threshold": at}
        for at in thresholds
    ]).on_conflict_do_nothing().returning(MilestoneAward.threshold)
    return set(await db.scalars(claim))


async def _stored_merge_order(
    db: AsyncSession, notice: PendingMilestoneNotice,
) -> list[tuple[datetime, int]]:
    merges = list(await db.execute(
        select(CountedMerge.merged_at, CountedMerge.pr_number)
        .where(
            CountedMerge.owner == notice.owner.lower(),
            CountedMerge.repo == notice.repo.lower(),
            CountedMerge.author_id == notice.author_id,
        )
        .order_by(CountedMerge.merged_at, CountedMerge.pr_number)
    ))

    if not any(number == notice.pr_number for _, number in merges):
        raise RuntimeError("The current merge is missing from stored contribution history")

    return [(merged_at, number) for merged_at, number in merges]


async def _github_repository_merge_order(
    gh: GitHubClient, notice: PendingMilestoneNotice, author_id: str,
) -> list[tuple[datetime, int]]:
    query = """
        query(
          $owner: String!,
          $name: String!,
          $cursor: String
        ) {
          repository(owner: $owner, name: $name) {
            pullRequests(states: [MERGED], first: 100, after: $cursor) {
              totalCount
              nodes {
                number
                mergedAt
                author {
                  ... on User {
                    id
                  }
                }
              }
              pageInfo {
                hasNextPage
                endCursor
              }
            }
          }
        }
    """
    merges = {}
    cursor = None
    seen_cursors = set()
    total_count = None
    seen_count = 0

    while True:
        response = await gh.request(
            "POST", "/graphql", notice.installation_id,
            json={
                "query": query,
                "variables": {
                    "owner": notice.owner,
                    "name": notice.repo,
                    "cursor": cursor,
                },
            },
        )
        data = response.get("data") if isinstance(response, dict) else None
        if not isinstance(data, dict) or response.get("errors"):
            raise RuntimeError("GitHub GraphQL returned incomplete repository pull request history")

        repository = data.get("repository")
        connection = repository.get("pullRequests") if isinstance(repository, dict) else None
        if not isinstance(connection, dict):
            raise TypeError("GitHub GraphQL did not return repository pull request history")

        page_count = connection.get("totalCount")
        if (
            not isinstance(page_count, int)
            or isinstance(page_count, bool)
            or page_count < 0
        ):
            raise TypeError("GitHub GraphQL returned an invalid repository pull request count")
        if total_count is None:
            total_count = page_count
        elif page_count != total_count:
            raise RuntimeError("GitHub repository pull request count changed during pagination")

        nodes = connection.get("nodes")
        page_info = connection.get("pageInfo")
        if not isinstance(nodes, list) or not isinstance(page_info, dict):
            raise TypeError("GitHub GraphQL returned incomplete repository pull request history")

        seen_count += len(nodes)

        for pr in nodes:
            if not isinstance(pr, dict):
                raise TypeError("GitHub GraphQL returned an invalid pull request")

            author = pr.get("author")
            if author is None:
                continue
            if not isinstance(author, dict):
                raise TypeError("GitHub GraphQL returned an invalid pull request author")
            if author.get("id") != author_id:
                continue

            number = pr.get("number")
            merged_at = pr.get("mergedAt")
            if not isinstance(number, int) or isinstance(number, bool):
                raise TypeError("GitHub GraphQL returned an invalid pull request number")
            if not isinstance(merged_at, str):
                raise TypeError("GitHub GraphQL returned an invalid merge timestamp")
            if number in merges:
                raise RuntimeError("GitHub GraphQL returned a duplicate merged pull request")

            merges[number] = datetime.fromisoformat(merged_at)

        has_next_page = page_info.get("hasNextPage")
        if not isinstance(has_next_page, bool):
            raise TypeError("GitHub GraphQL returned invalid pagination information")
        if not has_next_page:
            break

        next_cursor = page_info.get("endCursor")
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
            raise RuntimeError("GitHub GraphQL returned an invalid pagination cursor")
        seen_cursors.add(next_cursor)
        cursor = next_cursor

    if seen_count != total_count:
        raise RuntimeError("GitHub returned incomplete repository pull request history")
    if notice.pr_number not in merges:
        raise RuntimeError("The current merge is not yet visible in GitHub's pull requests")

    return sorted((merged_at, number) for number, merged_at in merges.items())


async def _github_merge_order(
    gh: GitHubClient, notice: PendingMilestoneNotice,
) -> tuple[list[tuple[datetime, int]], str]:
    author_query = """
        query($owner: String!, $name: String!, $number: Int!) {
          repository(owner: $owner, name: $name) {
            pullRequest(number: $number) {
              author {
                ... on User {
                  id
                  login
                }
              }
            }
          }
        }
    """
    query = """
        query(
          $owner: String!,
          $name: String!,
          $search: String!,
          $cursor: String
        ) {
          search(type: ISSUE, query: $search, first: 100, after: $cursor) {
            issueCount
            nodes {
              ... on PullRequest {
                number
                mergedAt
                author {
                  ... on User {
                    id
                  }
                }
              }
            }
            pageInfo {
              hasNextPage
              endCursor
            }
          }
        }
    """
    author_response = await gh.request(
        "POST", "/graphql", notice.installation_id,
        json={
            "query": author_query,
            "variables": {
                "owner": notice.owner,
                "name": notice.repo,
                "number": notice.pr_number,
            },
        },
    )
    if not isinstance(author_response, dict) or author_response.get("errors"):
        raise RuntimeError("GitHub GraphQL could not resolve the merge author")

    author_data = author_response.get("data")
    repository = author_data.get("repository") if isinstance(author_data, dict) else None
    anchor = repository.get("pullRequest") if isinstance(repository, dict) else None
    anchor_author = anchor.get("author") if isinstance(anchor, dict) else None
    author_id = anchor_author.get("id") if isinstance(anchor_author, dict) else None
    current_login = anchor_author.get("login") if isinstance(anchor_author, dict) else None
    if (
        not isinstance(author_id, str)
        or not author_id
        or not isinstance(current_login, str)
        or not current_login
    ):
        raise RuntimeError("GitHub did not confirm the merge author's identity")
    merges = {}
    cursor = None
    seen_cursors = set()
    total_count = None

    while True:
        response = await gh.request(
            "POST", "/graphql", notice.installation_id,
            json={
                "query": query,
                "variables": {
                    "owner": notice.owner,
                    "name": notice.repo,
                    "search": (
                        f"repo:{notice.owner}/{notice.repo} "
                        f"is:pr is:merged author:{current_login}"
                    ),
                    "cursor": cursor,
                },
            },
        )
        data = response.get("data") if isinstance(response, dict) else None
        if not isinstance(data, dict) or response.get("errors"):
            raise RuntimeError("GitHub GraphQL returned incomplete pull request history")

        connection = data.get("search")
        if not isinstance(connection, dict):
            raise TypeError("GitHub GraphQL did not return contributor merge history")

        issue_count = connection.get("issueCount")
        if not isinstance(issue_count, int) or isinstance(issue_count, bool) or issue_count < 0:
            raise TypeError("GitHub GraphQL returned an invalid search result count")
        if total_count is None:
            total_count = issue_count
            if total_count > 1000:
                return await _github_repository_merge_order(
                    gh, notice, author_id,
                ), current_login
        elif issue_count != total_count:
            raise RuntimeError("GitHub search result count changed during pagination")

        nodes = connection.get("nodes")
        page_info = connection.get("pageInfo")
        if not isinstance(nodes, list) or not isinstance(page_info, dict):
            raise TypeError("GitHub GraphQL returned incomplete contributor merge history")

        for pr in nodes:
            if not isinstance(pr, dict):
                raise TypeError("GitHub GraphQL returned an invalid pull request")
            author = pr.get("author")
            if not isinstance(author, dict) or author.get("id") != author_id:
                raise RuntimeError("GitHub search returned a pull request with an unexpected author")

            number = pr.get("number")
            merged_at = pr.get("mergedAt")
            if not isinstance(number, int) or isinstance(number, bool):
                raise TypeError("GitHub GraphQL returned an invalid pull request number")
            if not isinstance(merged_at, str):
                raise TypeError("GitHub GraphQL returned an invalid merge timestamp")
            if number in merges:
                raise RuntimeError("GitHub GraphQL returned a duplicate merged pull request")
            merges[number] = datetime.fromisoformat(merged_at)

        has_next_page = page_info.get("hasNextPage")
        if not isinstance(has_next_page, bool):
            raise TypeError("GitHub GraphQL returned invalid pagination information")
        if not has_next_page:
            break

        next_cursor = page_info.get("endCursor")
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
            raise RuntimeError("GitHub GraphQL returned an invalid pagination cursor")
        seen_cursors.add(next_cursor)
        cursor = next_cursor

    if len(merges) != total_count:
        raise RuntimeError("GitHub returned incomplete contributor merge history")
    if notice.pr_number not in merges:
        raise RuntimeError("The current merge is not yet visible in GitHub's pull requests")

    return sorted(
        (merged_at, number) for number, merged_at in merges.items()
    ), current_login


async def _expand_crossings(
    db: AsyncSession, gh: GitHubClient, notice: PendingMilestoneNotice, lease: datetime, cfg: ProgressionConfig,
) -> list[str]:
    repo_query = (
        select(AccountRepo).join(Account, Account.id == AccountRepo.account_id)
        .where(Account.github_installation_id == notice.installation_id,
               func.lower(AccountRepo.repo_name) == notice.repo.lower())
    )
    snapshot = (await db.execute(repo_query.with_only_columns(
        AccountRepo.contribution_backfill_page, AccountRepo.milestone_baseline_at, AccountRepo.created_at,
    ))).one_or_none()
    backfill_page = snapshot.contribution_backfill_page if snapshot else None
    templates = (
        {milestone.at: milestone.message for milestone in cfg.milestones}
        if cfg.milestones is not None else dict.fromkeys(cfg.milestone_thresholds)
    )
    awarded = set(await db.scalars(select(MilestoneAward.threshold).where(
        MilestoneAward.owner == notice.owner.lower(), MilestoneAward.repo == notice.repo.lower(),
        MilestoneAward.author_id == notice.author_id,
    )))
    remaining = templates.keys() - awarded
    await db.commit()
    if backfill_page:
        return []  # The existing lease schedules another attempt after the history import.

    merges: list[tuple[datetime, int]] = []
    known_merges: set[int] = set()
    if backfill_page == 0 and snapshot is not None and remaining:
        stored = await _stored_merge_order(db, notice)
        known_merges = {number for _, number in stored}
        # Reconcile every eligible merge notice so a missed webhook cannot
        # leave the local count permanently below a milestone threshold.
        async with asyncio.timeout(_ATTEMPT_TIMEOUT):
            merges, current_login = await _github_merge_order(gh, notice)
        if not known_merges.issubset(number for _, number in merges):
            raise RuntimeError("GitHub's merge history is missing a recorded contribution")
    # Hold the lock only for persistence, not during the GitHub requests.
    repo = await db.scalar(repo_query.with_for_update(of=AccountRepo).execution_options(populate_existing=True))
    if repo is not None and repo.contribution_backfill_page > 0:
        await db.rollback()
        return []  # The existing lease schedules another attempt after the history import.

    # Consume the candidate and reserve the resulting notices in one transaction.
    claimed = await db.scalar(
        delete(PendingMilestoneNotice).where(
            PendingMilestoneNotice.id == notice.id, PendingMilestoneNotice.available_at == lease,
        ).returning(PendingMilestoneNotice.id)
    )
    if claimed is None or repo is None:
        await db.commit()
        return []

    baseline = repo.milestone_baseline_at or repo.created_at
    # A previous notice may have arrived too early to cross the stored-count gate.
    # Allow this notice to claim crossings up to the latest merge we have actually recorded.
    observed_rank = max((rank for rank, (_, number) in enumerate(merges, 1) if number in known_merges), default=0)
    suppressed = sorted(
        at for at in remaining
        if at <= observed_rank and merges[at - 1][0] < baseline
    )
    due = sorted(
        at for at in remaining
        if at <= observed_rank and merges[at - 1][0] >= baseline
    )
    reserved = await _claim_thresholds(db, notice, suppressed + due)
    notices = [queue_milestone(
        db, notice.owner, notice.repo, notice.installation_id, merges[at - 1][1], "crossing", current_login,
        at, False, body=templates[at].format(author=current_login, merged_prs=at)
        if templates[at] is not None else milestone_body("merge", at, False, current_login),
    ) for at in due if at in reserved]
    await db.commit()
    return notices


async def _qualify(
    gh: GitHubClient, cfg: ProgressionConfig, notice: PendingMilestoneNotice,
) -> str | None:
    thresholds = cfg.milestone_thresholds
    if notice.kind == "crossing" and cfg.milestones is not None:
        thresholds = [milestone.at for milestone in cfg.milestones]

    if notice.count not in thresholds:
        return None

    try:
        async with asyncio.timeout(_ATTEMPT_TIMEOUT):
            role = await gh.get_collaborator_role(
                notice.owner, notice.repo, notice.login, notice.installation_id
            )
    except Exception as exc:
        if notice.kind == "crossing":
            raise
        log.warning(
            "Could not verify milestone eligibility for @%s in %s/%s; skipping notice: %s",
            notice.login,
            notice.owner,
            notice.repo,
            exc,
        )
        return None

    if role is None:
        if notice.kind == "crossing":
            raise RuntimeError("GitHub returned no verifiable collaborator role")
        log.warning(
            "GitHub returned no verifiable role for @%s in %s/%s; skipping milestone notice",
            notice.login,
            notice.owner,
            notice.repo,
        )
        return None

    if role not in MILESTONE_PERMISSIONS:
        return None

    if notice.kind == "crossing":
        return notice.body
    return milestone_body(notice.kind, notice.count, notice.history_pending, notice.login)


async def deliver_milestone(
    db: AsyncSession, gh: GitHubClient, notice_id: str, loader: ConfigLoader | None = None,
) -> None:
    now = datetime.now(UTC)
    lease = now + _CLAIM_DURATION
    notice = await db.scalar(
        update(PendingMilestoneNotice)
        .where(PendingMilestoneNotice.id == notice_id, PendingMilestoneNotice.available_at <= now)
        .values(available_at=lease)
        .returning(PendingMilestoneNotice)
    )
    await db.commit()
    if notice is None:
        return

    claim = (PendingMilestoneNotice.id == notice_id, PendingMilestoneNotice.available_at == lease)
    post_started = notice.post_started
    marker = f"<!-- hiero-bot:milestone:{notice_id} -->"
    try:
        body = notice.body
        if body is None or (notice.kind == "crossing" and not post_started):
            if loader is None:
                raise ValueError("A config loader is required for an unqualified notice")
            try:
                async with asyncio.timeout(_ATTEMPT_TIMEOUT):
                    config = await loader.load(notice.owner, notice.repo, notice.installation_id)
            except ConfigInvalid:
                if notice.kind == "crossing" or (notice.kind == "merge" and notice.author_id is not None):
                    raise
                config = None
            cfg = config.workflows.progression if config is not None else None
            body = None
            if cfg and cfg.enabled and cfg.celebrate_milestones:
                if notice.kind == "merge" and notice.author_id is not None:
                    for crossing in await _expand_crossings(db, gh, notice, lease, cfg):
                        await deliver_milestone(db, gh, crossing, loader)
                    return
                body = await _qualify(gh, cfg, notice)
        if body is not None:
            if not post_started:
                prepared = await db.scalar(
                    update(PendingMilestoneNotice).where(*claim).values(body=body, post_started=True)
                    .returning(PendingMilestoneNotice.id)
                )
                await db.commit()
                if prepared is None:
                    return
            if (lease - datetime.now(UTC)).total_seconds() < _ATTEMPT_TIMEOUT:
                return
            async with asyncio.timeout(_ATTEMPT_TIMEOUT):
                comments = []
                if post_started:
                    comments = await gh.paginate(
                        f"/repos/{notice.owner}/{notice.repo}/issues/{notice.pr_number}/comments",
                        notice.installation_id, require_complete=True,
                    )
                if not any(marker in (c.get("body") or "") and _is_own_comment(c) for c in comments):
                    await gh.post_comment(
                        notice.owner, notice.repo, notice.pr_number, f"{body}\n\n{marker}", notice.installation_id,
                    )
        await db.execute(delete(PendingMilestoneNotice).where(*claim))
        await db.commit()
    except Exception as exc:
        await db.rollback()
        log.warning("Milestone notice %s remains queued for retry: %s", notice_id, exc)


async def retry_milestone_notices(
    gh: GitHubClient, loader: ConfigLoader, sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with sessions() as db:
        due = list(await db.scalars(
            select(PendingMilestoneNotice.id)
            .where(PendingMilestoneNotice.available_at <= datetime.now(UTC))
            .order_by(PendingMilestoneNotice.available_at, PendingMilestoneNotice.id)
            .limit(_BATCH_SIZE)
        ))
    for notice_id in due:
        async with sessions() as db:
            await deliver_milestone(db, gh, notice_id, loader)
