"""Persist, deliver, and reconcile GitHub contribution milestone comments."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config.loader import ConfigInvalid, ConfigLoader
from app.db.models import PendingMilestoneNotice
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
) -> str:
    notice_id = uuid4().hex
    db.add(PendingMilestoneNotice(
        id=notice_id, owner=owner, repo=repo, installation_id=installation_id,
        pr_number=number, kind=kind, login=login, count=count, history_pending=history_pending,
        body=body, available_at=datetime.now(UTC),
    ))
    return notice_id


async def _qualify(
    gh: GitHubClient, loader: ConfigLoader, notice: PendingMilestoneNotice,
) -> str | None:
    try:
        async with asyncio.timeout(_ATTEMPT_TIMEOUT):
            config = await loader.load(notice.owner, notice.repo, notice.installation_id)
    except ConfigInvalid:
        return None
    if config is None:
        return None

    cfg = config.workflows.progression
    if not cfg.enabled or not cfg.celebrate_milestones or notice.count not in cfg.milestone_thresholds:
        return None

    try:
        async with asyncio.timeout(_ATTEMPT_TIMEOUT):
            role = await gh.get_collaborator_role(
                notice.owner, notice.repo, notice.login, notice.installation_id
            )
    except Exception as exc:
        log.warning(
            "Could not verify milestone eligibility for @%s in %s/%s; skipping notice: %s",
            notice.login,
            notice.owner,
            notice.repo,
            exc,
        )
        return None

    if role is None:
        log.warning(
            "GitHub returned no verifiable role for @%s in %s/%s; skipping milestone notice",
            notice.login,
            notice.owner,
            notice.repo,
        )
        return None

    if role not in MILESTONE_PERMISSIONS:
        return None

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
        if body is None:
            if loader is None:
                raise ValueError("A config loader is required for an unqualified notice")
            body = await _qualify(gh, loader, notice)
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
