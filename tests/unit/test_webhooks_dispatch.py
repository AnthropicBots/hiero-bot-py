# tests/unit/test_webhooks_dispatch.py
#
# Issue #96 — app/github/webhooks.py had only partial coverage: the
# timestamp-skew replay defense, the event dispatcher, the slash-command
# handlers, and several installation-event edge cases had no tests at all.

import types
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import yaml
from fastapi import HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.billing.tiers import clear_tier_map_cache
from app.config.schema import RepoConfig
from app.db.models import (
    Account,
    AccountRepo,
    ContributorActivityDay,
    CountedMerge,
    MilestoneAward,
    PendingMilestoneNotice,
    WebhookDelivery,
)
from app.github.webhooks import WebhookRouter
from app.utils.settings import settings
from app.workflows import contribution_backfill
from app.workflows.counters import contribution_counts, record_merge
from app.workflows.milestone_notices import retry_milestone_notices


@pytest.fixture(autouse=True)
def _billing_enabled_with_check_eligibility_premium(monkeypatch, tmp_path):
    """This module's /check-eligibility and /help tests assert the
    free/premium boundary for progression.check_eligibility (issue #249:
    can_use()'s master switch defaults off = everything free, so that
    boundary only exists once an operator opts in)."""
    tier_file = tmp_path / "billing-tiers.yml"
    tier_file.write_text(
        yaml.safe_dump(
            {"features": {"progression": {"tier": "free", "subfeatures": {"check_eligibility": {"tier": "premium"}}}}}
        )
    )
    monkeypatch.setattr("app.billing.gating.settings.billing_enabled", True)
    monkeypatch.setattr("app.billing.tiers.settings.billing_tier_map_file", str(tier_file))
    clear_tier_map_cache()
    yield
    clear_tier_map_cache()


def make_request(headers: dict, json_body: dict, body: bytes = b""):
    request = MagicMock()
    request.headers = {
        **headers,
        "X-GitHub-Delivery": headers.get("X-GitHub-Delivery", str(uuid4())),
    }
    request.body = AsyncMock(return_value=body)
    request.json = AsyncMock(return_value=json_body)
    return request


_UNSET = object()


def make_router(config=_UNSET):
    gh = MagicMock()
    config_loader = MagicMock()
    config_loader.invalidate = MagicMock()
    config_loader.load = AsyncMock(
        return_value={"enabled": True} if config is _UNSET else config
    )
    router = WebhookRouter(gh, config_loader)
    router._verify_signature = MagicMock()  # signature checked elsewhere
    return router, gh, config_loader


def mock_github_merges(gh, *merges):
    gh.request = AsyncMock(
        return_value={
            "data": {
                "repository": {
                    "pullRequest": {
                        "author": {
                            "id": "contributor-node",
                            "login": "Alice",
                        },
                    },
                },
                "search": {
                    "issueCount": len(merges),
                    "nodes": [
                        {
                            "number": number,
                            "mergedAt": stamp,
                            "author": {"id": "contributor-node"},
                        }
                        for number, stamp in merges
                    ],
                    "pageInfo": {
                        "hasNextPage": False,
                        "endCursor": None,
                    },
                },
            }
        }
    )


async def add_activity_tracking(
    db,
    *,
    installation_id: int = 7,
    owner: str = "Hiero",
    repo: str = "SDK",
    since: datetime = datetime(2026, 12, 1, tzinfo=UTC),
) -> None:
    account = Account(
        github_installation_id=installation_id,
        github_account_id=installation_id,
        org_login=owner,
        account_type="Organization",
        installed_at=since,
    )
    db.add(account)
    await db.flush()
    db.add(
        AccountRepo(
            account_id=account.id,
            repo_name=repo,
            created_at=since,
        )
    )
    await db.flush()


# ── Timestamp skew (defense-in-depth #2) ────────────────────────────────


@pytest.mark.asyncio
async def test_stale_date_header_is_rejected(db):
    router, _, _ = make_router()
    stale = datetime.now(UTC) - timedelta(seconds=999)
    request = make_request(
        {
            "X-GitHub-Event": "ping",
            "X-GitHub-Delivery": "skew-test-1",
            "Date": stale.strftime("%a, %d %b %Y %H:%M:%S GMT"),
        },
        {},
    )

    with pytest.raises(HTTPException) as exc:
        await router.handle(request, db)

    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_fresh_date_header_is_accepted(db):
    router, _, _ = make_router()
    now = datetime.now(UTC)
    request = make_request(
        {
            "X-GitHub-Event": "ping",
            "X-GitHub-Delivery": "skew-test-2",
            "Date": now.strftime("%a, %d %b %Y %H:%M:%S GMT"),
        },
        {},
    )

    result = await router.handle(request, db)
    assert result == {"ok": True, "skipped": "no repo/installation"}


@pytest.mark.asyncio
async def test_unparseable_date_header_does_not_fail_the_request(db):
    router, _, _ = make_router()
    request = make_request(
        {
            "X-GitHub-Event": "ping",
            "X-GitHub-Delivery": "skew-test-3",
            "Date": "not-a-real-date",
        },
        {},
    )

    result = await router.handle(request, db)
    assert result == {"ok": True, "skipped": "no repo/installation"}


# ── Top-level routing via handle() ──────────────────────────────────────


@pytest.mark.asyncio
async def test_review_webhook_counts_once_without_requiring_repository_config(db):
    router, _, loader = make_router(config=None)
    body = {
        "action": "submitted",
        "repository": {"owner": {"login": "Hiero"}, "name": "SDK"},
        "installation": {"id": 7},
        "pull_request": {"number": 42},
        "review": {
            "user": {"login": "Alice", "id": 101},
            "submitted_at": "2026-12-14T12:00:00Z",
        },
    }
    for delivery_id in ("review-one", "review-two"):
        request = make_request(
            {
                "X-GitHub-Event": "pull_request_review",
                "X-GitHub-Delivery": delivery_id,
            },
            body,
        )
        assert await router.handle(request, db) == {"ok": True}

    loader.load.assert_not_awaited()
    assert await contribution_counts(db, "hiero", "sdk", 101) == (0, 1)


@pytest.mark.asyncio
async def test_activity_webhook_records_human_without_config_and_skips_bot(db):
    router, _, loader = make_router(config=None)
    await add_activity_tracking(db)
    body = {
        "repository": {"owner": {"login": "Hiero"}, "name": "SDK"},
        "installation": {"id": 7},
        "sender": {"login": "Alice", "id": 101, "type": "User"},
        "comment": {
            "user": {"login": "Alice", "id": 101, "type": "User"},
            "created_at": "2026-12-15T12:00:00Z",
        },
    }
    request = make_request({"X-GitHub-Event": "issue_comment"}, body)

    assert await router.handle(request, db) == {
        "ok": True,
        "skipped": "no config",
    }

    body["sender"] = {"login": "renovate[bot]", "id": 103, "type": "Bot"}
    request = make_request({"X-GitHub-Event": "push"}, body)
    assert await router.handle(request, db) == {
        "ok": True,
        "skipped": "no config",
    }

    activity_rows = (
        (await db.execute(select(ContributorActivityDay.user_id))).scalars().all()
    )
    assert activity_rows == [101]
    assert loader.load.await_count == 2


@pytest.mark.asyncio
async def test_delayed_activity_webhook_uses_event_day_not_delivery_day(db):
    router, _, _ = make_router(config=None)
    await add_activity_tracking(db)
    body = {
        "repository": {"owner": {"login": "Hiero"}, "name": "SDK"},
        "installation": {"id": 7},
        "sender": {"login": "Alice", "id": 101, "type": "User"},
        "comment": {
            "user": {"login": "Alice", "id": 101, "type": "User"},
            "created_at": "2026-12-15T23:59:59Z",
        },
    }

    await router.handle(make_request({"X-GitHub-Event": "issue_comment"}, body), db)

    activity_date = await db.scalar(
        select(ContributorActivityDay.activity_date).where(
            ContributorActivityDay.user_id == 101
        )
    )
    assert activity_date == date(2026, 12, 15)


@pytest.mark.asyncio
async def test_activity_webhook_edits_and_non_merge_pr_actions_use_event_actor_and_time(
    db,
):
    router, _, _ = make_router(config=None)
    await add_activity_tracking(db)
    common = {
        "repository": {"owner": {"login": "Hiero"}, "name": "SDK"},
        "installation": {"id": 7},
    }
    payloads = [
        (
            "issue_comment",
            {
                "action": "edited",
                "sender": {"login": "editor", "id": 201, "type": "User"},
                "comment": {
                    "user": {"login": "original-author", "id": 101, "type": "User"},
                    "created_at": "2026-12-14T23:59:59Z",
                    "updated_at": "2026-12-15T00:01:00Z",
                },
            },
        ),
        (
            "pull_request",
            {
                "action": "synchronize",
                "sender": {"login": "maintainer", "id": 202, "type": "User"},
                "pull_request": {
                    "merged": True,
                    "merged_at": "2026-12-14T23:59:59Z",
                    "updated_at": "2026-12-16T00:01:00Z",
                },
            },
        ),
    ]

    for event, body in payloads:
        await router.handle(
            make_request({"X-GitHub-Event": event}, {**common, **body}), db
        )

    rows = (
        await db.execute(
            select(
                ContributorActivityDay.user_id,
                ContributorActivityDay.activity_date,
            ).order_by(ContributorActivityDay.user_id)
        )
    ).all()
    assert rows == [
        (201, date(2026, 12, 15)),
        (202, date(2026, 12, 16)),
    ]


@pytest.mark.asyncio
async def test_edited_comment_without_updated_at_is_not_credited_via_created_at(db):
    """An 'edited' comment/review event with no updated_at is an unexpected,
    incomplete payload (GitHub always sets updated_at, even equal to
    created_at for a never-edited comment). _activity_entries() must not
    fall back to created_at in that case: created_at is the *original*
    post time, so crediting it would attribute the edit to the wrong day
    (or before this repo's tracking window even started) instead of simply
    skipping an entry it cannot date correctly."""
    router, _, _ = make_router(config=None)
    await add_activity_tracking(db)
    body = {
        "action": "edited",
        "repository": {"owner": {"login": "Hiero"}, "name": "SDK"},
        "installation": {"id": 7},
        "sender": {"login": "editor", "id": 301, "type": "User"},
        "comment": {
            "user": {"login": "original-author", "id": 101, "type": "User"},
            "created_at": "2026-12-01T00:00:00Z",
            # updated_at deliberately omitted.
        },
    }

    await router.handle(make_request({"X-GitHub-Event": "issue_comment"}, body), db)

    assert await db.scalar(select(ContributorActivityDay.user_id)) is None


@pytest.mark.asyncio
async def test_webhooks_record_all_activity_types_and_push_commit_authors(db):
    router, gh, _ = make_router(config=None)
    await add_activity_tracking(db)
    gh.get_user = AsyncMock(
        side_effect=lambda login, installation_id: {
            "login": login,
            "id": {
                "commit-author": 106,
                "second-author": 108,
            }[login],
            "type": "User",
        }
    )
    timestamp = "2026-12-15T23:59:59Z"
    common = {
        "repository": {"owner": {"login": "Hiero"}, "name": "SDK"},
        "installation": {"id": 7},
    }
    payloads = {
        "issues": {
            "sender": {"login": "user-101", "id": 101, "type": "User"},
            "issue": {"updated_at": timestamp},
        },
        "issue_comment": {
            "sender": {"login": "user-102", "id": 102, "type": "User"},
            "comment": {
                "user": {"login": "user-102", "id": 102, "type": "User"},
                "created_at": timestamp,
            },
        },
        "pull_request": {
            "action": "opened",
            "sender": {"login": "user-103", "id": 103, "type": "User"},
            "pull_request": {"created_at": timestamp, "updated_at": timestamp},
        },
        "pull_request_review": {
            "action": "submitted",
            "sender": {"login": "user-104", "id": 104, "type": "User"},
            "pull_request": {"number": 44},
            "review": {
                "user": {"login": "user-104", "id": 104, "type": "User"},
                "submitted_at": timestamp,
            },
        },
        "pull_request_review_comment": {
            "sender": {"login": "user-105", "id": 105, "type": "User"},
            "comment": {
                "user": {"login": "user-105", "id": 105, "type": "User"},
                "created_at": timestamp,
            },
        },
        "push": {
            "sender": {"login": "pusher", "id": 999, "type": "User"},
            "commits": [
                {
                    "author": {"name": "Commit Author", "username": "commit-author"},
                    "timestamp": "2026-12-15T23:59:59Z",
                },
                {
                    "author": {"name": "Commit Author", "username": "commit-author"},
                    "timestamp": "2026-12-16T00:01:00Z",
                },
                {
                    "author": {"name": "Second Author", "username": "second-author"},
                    "timestamp": "2026-12-16T00:01:00Z",
                },
            ],
        },
        "commit_comment": {
            "sender": {"login": "user-107", "id": 107, "type": "User"},
            "comment": {
                "user": {"login": "user-107", "id": 107, "type": "User"},
                "created_at": timestamp,
            },
        },
    }

    for event, body in payloads.items():
        await router.handle(
            make_request(
                {"X-GitHub-Event": event},
                {**common, **body},
            ),
            db,
        )

    activity_rows = (
        await db.execute(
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
        (101, date(2026, 12, 15)),
        (102, date(2026, 12, 15)),
        (103, date(2026, 12, 15)),
        (104, date(2026, 12, 15)),
        (105, date(2026, 12, 15)),
        (106, date(2026, 12, 15)),
        (106, date(2026, 12, 16)),
        (107, date(2026, 12, 15)),
        (108, date(2026, 12, 16)),
    ]
    assert gh.get_user.await_count == 2


@pytest.mark.asyncio
async def test_push_webhook_recovers_commit_that_reconciliation_cannot(db):
    """Documents the intentional recovery discrepancy between the two
    commit-attribution paths for the identical underlying commit: the push
    webhook payload carries a `username` candidate on commit.author even
    when GitHub has not linked a full account, so it can resolve and credit
    the commit via a username lookup. Branch-commit reconciliation, used to
    recover activity when that webhook was missed, only ever receives a
    pre-resolved (here: null) `author` field from the commits-list API with
    no username to look up, so the identical commit goes uncredited there."""

    # -- Half 1: the push webhook path credits the commit via get_user() --
    router, gh, _ = make_router(config=None)
    await add_activity_tracking(db, owner="Org", repo="Repo", installation_id=17)
    gh.get_user = AsyncMock(
        return_value={"login": "commit-author", "id": 601, "type": "User"}
    )
    occurred_at = datetime.now(UTC) - timedelta(hours=1)
    push_body = {
        "repository": {"owner": {"login": "Org"}, "name": "Repo"},
        "installation": {"id": 17},
        "commits": [
            {
                # No linked GitHub id, same as reconciliation would see,
                # but the push payload additionally offers a username.
                "author": {"name": "Commit Author", "username": "commit-author"},
                "timestamp": occurred_at.isoformat(),
            },
        ],
    }
    await router.handle(make_request({"X-GitHub-Event": "push"}, push_body), db)

    push_rows = (
        (await db.execute(select(ContributorActivityDay.user_id))).scalars().all()
    )
    assert push_rows == [601]
    gh.get_user.assert_awaited_once_with("commit-author", 17)

    # -- Half 2: reconciliation cannot recover the same commit shape --
    # A *different* repo under the same installation is used so this
    # half's result can't be confused with half 1's row: the commits-list
    # API payload reconciliation receives for an equivalent
    # unmatched-identity commit has no username field at all (unlike the
    # push payload above), so there is nothing to look up and the commit
    # goes uncredited.
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    account = await db.scalar(
        select(Account).where(Account.github_installation_id == 17)
    )
    db.add(
        AccountRepo(
            account_id=account.id,
            repo_name="Repo2",
            created_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
    )
    await db.commit()

    class GitHubCommitsOnly:
        async def get(self, path, installation_id, *, params=None):
            if path == "/repos/Org/Repo2/events":
                return []
            assert path == "/repos/Org/Repo2/commits"
            return [
                {
                    # The commits-list API's top-level author: null,
                    # because GitHub could not link an account — and,
                    # unlike the push payload, there is no username field
                    # here at all for us to resolve.
                    "author": None,
                    "commit": {
                        "author": {"date": occurred_at.isoformat()},
                    },
                }
            ]

        async def post(self, path, installation_id, *, json):
            return {
                "data": {
                    "repository": {
                        "refs": {
                            "nodes": [],
                            "pageInfo": {"endCursor": None, "hasNextPage": False},
                        }
                    }
                }
            }

    await contribution_backfill.reconcile_recent_activity(GitHubCommitsOnly(), sessions)

    reconciled_rows = (
        await db.execute(
            select(ContributorActivityDay.user_id, ContributorActivityDay.repo).where(
                ContributorActivityDay.repo == "Repo2"
            )
        )
    ).all()
    # The identical commit, recovered through reconciliation instead of a
    # delivered webhook, is NOT credited: no username was available to
    # resolve, unlike half 1 above.
    assert reconciled_rows == []


@pytest.mark.asyncio
async def test_activity_webhooks_ignore_deletions_dismissals_and_preinstallation_events(
    db,
):
    router, _, _ = make_router(config=None)
    installed_at = datetime(2026, 12, 16, tzinfo=UTC)
    await add_activity_tracking(db, since=installed_at)
    common = {
        "repository": {"owner": {"login": "Hiero"}, "name": "SDK"},
        "installation": {"id": 7},
        "sender": {"login": "actor", "id": 301, "type": "User"},
    }
    deleted_events = [
        (
            "issues",
            {
                "action": "deleted",
                "issue": {"updated_at": "2026-12-17T12:00:00Z"},
            },
        ),
        (
            "issue_comment",
            {
                "action": "deleted",
                "comment": {"created_at": "2026-12-17T12:00:00Z"},
            },
        ),
        (
            "pull_request_review",
            {
                "action": "dismissed",
                "review": {"submitted_at": "2026-12-17T12:00:00Z"},
            },
        ),
    ]

    for event, body in deleted_events:
        await router.handle(
            make_request(
                {"X-GitHub-Event": event},
                {**common, **body},
            ),
            db,
        )

    await router.handle(
        make_request(
            {"X-GitHub-Event": "issue_comment"},
            {
                **common,
                "action": "created",
                "comment": {
                    "created_at": "2026-12-15T23:59:59Z",
                },
            },
        ),
        db,
    )

    assert await db.scalar(select(ContributorActivityDay.user_id)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "permission, backfill_page, announce",
    [
        ("write", 0, False),
        ("triage", 0, True),
        ("admin", 0, True),
        ("maintain", 0, False),
        (None, 0, False),
        ("write", 1, False),
    ],
)
async def test_submitted_review_announces_only_new_exact_milestone(
    db, permission, backfill_page, announce
):
    config = RepoConfig(repo="hiero/sdk")
    config.workflows.progression.milestone_thresholds = [2]
    router, gh, _ = make_router(config=config)
    gh.get_collaborator_role = AsyncMock(
        return_value=permission,
        side_effect=RuntimeError("GitHub unavailable") if permission is None else None,
    )
    gh.post_comment = AsyncMock()
    account = Account(
        github_installation_id=7,
        github_account_id=23,
        org_login="hiero",
        account_type="Organization",
    )
    db.add(account)
    await db.flush()
    db.add(
        AccountRepo(
            account_id=account.id,
            repo_name="sdk",
            contribution_backfill_page=backfill_page,
        )
    )
    await db.commit()

    for i, pr_number in enumerate((41, 42, 42, 43)):
        request = make_request(
            {
                "X-GitHub-Event": "pull_request_review",
                "X-GitHub-Delivery": f"review-{i}",
            },
            {
                "action": "submitted",
                "repository": {"owner": {"login": "hiero"}, "name": "SDK"},
                "installation": {"id": 7},
                "pull_request": {"number": pr_number},
                "review": {
                    "user": {"login": "Alice", "id": 101},
                    "submitted_at": "2026-12-14T12:00:00Z",
                },
            },
        )
        assert await router.handle(request, db) == {"ok": True}

    assert await contribution_counts(db, "hiero", "sdk", 101) == (0, 3)
    gh.get_collaborator_role.assert_awaited_once()
    assert gh.post_comment.await_count == int(announce)
    if announce:
        assert gh.post_comment.await_args.args[:3] == ("hiero", "SDK", 42)
        message = gh.post_comment.await_args.args[3]
        if backfill_page:
            assert "2 distinct PR reviews recorded" in message
            assert "Historical contributions are still importing." in message
        else:
            assert "2 distinct PRs reviewed" in message


@pytest.mark.asyncio
async def test_default_merge_milestones_wait_for_backfill_and_catch_up(db):
    config = RepoConfig(repo="hiero/sdk")
    config.workflows.progression.milestone_thresholds = [1, 2, 3]
    config.workflows.progression.recommend_issues_after_merge = False
    router, gh, loader = make_router(config=config)
    gh.get_collaborator_role = AsyncMock(return_value="none")
    gh.post_comment = AsyncMock()
    account = Account(
        github_installation_id=7,
        github_account_id=23,
        org_login="hiero",
        account_type="Organization",
    )
    db.add(account)
    await db.flush()
    baseline = datetime(2026, 10, 6, tzinfo=UTC)
    repo = AccountRepo(
        account_id=account.id,
        repo_name="sdk",
        contribution_backfill_page=2,
        milestone_baseline_at=baseline,
    )
    db.add(repo)
    await db.commit()
    body = {
        "action": "closed",
        "repository": {"owner": {"login": "hiero"}, "name": "sdk"},
        "installation": {"id": 7},
        "pull_request": {
            "number": 42,
            "merged": True,
            "merged_at": "2026-10-06T16:00:00Z",
            "user": {"id": 101, "login": "Alice"},
        },
    }
    for delivery in ("merge-one", "merge-two"):
        request = make_request(
            {
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": delivery,
            },
            body,
        )
        assert await router.handle(request, db) == {"ok": True}

    assert await contribution_counts(db, "hiero", "sdk", 101) == (1, 0)
    gh.post_comment.assert_not_awaited()
    assert len((await db.scalars(select(PendingMilestoneNotice))).all()) == 1

    await record_merge(db, "hiero", "sdk", 39, 101, baseline - timedelta(hours=1))
    await record_merge(db, "hiero", "sdk", 41, 101, baseline + timedelta(hours=1))
    mock_github_merges(
        gh,
        (39, "2026-10-05T23:00:00Z"),
        (41, "2026-10-06T01:00:00Z"),
        (42, "2026-10-06T16:00:00Z"),
    )
    repo.contribution_backfill_page = 0
    await db.execute(
        update(PendingMilestoneNotice).values(
            available_at=datetime.now(UTC) - timedelta(seconds=1)
        )
    )
    await db.commit()
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    await retry_milestone_notices(gh, loader, sessions)
    await retry_milestone_notices(gh, loader, sessions)

    assert [call.args[2] for call in gh.post_comment.await_args_list] == [41, 42]
    assert [
        "2 merged PRs" in call.args[3] for call in gh.post_comment.await_args_list
    ] == [True, False]
    assert "3 merged PRs" in gh.post_comment.await_args_list[1].args[3]
    assert list(
        await db.scalars(
            select(MilestoneAward.threshold).order_by(MilestoneAward.threshold)
        )
    ) == [1, 2, 3]


@pytest.mark.asyncio
async def test_configured_merge_milestones_wait_for_backfill_and_fire_once_at_crossings(
    db,
):
    config = RepoConfig.model_validate(
        {
            "repo": "hiero/sdk",
            "workflows": {
                "progression": {
                    "milestones": [
                        {
                            "at": 4,
                            "message": "Milestone four for @{author}: {merged_prs} merged pull requests",
                        },
                        {"at": 1, "message": "Historical"},
                        {
                            "at": 3,
                            "message": "Milestone three for @{author}: {merged_prs} merged pull requests",
                        },
                    ]
                }
            },
        }
    )
    router, gh, loader = make_router(config=config)
    router._dispatch = AsyncMock()
    gh.get_collaborator_role = AsyncMock(return_value="none")
    gh.post_comment = AsyncMock()
    account = Account(
        github_installation_id=7,
        github_account_id=23,
        org_login="hiero",
        account_type="Organization",
    )
    db.add(account)
    await db.flush()
    baseline = datetime(2026, 10, 6, tzinfo=UTC)
    repo = AccountRepo(
        account_id=account.id,
        repo_name="sdk",
        contribution_backfill_page=2,
        milestone_baseline_at=baseline,
    )
    db.add(repo)
    await db.commit()

    def send_merge(number, login="Alice"):
        request = make_request(
            {"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": str(uuid4())},
            {
                "action": "closed",
                "repository": {"owner": {"login": "hiero"}, "name": "sdk"},
                "installation": {"id": 7},
                "pull_request": {
                    "number": number,
                    "merged": True,
                    "merged_at": "2026-10-07T00:00:00Z",
                    "user": {"id": 101, "login": login},
                },
            },
        )
        return router.handle(request, db)

    await send_merge(42)
    gh.post_comment.assert_not_awaited()
    assert len((await db.scalars(select(PendingMilestoneNotice))).all()) == 1

    await record_merge(db, "hiero", "sdk", 1, 101, baseline - timedelta(days=1))
    await record_merge(db, "hiero", "sdk", 2, 101, baseline - timedelta(hours=1))
    await record_merge(db, "hiero", "sdk", 41, 101, baseline + timedelta(hours=1))
    mock_github_merges(
        gh,
        (1, "2026-10-05T00:00:00Z"),
        (2, "2026-10-05T23:00:00Z"),
        (41, "2026-10-06T01:00:00Z"),
        (42, "2026-10-07T00:00:00Z"),
        (43, "2026-10-08T00:00:00Z"),
    )
    repo.contribution_backfill_page = 0
    await db.execute(
        update(PendingMilestoneNotice).values(
            available_at=datetime.now(UTC) - timedelta(seconds=1)
        )
    )
    await db.commit()
    await retry_milestone_notices(
        gh, loader, async_sessionmaker(db.bind, expire_on_commit=False)
    )
    bodies = [call.args[3].split("\n\n")[0] for call in gh.post_comment.await_args_list]
    assert [call.args[2] for call in gh.post_comment.await_args_list] == [41, 42]
    assert bodies == [
        "Milestone three for @Alice: 3 merged pull requests",
        "Milestone four for @Alice: 4 merged pull requests",
    ]
    assert list(
        await db.scalars(
            select(MilestoneAward.threshold).order_by(MilestoneAward.threshold)
        )
    ) == [1, 3, 4]

    await send_merge(42)
    await send_merge(43, login="AliceRenamed")
    assert gh.post_comment.await_count == 2
    assert not (await db.scalars(select(PendingMilestoneNotice))).all()


@pytest.mark.asyncio
async def test_delayed_merge_notices_use_the_rank_at_each_pr(db):
    config = RepoConfig(repo="hiero/sdk")
    config.workflows.progression.milestone_thresholds = [1, 2, 3]
    router, gh, loader = make_router(config=config)
    router._dispatch = AsyncMock()
    gh.get_collaborator_role = AsyncMock(return_value="read")
    gh.post_comment = AsyncMock()
    account = Account(github_installation_id=7, org_login="hiero")
    db.add(account)
    await db.flush()
    repo = AccountRepo(
        account_id=account.id,
        repo_name="sdk",
        contribution_backfill_page=2,
        milestone_baseline_at=datetime(2026, 10, 6, tzinfo=UTC),
    )
    db.add(repo)
    await db.commit()

    async def send_merge(number, at):
        request = make_request(
            {"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": str(uuid4())},
            {
                "action": "closed",
                "repository": {"owner": {"login": "hiero"}, "name": "sdk"},
                "installation": {"id": 7},
                "pull_request": {
                    "number": number,
                    "merged": True,
                    "merged_at": at,
                    "user": {"id": 101, "login": "Alice"},
                },
            },
        )
        assert await router.handle(request, db) == {"ok": True}

    await send_merge(42, "2026-10-07T00:00:00Z")
    await send_merge(41, "2026-10-07T00:00:00Z")
    await send_merge(40, "2026-10-08T00:00:00Z")
    gh.post_comment.assert_not_awaited()
    mock_github_merges(
        gh,
        (40, "2026-10-08T00:00:00Z"),
        (41, "2026-10-07T00:00:00Z"),
        (42, "2026-10-07T00:00:00Z"),
    )
    repo.contribution_backfill_page = 0
    retry_at = datetime.now(UTC) - timedelta(seconds=10)
    for offset, number in enumerate((41, 42, 40)):
        await db.execute(
            update(PendingMilestoneNotice)
            .where(PendingMilestoneNotice.pr_number == number)
            .values(available_at=retry_at + timedelta(seconds=offset))
        )
    await db.commit()

    await retry_milestone_notices(
        gh, loader, async_sessionmaker(db.bind, expire_on_commit=False)
    )
    calls = gh.post_comment.await_args_list
    assert [call.args[2] for call in calls] == [41, 42, 40]
    assert "First merged PR" in calls[0].args[3]
    assert "2 merged PRs" in calls[1].args[3]
    assert "3 merged PRs" in calls[2].args[3]


@pytest.mark.asyncio
async def test_out_of_order_webhooks_and_notices_preserve_rank_ownership(db):
    config = RepoConfig(repo="hiero/sdk")
    config.workflows.progression.milestone_thresholds = [1, 2, 3]
    router, gh, loader = make_router(config=config)
    router._dispatch = AsyncMock()
    gh.get_collaborator_role = AsyncMock(return_value="read")
    gh.post_comment = AsyncMock()
    account = Account(github_installation_id=7, org_login="hiero")
    db.add(account)
    await db.flush()
    repo = AccountRepo(
        account_id=account.id,
        repo_name="sdk",
        contribution_backfill_page=2,
        milestone_baseline_at=datetime(2026, 10, 6, tzinfo=UTC),
    )
    db.add(repo)
    await db.commit()

    async def send_merge(number, at):
        request = make_request(
            {"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": str(uuid4())},
            {
                "action": "closed",
                "repository": {"owner": {"login": "hiero"}, "name": "sdk"},
                "installation": {"id": 7},
                "pull_request": {
                    "number": number,
                    "merged": True,
                    "merged_at": at,
                    "user": {"id": 101, "login": "Alice"},
                },
            },
        )
        assert await router.handle(request, db) == {"ok": True}

    await send_merge(40, "2026-10-08T00:00:00Z")
    assert await contribution_counts(db, "hiero", "sdk", 101) == (1, 0)
    gh.post_comment.assert_not_awaited()
    await send_merge(42, "2026-10-07T00:00:00Z")
    await send_merge(41, "2026-10-07T00:00:00Z")

    mock_github_merges(
        gh,
        (40, "2026-10-08T00:00:00Z"),
        (41, "2026-10-07T00:00:00Z"),
        (42, "2026-10-07T00:00:00Z"),
    )
    repo.contribution_backfill_page = 0
    retry_at = datetime.now(UTC) - timedelta(seconds=10)
    for offset, number in enumerate((40, 42, 41)):
        await db.execute(
            update(PendingMilestoneNotice)
            .where(PendingMilestoneNotice.pr_number == number)
            .values(available_at=retry_at + timedelta(seconds=offset))
        )
    await db.commit()
    await retry_milestone_notices(
        gh, loader, async_sessionmaker(db.bind, expire_on_commit=False)
    )

    calls = gh.post_comment.await_args_list
    assert [call.args[2] for call in calls] == [41, 42, 40]
    assert "First merged PR" in calls[0].args[3]
    assert "2 merged PRs" in calls[1].args[3]
    assert "3 merged PRs" in calls[2].args[3]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("thresholds", "expected"), [([1, 2, 3], [41, 42, 40]), ([3], [40])]
)
async def test_out_of_order_webhooks_after_backfill_use_actual_merge_order(
    db, thresholds, expected
):
    config = RepoConfig(repo="hiero/sdk")
    config.workflows.progression.milestone_thresholds = thresholds
    router, gh, _ = make_router(config=config)
    router._dispatch = AsyncMock()
    gh.get_collaborator_role = AsyncMock(return_value="read")
    gh.post_comment = AsyncMock()
    mock_github_merges(
        gh,
        (40, "2026-10-08T00:00:00Z"),
        (41, "2026-10-07T00:00:00Z"),
        (42, "2026-10-07T00:00:00Z"),
    )
    account = Account(github_installation_id=7, org_login="hiero")
    db.add(account)
    await db.flush()
    repo = AccountRepo(
        account_id=account.id,
        repo_name="sdk",
        contribution_backfill_page=0,
        milestone_baseline_at=datetime(2026, 10, 6, tzinfo=UTC),
    )
    db.add(repo)
    await db.commit()

    async def send_merge(number, at):
        request = make_request(
            {"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": str(uuid4())},
            {
                "action": "closed",
                "repository": {"owner": {"login": "hiero"}, "name": "sdk"},
                "installation": {"id": 7},
                "pull_request": {
                    "number": number,
                    "merged": True,
                    "merged_at": at,
                    "user": {"id": 101, "login": "Alice"},
                },
            },
        )
        assert await router.handle(request, db) == {"ok": True}

    await send_merge(40, "2026-10-08T00:00:00Z")
    assert await contribution_counts(db, "hiero", "sdk", 101) == (1, 0)
    await send_merge(42, "2026-10-07T00:00:00Z")
    await send_merge(41, "2026-10-07T00:00:00Z")

    assert [call.args[2] for call in gh.post_comment.await_args_list] == expected
    assert gh.request.await_count == 2


@pytest.mark.asyncio
async def test_missing_merge_webhook_does_not_hide_milestone_crossing(db):
    config = RepoConfig(repo="hiero/sdk")
    config.workflows.progression.milestone_thresholds = [5]
    router, gh, _ = make_router(config=config)
    router._dispatch = AsyncMock()
    gh.get_collaborator_role = AsyncMock(return_value="read")
    gh.post_comment = AsyncMock()

    account = Account(github_installation_id=7, org_login="hiero")
    db.add(account)
    await db.flush()
    baseline = datetime(2026, 10, 6, tzinfo=UTC)
    repo = AccountRepo(
        account_id=account.id,
        repo_name="sdk",
        contribution_backfill_page=0,
        milestone_baseline_at=baseline,
    )
    db.add(repo)
    await db.flush()

    for number, day in ((10, 1), (20, 2), (30, 3)):
        await record_merge(
            db,
            "hiero",
            "sdk",
            number,
            101,
            baseline + timedelta(days=day),
        )
    await db.commit()

    mock_github_merges(
        gh,
        (10, "2026-10-07T00:00:00Z"),
        (20, "2026-10-08T00:00:00Z"),
        (30, "2026-10-09T00:00:00Z"),
        (40, "2026-10-10T00:00:00Z"),
        (50, "2026-10-11T00:00:00Z"),
    )

    request = make_request(
        {"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": str(uuid4())},
        {
            "action": "closed",
            "repository": {"owner": {"login": "hiero"}, "name": "sdk"},
            "installation": {"id": 7},
            "pull_request": {
                "number": 50,
                "merged": True,
                "merged_at": "2026-10-11T00:00:00Z",
                "user": {"id": 101, "login": "Alice"},
            },
        },
    )
    assert await router.handle(request, db) == {"ok": True}

    assert gh.request.await_count == 2
    gh.post_comment.assert_awaited_once()
    assert gh.post_comment.await_args.args[2] == 50
    assert "5 merged PRs" in gh.post_comment.await_args.args[3]
    assert list(await db.scalars(select(MilestoneAward.threshold))) == [5]


@pytest.mark.asyncio
async def test_prebaseline_milestones_are_suppressed_without_repeated_reconciliation(
    db,
):
    config = RepoConfig(repo="hiero/sdk")
    config.workflows.progression.milestone_thresholds = [1, 2, 3]
    router, gh, loader = make_router(config=config)
    router._dispatch = AsyncMock()
    gh.get_collaborator_role = AsyncMock(return_value="read")
    gh.post_comment = AsyncMock()

    account = Account(github_installation_id=7, org_login="hiero")
    db.add(account)
    await db.flush()
    baseline = datetime(2026, 10, 6, tzinfo=UTC)
    db.add(
        AccountRepo(
            account_id=account.id,
            repo_name="sdk",
            contribution_backfill_page=0,
            milestone_baseline_at=baseline,
        )
    )
    await db.flush()

    await record_merge(db, "hiero", "sdk", 10, 101, baseline - timedelta(days=2))
    await record_merge(db, "hiero", "sdk", 20, 101, baseline - timedelta(days=1))
    await db.commit()

    mock_github_merges(
        gh,
        (10, "2026-10-04T00:00:00Z"),
        (20, "2026-10-05T00:00:00Z"),
        (30, "2026-10-07T00:00:00Z"),
    )

    sessions = async_sessionmaker(db.bind, expire_on_commit=False)

    async def send_merge(number, merged_at):
        request = make_request(
            {"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": str(uuid4())},
            {
                "action": "closed",
                "repository": {"owner": {"login": "hiero"}, "name": "sdk"},
                "installation": {"id": 7},
                "pull_request": {
                    "number": number,
                    "merged": True,
                    "merged_at": merged_at,
                    "user": {"id": 101, "login": "Alice"},
                },
            },
        )
        assert await router.handle(request, db) == {"ok": True}
        await db.execute(
            update(PendingMilestoneNotice).values(
                available_at=datetime.now(UTC) - timedelta(seconds=1)
            )
        )
        await db.commit()
        await retry_milestone_notices(gh, loader, sessions)

    await send_merge(30, "2026-10-07T00:00:00Z")

    assert list(
        await db.scalars(
            select(MilestoneAward.threshold).order_by(MilestoneAward.threshold)
        )
    ) == [1, 2, 3]
    assert gh.request.await_count == 2
    gh.post_comment.assert_awaited_once()
    assert "3 merged PRs" in gh.post_comment.await_args.args[3]

    mock_github_merges(
        gh,
        (10, "2026-10-04T00:00:00Z"),
        (20, "2026-10-05T00:00:00Z"),
        (30, "2026-10-07T00:00:00Z"),
        (40, "2026-10-08T00:00:00Z"),
    )
    await send_merge(40, "2026-10-08T00:00:00Z")

    gh.request.assert_not_awaited()
    assert gh.post_comment.await_count == 1


@pytest.mark.asyncio
async def test_merge_missing_from_stored_history_stays_pending_without_an_award(db):
    config = RepoConfig(repo="hiero/sdk")
    router, gh, loader = make_router(config=config)
    router._dispatch = AsyncMock()
    gh.post_comment = AsyncMock()
    gh.get_collaborator_role = AsyncMock(return_value="read")
    account = Account(github_installation_id=7, org_login="hiero")
    db.add(account)
    await db.flush()
    repo = AccountRepo(
        account_id=account.id,
        repo_name="sdk",
        contribution_backfill_page=2,
        milestone_baseline_at=datetime(2026, 10, 6, tzinfo=UTC),
    )
    db.add(repo)
    await db.commit()

    merged_at = "2026-10-07T00:00:00Z"
    request = make_request(
        {"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": str(uuid4())},
        {
            "action": "closed",
            "repository": {"owner": {"login": "hiero"}, "name": "sdk"},
            "installation": {"id": 7},
            "pull_request": {
                "number": 41,
                "merged": True,
                "merged_at": merged_at,
                "user": {"id": 101, "login": "Alice"},
            },
        },
    )
    assert await router.handle(request, db) == {"ok": True}

    assert (
        await db.scalar(
            select(CountedMerge.pr_number).where(
                CountedMerge.owner == "hiero",
                CountedMerge.repo == "sdk",
                CountedMerge.pr_number == 41,
            )
        )
        == 41
    )
    assert not list(await db.scalars(select(MilestoneAward)))
    assert len(list(await db.scalars(select(PendingMilestoneNotice)))) == 1
    gh.post_comment.assert_not_awaited()

    await db.execute(
        delete(CountedMerge).where(
            CountedMerge.owner == "hiero",
            CountedMerge.repo == "sdk",
            CountedMerge.pr_number == 41,
        )
    )
    mock_github_merges(gh, (41, merged_at))
    repo.contribution_backfill_page = 0
    await db.execute(
        update(PendingMilestoneNotice).values(
            available_at=datetime.now(UTC) - timedelta(seconds=1)
        )
    )
    await db.commit()

    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    await retry_milestone_notices(gh, loader, sessions)

    assert not list(await db.scalars(select(MilestoneAward)))
    assert len(list(await db.scalars(select(PendingMilestoneNotice)))) == 1
    gh.post_comment.assert_not_awaited()

    await record_merge(
        db,
        "hiero",
        "sdk",
        41,
        101,
        datetime.fromisoformat(merged_at),
    )
    await db.execute(
        update(PendingMilestoneNotice).values(
            available_at=datetime.now(UTC) - timedelta(seconds=1)
        )
    )
    await db.commit()

    await retry_milestone_notices(gh, loader, sessions)

    gh.post_comment.assert_awaited_once()
    assert gh.post_comment.await_args.args[2] == 41
    assert not list(await db.scalars(select(PendingMilestoneNotice)))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event, prior_comment_landed",
    [
        ("pull_request_review", False),
        ("pull_request_review", True),
        ("pull_request", False),
        ("pull_request", True),
    ],
)
async def test_milestone_comment_retries_without_recounting(
    db, monkeypatch, event, prior_comment_landed
):
    monkeypatch.setattr(settings, "github_app_id", "1234")
    config = RepoConfig(repo="hiero/sdk")
    config.workflows.progression.milestone_thresholds = [1]
    config.workflows.progression.recommend_issues_after_merge = False
    router, gh, loader = make_router(config=config)
    gh.get_collaborator_role = AsyncMock(return_value="read")
    gh.post_comment = AsyncMock(
        side_effect=[TimeoutError("GitHub reply did not arrive"), None]
    )
    account = Account(
        github_installation_id=7,
        github_account_id=23,
        org_login="hiero",
        account_type="Organization",
    )
    db.add(account)
    await db.flush()
    db.add(
        AccountRepo(
            account_id=account.id,
            repo_name="sdk",
            contribution_backfill_page=0,
            milestone_baseline_at=datetime(2026, 10, 1, tzinfo=UTC),
        )
    )
    await db.commit()

    reviewer = {"login": "Alice", "id": 101}
    is_review = event == "pull_request_review"
    mock_github_merges(gh, (42, "2026-10-06T16:00:00Z"))
    body = {
        "action": "submitted" if is_review else "closed",
        "repository": {"owner": {"login": "hiero"}, "name": "sdk"},
        "installation": {"id": 7},
        "pull_request": {
            "number": 42,
            "user": reviewer,
            "merged": True,
            "merged_at": "2026-10-06T16:00:00Z",
        },
        "review": {
            "user": reviewer,
            "submitted_at": "2026-12-14T12:00:00Z",
        },
    }
    for delivery in ("first-delivery", "duplicate-contribution"):
        request = make_request(
            {"X-GitHub-Event": event, "X-GitHub-Delivery": delivery}, body
        )
        assert await router.handle(request, db) == {"ok": True}

    notices = (await db.scalars(select(PendingMilestoneNotice))).all()
    assert len(notices) == 1 and notices[0].post_started
    count = await contribution_counts(db, "hiero", "sdk", 101)
    assert count == ((0, 1) if is_review else (1, 0))
    first_body = gh.post_comment.await_args.args[3]
    assert first_body.endswith(f"<!-- hiero-bot:milestone:{notices[0].id} -->")
    gh.post_comment.assert_awaited_once()
    gh.paginate = AsyncMock(
        return_value=[
            {
                "body": first_body,
                "user": {"type": "Bot"},
                "performed_via_github_app": {
                    "id": 1234 if prior_comment_landed else 9999
                },
            }
        ]
    )
    # The retry worker can recover via a fresh DB session after a restart.
    await db.execute(
        update(PendingMilestoneNotice).values(
            available_at=datetime.now(UTC) - timedelta(seconds=1)
        )
    )
    await db.commit()
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    await retry_milestone_notices(gh, loader, sessions)
    await retry_milestone_notices(gh, loader, sessions)

    gh.paginate.assert_awaited_once_with(
        "/repos/hiero/sdk/issues/42/comments", 7, require_complete=True
    )
    assert gh.post_comment.await_count == (1 if prior_comment_landed else 2)
    assert gh.post_comment.await_args.args[3] == first_body
    assert (await db.scalars(select(PendingMilestoneNotice))).all() == []
    assert await contribution_counts(db, "hiero", "sdk", 101) == count


@pytest.mark.asyncio
async def test_installation_event_is_routed_before_repo_check(db):
    router, _, _ = make_router()
    router._handle_installation = AsyncMock(
        return_value={"ok": True, "action": "created"}
    )

    request = make_request(
        {"X-GitHub-Event": "installation", "X-GitHub-Delivery": "installation-route"},
        {"action": "created", "installation": {"id": 1}},
    )

    result = await router.handle(request, db)
    assert result == {"ok": True, "action": "created"}
    router._handle_installation.assert_awaited_once()


@pytest.mark.asyncio
async def test_installation_repositories_event_is_routed_before_repo_check(db):
    router, _, _ = make_router()
    router._handle_installation_repositories = AsyncMock(
        return_value={"ok": True, "action": "added"}
    )

    request = make_request(
        {
            "X-GitHub-Event": "installation_repositories",
            "X-GitHub-Delivery": "installation-repos-route",
        },
        {"action": "added", "installation": {"id": 1}},
    )

    result = await router.handle(request, db)
    assert result == {"ok": True, "action": "added"}
    router._handle_installation_repositories.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_config_is_skipped(db):
    router, _, _config_loader = make_router(config=None)

    payload = {
        "repository": {"owner": {"login": "hiero"}, "name": "sdk-js"},
        "installation": {"id": 42},
    }
    request = make_request(
        {"X-GitHub-Event": "ping", "X-GitHub-Delivery": "no-config"}, payload
    )

    result = await router.handle(request, db)
    assert result == {"ok": True, "skipped": "no config"}


# ── _dispatch(): issues / pull_request / issue_comment routing ─────────


@pytest.mark.asyncio
async def test_dispatch_issues_opened_calls_onboarding(ctx):
    router, _gh, _ = make_router()

    with patch("app.github.webhooks.OnboardingWorkflow") as mock_cls:
        mock_cls.return_value.handle_new_contributor = AsyncMock()
        await router._dispatch("issues", {"action": "opened"}, ctx)
        mock_cls.return_value.handle_new_contributor.assert_awaited_once()


@pytest.mark.asyncio
async def test_dispatch_issues_labeled_calls_issue_management(ctx):
    router, _gh, _ = make_router()

    with patch("app.github.webhooks.IssueManagementWorkflow") as mock_cls:
        mock_cls.return_value.handle_label_escalation = AsyncMock()
        await router._dispatch("issues", {"action": "labeled"}, ctx)
        mock_cls.return_value.handle_label_escalation.assert_awaited_once()


@pytest.mark.asyncio
async def test_dispatch_pull_request_draft_is_skipped(ctx):
    router, _gh, _ = make_router()

    with patch("app.github.webhooks.PullRequestWorkflow") as mock_cls:
        mock_cls.return_value.handle_pr_opened = AsyncMock()
        await router._dispatch(
            "pull_request",
            {"action": "opened", "pull_request": {"draft": True}},
            ctx,
        )
        mock_cls.return_value.handle_pr_opened.assert_not_awaited()


@pytest.mark.asyncio
async def test_dispatch_pull_request_ready_for_review_calls_pr_reviewer_and_health(ctx):
    ctx["config"].workflows.pr_health.signals.ci_passing.enabled = False
    router, _gh, _ = make_router()

    with (
        patch("app.github.webhooks.PullRequestWorkflow") as mock_pr,
        patch("app.github.webhooks.ReviewerAssignmentWorkflow") as mock_reviewer,
        patch("app.github.webhooks.PRHealthWorkflow") as mock_health,
    ):
        mock_pr.return_value.handle_pr_opened = AsyncMock()
        mock_reviewer.return_value.handle_pr_opened = AsyncMock()
        mock_health.return_value.score_pr = AsyncMock()

        await router._dispatch(
            "pull_request",
            {
                "action": "ready_for_review",
                "pull_request": {
                    "state": "open",
                    "number": 1,
                    "draft": False,
                    "head": {"sha": "a" * 40},
                },
            },
            ctx,
        )

        mock_pr.return_value.handle_pr_opened.assert_awaited_once()
        mock_reviewer.return_value.handle_pr_opened.assert_awaited_once()
        mock_health.return_value.score_pr.assert_awaited_once()


@pytest.mark.asyncio
async def test_dispatch_pull_request_opened_calls_pr_reviewer_and_health(ctx):
    ctx["config"].workflows.pr_health.signals.ci_passing.enabled = False
    router, _gh, _ = make_router()

    with (
        patch("app.github.webhooks.PullRequestWorkflow") as mock_pr,
        patch("app.github.webhooks.ReviewerAssignmentWorkflow") as mock_reviewer,
        patch("app.github.webhooks.PRHealthWorkflow") as mock_health,
    ):
        mock_pr.return_value.handle_pr_opened = AsyncMock()
        mock_reviewer.return_value.handle_pr_opened = AsyncMock()
        mock_health.return_value.score_pr = AsyncMock()

        await router._dispatch(
            "pull_request",
            {
                "action": "opened",
                "pull_request": {
                    "state": "open",
                    "number": 1,
                    "draft": False,
                    "head": {"sha": "a" * 40},
                },
            },
            ctx,
        )

        mock_pr.return_value.handle_pr_opened.assert_awaited_once()
        mock_reviewer.return_value.handle_pr_opened.assert_awaited_once()
        mock_health.return_value.score_pr.assert_awaited_once()


@pytest.mark.asyncio
async def test_dispatch_pull_request_synchronize_skips_reviewer_assignment(ctx):
    """Reviewer assignment only runs on the initial 'opened' action."""
    ctx["config"].workflows.pr_health.signals.ci_passing.enabled = False
    router, _gh, _ = make_router()

    with (
        patch("app.github.webhooks.PullRequestWorkflow") as mock_pr,
        patch("app.github.webhooks.ReviewerAssignmentWorkflow") as mock_reviewer,
        patch("app.github.webhooks.PRHealthWorkflow") as mock_health,
    ):
        mock_pr.return_value.handle_pr_opened = AsyncMock()
        mock_reviewer.return_value.handle_pr_opened = AsyncMock()
        mock_health.return_value.score_pr = AsyncMock()

        await router._dispatch(
            "pull_request",
            {
                "action": "synchronize",
                "pull_request": {
                    "state": "open",
                    "number": 1,
                    "draft": False,
                    "head": {"sha": "a" * 40},
                },
            },
            ctx,
        )

        mock_pr.return_value.handle_pr_opened.assert_awaited_once()
        mock_reviewer.return_value.handle_pr_opened.assert_not_awaited()
        mock_health.return_value.score_pr.assert_awaited_once()


@pytest.mark.parametrize("waits_for_ci", [True, False])
@pytest.mark.parametrize("changed", [("body",), ("title",), ("title", "body")])
@pytest.mark.asyncio
async def test_dispatch_pull_request_edited_does_not_rescore(ctx, changed, waits_for_ci):
    """Issue #275: health is scored on new commits, never on description edits."""
    ctx["config"].workflows.pr_health.signals.ci_passing.enabled = waits_for_ci
    router, _gh, _ = make_router()
    pr = {
        "state": "open",
        "number": 1,
        "draft": False,
        "title": "New title",
        "body": "Fixes #123",
        "head": {"sha": "a" * 40},
    }

    with (
        patch("app.github.webhooks.PullRequestWorkflow") as mock_pr,
        patch("app.github.webhooks.PRHealthWorkflow") as mock_health,
        patch("app.github.webhooks.queue_health_check", AsyncMock()) as mock_queue,
    ):
        mock_pr.return_value.handle_pr_opened = AsyncMock()
        mock_health.return_value.score_pr = AsyncMock()
        score_pr = mock_health.return_value.score_pr

        await router._dispatch(
            "pull_request",
            {
                "action": "edited",
                "pull_request": pr,
                "changes": {field: {"from": "Old"} for field in changed},
            },
            ctx,
        )

        score_pr.assert_not_awaited()
        mock_queue.assert_not_awaited()
        mock_pr.return_value.handle_pr_opened.assert_not_awaited()

        # The next commit scores the PR again, with the edited description.
        await router._dispatch(
            "pull_request",
            {"action": "synchronize", "pull_request": {**pr, "head": {"sha": "b" * 40}}},
            ctx,
        )

        if waits_for_ci:
            mock_queue.assert_awaited_once()
            assert mock_queue.await_args.args[1]["body"] == "Fixes #123"
            score_pr.assert_not_awaited()
        else:
            score_pr.assert_awaited_once()
            assert score_pr.await_args.args[1]["pull_request"]["body"] == "Fixes #123"
            mock_queue.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_pr_substep_still_runs_remaining_steps_and_is_retried(ctx):
    """A failing PR substep must not skip later steps in the same delivery.

    The failure must surface to _dispatch() so the delivery can be retried.
    On redelivery, the failed reviewer-assignment step is retried. Earlier
    successful steps may run again and must remain safe to repeat.
    """
    ctx["config"].workflows.pr_health.signals.ci_passing.enabled = False
    ctx["delivery_id"] = "pr-step-failure"
    router, _gh, _ = make_router()

    with (
        patch("app.github.webhooks.PullRequestWorkflow") as mock_pr,
        patch("app.github.webhooks.ReviewerAssignmentWorkflow") as mock_reviewer,
        patch("app.github.webhooks.PRHealthWorkflow") as mock_health,
    ):
        mock_pr.return_value.handle_pr_opened = AsyncMock()
        mock_reviewer.return_value.handle_pr_opened = AsyncMock(
            side_effect=[RuntimeError("GitHub 422"), None]
        )
        mock_health.return_value.score_pr = AsyncMock()

        # First delivery: reviewer assignment fails. _dispatch() swallows the
        # resulting exception (same as any other handler failure) rather
        # than raising out of handle() / _dispatch() to the caller.
        await router._dispatch(
            "pull_request",
            {
                "action": "opened",
                "pull_request": {
                    "state": "open",
                    "number": 1,
                    "draft": False,
                    "head": {"sha": "a" * 40},
                    "user": {"login": "alice"},
                },
            },
            ctx,
        )

        # The steps before AND after the failing one still ran.
        mock_pr.return_value.handle_pr_opened.assert_awaited_once()
        mock_health.return_value.score_pr.assert_awaited_once()
        mock_reviewer.return_value.handle_pr_opened.assert_awaited_once()

        # Redelivery of the identical event (as would happen once the
        # delivery claim is released and GitHub or an operator retries it).
        await router._dispatch(
            "pull_request",
            {
                "action": "opened",
                "pull_request": {
                    "state": "open",
                    "number": 1,
                    "draft": False,
                    "head": {"sha": "a" * 40},
                    "user": {"login": "alice"},
                },
            },
            ctx,
        )

        # Reviewer assignment is retried and this time completes.
        assert mock_reviewer.return_value.handle_pr_opened.await_count == 2
        # The steps that already succeeded ran again too (they are
        # naturally idempotent — see _handle_pull_request's comment) but
        # did not themselves fail or need special-casing.
        assert mock_pr.return_value.handle_pr_opened.await_count == 2
        assert mock_health.return_value.score_pr.await_count == 2


@pytest.mark.asyncio
async def test_dispatch_pull_request_closed_merged_calls_progression(ctx):
    router, _gh, _ = make_router()

    with patch("app.github.webhooks.ProgressionWorkflow") as mock_cls:
        mock_cls.return_value.handle_merged_pr = AsyncMock()
        await router._dispatch(
            "pull_request",
            {"action": "closed", "pull_request": {"draft": False, "merged": True}},
            ctx,
        )
        mock_cls.return_value.handle_merged_pr.assert_awaited_once()


@pytest.mark.asyncio
async def test_dispatch_pull_request_closed_not_merged_skips_progression(ctx):
    router, _gh, _ = make_router()

    with patch("app.github.webhooks.ProgressionWorkflow") as mock_cls:
        mock_cls.return_value.handle_merged_pr = AsyncMock()
        await router._dispatch(
            "pull_request",
            {"action": "closed", "pull_request": {"draft": False, "merged": False}},
            ctx,
        )
        mock_cls.return_value.handle_merged_pr.assert_not_awaited()


@pytest.mark.asyncio
async def test_dispatch_issue_comment_with_slash_prefix_triggers_command(ctx):
    router, _gh, _ = make_router()
    router._handle_slash_command = AsyncMock()

    await router._dispatch(
        "issue_comment",
        {"action": "created", "comment": {"body": "/help"}},
        ctx,
    )
    router._handle_slash_command.assert_awaited_once()


@pytest.mark.asyncio
async def test_dispatch_issue_comment_without_slash_prefix_is_ignored(ctx):
    router, _gh, _ = make_router()
    router._handle_slash_command = AsyncMock()

    await router._dispatch(
        "issue_comment",
        {"action": "created", "comment": {"body": "just a normal comment"}},
        ctx,
    )
    router._handle_slash_command.assert_not_awaited()


@pytest.mark.asyncio
async def test_dispatch_unknown_event_does_not_raise(ctx):
    router, _gh, _ = make_router()
    await router._dispatch(
        "star", {"action": "created"}, ctx
    )  # no handler — should just log


@pytest.mark.asyncio
async def test_dispatch_swallows_handler_exceptions(ctx):
    """A bug in one workflow must not crash the webhook delivery."""
    router, _gh, _ = make_router()

    with patch("app.github.webhooks.OnboardingWorkflow") as mock_cls:
        mock_cls.return_value.handle_new_contributor = AsyncMock(
            side_effect=RuntimeError("boom")
        )
        # Should not raise.
        await router._dispatch("issues", {"action": "opened"}, ctx)


@pytest.mark.asyncio
async def test_push_dispatch_failure_releases_delivery_for_retry(db):
    """A non-PR, non-activity event (push here) whose downstream handler
    fails must not leave its delivery claim held forever: _dispatch() still
    swallows the exception (a buggy handler must not turn into a GitHub-
    facing 500 on every retry), but it must release the claim so a manual
    redelivery of the same X-GitHub-Delivery is actually reprocessed
    instead of being silently treated as a duplicate."""

    router, _gh, _ = make_router()
    delivery_id = "push-handler-failure"
    request = make_request(
        {"X-GitHub-Event": "push", "X-GitHub-Delivery": delivery_id},
        {
            "repository": {"owner": {"login": "Hiero"}, "name": "SDK"},
            "installation": {"id": 7},
            "commits": [],
        },
    )

    with patch("app.github.webhooks.ConflictLabelWorkflow") as mock_cls:
        mock_cls.return_value.handle_push = AsyncMock(side_effect=RuntimeError("boom"))
        # _dispatch() swallows this: handle() still reports success to
        # GitHub rather than surfacing a 500 for a workflow bug.
        assert await router.handle(request, db) == {"ok": True}

    # But the delivery claim must be released, unlike before this fix.
    assert (
        await db.scalar(
            select(WebhookDelivery).where(WebhookDelivery.id == delivery_id)
        )
    ) is None

    # A manual redelivery of the same event now actually reprocesses it
    # rather than being dropped as a duplicate.
    retry_request = make_request(
        {"X-GitHub-Event": "push", "X-GitHub-Delivery": delivery_id},
        {
            "repository": {"owner": {"login": "Hiero"}, "name": "SDK"},
            "installation": {"id": 7},
            "commits": [],
        },
    )
    assert await router.handle(retry_request, db) == {"ok": True}


# ── Slash commands ───────────────────────────────────────────────────────


def slash_payload(body: str, issue_number=5, commenter="alice"):
    return {
        "comment": {"body": body, "user": {"login": commenter}},
        "issue": {"number": issue_number},
    }


@pytest.mark.asyncio
async def test_slash_assign_calls_onboarding_self_assign(ctx):
    router, _gh, _ = make_router()

    with patch("app.github.webhooks.OnboardingWorkflow") as mock_cls:
        mock_cls.return_value.handle_self_assign = AsyncMock()
        await router._handle_slash_command("/assign", slash_payload("/assign"), ctx)
        mock_cls.return_value.handle_self_assign.assert_awaited_once()


@pytest.mark.asyncio
async def test_slash_unassign_removes_and_comments(ctx):
    router, gh, _ = make_router()
    gh.remove_assignees = AsyncMock()
    gh.post_comment = AsyncMock()

    await router._handle_slash_command(
        "/unassign", slash_payload("/unassign", issue_number=7, commenter="bob"), ctx
    )

    gh.remove_assignees.assert_awaited_once_with(
        ctx["owner"], ctx["repo"], 7, ["bob"], ctx["installation_id"]
    )
    gh.post_comment.assert_awaited_once()


@pytest.mark.asyncio
async def test_slash_unassign_without_issue_number_is_a_noop(ctx):
    router, gh, _ = make_router()
    gh.remove_assignees = AsyncMock()

    payload = {"comment": {"body": "/unassign", "user": {"login": "bob"}}, "issue": {}}
    await router._handle_slash_command("/unassign", payload, ctx)

    gh.remove_assignees.assert_not_awaited()


@pytest.mark.asyncio
async def test_slash_check_eligibility_calls_progression(ctx):
    router, _gh, _ = make_router()

    with patch("app.github.webhooks.ProgressionWorkflow") as mock_cls:
        mock_cls.return_value.check_and_report = AsyncMock()
        await router._handle_slash_command(
            "/check-eligibility", slash_payload("/check-eligibility"), ctx
        )
        mock_cls.return_value.check_and_report.assert_awaited_once()


@pytest.mark.asyncio
async def test_slash_check_eligibility_delegates_when_progression_disabled(ctx):
    router, _gh, _ = make_router()
    ctx["config"].workflows.progression.enabled = False

    with patch("app.github.webhooks.ProgressionWorkflow") as mock_cls:
        mock_cls.return_value.check_and_report = AsyncMock()

        await router._handle_slash_command(
            "/check-eligibility",
            slash_payload("/check-eligibility", issue_number=10),
            ctx,
        )

        mock_cls.return_value.check_and_report.assert_awaited_once()


@pytest.mark.asyncio
async def test_slash_check_eligibility_silently_ignored_on_free_tier(ctx):
    router, gh, _ = make_router()
    gh.post_comment = AsyncMock()
    ctx["account"] = types.SimpleNamespace(plan_tier="free")

    with patch("app.github.webhooks.ProgressionWorkflow") as mock_cls:
        mock_cls.return_value.check_and_report = AsyncMock()
        await router._handle_slash_command(
            "/check-eligibility",
            slash_payload("/check-eligibility", issue_number=10),
            ctx,
        )
        mock_cls.return_value.check_and_report.assert_not_awaited()
        gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_slash_help_posts_help_text(ctx):
    router, gh, _ = make_router()
    gh.post_comment = AsyncMock()

    await router._handle_slash_command(
        "/help",
        slash_payload("/help", issue_number=9),
        ctx,
    )

    gh.post_comment.assert_awaited_once()
    assert "Maintainer Bot Help" in gh.post_comment.call_args[0][3]


@pytest.mark.asyncio
async def test_slash_help_uses_configured_intro(ctx):
    router, gh, _ = make_router()
    gh.post_comment = AsyncMock()
    ctx["config"].messages.help_intro = "## Custom repository help"

    await router._handle_slash_command(
        "/help",
        slash_payload("/help", issue_number=9),
        ctx,
    )

    gh.post_comment.assert_awaited_once()
    help_body = gh.post_comment.call_args.args[3]
    assert help_body.startswith("## Custom repository help")
    for command in (
        "/assign",
        "/unassign",
        "/check-eligibility",
        "/label <name>",
        "/help",
    ):
        assert command in help_body
    assert "hiero" not in help_body.lower()


@pytest.mark.asyncio
async def test_slash_help_hides_premium_commands_on_free_account(ctx):
    router, gh, _ = make_router()
    gh.post_comment = AsyncMock()
    ctx["account"] = types.SimpleNamespace(plan_tier="free")

    await router._handle_slash_command(
        "/help", slash_payload("/help", issue_number=9), ctx
    )

    gh.post_comment.assert_awaited_once()
    help_body = gh.post_comment.call_args[0][3]
    assert "/check-eligibility" not in help_body
    assert "/assign" in help_body
    assert "/unassign" in help_body
    assert "/label" in help_body
    assert "/help" in help_body


@pytest.mark.asyncio
async def test_slash_help_includes_check_eligibility_on_premium_account(ctx):
    router, gh, _ = make_router()
    gh.post_comment = AsyncMock()
    ctx["account"] = types.SimpleNamespace(plan_tier="premium")

    await router._handle_slash_command(
        "/help", slash_payload("/help", issue_number=9), ctx
    )

    gh.post_comment.assert_awaited_once()
    help_body = gh.post_comment.call_args[0][3]
    assert "/check-eligibility" in help_body
    assert "/assign" in help_body


@pytest.mark.asyncio
async def test_slash_help_hides_disabled_workflow_commands(ctx):
    router, gh, _ = make_router()
    gh.post_comment = AsyncMock()
    ctx["config"].workflows.onboarding.enabled = False

    await router._handle_slash_command(
        "/help", slash_payload("/help", issue_number=9), ctx
    )

    gh.post_comment.assert_awaited_once()
    help_body = gh.post_comment.call_args[0][3]
    assert "/assign" not in help_body
    assert "/unassign" not in help_body
    assert "/help" in help_body


@pytest.mark.asyncio
async def test_slash_help_without_issue_number_is_a_noop(ctx):
    router, gh, _ = make_router()
    gh.post_comment = AsyncMock()

    payload = {"comment": {"body": "/help", "user": {"login": "bob"}}, "issue": {}}
    await router._handle_slash_command("/help", payload, ctx)

    gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_slash_label_dispatches_to_label_handler(ctx):
    router, _gh, _ = make_router()
    router._handle_label_command = AsyncMock()

    await router._handle_slash_command(
        "/label good-first-issue",
        slash_payload("/label good-first-issue"),
        ctx,
    )
    router._handle_label_command.assert_awaited_once()
    assert router._handle_label_command.call_args[0][0] == "good-first-issue"


@pytest.mark.asyncio
async def test_slash_label_preserves_full_argument_string(ctx):
    router, _gh, _ = make_router()
    router._handle_label_command = AsyncMock()

    await router._handle_slash_command(
        "/label action: review, Bug-Fix",
        slash_payload("/label action: review, Bug-Fix"),
        ctx,
    )
    router._handle_label_command.assert_awaited_once_with(
        "action: review, Bug-Fix", slash_payload("/label action: review, Bug-Fix"), ctx
    )


@pytest.mark.asyncio
async def test_slash_label_without_args_is_a_noop(ctx):
    router, _gh, _ = make_router()
    router._handle_label_command = AsyncMock()

    await router._handle_slash_command("/label", slash_payload("/label"), ctx)
    router._handle_label_command.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_slash_command_is_ignored(ctx):
    router, gh, _ = make_router()
    gh.post_comment = AsyncMock()

    await router._handle_slash_command("/nonsense", slash_payload("/nonsense"), ctx)
    gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_label_command_without_issue_number_returns_early(ctx):
    router, gh, _ = make_router()
    gh.get_collaborator_permission = AsyncMock()

    payload = {"comment": {"body": "/label bug", "user": {"login": "bob"}}, "issue": {}}
    await router._handle_label_command("bug", payload, ctx)

    gh.get_collaborator_permission.assert_not_awaited()


# ── Installation event edge cases ───────────────────────────────────────


@pytest.mark.asyncio
async def test_handle_installation_without_id_returns_bad_request(db):
    router, _, _ = make_router()

    with pytest.raises(HTTPException) as exc_info:
        await router._handle_installation(
            {"action": "created", "installation": {}},
            db,
        )

    assert exc_info.value.status_code == 400
    assert "installation ID is missing" in exc_info.value.detail


@pytest.mark.asyncio
async def test_handle_installation_unsuspended_updates_existing_account(db):
    router, _, _ = make_router()

    acc = Account(github_installation_id=5555, org_login="oldname", plan_tier="free")
    db.add(acc)
    await db.commit()

    payload = {
        "action": "unsuspended",
        "installation": {
            "id": 5555,
            "account": {"id": 111, "login": "newname", "type": "Organization"},
        },
    }
    result = await router._handle_installation(payload, db)
    assert result == {"ok": True, "action": "unsuspended"}

    row = (
        await db.execute(select(Account).where(Account.github_installation_id == 5555))
    ).scalar_one()
    assert row.org_login == "newname"
    assert row.suspended_at is None


@pytest.mark.asyncio
async def test_handle_installation_repositories_without_id_returns_bad_request(db):
    router, _, _ = make_router()

    with pytest.raises(HTTPException) as exc_info:
        await router._handle_installation_repositories(
            {"action": "added", "installation": {}},
            db,
        )

    assert exc_info.value.status_code == 400
    assert "installation ID is missing" in exc_info.value.detail


@pytest.mark.asyncio
async def test_handle_installation_repositories_unknown_account_returns_retryable_error(
    db,
):
    router, _, _ = make_router()

    with pytest.raises(HTTPException) as exc_info:
        await router._handle_installation_repositories(
            {
                "action": "added",
                "installation": {"id": 424242},
                "repositories_added": [{"name": "test-repo"}],
            },
            db,
        )

    assert exc_info.value.status_code == 409
    assert "Installation account not found" in exc_info.value.detail


@pytest.mark.asyncio
async def test_handle_installation_repositories_adds_repositories(db):

    router, _, _ = make_router()
    account = Account(
        github_installation_id=6001,
        org_login="test-org",
        plan_tier="free",
    )
    db.add(account)
    await db.commit()
    await db.refresh(account)

    result = await router._handle_installation_repositories(
        {
            "action": "added",
            "installation": {"id": 6001},
            "repositories_added": [
                {"name": "repo-one"},
                {"name": "repo-two"},
            ],
        },
        db,
    )

    assert result == {"ok": True, "action": "added"}

    repos = (
        (
            await db.execute(
                select(AccountRepo).where(AccountRepo.account_id == account.id)
            )
        )
        .scalars()
        .all()
    )

    assert {repo.repo_name for repo in repos} == {"repo-one", "repo-two"}


@pytest.mark.asyncio
async def test_config_load_failure_releases_delivery_for_retry(db):
    """An unexpected (non-ConfigInvalid) failure loading config must release
    the delivery claim and propagate, so GitHub's automatic retry on the
    resulting error response is not silently dropped as a duplicate."""

    router, _gh, loader = make_router()
    loader.load = AsyncMock(side_effect=RuntimeError("config store unavailable"))
    delivery_id = "config-load-failure"
    request = make_request(
        {"X-GitHub-Event": "push", "X-GitHub-Delivery": delivery_id},
        {
            "repository": {"owner": {"login": "Hiero"}, "name": "SDK"},
            "installation": {"id": 7},
            "commits": [],
        },
    )

    with pytest.raises(RuntimeError):
        await router.handle(request, db)

    assert (
        await db.scalar(
            select(WebhookDelivery).where(WebhookDelivery.id == delivery_id)
        )
    ) is None


@pytest.mark.asyncio
async def test_account_lookup_failure_releases_delivery_for_retry(db):
    """An unexpected failure looking up the Account for plan-tier checks
    must release the delivery claim and propagate, for the same reason as
    the config-load case above."""

    router, _gh, _ = make_router()
    delivery_id = "account-lookup-failure"
    request = make_request(
        {"X-GitHub-Event": "push", "X-GitHub-Delivery": delivery_id},
        {
            "repository": {"owner": {"login": "Hiero"}, "name": "SDK"},
            "installation": {"id": 7},
            "commits": [],
        },
    )

    with (
        patch.object(
            type(db),
            "scalar",
            new=AsyncMock(side_effect=RuntimeError("db unavailable")),
        ),
        pytest.raises(RuntimeError),
    ):
        await router.handle(request, db)

    assert (
        await db.scalar(
            select(WebhookDelivery).where(WebhookDelivery.id == delivery_id)
        )
    ) is None


@pytest.mark.asyncio
async def test_installation_repositories_transient_failure_releases_delivery_for_retry(
    db,
):
    """A transient failure (DB error, connection drop, etc.) while processing
    an installation_repositories delivery must not leave the delivery
    permanently marked as claimed: is_replay() commits that claim before this
    handler runs, so if the handler then fails for a reason that isn't a
    permanent validation error, the claim must be released so GitHub's retry
    of the same delivery is processed rather than silently dropped as a
    duplicate."""

    router, _, _ = make_router()
    account = Account(
        github_installation_id=6004,
        org_login="test-org-4",
        plan_tier="free",
    )
    db.add(account)
    await db.commit()

    delivery_id = "transient-failure-delivery"
    request = make_request(
        {
            "X-GitHub-Event": "installation_repositories",
            "X-GitHub-Delivery": delivery_id,
        },
        {
            "action": "added",
            "installation": {"id": 6004},
            "repositories_added": [{"name": "repo-five"}],
        },
    )

    with (
        patch.object(
            WebhookRouter,
            "_handle_installation_repositories",
            new=AsyncMock(side_effect=RuntimeError("simulated transient DB failure")),
        ),
        pytest.raises(RuntimeError),
    ):
        await router.handle(request, db)

    # The delivery claim committed by is_replay() must have been released,
    # so a retry of the same X-GitHub-Delivery is not treated as a dup.
    assert (
        await db.scalar(
            select(WebhookDelivery).where(WebhookDelivery.id == delivery_id)
        )
    ) is None

    # Simulate GitHub's retry of the same delivery: this time it succeeds.
    retry_request = make_request(
        {
            "X-GitHub-Event": "installation_repositories",
            "X-GitHub-Delivery": delivery_id,
        },
        {
            "action": "added",
            "installation": {"id": 6004},
            "repositories_added": [{"name": "repo-five"}],
        },
    )
    result = await router.handle(retry_request, db)
    assert result == {"ok": True, "action": "added"}

    repo = await db.scalar(
        select(AccountRepo).where(
            AccountRepo.account_id == account.id,
            AccountRepo.repo_name == "repo-five",
        )
    )
    assert repo is not None


@pytest.mark.asyncio
async def test_installation_repositories_permanent_validation_failure_keeps_delivery_claimed(
    db,
):
    """A permanent validation failure (malformed payload) must NOT release
    the delivery claim: retrying the exact same malformed payload would just
    fail again, so it should continue to be treated as already-handled."""

    router, _, _ = make_router()
    delivery_id = "permanent-failure-delivery"
    request = make_request(
        {
            "X-GitHub-Event": "installation_repositories",
            "X-GitHub-Delivery": delivery_id,
        },
        {
            "action": "added",
            "installation": {"id": "not-an-int"},
            "repositories_added": [{"name": "repo-six"}],
        },
    )

    with pytest.raises(HTTPException) as exc_info:
        await router.handle(request, db)
    assert exc_info.value.status_code == 400

    # Permanent (4xx, non-409) failures are not released.
    assert (
        await db.scalar(
            select(WebhookDelivery).where(WebhookDelivery.id == delivery_id)
        )
    ) is not None


@pytest.mark.asyncio
async def test_handle_installation_repositories_added_uses_webhook_delivery_time(db):
    """A newly added repo's tracking boundary must come from when GitHub says
    it sent the webhook, not from whenever this process happens to flush the
    INSERT — those can differ under retry/processing delay, and the gap
    would silently exclude legitimate early activity."""

    router, _, _ = make_router()
    account = Account(
        github_installation_id=6002,
        org_login="test-org-2",
        plan_tier="free",
    )
    db.add(account)
    await db.commit()
    await db.refresh(account)

    delivery_sent_at = datetime(2026, 1, 1, tzinfo=UTC)

    await router._handle_installation_repositories(
        {
            "action": "added",
            "installation": {"id": 6002},
            "repositories_added": [{"name": "repo-three"}],
        },
        db,
        delivery_sent_at,
    )

    repo = await db.scalar(
        select(AccountRepo).where(
            AccountRepo.account_id == account.id,
            AccountRepo.repo_name == "repo-three",
        )
    )
    assert repo.created_at == delivery_sent_at


@pytest.mark.asyncio
async def test_handle_installation_repositories_added_falls_back_without_delivery_time(
    db,
):
    """When no usable Date header is available, fall back to processing time
    rather than failing — but this must be an explicit, visible fallback."""

    router, _, _ = make_router()
    account = Account(
        github_installation_id=6003,
        org_login="test-org-3",
        plan_tier="free",
    )
    db.add(account)
    await db.commit()
    await db.refresh(account)

    before = datetime.now(UTC)
    await router._handle_installation_repositories(
        {
            "action": "added",
            "installation": {"id": 6003},
            "repositories_added": [{"name": "repo-four"}],
        },
        db,
    )
    after = datetime.now(UTC)

    repo = await db.scalar(
        select(AccountRepo).where(
            AccountRepo.account_id == account.id,
            AccountRepo.repo_name == "repo-four",
        )
    )
    assert before <= repo.created_at <= after


@pytest.mark.asyncio
async def test_handle_installation_repositories_duplicate_addition_is_idempotent(db):

    router, _, _ = make_router()
    account = Account(
        github_installation_id=6002,
        org_login="test-org",
        plan_tier="free",
    )
    db.add(account)
    await db.commit()
    await db.refresh(account)

    payload = {
        "action": "added",
        "installation": {"id": 6002},
        "repositories_added": [{"name": "repo-one"}],
    }

    first = await router._handle_installation_repositories(payload, db)
    second = await router._handle_installation_repositories(payload, db)

    assert first == {"ok": True, "action": "added"}
    assert second == {"ok": True, "action": "added"}

    repos = (
        (
            await db.execute(
                select(AccountRepo).where(
                    AccountRepo.account_id == account.id,
                    AccountRepo.repo_name == "repo-one",
                )
            )
        )
        .scalars()
        .all()
    )

    assert len(repos) == 1


@pytest.mark.asyncio
async def test_handle_installation_repositories_removes_repositories(db):

    router, _, _ = make_router()
    account = Account(
        github_installation_id=6003,
        org_login="test-org",
        plan_tier="free",
    )
    db.add(account)
    await db.commit()
    await db.refresh(account)

    db.add_all(
        [
            AccountRepo(account_id=account.id, repo_name="repo-one"),
            AccountRepo(account_id=account.id, repo_name="repo-two"),
        ]
    )
    await db.commit()

    result = await router._handle_installation_repositories(
        {
            "action": "removed",
            "installation": {"id": 6003},
            "repositories_removed": [{"name": "repo-one"}],
        },
        db,
    )

    assert result == {"ok": True, "action": "removed"}

    repos = (
        (
            await db.execute(
                select(AccountRepo).where(AccountRepo.account_id == account.id)
            )
        )
        .scalars()
        .all()
    )

    assert {repo.repo_name for repo in repos} == {"repo-two"}


@pytest.mark.asyncio
async def test_handle_installation_repositories_rejects_invalid_payload(db):
    router, _, _ = make_router()
    account = Account(
        github_installation_id=6004,
        org_login="test-org",
        plan_tier="free",
    )
    db.add(account)
    await db.commit()

    with pytest.raises(HTTPException) as exc_info:
        await router._handle_installation_repositories(
            {
                "action": "added",
                "installation": {"id": 6004},
                "repositories_added": [{"name": ""}],
            },
            db,
        )

    assert exc_info.value.status_code == 400
    assert "repository name is empty or too long" in exc_info.value.detail


@pytest.mark.asyncio
async def test_handle_installation_repositories_invalid_entry_does_not_partially_add(
    db,
):

    router, _, _ = make_router()
    account = Account(
        github_installation_id=6005,
        org_login="test-org",
        plan_tier="free",
    )
    db.add(account)
    await db.commit()
    await db.refresh(account)

    with pytest.raises(HTTPException) as exc_info:
        await router._handle_installation_repositories(
            {
                "action": "added",
                "installation": {"id": 6005},
                "repositories_added": [
                    {"name": "valid-repo"},
                    {"name": ""},
                ],
            },
            db,
        )

    assert exc_info.value.status_code == 400

    repos = (
        (
            await db.execute(
                select(AccountRepo).where(AccountRepo.account_id == account.id)
            )
        )
        .scalars()
        .all()
    )

    assert repos == []


def test_parse_label_names_keeps_unquoted_multiword_label_together():
    from app.github.webhooks import _parse_label_names

    assert _parse_label_names("good first issue") == ["good first issue"]


@pytest.mark.asyncio
async def test_slash_label_passes_multiword_label_as_one_argument(ctx):
    router, _gh, _ = make_router()
    router._handle_label_command = AsyncMock()
    payload = slash_payload("/label good first issue")

    await router._handle_slash_command("/label good first issue", payload, ctx)

    router._handle_label_command.assert_awaited_once_with(
        "good first issue", payload, ctx
    )
