import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config.schema import RepoConfig
from app.db.database import Base
from app.db.models import MilestoneAward, PendingMilestoneNotice
from app.workflows.milestone_notices import (
    _authoritative_merge_order,
    queue_milestone,
    retry_milestone_notices,
)


@pytest.mark.asyncio
async def test_authoritative_merge_order_follows_all_graphql_pages():
    gh = AsyncMock()
    gh.graphql.side_effect = [
        {
            "repository": {
                "pullRequests": {
                    "nodes": [
                        {
                            "number": 42,
                            "mergedAt": "2026-10-08T00:00:00Z",
                            "author": {"fullDatabaseId": 101},
                        },
                        {
                            "number": 100,
                            "mergedAt": None,
                            "author": {"fullDatabaseId": 101},
                        },
                        {
                            "number": 99,
                            "mergedAt": "2026-10-07T00:00:00Z",
                            "author": {"fullDatabaseId": 202},
                        },
                    ],
                    "pageInfo": {
                        "hasNextPage": True,
                        "endCursor": "cursor-page-1",
                    },
                },
            },
        },
        {
            "repository": {
                "pullRequests": {
                    "nodes": [
                        {
                            "number": 41,
                            "mergedAt": "2026-10-07T00:00:00Z",
                            "author": {"fullDatabaseId": 101},
                        },
                        {
                            "number": 43,
                            "mergedAt": "2026-10-09T00:00:00Z",
                            "author": {"fullDatabaseId": 101},
                        },
                    ],
                    "pageInfo": {
                        "hasNextPage": False,
                        "endCursor": None,
                    },
                },
            },
        },
    ]
    notice = SimpleNamespace(
        owner="hiero",
        repo="sdk",
        installation_id=7,
        author_id=101,
        pr_number=42,
    )

    result = await _authoritative_merge_order(gh, notice)

    assert result == [
        (datetime(2026, 10, 7, tzinfo=UTC), 41),
        (datetime(2026, 10, 8, tzinfo=UTC), 42),
        (datetime(2026, 10, 9, tzinfo=UTC), 43),
    ]
    assert gh.graphql.await_count == 2
    assert gh.graphql.await_args_list[0].kwargs["variables"] == {
        "owner": "hiero",
        "name": "sdk",
        "cursor": None,
    }
    assert gh.graphql.await_args_list[1].kwargs["variables"] == {
        "owner": "hiero",
        "name": "sdk",
        "cursor": "cursor-page-1",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lookup_result",
    [
        TimeoutError("GitHub timed out"),
        RuntimeError("GitHub API unavailable"),
        None,
    ],
)
async def test_role_lookup_failure_discards_notice_without_retry(db, lookup_result):
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    loader = AsyncMock()
    loader.load.return_value = RepoConfig(repo="hiero/sdk")
    gh = AsyncMock()

    if isinstance(lookup_result, BaseException):
        gh.get_collaborator_role.side_effect = lookup_result
    else:
        gh.get_collaborator_role.return_value = lookup_result

    notice_id = queue_milestone(
        db, "hiero", "sdk", 7, 42, "review", "Alice", 1, False
    )
    await db.commit()

    await retry_milestone_notices(gh, loader, sessions)

    assert await db.get(PendingMilestoneNotice, notice_id) is None
    gh.get_collaborator_role.assert_awaited_once()
    gh.post_comment.assert_not_awaited()
    gh.paginate.assert_not_awaited()

    await retry_milestone_notices(gh, loader, sessions)

    gh.get_collaborator_role.assert_awaited_once()
    gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["write", "maintain"])
async def test_confirmed_ineligible_role_clears_notice_without_retry(db, role):
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    loader = AsyncMock()
    loader.load.return_value = RepoConfig(repo="hiero/sdk")
    gh = AsyncMock()
    gh.get_collaborator_role.return_value = role

    queue_milestone(
        db, "hiero", "sdk", 7, 42, "review", "Alice", 1, False
    )
    await db.commit()

    await retry_milestone_notices(gh, loader, sessions)
    await retry_milestone_notices(gh, loader, sessions)

    gh.get_collaborator_role.assert_awaited_once()
    gh.post_comment.assert_not_awaited()
    assert (await db.scalars(select(PendingMilestoneNotice))).all() == []


@pytest.mark.asyncio
async def test_unverifiable_crossing_preserves_award_and_retries(db):
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    loader = AsyncMock()
    loader.load.return_value = RepoConfig(repo="hiero/sdk")
    gh = AsyncMock()
    gh.get_collaborator_role.side_effect = [None, "read"]
    db.add(MilestoneAward(owner="hiero", repo="sdk", author_id=101, threshold=1))
    notice_id = queue_milestone(
        db, "hiero", "sdk", 7, 42, "crossing", "Alice", 1, False, body="First merge",
    )
    await db.commit()

    await retry_milestone_notices(gh, loader, sessions)
    gh.post_comment.assert_not_awaited()
    assert await db.get(PendingMilestoneNotice, notice_id) is not None
    assert list(await db.scalars(select(MilestoneAward.threshold))) == [1]

    await db.execute(update(PendingMilestoneNotice).values(available_at=datetime.now(UTC) - timedelta(seconds=1)))
    await db.commit()
    await retry_milestone_notices(gh, loader, sessions)
    await retry_milestone_notices(gh, loader, sessions)
    gh.post_comment.assert_awaited_once_with("hiero", "sdk", 42, f"First merge\n\n<!-- hiero-bot:milestone:{notice_id} -->", 7)
    assert await db.get(PendingMilestoneNotice, notice_id) is None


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
