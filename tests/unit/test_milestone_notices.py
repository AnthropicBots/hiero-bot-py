import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config.schema import ProgressionConfig, RepoConfig
from app.db.database import Base
from app.db.models import (
    Account,
    AccountRepo,
    CountedMerge,
    MilestoneAward,
    PendingMilestoneNotice,
)
from app.workflows.milestone_notices import (
    _expand_crossings,
    _github_merge_order,
    _stored_merge_order,
    queue_milestone,
    retry_milestone_notices,
)


@pytest.mark.asyncio
async def test_github_merge_order_reads_all_pages_and_scopes_to_contributor():
    author_response = {
        "data": {
            "repository": {
                "pullRequest": {
                    "author": {
                        "id": "contributor-node",
                        "login": "AliceNew",
                    },
                },
            },
        },
    }

    def connection(number, timestamp, next_cursor=None):
        return {"data": {
            "search": {
                "issueCount": 2,
                "nodes": [{
                    "number": number,
                    "mergedAt": timestamp,
                    "author": {"id": "contributor-node"},
                }],
                "pageInfo": {
                    "hasNextPage": next_cursor is not None,
                    "endCursor": next_cursor,
                },
            },
        }}

    gh = SimpleNamespace(request=AsyncMock(side_effect=[
        author_response,
        connection(40, "2026-10-08T00:00:00Z", "first"),
        connection(41, "2026-10-07T00:00:00Z"),
    ]))
    notice = SimpleNamespace(
        owner="hiero",
        repo="sdk",
        login="Alice",
        author_id=101,
        pr_number=40,
        installation_id=7,
    )

    order, current_login = await _github_merge_order(gh, notice)

    assert [number for _, number in order] == [41, 40]
    assert current_login == "AliceNew"
    assert len(gh.request.await_args_list) == 3
    assert all(call.args == ("POST", "/graphql", 7) for call in gh.request.await_args_list)
    assert gh.request.await_args_list[0].kwargs["json"]["variables"] == {
        "owner": "hiero",
        "name": "sdk",
        "number": 40,
    }
    assert [call.kwargs["json"]["variables"]["cursor"] for call in gh.request.await_args_list[1:]] == [
        None, "first",
    ]
    assert all(
        call.kwargs["json"]["variables"]["search"]
        == "repo:hiero/sdk is:pr is:merged author:AliceNew"
        for call in gh.request.await_args_list[1:]
    )


@pytest.mark.asyncio
async def test_github_merge_order_falls_back_when_search_limit_is_exceeded():
    author_response = {
        "data": {
            "repository": {
                "pullRequest": {
                    "author": {
                        "id": "contributor-node",
                        "login": "AliceNew",
                    },
                },
            },
        },
    }
    search_response = {
        "data": {
            "search": {
                "issueCount": 1001,
                "nodes": [],
                "pageInfo": {
                    "hasNextPage": False,
                    "endCursor": None,
                },
            },
        },
    }

    def repository_connection(nodes, next_cursor=None):
        return {
            "data": {
                "repository": {
                    "pullRequests": {
                        "totalCount": 3,
                        "nodes": nodes,
                        "pageInfo": {
                            "hasNextPage": next_cursor is not None,
                            "endCursor": next_cursor,
                        },
                    },
                },
            },
        }

    gh = SimpleNamespace(request=AsyncMock(side_effect=[
        author_response,
        search_response,
        repository_connection([
            {
                "number": 40,
                "mergedAt": "2026-10-06T00:00:00Z",
                "author": {"id": "contributor-node"},
            },
            {
                "number": 41,
                "mergedAt": "2026-10-07T00:00:00Z",
                "author": {"id": "other-node"},
            },
        ], "first"),
        repository_connection([
            {
                "number": 42,
                "mergedAt": "2026-10-08T00:00:00Z",
                "author": {"id": "contributor-node"},
            },
        ]),
    ]))
    notice = SimpleNamespace(
        owner="hiero",
        repo="sdk",
        login="Alice",
        author_id=101,
        pr_number=42,
        installation_id=7,
    )

    order, current_login = await _github_merge_order(gh, notice)

    assert [number for _, number in order] == [40, 42]
    assert current_login == "AliceNew"
    assert len(gh.request.await_args_list) == 4

    author_call, search_call = gh.request.await_args_list[:2]
    assert author_call.kwargs["json"]["variables"] == {
        "owner": "hiero",
        "name": "sdk",
        "number": 42,
    }
    assert search_call.kwargs["json"]["variables"]["search"] == (
        "repo:hiero/sdk is:pr is:merged author:AliceNew"
    )

    fallback_calls = gh.request.await_args_list[2:]
    assert [call.kwargs["json"]["variables"]["cursor"] for call in fallback_calls] == [
        None, "first",
    ]
    assert all(call.args == ("POST", "/graphql", 7) for call in fallback_calls)
    assert all(
        "pullRequests(states: [MERGED]" in call.kwargs["json"]["query"]
        for call in fallback_calls
    )


@pytest.mark.asyncio
async def test_stored_merge_order_uses_stored_history(db):
    db.add_all([
        CountedMerge(
            owner="hiero",
            repo="sdk",
            pr_number=42,
            author_id=101,
            merged_at=datetime(2026, 10, 8, tzinfo=UTC),
        ),
        CountedMerge(
            owner="hiero",
            repo="sdk",
            pr_number=43,
            author_id=101,
            merged_at=datetime(2026, 10, 7, tzinfo=UTC),
        ),
        CountedMerge(
            owner="hiero",
            repo="sdk",
            pr_number=41,
            author_id=101,
            merged_at=datetime(2026, 10, 7, tzinfo=UTC),
        ),
        CountedMerge(
            owner="hiero",
            repo="sdk",
            pr_number=99,
            author_id=202,
            merged_at=datetime(2026, 10, 6, tzinfo=UTC),
        ),
        CountedMerge(
            owner="other",
            repo="sdk",
            pr_number=40,
            author_id=101,
            merged_at=datetime(2026, 10, 5, tzinfo=UTC),
        ),
        CountedMerge(
            owner="hiero",
            repo="other",
            pr_number=39,
            author_id=101,
            merged_at=datetime(2026, 10, 4, tzinfo=UTC),
        ),
    ])
    await db.flush()

    notice = SimpleNamespace(
        owner="Hiero",
        repo="SDK",
        author_id=101,
        pr_number=42,
    )

    result = await _stored_merge_order(db, notice)

    assert result == [
        (datetime(2026, 10, 7, tzinfo=UTC), 41),
        (datetime(2026, 10, 7, tzinfo=UTC), 43),
        (datetime(2026, 10, 8, tzinfo=UTC), 42),
    ]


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


@pytest.mark.asyncio
async def test_crossing_notice_uses_current_github_login_after_rename(db):
    baseline = datetime(2026, 10, 6, tzinfo=UTC)
    merged_at = datetime(2026, 10, 7, tzinfo=UTC)

    account = Account(github_installation_id=7, org_login="hiero")
    db.add(account)
    await db.flush()

    db.add(AccountRepo(
        account_id=account.id,
        repo_name="sdk",
        contribution_backfill_page=0,
        milestone_baseline_at=baseline,
    ))
    db.add(CountedMerge(
        owner="hiero",
        repo="sdk",
        pr_number=40,
        author_id=101,
        merged_at=merged_at,
    ))

    notice_id = queue_milestone(
        db, "hiero", "sdk", 7, 40, "merge", "Alice", 1, False,
        author_id=101,
    )
    await db.commit()

    notice = await db.get(PendingMilestoneNotice, notice_id)
    assert notice is not None

    author_response = {
        "data": {
            "repository": {
                "pullRequest": {
                    "author": {
                        "id": "contributor-node",
                        "login": "AliceNew",
                    },
                },
            },
        },
    }
    search_response = {
        "data": {
            "search": {
                "issueCount": 1,
                "nodes": [{
                    "number": 40,
                    "mergedAt": "2026-10-07T00:00:00Z",
                    "author": {"id": "contributor-node"},
                }],
                "pageInfo": {
                    "hasNextPage": False,
                    "endCursor": None,
                },
            },
        },
    }
    gh = SimpleNamespace(request=AsyncMock(side_effect=[
        author_response,
        search_response,
    ]))

    crossing_ids = await _expand_crossings(
        db,
        gh,
        notice,
        notice.available_at,
        ProgressionConfig(milestone_thresholds=[1]),
    )

    assert len(crossing_ids) == 1

    crossing = await db.get(PendingMilestoneNotice, crossing_ids[0])
    assert crossing is not None
    assert crossing.login == "AliceNew"
    assert "@AliceNew" in crossing.body
    assert "Alice" not in crossing.body.replace("@AliceNew", "")
