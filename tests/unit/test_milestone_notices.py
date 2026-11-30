import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config.schema import RepoConfig
from app.db.database import Base
from app.db.models import PendingMilestoneNotice
from app.workflows.milestone_notices import queue_milestone, retry_milestone_notices


@pytest.mark.asyncio
@pytest.mark.parametrize("first_lookup", [TimeoutError("GitHub timed out"), None])
async def test_role_lookup_failure_preserves_notice_for_retry(db, first_lookup):
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    loader = AsyncMock()
    loader.load.return_value = RepoConfig(repo="hiero/sdk")
    gh = AsyncMock()
    gh.get_collaborator_role.side_effect = [first_lookup, "read"]
    notice_id = queue_milestone(db, "hiero", "sdk", 7, 42, "review", "Alice", 1, False)
    await db.commit()

    await retry_milestone_notices(gh, loader, sessions)
    notice = await db.get(PendingMilestoneNotice, notice_id)
    assert notice is not None and not notice.post_started and notice.body is None
    assert notice.available_at > datetime.now(UTC)
    gh.post_comment.assert_not_awaited()

    await db.execute(update(PendingMilestoneNotice).values(available_at=datetime.now(UTC) - timedelta(seconds=1)))
    await db.commit()
    await retry_milestone_notices(gh, loader, sessions)
    await retry_milestone_notices(gh, loader, sessions)

    assert gh.get_collaborator_role.await_count == 2
    gh.post_comment.assert_awaited_once()
    gh.paginate.assert_not_awaited()
    assert (await db.scalars(select(PendingMilestoneNotice))).all() == []


@pytest.mark.asyncio
async def test_confirmed_ineligible_role_clears_notice_without_retry(db):
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    loader = AsyncMock()
    loader.load.return_value = RepoConfig(repo="hiero/sdk")
    gh = AsyncMock()
    gh.get_collaborator_role.return_value = "maintain"
    queue_milestone(db, "hiero", "sdk", 7, 42, "review", "Alice", 1, False)
    await db.commit()

    await retry_milestone_notices(gh, loader, sessions)
    await retry_milestone_notices(gh, loader, sessions)

    gh.get_collaborator_role.assert_awaited_once()
    gh.post_comment.assert_not_awaited()
    assert (await db.scalars(select(PendingMilestoneNotice))).all() == []


@pytest.mark.asyncio
async def test_concurrent_workers_claim_only_one_delivery(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'notices.sqlite'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    posting = asyncio.Event()
    finish_post = asyncio.Event()

    async def post_comment(*args):
        posting.set()
        await finish_post.wait()

    gh = AsyncMock()
    gh.post_comment = AsyncMock(side_effect=post_comment)
    loader = AsyncMock()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with sessions() as db:
            queue_milestone(
                db, "hiero", "sdk", 7, 42, "review", "Alice", 1, False,
                body="First review",
            )
            await db.commit()

        first = asyncio.create_task(retry_milestone_notices(gh, loader, sessions))
        try:
            await asyncio.wait_for(posting.wait(), timeout=2)
            await asyncio.wait_for(retry_milestone_notices(gh, loader, sessions), timeout=2)
            gh.post_comment.assert_awaited_once()
        finally:
            finish_post.set()
            await first

        async with sessions() as db:
            assert (await db.scalars(select(PendingMilestoneNotice))).all() == []
    finally:
        await engine.dispose()
