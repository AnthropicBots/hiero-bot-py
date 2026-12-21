import asyncio
import os
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.workflows.progression as progression_module
from app.db.models import (
    AuditLog,
    ContributorProgression,
    ProgressionNotification,
)
from app.workflows.progression import ProgressionWorkflow


class NoOpLock:
    @asynccontextmanager
    async def acquire(self):
        yield


class NoOpLockRegistry:
    def get(self, key):
        return NoOpLock()


@pytest.mark.asyncio
async def test_postgres_progression_outbox_serializes_independent_workers(
    mock_gh,
    base_config,
    monkeypatch,
):
    database_url = os.getenv("TEST_POSTGRES_URL")
    if not database_url:
        pytest.skip("TEST_POSTGRES_URL is not configured")

    owner = f"progression-test-{uuid4().hex}"
    repo = "sdk-js"
    user_id = 101

    engine = create_async_engine(database_url, pool_size=5)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    tables = (
        ContributorProgression.__table__,
        ProgressionNotification.__table__,
        AuditLog.__table__,
    )

    monkeypatch.setattr(
        progression_module,
        "_suggestion_locks",
        NoOpLockRegistry(),
    )

    barrier = asyncio.Barrier(2)

    stats = {
        "user_id": user_id,
        "login": "alice",
        "merged_prs": 5,
        "reviews_given": 3,
        "active_days": 1,
        "activity_complete": True,
        "partial": False,
        "source": "stored",
    }

    async def synchronized_stats(ctx, author):
        await barrier.wait()
        return stats

    def merged_payload(pr_number):
        return {
            "pull_request": {
                "number": pr_number,
                "user": {
                    "id": user_id,
                    "login": "alice",
                    "type": "User",
                },
                "merged_at": "2026-12-21T12:00:00Z",
            }
        }

    async def process_merge(pr_number):
        async with factory() as db:
            ctx = {
                "owner": owner,
                "repo": repo,
                "installation_id": 42,
                "config": base_config,
                "db": db,
                "new_contribution": False,
            }

            workflow = ProgressionWorkflow(mock_gh)

            with patch.object(
                workflow,
                "_stored_stats",
                AsyncMock(side_effect=synchronized_stats),
            ):
                await workflow.handle_merged_pr(
                    ctx,
                    merged_payload(pr_number),
                )

            # Match the transaction commit performed by webhook dispatch.
            await db.commit()

    try:
        async with engine.begin() as conn:
            for table in tables:
                await conn.run_sync(
                    lambda sync_conn, table=table: table.create(
                        sync_conn,
                        checkfirst=True,
                    )
                )

        await asyncio.wait_for(
            asyncio.gather(
                process_merge(5),
                process_merge(6),
            ),
            timeout=15,
        )

        mock_gh.post_comment.assert_not_awaited()

        async with factory() as db:
            result = await db.execute(
                select(ProgressionNotification).where(
                    ProgressionNotification.owner == owner,
                    ProgressionNotification.repo == repo,
                    ProgressionNotification.user_id == user_id,
                    ProgressionNotification.role == "triager",
                )
            )
            notifications = result.scalars().all()

            assert len(notifications) == 1

            notification = notifications[0]
            assert notification.status == "pending"
            assert notification.role == "triager"
            assert notification.pr_number in (5, 6)

            result = await db.execute(
                select(ContributorProgression).where(
                    ContributorProgression.owner == owner,
                    ContributorProgression.repo == repo,
                    ContributorProgression.user_id == user_id,
                )
            )
            state = result.scalar_one()

            assert state.highest_announced_role == "triager"

    finally:
        async with factory() as db:
            await db.execute(
                delete(ProgressionNotification).where(
                    ProgressionNotification.owner == owner,
                    ProgressionNotification.repo == repo,
                )
            )
            await db.execute(
                delete(AuditLog).where(
                    AuditLog.owner == owner,
                    AuditLog.repo == repo,
                )
            )
            await db.execute(
                delete(ContributorProgression).where(
                    ContributorProgression.owner == owner,
                    ContributorProgression.repo == repo,
                )
            )
            await db.commit()

        await engine.dispose()
