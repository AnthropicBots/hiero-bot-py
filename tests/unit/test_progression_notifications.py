import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.db.database import Base
from app.db.models import ProgressionNotification
from app.workflows import progression_notifications
from app.workflows.progression_notifications import (
    _claim_notification,
    _renew_lease,
    retry_progression_notifications,
)


def make_session_factory(db):
    return async_sessionmaker(
        bind=db.bind,
        class_=AsyncSession,
        expire_on_commit=False,
    )


async def create_notification(db):
    notification = ProgressionNotification(
        id="a" * 32,
        owner="hiero",
        repo="sdk-js",
        user_id=101,
        installation_id=42,
        pr_number=5,
        role="triager",
        body="Alice may now be eligible for triager.",
        status="pending",
        attempts=0,
        next_attempt_at=datetime.now(UTC) - timedelta(seconds=1),
    )

    db.add(notification)
    await db.commit()

    return notification.id


async def get_notification(sessions, notification_id):
    async with sessions() as db:
        result = await db.execute(
            select(ProgressionNotification).where(
                ProgressionNotification.id == notification_id
            )
        )
        return result.scalar_one()


@pytest.mark.asyncio
async def test_notification_is_delivered_successfully(mock_gh, db):
    sessions = make_session_factory(db)
    notification_id = await create_notification(db)

    mock_gh.list_issue_comments.return_value = []

    await retry_progression_notifications(mock_gh, sessions)

    mock_gh.list_issue_comments.assert_awaited_once_with(
        "hiero",
        "sdk-js",
        5,
        42,
        require_complete=True,
    )

    mock_gh.post_comment.assert_awaited_once()

    posted_body = mock_gh.post_comment.await_args.args[3]

    assert "Alice may now be eligible for triager." in posted_body
    assert f"<!-- hiero-bot:progression:{notification_id} -->" in posted_body

    notification = await get_notification(sessions, notification_id)

    assert notification.status == "delivered"
    assert notification.delivered_at is not None
    assert notification.lease_until is None
    assert notification.attempts == 1


@pytest.mark.asyncio
async def test_lease_is_renewed_during_long_running_delivery(
    mock_gh,
    monkeypatch,
    tmp_path,
):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'heartbeat.db'}")

    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        sessions = async_sessionmaker(
            bind=engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )

        async with sessions() as db:
            notification_id = await create_notification(db)

        monkeypatch.setattr(
            progression_notifications,
            "_LEASE_RENEW_INTERVAL",
            timedelta(milliseconds=10),
        )

        started = asyncio.Event()
        release = asyncio.Event()

        async def delayed_comment_fetch(*args, **kwargs):
            started.set()
            await release.wait()
            return []

        mock_gh.list_issue_comments.side_effect = delayed_comment_fetch

        delivery_task = asyncio.create_task(
            retry_progression_notifications(mock_gh, sessions)
        )

        try:
            await asyncio.wait_for(started.wait(), timeout=2)

            notification_before = await get_notification(
                sessions,
                notification_id,
            )
            original_lease = notification_before.lease_until

            await asyncio.sleep(0.05)

            notification_during = await get_notification(
                sessions,
                notification_id,
            )

            assert notification_during.lease_until > original_lease
            assert notification_during.status == "pending"
            assert notification_during.attempts == 1

        finally:
            release.set()
            await delivery_task

        notification = await get_notification(sessions, notification_id)

        assert notification.status == "delivered"
        assert notification.delivered_at is not None
        assert notification.lease_until is None

        mock_gh.post_comment.assert_awaited_once()

    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_expired_lease_cannot_be_renewed(db):
    sessions = make_session_factory(db)
    notification_id = await create_notification(db)

    claim = await _claim_notification(sessions, notification_id)

    assert claim is not None

    async with sessions() as session:
        await session.execute(
            ProgressionNotification.__table__.update()
            .where(ProgressionNotification.id == notification_id)
            .values(
                lease_until=datetime.now(UTC) - timedelta(seconds=1),
            )
        )
        await session.commit()

    renewed = await _renew_lease(
        sessions,
        notification_id,
        claim["attempts"],
    )

    assert renewed is False

    notification = await get_notification(sessions, notification_id)

    assert notification.lease_until < datetime.now(UTC)
    assert notification.attempts == 1
    assert notification.status == "pending"


@pytest.mark.asyncio
async def test_existing_marker_prevents_duplicate_comment(mock_gh, db):
    sessions = make_session_factory(db)
    notification_id = await create_notification(db)

    marker = f"<!-- hiero-bot:progression:{notification_id} -->"

    mock_gh.list_issue_comments.return_value = [
        {"id": 123, "body": f"Previously delivered announcement.\n\n{marker}"}
    ]

    await retry_progression_notifications(mock_gh, sessions)

    mock_gh.list_issue_comments.assert_awaited_once()
    mock_gh.post_comment.assert_not_awaited()

    notification = await get_notification(sessions, notification_id)

    assert notification.status == "delivered"
    assert notification.delivered_at is not None
    assert notification.attempts == 1


@pytest.mark.asyncio
async def test_failed_delivery_remains_pending_and_schedules_retry(
    mock_gh,
    db,
):
    sessions = make_session_factory(db)
    notification_id = await create_notification(db)

    mock_gh.list_issue_comments.return_value = []
    mock_gh.post_comment.side_effect = RuntimeError("GitHub unavailable")

    before = datetime.now(UTC)

    await retry_progression_notifications(mock_gh, sessions)

    notification = await get_notification(sessions, notification_id)

    assert notification.status == "pending"
    assert notification.attempts == 1
    assert notification.lease_until is None
    assert notification.delivered_at is None
    assert notification.next_attempt_at > before

    mock_gh.post_comment.assert_awaited_once()


@pytest.mark.asyncio
async def test_incomplete_comment_pagination_schedules_retry_without_posting(
    mock_gh,
    db,
):
    sessions = make_session_factory(db)
    notification_id = await create_notification(db)

    mock_gh.list_issue_comments.side_effect = ValueError(
        "GitHub comment pagination was incomplete"
    )

    before = datetime.now(UTC)

    await retry_progression_notifications(mock_gh, sessions)

    mock_gh.list_issue_comments.assert_awaited_once_with(
        "hiero",
        "sdk-js",
        5,
        42,
        require_complete=True,
    )
    mock_gh.post_comment.assert_not_awaited()

    notification = await get_notification(sessions, notification_id)

    assert notification.status == "pending"
    assert notification.attempts == 1
    assert notification.lease_until is None
    assert notification.delivered_at is None
    assert notification.next_attempt_at > before


@pytest.mark.asyncio
async def test_concurrent_workers_can_claim_notification_only_once(
    db,
):
    sessions = make_session_factory(db)
    notification_id = await create_notification(db)

    first, second = await asyncio.gather(
        _claim_notification(sessions, notification_id),
        _claim_notification(sessions, notification_id),
    )

    successful_claims = [claim for claim in (first, second) if claim is not None]

    assert len(successful_claims) == 1
    assert successful_claims[0]["id"] == notification_id

    notification = await get_notification(sessions, notification_id)

    assert notification.attempts == 1
    assert notification.lease_until is not None
    assert notification.status == "pending"
