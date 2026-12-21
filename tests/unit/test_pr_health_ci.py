import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

import pytest
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.database import Base
from app.db.models import PendingPRHealthCheck, PRHealthScore
from app.github.webhooks import WebhookRouter
from app.workflows import pr_health_ci as ci

HEAD = "a" * 40
OLD_HEAD = "b" * 40


def make_pr(sha=HEAD, *, draft=False):
    return {
        "number": 12, "state": "open", "draft": draft, "head": {"sha": sha},
        "user": {"login": "alice"}, "body": "Fixes #10",
    }


def make_ci(gh, *, runs=(), statuses=0, combined="pending", suites=()):
    gh.list_check_runs = AsyncMock(return_value=list(runs))
    gh.list_check_suites = AsyncMock(return_value=list(suites))
    gh.get_combined_status = AsyncMock(return_value={
        "total_count": statuses, "state": combined, "statuses": [],
    })


def make_config_loader(ctx):
    return AsyncMock(load=AsyncMock(return_value=ctx["config"]))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("run", "status_count", "combined", "suite", "expected"),
    [
        (None, 0, "pending", None, ci.CIState.ABSENT),
        (None, 0, "pending", "queued", ci.CIState.PENDING),
        ("in_progress", 1, "failure", None, ci.CIState.PENDING),
        ("failure", 1, "pending", None, ci.CIState.PENDING),
        ("success", 0, "pending", "queued", ci.CIState.PENDING),
        ("success", 1, "success", None, ci.CIState.PASSED),
        ("skipped", 0, "pending", None, ci.CIState.PASSED),
        ("neutral", 1, "success", None, ci.CIState.PASSED),
        ("failure", 1, "success", None, ci.CIState.FAILED),
        ("cancelled", 0, "pending", None, ci.CIState.FAILED),
        ("timed_out", 0, "pending", None, ci.CIState.FAILED),
        (None, 1, "error", None, ci.CIState.FAILED),
    ],
)
async def test_ci_state_for_current_head(mock_gh, run, status_count, combined, suite, expected):
    runs = [{"status": "completed", "conclusion": run}] if run else []
    if run == "in_progress":
        runs = [{"status": "in_progress", "conclusion": None}]
    make_ci(mock_gh, runs=runs, statuses=status_count, combined=combined,
            suites=[{"status": suite}] if suite else [])
    assert await ci.read_ci_state(mock_gh, "hiero", "sdk-js", HEAD, 42) is expected
    mock_gh.list_check_runs.assert_awaited_once_with("hiero", "sdk-js", HEAD, 42)
    mock_gh.get_combined_status.assert_awaited_once_with("hiero", "sdk-js", HEAD, 42)


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["check_run", "check_suite", "status"])
async def test_ci_event_queues_only_open_non_draft_prs_for_its_head(
    ctx, db, mock_gh, event
):
    router = WebhookRouter(mock_gh, make_config_loader(ctx))

    candidates = [
        make_pr(),
        {**make_pr(OLD_HEAD), "number": 13},
        {**make_pr(draft=True), "number": 14},
    ]
    mock_gh.list_pull_requests_for_commit = AsyncMock(
        return_value=candidates,
    )

    current_prs = {
        12: make_pr(),
        13: {**make_pr(OLD_HEAD), "number": 13},
        14: {**make_pr(draft=True), "number": 14},
    }

    async def get_current_pr(owner, repo, number, installation_id):
        return current_prs[number]

    mock_gh.get_pull_request = AsyncMock(side_effect=get_current_pr)

    payload = {"sha": HEAD} if event == "status" else {event: {"head_sha": HEAD}}

    await router._dispatch(event, payload, ctx)

    mock_gh.list_pull_requests_for_commit.assert_awaited_once_with(
        "hiero", "sdk-js", HEAD, 42
    )
    row = (await db.scalars(select(PendingPRHealthCheck))).one()
    assert (row.pr_number, row.head_sha) == (12, HEAD)
    mock_gh.add_label.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_signal_skips_ci_event_work(ctx, mock_gh):
    ctx["config"].workflows.pr_health.signals.ci_passing.enabled = False
    await ci.handle_ci_event(mock_gh, ctx, "status", {"sha": HEAD})
    mock_gh.list_pull_requests_for_commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_head_waits_then_scores_on_check_event(ctx, db, mock_gh):
    pr = make_pr()
    mock_gh.get_pull_request = AsyncMock(return_value=pr)
    make_ci(mock_gh, runs=[{"status": "in_progress", "conclusion": None}])
    factory = async_sessionmaker(db.bind, expire_on_commit=False)
    loader = make_config_loader(ctx)

    await ci.queue_health_check(ctx, pr)
    await ci.run_pending_health_checks(mock_gh, loader, factory)

    assert (await db.scalars(select(PRHealthScore))).all() == []
    mock_gh.add_label.assert_not_awaited()
    mock_gh.post_comment.assert_not_awaited()
    make_ci(mock_gh, runs=[{"status": "completed", "conclusion": "success"}])
    mock_gh.list_pull_requests_for_commit = AsyncMock(return_value=[pr])

    request = Mock()
    request.headers = {"X-GitHub-Event": "check_run", "X-GitHub-Delivery": "ci-completed"}
    request.body = AsyncMock(return_value=b"")
    request.json = AsyncMock(return_value={
        "action": "completed",
        "repository": {"owner": {"login": "hiero"}, "name": "sdk-js"},
        "installation": {"id": 42},
        "check_run": {"head_sha": HEAD},
    })
    router = WebhookRouter(mock_gh, loader)
    assert await router.handle(request, db) == {"ok": True}
    await ci.run_pending_health_checks(mock_gh, loader, factory)

    assert (await db.scalars(select(PRHealthScore))).one().score == 50
    assert (await db.scalars(select(PendingPRHealthCheck))).all() == []


@pytest.mark.asyncio
async def test_absent_ci_waits_then_renormalizes_the_score(ctx, db, mock_gh):
    pr = make_pr()
    mock_gh.get_pull_request = AsyncMock(return_value=pr)
    make_ci(mock_gh)
    factory = async_sessionmaker(db.bind, expire_on_commit=False)
    loader = make_config_loader(ctx)

    await ci.queue_health_check(ctx, pr)
    await ci.run_pending_health_checks(mock_gh, loader, factory)

    assert (await db.scalars(select(PRHealthScore))).all() == []
    now = datetime.now(UTC)
    await db.execute(update(PendingPRHealthCheck).values(
        first_seen_at=now - timedelta(minutes=2), run_after=now,
    ))
    await db.commit()
    await ci.run_pending_health_checks(mock_gh, loader, factory)

    row = (await db.scalars(select(PRHealthScore))).one()
    assert row.score == 28.6
    assert row.ci_passing is None
    assert (await db.scalars(select(PendingPRHealthCheck))).all() == []


@pytest.mark.asyncio
async def test_failed_ci_contributes_zero_to_the_score(ctx, db, mock_gh):
    pr = make_pr()
    mock_gh.get_pull_request = AsyncMock(return_value=pr)
    make_ci(mock_gh, runs=[{"status": "completed", "conclusion": "failure"}])
    factory = async_sessionmaker(db.bind, expire_on_commit=False)

    await ci.queue_health_check(ctx, pr)
    await ci.run_pending_health_checks(mock_gh, make_config_loader(ctx), factory)

    row = (await db.scalars(select(PRHealthScore))).one()
    assert row.score == 20
    assert row.ci_passing is False


@pytest.mark.asyncio
async def test_stale_head_is_discarded_before_reading_ci(ctx, db, mock_gh):
    await ci.queue_health_check(ctx, make_pr(OLD_HEAD))
    mock_gh.get_pull_request = AsyncMock(return_value=make_pr())
    factory = async_sessionmaker(db.bind, expire_on_commit=False)

    await ci.run_pending_health_checks(mock_gh, make_config_loader(ctx), factory)

    mock_gh.list_check_runs.assert_not_awaited()
    mock_gh.add_label.assert_not_awaited()
    assert (await db.scalars(select(PendingPRHealthCheck))).all() == []


@pytest.mark.asyncio
async def test_new_commit_replaces_older_pending_health_check(ctx, db):
    await ci.queue_health_check(ctx, make_pr(OLD_HEAD))
    await ci.queue_health_check(ctx, make_pr(HEAD))

    rows = (await db.scalars(select(PendingPRHealthCheck))).all()

    assert len(rows) == 1
    assert rows[0].pr_number == 12
    assert rows[0].head_sha == HEAD


@pytest.mark.asyncio
async def test_new_commit_during_worker_run_prevents_old_commit_scoring(
    ctx, db, mock_gh, monkeypatch
):
    original = make_pr()
    newer = make_pr(OLD_HEAD)

    await ci.queue_health_check(ctx, original)

    current_pr = original

    async def new_commit_arrives(*args, **kwargs):
        nonlocal current_pr
        current_pr = newer
        mock_gh.get_pull_request.return_value = current_pr

        await ci.queue_health_check(ctx, newer, mock_gh)
        return ci.CIState.PASSED

    monkeypatch.setattr(ci, "read_ci_state", new_commit_arrives)
    mock_gh.get_pull_request = AsyncMock(return_value=original)

    factory = async_sessionmaker(db.bind, expire_on_commit=False)

    await ci.run_pending_health_checks(
        mock_gh,
        make_config_loader(ctx),
        factory,
    )

    mock_gh.add_label.assert_not_awaited()
    mock_gh.post_comment.assert_not_awaited()
    assert (await db.scalars(select(PRHealthScore))).all() == []

    rows = (await db.scalars(select(PendingPRHealthCheck))).all()
    assert len(rows) == 1
    assert rows[0].head_sha == OLD_HEAD
    assert rows[0].lease_until is None


@pytest.mark.asyncio
async def test_new_commit_waits_for_direct_health_publication_lock(
    ctx, mock_gh, tmp_path, monkeypatch
):
    original = make_pr()
    newer = make_pr(OLD_HEAD)

    ctx["config"].workflows.pr_health.signals.ci_passing.enabled = False

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'direct-pr-health-lock.db'}",
        future=True,
    )

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(engine, expire_on_commit=False)

    publication_started = asyncio.Event()
    allow_publication = asyncio.Event()
    enqueue_lock_attempted = asyncio.Event()
    lock_attempts = 0

    def observe_lock_attempt(
        conn, cursor, statement, parameters, execution_context, executemany
    ):
        nonlocal lock_attempts

        if statement.strip().upper() == "BEGIN IMMEDIATE":
            lock_attempts += 1
            if lock_attempts == 2:
                enqueue_lock_attempted.set()

    event.listen(
        engine.sync_engine,
        "before_cursor_execute",
        observe_lock_attempt,
    )

    async def blocked_score(
        self,
        score_ctx,
        payload,
        *,
        ci_passing=None,
        before_publish=None,
    ):
        assert await before_publish() is True
        publication_started.set()
        await allow_publication.wait()

    monkeypatch.setattr(ci.PRHealthWorkflow, "score_pr", blocked_score)

    direct_task = None
    enqueue_task = None

    try:
        async with factory() as source_db:
            direct_ctx = {
                **ctx,
                "db": source_db,
            }

            mock_gh.get_pull_request = AsyncMock(
                side_effect=[original, newer]
            )

            router = WebhookRouter(
                mock_gh,
                make_config_loader(ctx),
            )

            direct_task = asyncio.create_task(
                router._schedule_health_score(
                    direct_ctx,
                    {"pull_request": original},
                )
            )

            await asyncio.wait_for(
                publication_started.wait(),
                timeout=5,
            )

            async def enqueue_new_commit():
                await ci.queue_health_check(
                    direct_ctx,
                    newer,
                    mock_gh,
                )

            enqueue_task = asyncio.create_task(enqueue_new_commit())

            await asyncio.wait_for(
                enqueue_lock_attempted.wait(),
                timeout=5,
            )

            assert not enqueue_task.done()

            allow_publication.set()

            await asyncio.wait_for(direct_task, timeout=10)
            await asyncio.wait_for(enqueue_task, timeout=10)

        async with factory() as verify_db:
            rows = (
                await verify_db.scalars(
                    select(PendingPRHealthCheck)
                )
            ).all()

        assert len(rows) == 1
        assert rows[0].head_sha == OLD_HEAD

    finally:
        allow_publication.set()

        for task in (enqueue_task, direct_task):
            if task is not None and not task.done():
                task.cancel()

        await asyncio.gather(
            *(
                task
                for task in (enqueue_task, direct_task)
                if task is not None
            ),
            return_exceptions=True,
        )

        event.remove(
            engine.sync_engine,
            "before_cursor_execute",
            observe_lock_attempt,
        )
        await engine.dispose()


@pytest.mark.asyncio
async def test_new_commit_waits_for_worker_publication_lock(
    ctx, mock_gh, tmp_path, monkeypatch
):
    original = make_pr()
    newer = make_pr(OLD_HEAD)

    ctx["config"].workflows.pr_health.signals.ci_passing.enabled = False

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'worker-pr-health-lock.db'}",
        future=True,
    )

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(engine, expire_on_commit=False)

    publication_started = asyncio.Event()
    allow_publication = asyncio.Event()
    enqueue_lock_attempted = asyncio.Event()
    lock_attempts = 0

    def observe_lock_attempt(
        conn, cursor, statement, parameters, execution_context, executemany
    ):
        nonlocal lock_attempts

        if statement.strip().upper() == "BEGIN IMMEDIATE":
            lock_attempts += 1
            if lock_attempts == 2:
                enqueue_lock_attempted.set()

    event.listen(
        engine.sync_engine,
        "before_cursor_execute",
        observe_lock_attempt,
    )

    async def blocked_score(
        self,
        score_ctx,
        payload,
        *,
        ci_passing=None,
        before_publish=None,
    ):
        assert await before_publish() is True
        publication_started.set()
        await allow_publication.wait()

    monkeypatch.setattr(ci.PRHealthWorkflow, "score_pr", blocked_score)

    worker_task = None
    enqueue_task = None

    try:
        async with factory() as source_db:
            worker_ctx = {
                **ctx,
                "db": source_db,
            }

            await ci.queue_health_check(worker_ctx, original)

            mock_gh.get_pull_request = AsyncMock(
                side_effect=[original, original, newer]
            )

            worker_task = asyncio.create_task(
                ci.run_pending_health_checks(
                    mock_gh,
                    make_config_loader(ctx),
                    factory,
                )
            )

            await asyncio.wait_for(
                publication_started.wait(),
                timeout=5,
            )

            async def enqueue_new_commit():
                await ci.queue_health_check(
                    worker_ctx,
                    newer,
                    mock_gh,
                )

            enqueue_task = asyncio.create_task(enqueue_new_commit())

            await asyncio.wait_for(
                enqueue_lock_attempted.wait(),
                timeout=5,
            )

            assert not enqueue_task.done()

            allow_publication.set()

            await asyncio.wait_for(worker_task, timeout=10)
            await asyncio.wait_for(enqueue_task, timeout=10)

        async with factory() as verify_db:
            rows = (
                await verify_db.scalars(
                    select(PendingPRHealthCheck)
                )
            ).all()

        assert len(rows) == 1
        assert rows[0].head_sha == OLD_HEAD
        assert rows[0].lease_until is None

    finally:
        allow_publication.set()

        for task in (enqueue_task, worker_task):
            if task is not None and not task.done():
                task.cancel()

        await asyncio.gather(
            *(
                task
                for task in (enqueue_task, worker_task)
                if task is not None
            ),
            return_exceptions=True,
        )

        event.remove(
            engine.sync_engine,
            "before_cursor_execute",
            observe_lock_attempt,
        )
        await engine.dispose()


@pytest.mark.asyncio
async def test_head_change_during_scoring_prevents_effects(ctx, db, mock_gh):
    await ci.queue_health_check(ctx, make_pr())
    mock_gh.get_pull_request = AsyncMock(side_effect=[make_pr(), make_pr(OLD_HEAD)])
    make_ci(mock_gh, runs=[{"status": "completed", "conclusion": "success"}])
    factory = async_sessionmaker(db.bind, expire_on_commit=False)

    await ci.run_pending_health_checks(mock_gh, make_config_loader(ctx), factory)

    mock_gh.add_label.assert_not_awaited()
    assert (await db.scalars(select(PRHealthScore))).all() == []


@pytest.mark.asyncio
async def test_title_edit_does_not_queue_health_scoring(ctx, db, mock_gh):
    original = {**make_pr(), "title": "Old title"}
    edited = {**original, "title": "Updated title"}

    loader = make_config_loader(ctx)
    router = WebhookRouter(mock_gh, loader)

    await router._dispatch(
        "pull_request",
        {
            "action": "edited",
            "pull_request": edited,
            "changes": {"title": {"from": "Old title"}},
        },
        ctx,
    )

    assert (await db.scalars(select(PendingPRHealthCheck))).all() == []
    assert (await db.scalars(select(PRHealthScore))).all() == []
    mock_gh.get_pull_request.assert_not_awaited()
    mock_gh.add_label.assert_not_awaited()
    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_body_edit_queues_health_scoring(ctx, db, mock_gh):
    original = make_pr()
    edited = {**original, "body": "Updated description."}

    mock_gh.get_pull_request = AsyncMock(return_value=edited)

    router = WebhookRouter(mock_gh, make_config_loader(ctx))

    await router._dispatch(
        "pull_request",
        {
            "action": "edited",
            "pull_request": edited,
            "changes": {"body": {"from": "Fixes #10"}},
        },
        ctx,
    )

    pending = (await db.scalars(select(PendingPRHealthCheck))).one()

    assert pending.pr_number == 12
    assert pending.head_sha == HEAD
    assert (await db.scalars(select(PRHealthScore))).all() == []
    mock_gh.get_pull_request.assert_awaited_once()
    mock_gh.add_label.assert_not_awaited()


@pytest.mark.asyncio
async def test_description_change_during_scoring_requeues_without_publishing(ctx, db, mock_gh):
    original = make_pr()
    edited = {**original, "body": "No linked issue now."}
    await ci.queue_health_check(ctx, original)
    mock_gh.get_pull_request = AsyncMock(side_effect=[original, edited, edited, edited])
    make_ci(mock_gh, runs=[{"status": "completed", "conclusion": "success"}])
    factory = async_sessionmaker(db.bind, expire_on_commit=False)
    loader = make_config_loader(ctx)

    await ci.run_pending_health_checks(mock_gh, loader, factory)

    mock_gh.add_label.assert_not_awaited()
    assert (await db.scalars(select(PRHealthScore))).all() == []
    pending = (await db.scalars(select(PendingPRHealthCheck))).one()
    assert pending.head_sha == HEAD
    assert pending.lease_until is None

    await ci.run_pending_health_checks(mock_gh, loader, factory)

    assert (await db.scalars(select(PRHealthScore))).one().has_linked_issue is False
    assert (await db.scalars(select(PendingPRHealthCheck))).all() == []


@pytest.mark.asyncio
async def test_event_received_during_worker_lease_is_preserved(ctx, db, mock_gh, monkeypatch):
    pr = make_pr()
    await ci.queue_health_check(ctx, pr)
    factory = async_sessionmaker(db.bind, expire_on_commit=False)

    async def new_event(gh, loader, worker_db, job):
        await ci.queue_health_check({**ctx, "db": worker_db}, pr)

    monkeypatch.setattr(ci, "_run_check", new_event)
    await ci.run_pending_health_checks(mock_gh, make_config_loader(ctx), factory)

    row = (await db.scalars(select(PendingPRHealthCheck))).one()
    assert row.version == 1 and row.lease_until is None


@pytest.mark.asyncio
async def test_converted_to_draft_cancels_pending_health_check(ctx, db, mock_gh):
    await ci.queue_health_check(ctx, make_pr())

    router = WebhookRouter(mock_gh, make_config_loader(ctx))

    await router._dispatch(
        "pull_request",
        {
            "action": "converted_to_draft",
            "pull_request": make_pr(draft=True),
        },
        ctx,
    )

    assert (await db.scalars(select(PendingPRHealthCheck))).all() == []
    mock_gh.add_label.assert_not_awaited()
    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_pull_request_opened_queues_ci_without_publishing_health(ctx, db, mock_gh):
    router = WebhookRouter(mock_gh, make_config_loader(ctx))
    mock_gh.get_pull_request = AsyncMock(return_value=make_pr())
    with (
        patch("app.github.webhooks.PullRequestWorkflow") as quality,
        patch("app.github.webhooks.PRSizeWorkflow") as size,
        patch("app.github.webhooks.ConflictLabelWorkflow") as conflicts,
    ):
        quality.return_value.handle_pr_opened = AsyncMock()
        size.return_value.label_pr = AsyncMock()
        conflicts.return_value.handle_pr_event = AsyncMock()

        await router._dispatch("pull_request", {"action": "opened", "pull_request": make_pr()}, ctx)

        quality.return_value.handle_pr_opened.assert_awaited_once()
    assert (await db.scalars(select(PendingPRHealthCheck))).one().head_sha == HEAD
    mock_gh.add_label.assert_not_awaited()
    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_active_worker_lease_defers_processing_until_expiry(ctx, db, mock_gh):
    pr = make_pr()
    mock_gh.get_pull_request = AsyncMock(return_value=pr)
    make_ci(mock_gh, runs=[{"status": "completed", "conclusion": "success"}])
    factory = async_sessionmaker(db.bind, expire_on_commit=False)
    loader = make_config_loader(ctx)

    await ci.queue_health_check(ctx, pr)
    await db.execute(update(PendingPRHealthCheck).values(lease_until=datetime.now(UTC) + timedelta(minutes=1)))
    await db.commit()

    await ci.run_pending_health_checks(mock_gh, loader, factory)

    mock_gh.get_pull_request.assert_not_awaited()
    await db.execute(update(PendingPRHealthCheck).values(lease_until=datetime.now(UTC) - timedelta(seconds=1)))
    await db.commit()

    await ci.run_pending_health_checks(mock_gh, loader, factory)

    assert (await db.scalars(select(PRHealthScore))).one().score == 50
