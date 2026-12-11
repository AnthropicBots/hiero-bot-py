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
from app.workflows.counters import merge_rank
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


async def _expand_crossings(
    db: AsyncSession, notice: PendingMilestoneNotice, lease: datetime, cfg: ProgressionConfig,
) -> list[str]:
    # Use the same repository row lock as the counter and backfill transactions.
    repo = await db.scalar(
        select(AccountRepo).join(Account, Account.id == AccountRepo.account_id)
        .where(Account.github_installation_id == notice.installation_id,
               func.lower(AccountRepo.repo_name) == notice.repo.lower())
        .with_for_update(of=AccountRepo)
    )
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
    author_merges = (
        CountedMerge.owner == notice.owner.lower(), CountedMerge.repo == notice.repo.lower(),
        CountedMerge.author_id == notice.author_id,
    )
    event_time = await db.scalar(select(CountedMerge.merged_at).where(
        *author_merges, CountedMerge.pr_number == notice.pr_number,
    ))
    if event_time is None or event_time < baseline:
        await db.commit()
        return []

    count = await merge_rank(db, notice.owner, notice.repo, notice.author_id, notice.pr_number, event_time)
    historical = await db.scalar(
        select(func.count()).select_from(CountedMerge).where(*author_merges, CountedMerge.merged_at < baseline)
    )
    templates = (
        {milestone.at: milestone.message for milestone in cfg.milestones}
        if cfg.milestones is not None else dict.fromkeys(cfg.milestone_thresholds)
    )
    due = sorted(at for at in templates if historical < at <= count)
    eligible = []
    for at in due:
        ranked_pr = await db.scalar(
            select(CountedMerge.pr_number).where(*author_merges)
            .order_by(CountedMerge.merged_at, CountedMerge.pr_number)
            .offset(at - 1).limit(1)
        )
        if ranked_pr is None:
            continue

        if ranked_pr != notice.pr_number:
            pending = await db.scalar(
                select(PendingMilestoneNotice.id).where(
                    func.lower(PendingMilestoneNotice.owner) == notice.owner.lower(),
                    func.lower(PendingMilestoneNotice.repo) == notice.repo.lower(),
                    PendingMilestoneNotice.author_id == notice.author_id,
                    PendingMilestoneNotice.pr_number == ranked_pr,
                    PendingMilestoneNotice.kind == "merge",
                ).limit(1)
            )
            if pending is not None:
                continue

        eligible.append(at)

    reserved = await _claim_thresholds(db, notice, eligible)
    notices = [queue_milestone(
        db, notice.owner, notice.repo, notice.installation_id, notice.pr_number, "crossing", notice.login,
        at, False, body=templates[at].format(author=notice.login, merged_prs=count)
        if templates[at] is not None else milestone_body("merge", at, False, notice.login),
    ) for at in eligible if at in reserved]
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
                    for crossing in await _expand_crossings(db, notice, lease, cfg):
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
