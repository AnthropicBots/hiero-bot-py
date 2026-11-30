import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.database import Base
from app.db.models import Account, AccountRepo
from app.workflows import contribution_backfill
from app.workflows.counters import (
    contribution_counts,
    record_contribution_event,
    record_merge,
    record_review,
)

MERGED_AT = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.mark.asyncio
async def test_contribution_counters_deduplicate_retries_and_reviewers(db):
    await record_merge(db, "Org", "Repo", 7, 101, MERGED_AT)
    await record_merge(db, "org", "repo", 7, 101, MERGED_AT)
    await record_merge(db, "org", "another-repo", 7, 101, MERGED_AT)
    await record_review(db, "org", "repo", 8, 101)
    await record_review(db, "org", "repo", 8, 101)
    await record_review(db, "org", "repo", 8, 102)
    await record_review(db, "org", "repo", 9, 101)
    await db.commit()

    assert await contribution_counts(db, "Org", "repo", 101) == (1, 2)
    assert await contribution_counts(db, "org", "repo", 102) == (0, 1)
    assert await contribution_counts(db, "org", "another-repo", 101) == (1, 0)


@pytest.mark.asyncio
async def test_contribution_event_counts_only_merged_and_submitted(db):
    pull = {"number": 42, "user": {"login": "Alice", "id": 101}, "merged": True, "merged_at": MERGED_AT.isoformat()}
    review = {"user": {"login": "Bob", "id": 102}}
    for inserted in (True, False):
        assert inserted is await record_contribution_event(
            db, "org", "repo", "pull_request", {"action": "closed", "pull_request": pull},
        )
        assert inserted is await record_contribution_event(
            db, "org", "repo", "pull_request_review",
            {"action": "submitted", "pull_request": pull, "review": review},
        )
    assert not await record_contribution_event(
        db, "org", "repo", "pull_request", {"action": "opened", "pull_request": pull},
    )
    assert not await record_contribution_event(
        db, "org", "repo", "pull_request_review",
        {"action": "dismissed", "pull_request": pull, "review": review},
    )
    assert await contribution_counts(db, "org", "repo", 101) == (1, 0)
    assert await contribution_counts(db, "org", "repo", 102) == (0, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["pull_request", "pull_request_review"])
async def test_first_webhook_after_backfill_is_recorded_once(db, event):
    pull = {
        "number": 42,
        "user": {"login": "Alice", "id": 101},
        "merged": True,
        "merged_at": MERGED_AT.isoformat(),
    }
    review = {"user": {"login": "Alice", "id": 101}}

    if event == "pull_request":
        await record_merge(db, "org", "repo", 42, 101, MERGED_AT)
        payload = {"action": "closed", "pull_request": pull}
    else:
        await record_review(db, "org", "repo", 42, 101)
        payload = {
            "action": "submitted",
            "pull_request": pull,
            "review": review,
        }

    assert await record_contribution_event(db, "org", "repo", event, payload)
    assert not await record_contribution_event(db, "org", "repo", event, payload)

    if event == "pull_request":
        assert await contribution_counts(db, "org", "repo", 101) == (1, 0)
    else:
        assert await contribution_counts(db, "org", "repo", 101) == (0, 1)


@pytest.mark.asyncio
async def test_backfill_retries_failed_page_and_resumes_without_duplicates(db, monkeypatch):
    monkeypatch.setattr(contribution_backfill, "PULLS_PER_PAGE", 1)
    monkeypatch.setattr(contribution_backfill, "REVIEWS_PER_PAGE", 2)
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    account = Account(
        github_installation_id=17, github_account_id=23, org_login="Org", account_type="Organization",
    )
    db.add(account)
    await db.flush()
    db.add(AccountRepo(account_id=account.id, repo_name="Repo"))
    await db.commit()

    class GitHubHistory:
        def __init__(self):
            self.fail_second_review_page = True
            self.pulled_pages = []

        async def get(self, path, installation_id, *, params=None):
            assert installation_id == 17
            if path == "/repos/Org/Repo/pulls":
                page = params["page"]
                self.pulled_pages.append(page)
                if page < 3:
                    return [{"number": page, "state": "closed", "user": {"login": "Alice", "id": 101}}]
                return []
            if path == "/repos/Org/Repo/pulls/1":
                return {"merged": True, "merged_at": MERGED_AT.isoformat()}
            if path == "/repos/Org/Repo/pulls/2":
                return {"merged": False, "merged_at": None}
            if path == "/repos/Org/Repo/pulls/2/reviews":
                return []
            assert path == "/repos/Org/Repo/pulls/1/reviews"
            if params["page"] == 1:
                return [
                    {"user": {"login": "Alice", "id": 101}, "submitted_at": "2026-01-01"},
                    {"user": {"login": "Pending draft", "id": 103}},
                ]
            if self.fail_second_review_page:
                raise RuntimeError("temporary review history error")
            return [{"user": {"login": "alice-renamed", "id": 101}, "submitted_at": "2026-01-02"}]

    gh = GitHubHistory()
    await contribution_backfill.backfill_contribution_counts(gh, sessions)
    async with sessions() as check:
        assert await check.scalar(select(AccountRepo.contribution_backfill_page)) == 1
        assert await contribution_counts(check, "org", "repo", 101) == (0, 0)

    # A live event can race with the historical read.
    await record_merge(db, "org", "repo", 1, 101, MERGED_AT)
    await db.commit()
    gh.fail_second_review_page = False
    for _ in range(4):
        await contribution_backfill.backfill_contribution_counts(gh, sessions)

    assert gh.pulled_pages == [1, 1, 2, 3]
    async with sessions() as check:
        assert await check.scalar(select(AccountRepo.contribution_backfill_page)) == 0
        assert await contribution_counts(check, "org", "repo", 101) == (1, 1)
        assert await contribution_counts(check, "org", "repo", 103) == (0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("bot", [
    {"id": 801, "login": "workflow", "type": "Bot"},
    {"id": 801, "login": "github-actions[bot]"},
])
async def test_bot_merges_and_reviews_are_ignored(db, bot):
    pull = {"number": 3, "user": bot, "merged": True, "merged_at": MERGED_AT.isoformat()}
    assert not await record_contribution_event(
        db, "org", "repo", "pull_request", {"action": "closed", "pull_request": pull},
    )
    assert not await record_contribution_event(
        db, "org", "repo", "pull_request_review",
        {"action": "submitted", "pull_request": pull, "review": {"user": bot}},
    )
    assert await contribution_counts(db, "org", "repo", bot["id"]) == (0, 0)


@pytest.mark.asyncio
async def test_concurrent_webhook_deliveries_claim_contribution_once(tmp_path):
    database_url = URL.create(
        "sqlite+aiosqlite",
        database=str(tmp_path / "concurrent-webhook.db"),
    )
    engine = create_async_engine(
        database_url,
        connect_args={"timeout": 30},
    )

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        factory = async_sessionmaker(
            engine,
            expire_on_commit=False,
        )
        ready = 0
        both_ready = asyncio.Event()

        pull = {
            "number": 42,
            "user": {"login": "Alice", "id": 101},
            "merged": True,
            "merged_at": MERGED_AT.isoformat(),
        }
        payload = {
            "action": "closed",
            "pull_request": pull,
        }

        async def deliver_webhook():
            nonlocal ready

            async with factory() as session:
                ready += 1
                if ready == 2:
                    both_ready.set()

                await both_ready.wait()

                recorded = await record_contribution_event(
                    session,
                    "org",
                    "repo",
                    "pull_request",
                    payload,
                )
                await session.commit()
                return recorded

        results = await asyncio.gather(
            deliver_webhook(),
            deliver_webhook(),
        )

        assert sorted(results) == [False, True]

        async with factory() as session:
            assert await contribution_counts(
                session,
                "org",
                "repo",
                101,
            ) == (1, 0)
    finally:
        await engine.dispose()
