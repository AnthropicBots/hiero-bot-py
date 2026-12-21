"""Defer PR-health scoring until the current commit's CI has settled."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from typing import cast

import httpx
from sqlalchemy import Table, delete, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config.loader import ConfigInvalid, ConfigLoader
from app.config.schema import RepoConfig
from app.db.models import PendingPRHealthCheck
from app.github.client import GitHubClient
from app.utils.logger import get_logger
from app.workflows.pr_actionable import is_actionable_pr
from app.workflows.prhealth import PRHealthWorkflow

log = get_logger("workflow.prhealth.ci")

DETECTION_GRACE = timedelta(minutes=1)
RECHECK_INTERVAL = timedelta(minutes=5)
WORKER_LEASE = timedelta(minutes=10)
_SHA = re.compile(r"[0-9a-f]{40}")


class CIState(Enum):
    ABSENT = auto()
    PENDING = auto()
    PASSED = auto()
    FAILED = auto()


def wait_for_ci(config: RepoConfig) -> bool:
    health = config.workflows.pr_health
    ci = health.signals.ci_passing
    return health.enabled and ci.enabled and ci.weight > 0


def _is_current(pr: dict, sha: str) -> bool:
    return (
        is_actionable_pr(pr)
        and (pr.get("head") or {}).get("sha") == sha
    )


@asynccontextmanager
async def locked_pr_session(
    ctx: dict,
    number: int,
) -> AsyncIterator[AsyncSession]:
    """Serialize PR-health queueing and publication for one PR."""
    source_db: AsyncSession = ctx["db"]
    bind = source_db.bind
    if bind is None:
        raise RuntimeError("PR health check session has no database bind")

    dialect = bind.dialect.name

    # The in-memory SQLite test fixture uses StaticPool, which shares one
    # connection between sessions. Reuse its existing session rather than
    # opening a second session on that same connection.
    bind_url = getattr(bind, "url", None)
    if (
        dialect == "sqlite"
        and bind_url is not None
        and bind_url.database in {None, "", ":memory:"}
    ):
        try:
            yield source_db
            await source_db.commit()
        except BaseException:
            await source_db.rollback()
            raise
        return

    factory = async_sessionmaker(
        bind=bind,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    async with factory() as db:
        try:
            if dialect == "postgresql":
                await db.execute(
                    text(
                        "SELECT pg_advisory_xact_lock("
                        "hashtext(:repo_key), :pr_number)"
                    ),
                    {
                        "repo_key": f'{ctx["owner"]}/{ctx["repo"]}',
                        "pr_number": number,
                    },
                )
            elif dialect == "sqlite":
                # SQLite has database-wide write reservations rather than
                # per-row locks. Keep this lock scoped to PR-health operations.
                await db.execute(text("BEGIN IMMEDIATE"))
            else:
                raise RuntimeError(
                    f"PR health check locking is not supported for {dialect!r}"
                )

            yield db
            await db.commit()
        except BaseException:
            await db.rollback()
            raise


async def _enqueue(
    db: AsyncSession,
    ctx: dict,
    number: int,
    sha: str,
) -> None:
    now = datetime.now(UTC)

    # Keep only the latest queued head for this PR.
    await db.execute(
        delete(PendingPRHealthCheck).where(
            PendingPRHealthCheck.owner == ctx["owner"],
            PendingPRHealthCheck.repo == ctx["repo"],
            PendingPRHealthCheck.pr_number == number,
            PendingPRHealthCheck.head_sha != sha,
        )
    )

    table = cast(Table, PendingPRHealthCheck.__table__)
    insert = (
        postgresql_insert
        if db.get_bind().dialect.name == "postgresql"
        else sqlite_insert
    )
    statement = insert(table).values(
        owner=ctx["owner"],
        repo=ctx["repo"],
        pr_number=number,
        head_sha=sha,
        installation_id=ctx["installation_id"],
        first_seen_at=now,
        run_after=now,
        version=0,
    )
    await db.execute(
        statement.on_conflict_do_update(
            index_elements=["owner", "repo", "pr_number", "head_sha"],
            set_={
                "installation_id": statement.excluded.installation_id,
                "run_after": now,
                "version": table.c.version + 1,
            },
        )
    )


async def queue_health_check(
    ctx: dict,
    pr: dict,
    gh: GitHubClient | None = None,
) -> None:
    sha = (pr.get("head") or {}).get("sha")
    number = pr.get("number")

    if (
        not is_actionable_pr(pr)
        or not isinstance(number, int)
        or isinstance(number, bool)
        or not isinstance(sha, str)
        or not _SHA.fullmatch(sha)
    ):
        return

    async with locked_pr_session(ctx, number) as db:
        if gh is not None:
            current = await gh.get_pull_request(
                ctx["owner"],
                ctx["repo"],
                number,
                ctx["installation_id"],
            )
            if not _is_current(current, sha):
                return

        await _enqueue(db, ctx, number, sha)


async def cancel_pending_health_checks(ctx: dict, number: int) -> None:
    if not isinstance(number, int) or isinstance(number, bool):
        return

    async with locked_pr_session(ctx, number) as db:
        await db.execute(
            delete(PendingPRHealthCheck).where(
                PendingPRHealthCheck.owner == ctx["owner"],
                PendingPRHealthCheck.repo == ctx["repo"],
                PendingPRHealthCheck.pr_number == number,
            )
        )


async def handle_ci_event(
    gh: GitHubClient,
    ctx: dict,
    event: str,
    payload: dict,
) -> None:
    if not wait_for_ci(ctx["config"]):
        return

    sha = (
        payload.get("sha")
        if event == "status"
        else (payload.get(event) or {}).get("head_sha")
    )
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        return

    prs = await gh.list_pull_requests_for_commit(
        ctx["owner"],
        ctx["repo"],
        sha,
        ctx["installation_id"],
    )

    # GitHub may omit PRs from fork check-event payloads. Resolve candidates
    # by commit, then re-fetch each PR while holding its queue lock. The
    # candidate list itself may be stale by the time this event is handled.
    for pr in prs:
        number = pr.get("number")
        if not isinstance(number, int) or isinstance(number, bool):
            continue

        async with locked_pr_session(ctx, number) as db:
            current = await gh.get_pull_request(
                ctx["owner"],
                ctx["repo"],
                number,
                ctx["installation_id"],
            )
            if _is_current(current, sha):
                await _enqueue(db, ctx, number, sha)


async def read_ci_state(
    gh: GitHubClient,
    owner: str,
    repo: str,
    sha: str,
    inst: int,
) -> CIState:
    runs = await gh.list_check_runs(owner, repo, sha, inst)
    status = await gh.get_combined_status(owner, repo, sha, inst)

    # The aggregate status covers all latest legacy contexts, including
    # contexts beyond the statuses array's first page.
    status_count = status.get("total_count")
    combined = status.get("state")
    if type(status_count) is not int or status_count < 0 or combined not in {
        "pending", "success", "failure", "error",
    }:
        raise ValueError("Unexpected GitHub combined status response")

    if any(run.get("status") != "completed" for run in runs):
        return CIState.PENDING
    if status_count and combined == "pending":
        return CIState.PENDING

    # A newly queued suite can be waiting even if other suites have run.
    suites = await gh.list_check_suites(owner, repo, sha, inst)
    if any(suite.get("status") != "completed" for suite in suites):
        return CIState.PENDING

    if not runs and not status_count:
        return CIState.ABSENT
    if combined in {"failure", "error"} and status_count:
        return CIState.FAILED
    if any(run.get("conclusion") not in {"success", "skipped", "neutral"} for run in runs):
        return CIState.FAILED
    return CIState.PASSED


async def _run_check(
    gh: GitHubClient,
    config_loader: ConfigLoader,
    db: AsyncSession,
    job: RowMapping,
) -> datetime | None:
    owner, repo, number, sha, inst = (
        job["owner"],
        job["repo"],
        job["pr_number"],
        job["head_sha"],
        job["installation_id"],
    )
    try:
        pr = await gh.get_pull_request(owner, repo, number, inst)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            # A removed PR or installation can no longer be scored.
            return None
        raise

    if not _is_current(pr, sha):
        return None

    try:
        config = await config_loader.load(owner, repo, inst)
    except ConfigInvalid:
        return None
    if config is None or not config.workflows.pr_health.enabled:
        return None

    ci_passing = None
    if wait_for_ci(config):
        state = await read_ci_state(gh, owner, repo, sha, inst)
        now = datetime.now(UTC)
        if state is CIState.PENDING:
            return now + RECHECK_INTERVAL
        if state is CIState.ABSENT:
            deadline = job["first_seen_at"] + DETECTION_GRACE
            if now < deadline:
                return deadline
        else:
            ci_passing = state is CIState.PASSED

    description_changed = False
    ctx = {
        "owner": owner,
        "repo": repo,
        "installation_id": inst,
        "config": config,
        "db": db,
    }

    # Serialize publication against webhook enqueueing for this PR.
    async with locked_pr_session(ctx, number) as publish_db:

        async def before_publish() -> bool:
            nonlocal description_changed

            current = await gh.get_pull_request(owner, repo, number, inst)
            if not _is_current(current, sha):
                return False

            if current.get("body") != pr.get("body"):
                description_changed = True
                return False

            active = await publish_db.scalar(
                select(PendingPRHealthCheck.id).where(
                    PendingPRHealthCheck.id == job["id"],
                    PendingPRHealthCheck.version == job["version"],
                    PendingPRHealthCheck.lease_until == job["lease_until"],
                    PendingPRHealthCheck.lease_until > datetime.now(UTC),
                )
            )
            return active is not None

        publish_ctx = {
            **ctx,
            "db": publish_db,
        }

        await PRHealthWorkflow(gh).score_pr(
            publish_ctx,
            {"pull_request": pr},
            ci_passing=ci_passing,
            before_publish=before_publish,
        )

    return datetime.now(UTC) if description_changed else None


async def _finish_check(
    db: AsyncSession,
    job: RowMapping,
    run_after: datetime | None,
) -> None:
    active_lease = (
        PendingPRHealthCheck.id == job["id"],
        PendingPRHealthCheck.lease_until == job["lease_until"],
    )
    same_version = PendingPRHealthCheck.version == job["version"]
    if run_after is None:
        await db.execute(
            delete(PendingPRHealthCheck).where(*active_lease, same_version)
        )
    else:
        await db.execute(
            update(PendingPRHealthCheck)
            .where(*active_lease, same_version)
            .values(lease_until=None, run_after=run_after)
        )
    # Preserve the newer event's due time if it arrived while this worker ran.
    await db.execute(
        update(PendingPRHealthCheck)
        .where(*active_lease)
        .values(lease_until=None)
    )
    await db.commit()


def _due_checks(now: datetime):
    return (
        PendingPRHealthCheck.run_after <= now,
        or_(
            PendingPRHealthCheck.lease_until.is_(None),
            PendingPRHealthCheck.lease_until <= now,
        ),
    )


async def run_pending_health_checks(
    gh: GitHubClient,
    config_loader: ConfigLoader,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as db:
        ids = list(
            await db.scalars(
                select(PendingPRHealthCheck.id)
                .where(*_due_checks(datetime.now(UTC)))
                .order_by(
                    PendingPRHealthCheck.run_after,
                    PendingPRHealthCheck.id,
                )
                .limit(30)
            )
        )

    for job_id in ids:
        async with session_factory() as db:
            now = datetime.now(UTC)
            claim = await db.execute(
                update(PendingPRHealthCheck)
                .where(
                    PendingPRHealthCheck.id == job_id,
                    *_due_checks(now),
                )
                .values(lease_until=now + WORKER_LEASE)
                .returning(*PendingPRHealthCheck.__table__.columns)
            )
            job = claim.mappings().one_or_none()
            await db.commit()
            if job is None:
                continue
            try:
                run_after = await _run_check(gh, config_loader, db, job)
            except Exception:
                await db.rollback()
                log.exception("PR health check %s will be retried", job_id)
                run_after = datetime.now(UTC) + RECHECK_INTERVAL

            await _finish_check(db, job, run_after)
