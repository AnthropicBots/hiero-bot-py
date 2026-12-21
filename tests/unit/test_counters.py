import asyncio
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.database import Base
from app.db.models import Account, AccountRepo, ContributorActivityDay
from app.workflows import contribution_backfill
from app.workflows.counters import (
    activity_days_count_in_window,
    contribution_counts,
    record_activity_day,
    record_contribution_event,
    record_merge,
    record_review,
)

MERGED_AT = datetime(2026, 1, 1, tzinfo=UTC)
REVIEWED_AT = datetime(2026, 1, 2, tzinfo=UTC)


def _branch_page(
    branch_name: str | None,
    cursor: str | None,
    has_next_page: bool = False,
) -> dict:
    return {
        "data": {
            "repository": {
                "refs": {
                    "nodes": [{"name": branch_name}] if branch_name else [],
                    "pageInfo": {
                        "endCursor": cursor,
                        "hasNextPage": has_next_page,
                    },
                }
            }
        }
    }


def test_reconciliation_timestamp_parser_accepts_utc_z_suffix():
    assert contribution_backfill._parse_utc_timestamp(
        "2026-12-15T12:00:00Z"
    ) == datetime(2026, 12, 15, 12, tzinfo=UTC)


@pytest.mark.asyncio
async def test_activity_days_count_in_window_uses_inclusive_utc_dates(db):
    today = datetime.now(UTC).date()
    for offset in (0, 6, 7):
        occurred_at = datetime.combine(today - timedelta(days=offset), datetime.min.time(), UTC)
        await record_activity_day(db, "Org", "Repo", 101, occurred_at)
    await record_activity_day(db, "Org", "Repo", 102, datetime.now(UTC))
    await db.commit()

    assert await activity_days_count_in_window(db, "ORG", "REPO", 101, 7) == 2


@pytest.mark.asyncio
async def test_contribution_counters_deduplicate_retries_and_reviewers(db):
    await record_merge(db, "Org", "Repo", 7, 101, MERGED_AT)
    await record_merge(db, "org", "repo", 7, 101, MERGED_AT)
    await record_merge(db, "org", "another-repo", 7, 101, MERGED_AT)
    await record_review(db, "org", "repo", 8, 101, REVIEWED_AT)
    await record_review(db, "org", "repo", 8, 101, REVIEWED_AT)
    await record_review(db, "org", "repo", 8, 102, REVIEWED_AT)
    await record_review(db, "org", "repo", 9, 101, REVIEWED_AT)
    await db.commit()

    assert await contribution_counts(db, "Org", "repo", 101) == (1, 2)
    assert await contribution_counts(db, "org", "repo", 102) == (0, 1)
    assert await contribution_counts(db, "org", "another-repo", 101) == (1, 0)


@pytest.mark.asyncio
async def test_contribution_event_counts_only_merged_and_submitted(db):
    pull = {
        "number": 42,
        "user": {"login": "Alice", "id": 101},
        "merged": True,
        "merged_at": MERGED_AT.isoformat(),
    }
    review = {
        "user": {"login": "Bob", "id": 102},
        "submitted_at": REVIEWED_AT.isoformat(),
    }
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
    review = {
        "user": {"login": "Alice", "id": 101},
        "submitted_at": REVIEWED_AT.isoformat(),
    }

    if event == "pull_request":
        await record_merge(db, "org", "repo", 42, 101, MERGED_AT)
        payload = {"action": "closed", "pull_request": pull}
    else:
        await record_review(db, "org", "repo", 42, 101, REVIEWED_AT)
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
        installed_at=datetime(2025, 12, 31, tzinfo=UTC),
    )
    db.add(account)
    await db.flush()
    db.add(
        AccountRepo(
            account_id=account.id,
            repo_name="Repo",
            created_at=datetime(2025, 12, 30, tzinfo=UTC),
        )
    )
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
        assert await check.scalar(
            select(ContributorActivityDay.user_id).where(
                ContributorActivityDay.user_id == 101
            )
        ) is None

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

        activity_dates = set(
            (await check.scalars(
                select(ContributorActivityDay.activity_date).where(
                    ContributorActivityDay.owner == "org",
                    ContributorActivityDay.repo == "repo",
                    ContributorActivityDay.user_id == 101,
                )
            )).all()
        )
        assert activity_dates == {
            date(2026, 1, 1),
            date(2026, 1, 2),
        }


@pytest.mark.asyncio
async def test_activity_backfill_runs_when_contribution_backfill_is_complete(db):
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    account = Account(
        github_installation_id=17,
        github_account_id=23,
        org_login="Org",
        account_type="Organization",
        installed_at=datetime(2025, 12, 31, tzinfo=UTC),
    )
    db.add(account)
    await db.flush()

    db.add(
        AccountRepo(
            account_id=account.id,
            repo_name="Repo",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            contribution_backfill_page=0,
            activity_backfill_page=1,
        )
    )
    await db.commit()

    class GitHubHistory:
        async def get(self, path, installation_id, *, params=None):
            assert installation_id == 17

            if path == "/repos/Org/Repo/pulls":
                assert params["page"] == 1
                return [
                    {
                        "number": 7,
                        "state": "closed",
                        "merged_at": "2026-01-01T12:00:00Z",
                        "user": {"login": "Alice", "id": 101},
                    }
                ]

            assert path == "/repos/Org/Repo/pulls/7/reviews"
            return [
                {
                    "user": {"login": "Bob", "id": 102},
                    "submitted_at": "2026-01-02T12:00:00Z",
                }
            ]

    await contribution_backfill.backfill_contribution_counts(
        GitHubHistory(), sessions
    )

    async with sessions() as check:
        repo = await check.scalar(select(AccountRepo))
        assert repo.contribution_backfill_page == 0
        assert repo.activity_backfill_page == 0

        assert await contribution_counts(check, "org", "repo", 101) == (0, 0)
        assert await contribution_counts(check, "org", "repo", 102) == (0, 0)

        activity_rows = (
            await check.execute(
                select(
                    ContributorActivityDay.user_id,
                    ContributorActivityDay.activity_date,
                ).order_by(
                    ContributorActivityDay.user_id,
                    ContributorActivityDay.activity_date,
                )
            )
        ).all()

        assert activity_rows == [
            (101, date(2026, 1, 1)),
            (102, date(2026, 1, 2)),
        ]


@pytest.mark.asyncio
async def test_recent_activity_reconciliation_fills_gaps_idempotently(db):
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    account = Account(
        github_installation_id=17,
        github_account_id=23,
        org_login="Org",
        account_type="Organization",
        installed_at=datetime.now(UTC) - timedelta(days=30),
    )
    db.add(account)
    await db.flush()
    db.add(
        AccountRepo(
            account_id=account.id,
            repo_name="Repo",
            created_at=datetime.now(UTC) - timedelta(days=7),
        )
    )
    await db.commit()

    now = datetime.now(UTC)
    yesterday = now - timedelta(days=1)
    class GitHubHistory:
        async def get(self, path, installation_id, *, params=None):
            assert installation_id == 17
            if path == "/repos/Org/Repo/events":
                assert params["page"] == 1
                return [
                    {
                        "type": event_type,
                        "created_at": now.isoformat(),
                        "actor": {
                            "login": f"user-{user_id}",
                            "id": user_id,
                            "type": "User",
                        },
                    }
                    for event_type, user_id in [
                        ("IssuesEvent", 101),
                        ("IssueCommentEvent", 102),
                        ("PullRequestEvent", 103),
                        ("PullRequestReviewEvent", 104),
                        ("PullRequestReviewCommentEvent", 105),
                        ("CommitCommentEvent", 106),
                        ("PushEvent", 999),
                    ]
                ]
            assert path == "/repos/Org/Repo/commits"
            assert params["sha"] == "main"
            assert params["since"]
            return [
                {
                    "author": {
                        "login": "commit-author",
                        "id": 107,
                        "type": "User",
                    },
                    "commit": {
                        "author": {"date": yesterday.isoformat()},
                    },
                }
            ]

        async def post(self, path, installation_id, *, json):
            assert path == "/graphql"
            assert installation_id == 17
            assert json["variables"]["after"] is None
            return _branch_page("main", "main-cursor")

    github = GitHubHistory()
    for _ in range(2):
        await contribution_backfill.reconcile_recent_activity(github, sessions)

    async with sessions() as check:
        rows = (
            await check.execute(
                select(
                    ContributorActivityDay.user_id,
                    ContributorActivityDay.activity_date,
                ).order_by(
                    ContributorActivityDay.user_id,
                    ContributorActivityDay.activity_date,
                )
            )
        ).all()

    assert rows == [
        (101, now.date()),
        (102, now.date()),
        (103, now.date()),
        (104, now.date()),
        (105, now.date()),
        (106, now.date()),
        (107, yesterday.date()),
    ]


@pytest.mark.asyncio
async def test_reconciliation_resumes_after_page_cap_without_losing_activity(
    db, monkeypatch
):
    monkeypatch.setattr(contribution_backfill, "MAX_PAGES", 1)
    monkeypatch.setattr(contribution_backfill, "ACTIVITY_EVENTS_PER_PAGE", 1)
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    account = Account(
        github_installation_id=17,
        github_account_id=23,
        org_login="Org",
        account_type="Organization",
    )
    db.add(account)
    await db.flush()
    repo = AccountRepo(account_id=account.id, repo_name="Repo")
    db.add(repo)
    await db.commit()
    now = datetime.now(UTC)

    class GitHubHistory:
        async def get(self, path, installation_id, *, params=None):
            if path == "/repos/Org/Repo/events":
                if params["page"] in (1, 2):
                    user_id = 201 + params["page"]
                    return [{
                        "type": "IssuesEvent",
                        "created_at": now.isoformat(),
                        "actor": {
                            "login": f"user-{user_id}",
                            "id": user_id,
                            "type": "User",
                        },
                    }]
                return []
            assert path == "/repos/Org/Repo/commits"
            assert params["sha"] == "main"
            return []

        async def post(self, path, installation_id, *, json):
            assert path == "/graphql"
            assert installation_id == 17

            if json["variables"]["after"] is None:
                return _branch_page("main", "main-cursor")

            assert json["variables"]["after"] == "main-cursor"
            return _branch_page(None, None)

    github = GitHubHistory()
    for expected_page in (2, 3):
        await contribution_backfill.reconcile_recent_activity(github, sessions)
        async with sessions() as check:
            assert await check.scalar(
                select(AccountRepo.activity_reconcile_page)
            ) == expected_page

    await contribution_backfill.reconcile_recent_activity(github, sessions)
    async with sessions() as check:
        repo = await check.scalar(select(AccountRepo))
        assert repo.activity_reconcile_source == "branches"
        assert await check.scalar(
            select(AccountRepo.activity_reconcile_page)
        ) == 1

    await contribution_backfill.reconcile_recent_activity(github, sessions)
    async with sessions() as check:
        repo = await check.scalar(select(AccountRepo))
        assert repo.activity_reconcile_source == "commits"
        assert repo.activity_reconcile_page == 1

    await contribution_backfill.reconcile_recent_activity(github, sessions)
    async with sessions() as check:
        repo = await check.scalar(select(AccountRepo))
        assert repo.activity_reconcile_source == "branches"
        assert repo.activity_reconcile_branch is None
        assert repo.activity_reconcile_branch_cursor == "main-cursor"

    await contribution_backfill.reconcile_recent_activity(github, sessions)
    async with sessions() as check:
        assert await check.scalar(
            select(AccountRepo.activity_reconcile_source)
        ) is None
        users = (
            await check.scalars(
                select(ContributorActivityDay.user_id).order_by(
                    ContributorActivityDay.user_id
                )
            )
        ).all()
    assert users == [202, 203]


@pytest.mark.asyncio
async def test_reconciliation_runs_commit_scan_when_repository_events_api_is_capped(
    db, monkeypatch
):
    monkeypatch.setattr(contribution_backfill, "MAX_PAGES", 10)
    monkeypatch.setattr(contribution_backfill, "ACTIVITY_EVENTS_PER_PAGE", 1)
    monkeypatch.setattr(contribution_backfill, "EVENTS_API_MAX_PAGES", 2)
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    account = Account(
        github_installation_id=17,
        github_account_id=23,
        org_login="Org",
        account_type="Organization",
    )
    db.add(account)
    await db.flush()
    db.add(AccountRepo(account_id=account.id, repo_name="Repo"))
    await db.commit()
    now = datetime.now(UTC)

    class GitHubHistory:
        def __init__(self):
            self.event_pages = []
            self.commit_branches = []

        async def get(self, path, installation_id, *, params=None):
            if path == "/repos/Org/Repo/events":
                self.event_pages.append(params["page"])
                return [{
                    "type": "IssuesEvent",
                    "created_at": now.isoformat(),
                    "actor": {
                        "login": "active-user",
                        "id": 301,
                        "type": "User",
                    },
                }]
            assert path == "/repos/Org/Repo/commits"
            self.commit_branches.append(params["sha"])
            if params["page"] > 1:
                return []
            return [{
                "author": {"id": 302, "login": "commit-author", "type": "User"},
                "commit": {"author": {"date": now.isoformat()}},
            }]

        async def post(self, path, installation_id, *, json):
            assert path == "/graphql"
            assert installation_id == 17

            if json["variables"]["after"] is None:
                return _branch_page("feature", "feature-cursor")

            assert json["variables"]["after"] == "feature-cursor"
            return _branch_page(None, None)

    github = GitHubHistory()
    await contribution_backfill.reconcile_recent_activity(github, sessions)

    async with sessions() as check:
        repo = await check.scalar(select(AccountRepo))
        assert repo.activity_reconcile_source is None
        users = (
            await check.scalars(
                select(ContributorActivityDay.user_id).order_by(
                    ContributorActivityDay.user_id
                )
            )
        ).all()
    assert users == [301, 302]
    assert github.event_pages == [1, 2]
    assert github.commit_branches == ["feature", "feature"]


@pytest.mark.asyncio
async def test_commit_reconciliation_continues_after_old_author_date(db, monkeypatch):
    monkeypatch.setattr(contribution_backfill, "MAX_PAGES", 10)
    monkeypatch.setattr(contribution_backfill, "ACTIVITY_EVENTS_PER_PAGE", 2)
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)

    tracking_start = datetime.now(UTC) - timedelta(days=60)

    account = Account(
        github_installation_id=17,
        github_account_id=23,
        org_login="Org",
        account_type="Organization",
        installed_at=tracking_start,
    )
    db.add(account)
    await db.flush()
    db.add(
        AccountRepo(
            account_id=account.id,
            repo_name="Repo",
            created_at=tracking_start,
        )
    )
    await db.commit()

    now = datetime.now(UTC)
    old_date = now - timedelta(days=30)
    recent_date = now - timedelta(days=1)

    class GitHubHistory:
        async def get(self, path, installation_id, *, params=None):
            if path == "/repos/Org/Repo/events":
                return []
            assert path == "/repos/Org/Repo/commits"
            assert params["sha"] == "main"

            if params["page"] == 1:
                return [
                    {
                        "author": {
                            "id": 601,
                            "login": "old-author",
                            "type": "User",
                        },
                        "commit": {
                            "author": {"date": old_date.isoformat()},
                        },
                    },
                    {
                        "author": {
                            "id": 602,
                            "login": "recent-author",
                            "type": "User",
                        },
                        "commit": {
                            "author": {"date": recent_date.isoformat()},
                        },
                    },
                ]
            return []

        async def post(self, path, installation_id, *, json):
            assert path == "/graphql"
            assert installation_id == 17
            assert json["variables"]["after"] is None
            return _branch_page("main", "main-cursor")

    await contribution_backfill.reconcile_recent_activity(
        GitHubHistory(), sessions
    )

    async with sessions() as check:
        rows = (
            await check.scalars(
                select(ContributorActivityDay.user_id).order_by(
                    ContributorActivityDay.user_id
                )
            )
        ).all()

    assert rows == [602]


@pytest.mark.asyncio
async def test_reconciliation_scans_feature_branches_and_resumes_commit_pages(
    db, monkeypatch
):
    monkeypatch.setattr(contribution_backfill, "MAX_PAGES", 2)
    monkeypatch.setattr(contribution_backfill, "ACTIVITY_EVENTS_PER_PAGE", 1)
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    account = Account(
        github_installation_id=17,
        github_account_id=23,
        org_login="Org",
        account_type="Organization",
    )
    db.add(account)
    await db.flush()
    db.add(AccountRepo(account_id=account.id, repo_name="Repo"))
    await db.commit()
    now = datetime.now(UTC)

    class GitHubHistory:
        def __init__(self):
            self.commit_requests = []

        async def get(self, path, installation_id, *, params=None):
            if path == "/repos/Org/Repo/events":
                return []
            assert path == "/repos/Org/Repo/commits"
            self.commit_requests.append((params["sha"], params["page"]))
            if params["page"] == 1:
                user_id = 501 if params["sha"] == "main" else 502
                return [{
                    "author": {
                        "id": user_id,
                        "login": f"user-{user_id}",
                        "type": "User",
                    },
                    "commit": {"author": {"date": now.isoformat()}},
                }]
            return []

        async def post(self, path, installation_id, *, json):
            assert path == "/graphql"
            assert installation_id == 17

            cursor = json["variables"]["after"]
            if cursor is None:
                return _branch_page("main", "main-cursor", True)
            if cursor == "main-cursor":
                return _branch_page("feature", "feature-cursor")

            assert cursor == "feature-cursor"
            return _branch_page(None, None)

    github = GitHubHistory()
    for _ in range(4):
        await contribution_backfill.reconcile_recent_activity(github, sessions)

    async with sessions() as check:
        repo = await check.scalar(select(AccountRepo))
        user_ids = (
            await check.scalars(
                select(ContributorActivityDay.user_id).order_by(
                    ContributorActivityDay.user_id
                )
            )
        ).all()

    assert repo.activity_reconcile_source is None
    assert user_ids == [501, 502]
    assert github.commit_requests == [
        ("main", 1),
        ("main", 2),
        ("feature", 1),
        ("feature", 2),
    ]


@pytest.mark.asyncio
async def test_reconciliation_continues_after_branch_is_deleted(db, monkeypatch):
    monkeypatch.setattr(contribution_backfill, "MAX_PAGES", 10)
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)

    account = Account(
        github_installation_id=17,
        github_account_id=23,
        org_login="Org",
        account_type="Organization",
    )
    db.add(account)
    await db.flush()
    db.add(AccountRepo(account_id=account.id, repo_name="Repo"))
    await db.commit()

    now = datetime.now(UTC)

    class GitHubHistory:
        def __init__(self):
            self.commit_branches = []

        async def get(self, path, installation_id, *, params=None):
            if path == "/repos/Org/Repo":
                return {"id": 123}

            if path == "/repos/Org/Repo/events":
                return []

            assert path == "/repos/Org/Repo/commits"
            branch = params["sha"]
            self.commit_branches.append(branch)

            if branch == "main":
                request = httpx.Request(
                    "GET",
                    "https://api.github.com/repos/Org/Repo/commits",
                )
                response = httpx.Response(404, request=request)
                raise httpx.HTTPStatusError(
                    "Not found",
                    request=request,
                    response=response,
                )

            assert branch == "feature"
            if params["page"] > 1:
                return []

            return [
                {
                    "author": {
                        "id": 502,
                        "login": "feature-user",
                        "type": "User",
                    },
                    "commit": {
                        "author": {"date": now.isoformat()},
                    },
                }
            ]

        async def post(self, path, installation_id, *, json):
            assert path == "/graphql"
            assert installation_id == 17

            if json["query"] == contribution_backfill._BRANCH_EXISTS_QUERY:
                assert json["variables"]["qualifiedName"] == "refs/heads/main"
                return {"data": {"repository": {"ref": None}}}

            cursor = json["variables"]["after"]
            if cursor is None:
                return _branch_page("main", "main-cursor", True)
            if cursor == "main-cursor":
                return _branch_page("feature", "feature-cursor")

            assert cursor == "feature-cursor"
            return _branch_page(None, None)

    github = GitHubHistory()
    await contribution_backfill.reconcile_recent_activity(github, sessions)

    async with sessions() as check:
        repo = await check.scalar(select(AccountRepo))
        user_ids = (
            await check.scalars(
                select(ContributorActivityDay.user_id).order_by(
                    ContributorActivityDay.user_id
                )
            )
        ).all()

    assert repo.activity_reconcile_source is None
    assert user_ids == [502]
    assert github.commit_branches == ["main", "feature"]


@pytest.mark.asyncio
async def test_reconciliation_visits_every_branch_exactly_once_across_runs(
    db, monkeypatch
):
    """Forces a DB round-trip (persist + resume) at every single page and
    every single branch transition across a three-branch scan — the
    harshest possible test of the branch_cursor carried in AccountRepo: if
    the GraphQL "after" cursor used to fetch the next branch were ever
    reset or dropped on a commits->branches transition, this would revisit
    "main" instead of advancing to "feature-a"/"feature-b", or loop
    forever instead of completing. Regression test for a reviewer claim
    that the cursor is dropped on that transition; not reproduced against
    this code, but worth locking in given how central this path is."""
    monkeypatch.setattr(contribution_backfill, "MAX_PAGES", 1)
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)

    account = Account(
        github_installation_id=17,
        github_account_id=23,
        org_login="Org",
        account_type="Organization",
    )
    db.add(account)
    await db.flush()
    db.add(AccountRepo(account_id=account.id, repo_name="Repo"))
    await db.commit()

    now = datetime.now(UTC)
    branches = ["main", "feature-a", "feature-b"]

    class GitHubHistory:
        def __init__(self):
            self.commit_branches = []

        async def get(self, path, installation_id, *, params=None):
            if path == "/repos/Org/Repo/events":
                return []
            assert path == "/repos/Org/Repo/commits"
            branch = params["sha"]
            self.commit_branches.append(branch)
            return [
                {
                    "author": {
                        "id": 500 + branches.index(branch),
                        "login": "user",
                        "type": "User",
                    },
                    "commit": {"author": {"date": now.isoformat()}},
                }
            ]

        async def post(self, path, installation_id, *, json):
            assert path == "/graphql"
            assert installation_id == 17
            cursor = json["variables"]["after"]
            index = 0 if cursor is None else branches.index(cursor.replace("-cursor", "")) + 1
            if index >= len(branches):
                return _branch_page(None, None)
            has_next = index < len(branches) - 1
            return _branch_page(branches[index], f"{branches[index]}-cursor", has_next)

    github = GitHubHistory()
    for _ in range(20):
        async with sessions() as chk:
            repo = await chk.scalar(select(AccountRepo))
        if repo is not None and repo.activity_reconcile_source is None and github.commit_branches:
            break
        await contribution_backfill.reconcile_recent_activity(github, sessions)

    async with sessions() as check:
        repo = await check.scalar(select(AccountRepo))
        user_ids = (
            await check.scalars(
                select(ContributorActivityDay.user_id).order_by(
                    ContributorActivityDay.user_id
                )
            )
        ).all()

    assert repo.activity_reconcile_source is None
    assert github.commit_branches == ["main", "feature-a", "feature-b"]
    assert user_ids == [500, 501, 502]


@pytest.mark.asyncio
async def test_reconciliation_finds_branch_added_before_saved_cursor(
    db, monkeypatch
):
    monkeypatch.setattr(contribution_backfill, "MAX_PAGES", 2)
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)

    account = Account(
        github_installation_id=17,
        github_account_id=23,
        org_login="Org",
        account_type="Organization",
    )
    db.add(account)
    await db.flush()
    db.add(AccountRepo(account_id=account.id, repo_name="Repo"))
    await db.commit()

    now = datetime.now(UTC)

    class GitHubHistory:
        def __init__(self):
            self.branches = ["main", "z-feature"]
            self.commit_branches = []

        async def get(self, path, installation_id, *, params=None):
            if path == "/repos/Org/Repo/events":
                return []

            assert path == "/repos/Org/Repo/commits"
            branch = params["sha"]
            self.commit_branches.append(branch)

            if branch == "aaa-new":
                return [
                    {
                        "author": {
                            "id": 777,
                            "login": "new-branch-user",
                            "type": "User",
                        },
                        "commit": {
                            "author": {"date": now.isoformat()},
                        },
                    }
                ]

            return []

        async def post(self, path, installation_id, *, json):
            assert path == "/graphql"
            assert installation_id == 17
            assert json["query"] == contribution_backfill._BRANCH_QUERY

            cursor = json["variables"]["after"]

            if cursor is None:
                index = 0
            else:
                previous_branch = next(
                    branch
                    for branch in self.branches
                    if f"{branch}-cursor" == cursor
                )
                index = self.branches.index(previous_branch) + 1

            if index >= len(self.branches):
                return _branch_page(None, None)

            branch = self.branches[index]
            next_cursor = f"{branch}-cursor"

            return _branch_page(
                branch,
                next_cursor,
                index < len(self.branches) - 1,
            )

    github = GitHubHistory()

    # Start the scan and persist the cursor after main.
    await contribution_backfill.reconcile_recent_activity(github, sessions)

    async with sessions() as check:
        repo = await check.scalar(select(AccountRepo))
        assert repo.activity_reconcile_source == "commits"
        assert repo.activity_reconcile_branch == "main"
        assert repo.activity_reconcile_branch_cursor == "main-cursor"

    # Add a branch alphabetically before the saved cursor.
    github.branches.insert(0, "aaa-new")

    # Finish the existing scan using its saved cursor.
    await contribution_backfill.reconcile_recent_activity(github, sessions)
    await contribution_backfill.reconcile_recent_activity(github, sessions)

    async with sessions() as check:
        repo = await check.scalar(select(AccountRepo))
        assert repo.activity_reconcile_source is None

    # The next full scan starts from the beginning and discovers aaa-new.
    await contribution_backfill.reconcile_recent_activity(github, sessions)
    await contribution_backfill.reconcile_recent_activity(github, sessions)

    async with sessions() as check:
        user_ids = (
            await check.scalars(
                select(ContributorActivityDay.user_id).order_by(
                    ContributorActivityDay.user_id
                )
            )
        ).all()

    assert "aaa-new" in github.commit_branches
    assert user_ids == [777]


@pytest.mark.asyncio
async def test_reconciliation_does_not_skip_branch_when_repository_is_missing(
    db, monkeypatch
):
    monkeypatch.setattr(contribution_backfill, "MAX_PAGES", 10)
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)

    account = Account(
        github_installation_id=17,
        github_account_id=23,
        org_login="Org",
        account_type="Organization",
    )
    db.add(account)
    await db.flush()
    db.add(AccountRepo(account_id=account.id, repo_name="Repo"))
    await db.commit()

    class GitHubHistory:
        async def get(self, path, installation_id, *, params=None):
            if path == "/repos/Org/Repo/events":
                return []

            if path == "/repos/Org/Repo/commits":
                request = httpx.Request(
                    "GET",
                    "https://api.github.com/repos/Org/Repo/commits",
                )
                response = httpx.Response(404, request=request)
                raise httpx.HTTPStatusError(
                    "Not found",
                    request=request,
                    response=response,
                )

            assert path == "/repos/Org/Repo"
            request = httpx.Request(
                "GET",
                "https://api.github.com/repos/Org/Repo",
            )
            response = httpx.Response(404, request=request)
            raise httpx.HTTPStatusError(
                "Not found",
                request=request,
                response=response,
            )

        async def post(self, path, installation_id, *, json):
            assert path == "/graphql"
            assert installation_id == 17
            assert json["query"] == contribution_backfill._BRANCH_QUERY
            assert json["variables"]["after"] is None
            return _branch_page("main", "main-cursor")

    await contribution_backfill.reconcile_recent_activity(
        GitHubHistory(),
        sessions,
    )

    async with sessions() as check:
        repo = await check.scalar(select(AccountRepo))

    assert repo.activity_reconcile_source == "commits"
    assert repo.activity_reconcile_branch == "main"
    assert repo.activity_reconcile_branch_cursor == "main-cursor"


@pytest.mark.asyncio
async def test_reconciliation_does_not_skip_existing_branch_on_commit_404(
    db, monkeypatch
):
    monkeypatch.setattr(contribution_backfill, "MAX_PAGES", 10)
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)

    account = Account(
        github_installation_id=17,
        github_account_id=23,
        org_login="Org",
        account_type="Organization",
    )
    db.add(account)
    await db.flush()
    db.add(AccountRepo(account_id=account.id, repo_name="Repo"))
    await db.commit()

    class GitHubHistory:
        async def get(self, path, installation_id, *, params=None):
            if path == "/repos/Org/Repo/events":
                return []

            if path == "/repos/Org/Repo":
                return {"id": 123}

            assert path == "/repos/Org/Repo/commits"
            request = httpx.Request(
                "GET",
                "https://api.github.com/repos/Org/Repo/commits",
            )
            response = httpx.Response(404, request=request)
            raise httpx.HTTPStatusError(
                "Not found",
                request=request,
                response=response,
            )

        async def post(self, path, installation_id, *, json):
            assert path == "/graphql"
            assert installation_id == 17

            if json["query"] == contribution_backfill._BRANCH_QUERY:
                assert json["variables"]["after"] is None
                return _branch_page("main", "main-cursor")

            assert json["query"] == contribution_backfill._BRANCH_EXISTS_QUERY
            assert json["variables"]["qualifiedName"] == "refs/heads/main"
            return {"data": {"repository": {"ref": {"name": "main"}}}}

    await contribution_backfill.reconcile_recent_activity(
        GitHubHistory(),
        sessions,
    )

    async with sessions() as check:
        repo = await check.scalar(select(AccountRepo))

    assert repo.activity_reconcile_source == "commits"
    assert repo.activity_reconcile_branch == "main"
    assert repo.activity_reconcile_branch_cursor == "main-cursor"


async def test_recent_reconciliation_starts_when_repository_is_added(db):
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    repo_added_at = datetime.now(UTC) - timedelta(days=1)
    account = Account(
        github_installation_id=17,
        github_account_id=23,
        org_login="Org",
        account_type="Organization",
        installed_at=repo_added_at - timedelta(days=30),
    )
    db.add(account)
    await db.flush()
    db.add(
        AccountRepo(
            account_id=account.id,
            repo_name="Repo",
            created_at=repo_added_at,
        )
    )
    await db.commit()
    old_event_at = repo_added_at - timedelta(minutes=1)

    class GitHubHistory:
        async def get(self, path, installation_id, *, params=None):
            if path == "/repos/Org/Repo/events":
                return [{
                    "type": "IssuesEvent",
                    "created_at": old_event_at.isoformat(),
                    "actor": {
                        "login": "pre-install-user",
                        "id": 401,
                        "type": "User",
                    },
                }]
            assert path == "/repos/Org/Repo/commits"
            assert params["sha"] == "main"
            assert params["since"] == repo_added_at.isoformat()
            return []

        async def post(self, path, installation_id, *, json):
            assert path == "/graphql"
            assert installation_id == 17
            assert json["variables"]["after"] is None
            return _branch_page("main", "main-cursor")

    await contribution_backfill.reconcile_recent_activity(
        GitHubHistory(), sessions
    )
    async with sessions() as check:
        assert await check.scalar(
            select(ContributorActivityDay.user_id)
        ) is None


@pytest.mark.asyncio
async def test_reconciliation_does_not_clobber_a_concurrent_workers_cursor(db):
    """Guards against the cursor race: if another worker already advanced the
    saved reconciliation cursor past what this call last observed, this call
    must detect the mismatch and back off instead of overwriting progress."""
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    account = Account(
        github_installation_id=17,
        github_account_id=23,
        org_login="Org",
        account_type="Organization",
        installed_at=datetime.now(UTC) - timedelta(days=30),
    )
    db.add(account)
    await db.flush()
    repo = AccountRepo(
        account_id=account.id,
        repo_name="Repo",
        created_at=datetime.now(UTC) - timedelta(days=7),
    )
    db.add(repo)
    await db.commit()
    repo_id = repo.id

    class UnexpectedCall(AssertionError):
        pass

    class GitHubUnused:
        async def get(self, *a, **k):
            raise UnexpectedCall("GitHub API should not be called")

        async def post(self, *a, **k):
            raise UnexpectedCall("GitHub API should not be called")

    # Simulate a concurrent worker that has already claimed and advanced the
    # cursor away from the fresh (page=0, source=None) state this call is
    # about to observe.
    async with sessions() as mutator:
        await mutator.execute(
            AccountRepo.__table__.update()
            .where(AccountRepo.id == repo_id)
            .values(activity_reconcile_source="events", activity_reconcile_page=2)
        )
        await mutator.commit()

    async with sessions() as db2:
        await contribution_backfill._reconcile_repo_activity(
            GitHubUnused(),
            db2,
            repo_id,
            "Org",
            "Repo",
            17,
            datetime.now(UTC) - timedelta(days=7),
            source=None,
            page=0,
            reconcile_since=None,
            branch=None,
            branch_cursor=None,
            branch_page=1,
            branch_index=0,
        )

    async with sessions() as check:
        row = (
            await check.execute(
                select(
                    AccountRepo.activity_reconcile_source,
                    AccountRepo.activity_reconcile_page,
                ).where(AccountRepo.id == repo_id)
            )
        ).one()

    # The concurrent worker's state must survive untouched.
    assert row == ("events", 2)


@pytest.mark.asyncio
async def test_concurrent_workers_fetching_the_same_page_do_not_duplicate_activity(db):
    """Two workers that both read the same starting cursor and both fetch
    and process the same GitHub page before either writes: the CAS only
    protects the stored cursor, not the fetch, so this exercises that the
    idempotent activity-day key is what actually keeps the result correct
    (exactly one activity day recorded), while exactly one worker's cursor
    advance wins and the other backs off cleanly."""
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    account = Account(
        github_installation_id=17,
        github_account_id=23,
        org_login="Org",
        account_type="Organization",
        installed_at=datetime.now(UTC) - timedelta(days=30),
    )
    db.add(account)
    await db.flush()
    repo = AccountRepo(
        account_id=account.id,
        repo_name="Repo",
        created_at=datetime.now(UTC) - timedelta(days=7),
        # Both workers observe this same in-progress cursor state.
        activity_reconcile_source="events",
        activity_reconcile_page=1,
    )
    db.add(repo)
    await db.commit()
    repo_id = repo.id

    occurred_at = datetime.now(UTC) - timedelta(hours=1)

    class GitHubSamePage:
        async def get(self, path, installation_id, *, params=None):
            assert path == "/repos/Org/Repo/events"
            # Fewer than a full page: both workers independently see the
            # same single event and both move on to the branch scan next.
            return [{
                "type": "IssuesEvent",
                "created_at": occurred_at.isoformat(),
                "actor": {"login": "alice", "id": 501, "type": "User"},
            }]

        async def post(self, path, installation_id, *, json):
            assert path == "/graphql"
            return _branch_page(None, None)

    common_args = {
        "repo_id": repo_id,
        "owner": "Org",
        "repo": "Repo",
        "installation_id": 17,
        "since": datetime.now(UTC) - timedelta(days=7),
        "source": "events",
        "page": 1,
        "reconcile_since": None,
        "branch": None,
        "branch_cursor": None,
        "branch_page": 1,
        "branch_index": 0,
    }

    # Worker A: fetches page 1, records the activity, advances the cursor.
    async with sessions() as db_a:
        await contribution_backfill._reconcile_repo_activity(
            GitHubSamePage(), db_a, **common_args
        )

    # Worker B: reads the identical starting snapshot (as if it had fetched
    # concurrently with A, before A had written anything) and processes the
    # same page independently.
    async with sessions() as db_b:
        await contribution_backfill._reconcile_repo_activity(
            GitHubSamePage(), db_b, **common_args
        )

    async with sessions() as check:
        rows = (
            await check.execute(select(ContributorActivityDay.user_id))
        ).all()
        cursor = (
            await check.execute(
                select(
                    AccountRepo.activity_reconcile_source,
                    AccountRepo.activity_reconcile_page,
                ).where(AccountRepo.id == repo_id)
            )
        ).one()

    # Both workers fetched and inserted the same activity day; the unique
    # key keeps that to a single row rather than two.
    assert [row[0] for row in rows] == [501]
    # Worker A ran its whole loop to completion (no branches to scan, so it
    # reaches the terminal "nothing left to reconcile" cursor state) and its
    # advances all applied. Worker B's matching-but-stale CAS attempt, once
    # it caught up to a point A had already advanced past, was rejected
    # rather than silently reapplied on top.
    assert cursor == (None, 0)


@pytest.mark.asyncio
async def test_commit_reconciliation_never_falls_back_to_committer(db):
    """A commit with no GitHub-linked author must not be credited to the
    (possibly different) GitHub-linked committer, e.g. whoever merged or
    rebased it."""
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    account = Account(
        github_installation_id=17,
        github_account_id=23,
        org_login="Org",
        account_type="Organization",
        installed_at=datetime.now(UTC) - timedelta(days=30),
    )
    db.add(account)
    await db.flush()
    db.add(
        AccountRepo(
            account_id=account.id,
            repo_name="Repo",
            created_at=datetime.now(UTC) - timedelta(days=7),
        )
    )
    await db.commit()

    now = datetime.now(UTC)
    yesterday = now - timedelta(days=1)

    class GitHubHistory:
        async def get(self, path, installation_id, *, params=None):
            if path == "/repos/Org/Repo/events":
                return []
            assert path == "/repos/Org/Repo/commits"
            return [
                {
                    # No GitHub-linked author (e.g. unmatched git identity).
                    "author": None,
                    # A different, GitHub-linked committer (e.g. whoever
                    # merged/rebased this commit) must NOT be credited.
                    "committer": {
                        "login": "merger",
                        "id": 999,
                        "type": "User",
                    },
                    "commit": {
                        "author": {"date": yesterday.isoformat()},
                    },
                }
            ]

        async def post(self, path, installation_id, *, json):
            return _branch_page("main", "main-cursor")

    await contribution_backfill.reconcile_recent_activity(
        GitHubHistory(), sessions
    )

    async with sessions() as check:
        rows = (
            await check.execute(select(ContributorActivityDay.user_id))
        ).all()
    assert rows == []


@pytest.mark.asyncio
async def test_activity_backfill_does_not_credit_before_installation(db):
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    installed_at = datetime(2026, 1, 2, tzinfo=UTC)
    account = Account(
        github_installation_id=17,
        github_account_id=23,
        org_login="Org",
        account_type="Organization",
        installed_at=installed_at,
    )
    db.add(account)
    await db.flush()
    db.add(
        AccountRepo(
            account_id=account.id,
            repo_name="Repo",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            contribution_backfill_page=0,
            activity_backfill_page=1,
        )
    )
    await db.commit()

    class GitHubHistory:
        async def get(self, path, installation_id, *, params=None):
            if path == "/repos/Org/Repo/pulls":
                return [{
                    "number": 7,
                    "state": "closed",
                    "merged_at": "2026-01-01T12:00:00Z",
                    "user": {"login": "Alice", "id": 101},
                }]
            return [
                {
                    "user": {"login": "Bob", "id": 102},
                    "submitted_at": "2026-01-01T23:59:59Z",
                },
                {
                    "user": {"login": "Carol", "id": 103},
                    "submitted_at": "2026-01-02T00:00:00Z",
                },
            ]

    await contribution_backfill.backfill_contribution_counts(
        GitHubHistory(), sessions
    )
    async with sessions() as check:
        rows = (
            await check.execute(
                select(
                    ContributorActivityDay.user_id,
                    ContributorActivityDay.activity_date,
                ).order_by(ContributorActivityDay.user_id)
            )
        ).all()
    assert rows == [(103, date(2026, 1, 2))]


@pytest.mark.asyncio
async def test_activity_backfill_respects_repository_tracking_start(db):
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    account = Account(
        github_installation_id=17,
        github_account_id=23,
        org_login="Org",
        account_type="Organization",
        installed_at=datetime(2025, 12, 31, tzinfo=UTC),
    )
    db.add(account)
    await db.flush()
    db.add(
        AccountRepo(
            account_id=account.id,
            repo_name="Repo",
            created_at=datetime(2026, 1, 2, tzinfo=UTC),
            contribution_backfill_page=0,
            activity_backfill_page=1,
        )
    )
    await db.commit()

    class GitHubHistory:
        async def get(self, path, installation_id, *, params=None):
            if path == "/repos/Org/Repo/pulls":
                return [{
                    "number": 7,
                    "state": "closed",
                    "merged_at": "2026-01-01T12:00:00Z",
                    "user": {"login": "Alice", "id": 101},
                }]
            return [
                {
                    "user": {"login": "Bob", "id": 102},
                    "submitted_at": "2026-01-01T23:59:59Z",
                },
                {
                    "user": {"login": "Carol", "id": 103},
                    "submitted_at": "2026-01-02T00:00:00Z",
                },
            ]

    await contribution_backfill.backfill_contribution_counts(
        GitHubHistory(), sessions
    )
    async with sessions() as check:
        rows = (
            await check.execute(
                select(
                    ContributorActivityDay.user_id,
                    ContributorActivityDay.activity_date,
                ).order_by(ContributorActivityDay.user_id)
            )
        ).all()
    assert rows == [(103, date(2026, 1, 2))]


@pytest.mark.asyncio
async def test_contribution_and_activity_backfills_advance_independently(db):
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    account = Account(
        github_installation_id=17,
        github_account_id=23,
        org_login="Org",
        account_type="Organization",
    )
    db.add(account)
    await db.flush()

    db.add(
        AccountRepo(
            account_id=account.id,
            repo_name="Repo",
            contribution_backfill_page=2,
            activity_backfill_page=1,
        )
    )
    await db.commit()

    class GitHubHistory:
        def __init__(self):
            self.requested_pages = []

        async def get(self, path, installation_id, *, params=None):
            assert installation_id == 17
            assert path == "/repos/Org/Repo/pulls"

            page = params["page"]
            self.requested_pages.append(page)
            return []

    gh = GitHubHistory()

    await contribution_backfill.backfill_contribution_counts(gh, sessions)

    assert gh.requested_pages == [2, 1]

    async with sessions() as check:
        repo = await check.scalar(select(AccountRepo))
        assert repo.contribution_backfill_page == 0
        assert repo.activity_backfill_page == 0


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
