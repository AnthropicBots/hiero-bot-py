from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from sqlalchemy import select

from app.billing.tiers import clear_tier_map_cache
from app.config.schema import ProgressionConfig, RoleRequirements, RoleThresholds
from app.db.models import (
    Account,
    AccountRepo,
    AuditLog,
    ContributorProgression,
    ProgressionNotification,
)
from app.workflows.progression import (
    ROLE_ORDER,
    ProgressionWorkflow,
)


@pytest.fixture(autouse=True)
def _billing_enabled_with_check_eligibility_premium(monkeypatch, tmp_path):
    """This module tests the free/premium boundary for /check-eligibility
    (issue #249: can_use()'s master switch defaults off = everything free,
    so that boundary only exists once an operator opts in)."""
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


def merged_pr_payload(login="alice", pr_number=5, user_id=101):
    return {
        "pull_request": {
            "number": pr_number,
            "user": {
                "id": user_id,
                "login": login,
                "type": "User",
            },
            "merged_at": "2025-01-10T12:00:00Z",
        }
    }


def all_comments(mock_gh):
    return [call.args[3] for call in mock_gh.post_comment.call_args_list]


def eligibility_notices(mock_gh):
    return [
        comment for comment in all_comments(mock_gh) if "may now be eligible" in comment
    ]


async def queued_notifications(ctx):
    result = await ctx["db"].execute(
        select(ProgressionNotification).order_by(
            ProgressionNotification.role,
        )
    )
    return list(result.scalars().all())


def eligibility_stats(
    *,
    merged_prs=5,
    reviews_given=3,
    active_days=1,
    login="alice",
):
    return {
        "user_id": 101,
        "login": login,
        "merged_prs": merged_prs,
        "reviews_given": reviews_given,
        "active_days": active_days,
        "activity_complete": True,
        "partial": False,
        "source": "stored",
    }


def eligibility_payload(login="alice", user_id=101, issue_number=3):
    return {
        "issue": {"number": issue_number},
        "comment": {
            "user": {
                "id": user_id,
                "login": login,
                "type": "User",
            }
        },
    }


def progression_config():
    return ProgressionConfig(
        roles=RoleThresholds(
            triager=RoleRequirements(
                min_merged_prs=3,
                min_reviews=2,
                min_active_days=1,
            ),
            admin=RoleRequirements(
                min_merged_prs=15,
                min_reviews=10,
                min_active_days=30,
            ),
            maintainer=RoleRequirements(
                min_merged_prs=50,
                min_reviews=30,
                min_active_days=60,
            ),
        )
    )


# ---------------------------------------------------------------------------
# Merge handling and issue recommendations
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recommends_issues_after_merge(mock_gh, ctx):
    mock_gh.list_issues = AsyncMock(
        return_value=[
            {
                "number": 10,
                "title": "Fix X",
                "html_url": "https://github.com/hiero/sdk/issues/10",
                "assignees": [],
                "pull_request": None,
            }
        ]
    )

    wf = ProgressionWorkflow(mock_gh)

    with patch.object(
        wf,
        "_stored_stats",
        AsyncMock(return_value=None),
    ):
        await wf.handle_merged_pr(ctx, merged_pr_payload())

    assert any("suggested next issues" in comment for comment in all_comments(mock_gh))


@pytest.mark.asyncio
async def test_skips_when_not_merged(mock_gh, ctx):
    wf = ProgressionWorkflow(mock_gh)

    await wf.handle_merged_pr(
        ctx,
        {
            "pull_request": {
                "number": 1,
                "user": {"id": 101, "login": "alice"},
                "merged_at": None,
            }
        },
    )

    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_skips_when_disabled(mock_gh, ctx):
    ctx["config"].workflows.progression.enabled = False

    wf = ProgressionWorkflow(mock_gh)
    await wf.handle_merged_pr(ctx, merged_pr_payload())

    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_issue_recommendations_when_disabled(mock_gh, ctx):
    ctx["config"].workflows.progression.recommend_issues_after_merge = False

    wf = ProgressionWorkflow(mock_gh)

    with patch.object(
        wf,
        "_stored_stats",
        AsyncMock(return_value=None),
    ):
        await wf.handle_merged_pr(ctx, merged_pr_payload())

    assert not any(
        "suggested next issues" in comment for comment in all_comments(mock_gh)
    )


@pytest.mark.asyncio
async def test_incomplete_backfill_skips_eligibility_but_keeps_recommendations(
    mock_gh,
    ctx,
):
    mock_gh.list_issues = AsyncMock(return_value=[])

    wf = ProgressionWorkflow(mock_gh)

    with patch.object(
        wf,
        "_stored_stats",
        AsyncMock(return_value=None),
    ):
        await wf.handle_merged_pr(ctx, merged_pr_payload())

    assert mock_gh.list_issues.await_count == 1
    assert eligibility_notices(mock_gh) == []


@pytest.mark.asyncio
async def test_duplicate_contribution_webhook_skips_recommendations_but_checks_eligibility(
    mock_gh,
    ctx,
):
    ctx["new_contribution"] = False
    wf = ProgressionWorkflow(mock_gh)

    stored_stats = AsyncMock(return_value=eligibility_stats())

    with patch.object(wf, "_stored_stats", stored_stats):
        await wf.handle_merged_pr(ctx, merged_pr_payload())

    stored_stats.assert_awaited_once()
    mock_gh.list_issues.assert_not_awaited()

    notices = await queued_notifications(ctx)

    assert len(notices) == 1
    assert notices[0].role == "triager"
    assert "triager" in notices[0].body

    state = (
        await ctx["db"].execute(select(ContributorProgression))
    ).scalars().one()

    assert state.highest_announced_role == "triager"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user",
    [
        {"login": "dependabot[bot]", "type": "Bot"},
        {"login": "dependabot[bot]"},
        {"login": "some-app", "type": "Bot"},
    ],
)
async def test_bot_authored_merge_gets_no_comment_or_progression_state(
    mock_gh,
    ctx,
    user,
):
    payload = merged_pr_payload()
    payload["pull_request"]["user"] = user

    wf = ProgressionWorkflow(mock_gh)
    stored_stats = AsyncMock()

    with patch.object(wf, "_stored_stats", stored_stats):
        await wf.handle_merged_pr(ctx, payload)

    stored_stats.assert_not_awaited()
    mock_gh.post_comment.assert_not_awaited()

    states = (await ctx["db"].execute(select(ContributorProgression))).scalars().all()

    assert states == []


@pytest.mark.asyncio
async def test_merge_without_numeric_github_user_id_is_skipped(mock_gh, ctx):
    payload = merged_pr_payload()
    payload["pull_request"]["user"] = {
        "login": "alice",
        "type": "User",
    }

    wf = ProgressionWorkflow(mock_gh)
    stored_stats = AsyncMock()

    with patch.object(wf, "_stored_stats", stored_stats):
        await wf.handle_merged_pr(ctx, payload)

    stored_stats.assert_not_awaited()
    mock_gh.post_comment.assert_not_awaited()


# ---------------------------------------------------------------------------
# Eligibility notice rendering and announcement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_eligible_role_announced_after_merge(mock_gh, ctx):
    wf = ProgressionWorkflow(mock_gh)

    with patch.object(
        wf,
        "_stored_stats",
        AsyncMock(return_value=eligibility_stats()),
    ):
        await wf.handle_merged_pr(ctx, merged_pr_payload())

    notices = await queued_notifications(ctx)

    assert len(notices) == 1
    assert notices[0].role == "triager"
    assert "triager" in notices[0].body

    mock_gh.post_comment.assert_not_awaited()

@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("plan_tier", "command_available"),
    [
        ("free", False),
        ("premium", True),
    ],
)
async def test_eligibility_notice_respects_account_tier(
    mock_gh,
    ctx,
    plan_tier,
    command_available,
):
    ctx["account"] = SimpleNamespace(plan_tier=plan_tier)

    wf = ProgressionWorkflow(mock_gh)

    with patch.object(
        wf,
        "_stored_stats",
        AsyncMock(return_value=eligibility_stats()),
    ):
        await wf.handle_merged_pr(ctx, merged_pr_payload())

    notices = await queued_notifications(ctx)

    assert len(notices) == 1
    assert ("/check-eligibility" in notices[0].body) is command_available


@pytest.mark.asyncio
async def test_eligibility_notice_uses_custom_template_and_real_stats(
    mock_gh,
    ctx,
):
    ctx["config"].messages.eligibility_notice = (
        "@{{ login }}: {{ role }}; merged={{ merged_prs }}; reviews={{ reviews }}"
    )

    wf = ProgressionWorkflow(mock_gh)

    with patch.object(
        wf,
        "_stored_stats",
        AsyncMock(return_value=eligibility_stats()),
    ):
        await wf.handle_merged_pr(ctx, merged_pr_payload())

    notices = await queued_notifications(ctx)

    assert len(notices) == 1
    assert notices[0].body == "@alice: triager; merged=5; reviews=3"


@pytest.mark.asyncio
async def test_second_qualifying_merge_does_not_repeat_notice(mock_gh, ctx):
    wf = ProgressionWorkflow(mock_gh)

    with patch.object(
        wf,
        "_stored_stats",
        AsyncMock(
            side_effect=[
                eligibility_stats(),
                eligibility_stats(),
            ]
        ),
    ):
        await wf.handle_merged_pr(ctx, merged_pr_payload(pr_number=5))
        await wf.handle_merged_pr(ctx, merged_pr_payload(pr_number=6))

    notices = await queued_notifications(ctx)

    assert len(notices) == 1
    assert notices[0].role == "triager"

    state = (
        await ctx["db"].execute(select(ContributorProgression))
    ).scalars().one()

    assert state.highest_announced_role == "triager"


@pytest.mark.asyncio
async def test_next_higher_role_is_announced_after_earlier_role(
    mock_gh,
    ctx,
):
    wf = ProgressionWorkflow(mock_gh)

    with patch.object(
        wf,
        "_stored_stats",
        AsyncMock(
            side_effect=[
                eligibility_stats(
                    merged_prs=5,
                    reviews_given=3,
                    active_days=1,
                ),
                eligibility_stats(
                    merged_prs=20,
                    reviews_given=12,
                    active_days=30,
                ),
            ]
        ),
    ):
        await wf.handle_merged_pr(ctx, merged_pr_payload(pr_number=5))
        await wf.handle_merged_pr(ctx, merged_pr_payload(pr_number=6))

    notices = await queued_notifications(ctx)

    assert len(notices) == 2
    assert {notice.role for notice in notices} == {"triager", "admin"}

    bodies = {notice.role: notice.body for notice in notices}
    assert "triager" in bodies["triager"]
    assert "admin" in bodies["admin"]

    state = (
        await ctx["db"].execute(select(ContributorProgression))
    ).scalars().one()

    assert state.highest_announced_role == "admin"


@pytest.mark.asyncio
async def test_announcement_state_advances_when_notification_is_queued(
    mock_gh,
    ctx,
):
    wf = ProgressionWorkflow(mock_gh)

    with patch.object(
        wf,
        "_stored_stats",
        AsyncMock(return_value=eligibility_stats()),
    ):
        await wf.handle_merged_pr(ctx, merged_pr_payload())

    state = (
        await ctx["db"].execute(select(ContributorProgression))
    ).scalars().one()

    notices = await queued_notifications(ctx)

    assert state.highest_announced_role == "triager"
    assert len(notices) == 1
    assert notices[0].status == "pending"
    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_duplicate_merge_does_not_duplicate_queued_eligibility_notice(
    mock_gh,
    ctx,
):
    ctx["new_contribution"] = False

    wf = ProgressionWorkflow(mock_gh)
    recommend_issues = AsyncMock()

    with (
        patch.object(
            wf,
            "_stored_stats",
            AsyncMock(return_value=eligibility_stats()),
        ),
        patch.object(
            wf,
            "_recommend_issues",
            recommend_issues,
        ),
    ):
        await wf.handle_merged_pr(ctx, merged_pr_payload())
        await wf.handle_merged_pr(ctx, merged_pr_payload())

    notices = await queued_notifications(ctx)

    assert len(notices) == 1
    assert notices[0].role == "triager"
    assert notices[0].status == "pending"

    recommend_issues.assert_not_awaited()
    mock_gh.post_comment.assert_not_awaited()


# ---------------------------------------------------------------------------
# Role thresholds and eligibility calculation
# ---------------------------------------------------------------------------


def test_default_role_thresholds():
    cfg = ProgressionConfig()

    assert cfg.roles.triager.min_merged_prs == 50
    assert cfg.roles.triager.min_reviews == 25
    assert cfg.roles.triager.min_active_days == 30

    assert cfg.roles.admin.min_merged_prs == 70
    assert cfg.roles.admin.min_reviews == 50
    assert cfg.roles.admin.min_active_days == 60

    assert cfg.roles.maintainer.min_merged_prs == 100
    assert cfg.roles.maintainer.min_reviews == 50
    assert cfg.roles.maintainer.min_active_days == 90


def test_role_order_is_fixed():
    assert ROLE_ORDER == ("triager", "admin", "maintainer")


def test_check_eligibility_not_eligible():
    cfg = ProgressionConfig()

    assert (
        ProgressionWorkflow._check_eligibility(
            {
                "merged_prs": 1,
                "reviews_given": 0,
                "active_days": 0,
                "activity_complete": True,
            },
            cfg,
        )
        is None
    )


def test_check_eligibility_requires_complete_activity_history():
    cfg = ProgressionConfig()

    stats = {
        "merged_prs": 100,
        "reviews_given": 200,
        "active_days": 100,
    }

    assert ProgressionWorkflow._check_eligibility(stats, cfg) is None

    stats["activity_complete"] = False

    assert ProgressionWorkflow._check_eligibility(stats, cfg) is None


def test_check_eligibility_triager():
    cfg = ProgressionConfig()

    assert (
        ProgressionWorkflow._check_eligibility(
            {
                "merged_prs": 50,
                "reviews_given": 25,
                "active_days": 30,
                "activity_complete": True,
            },
            cfg,
        )
        == "triager"
    )


def test_check_eligibility_admin():
    cfg = ProgressionConfig()

    assert (
        ProgressionWorkflow._check_eligibility(
            {
                "merged_prs": 70,
                "reviews_given": 50,
                "active_days": 60,
                "activity_complete": True,
            },
            cfg,
        )
        == "admin"
    )


def test_check_eligibility_maintainer():
    cfg = ProgressionConfig()

    assert (
        ProgressionWorkflow._check_eligibility(
            {
                "merged_prs": 100,
                "reviews_given": 50,
                "active_days": 90,
                "activity_complete": True,
            },
            cfg,
        )
        == "maintainer"
    )


@pytest.mark.parametrize(
    ("stats", "expected"),
    [
        # Triager: one below each threshold.
        (
            {
                "merged_prs": 49,
                "reviews_given": 25,
                "active_days": 30,
                "activity_complete": True,
            },
            None,
        ),
        (
            {
                "merged_prs": 50,
                "reviews_given": 24,
                "active_days": 30,
                "activity_complete": True,
            },
            None,
        ),
        (
            {
                "merged_prs": 50,
                "reviews_given": 25,
                "active_days": 29,
                "activity_complete": True,
            },
            None,
        ),
        # Admin: below its thresholds, but still eligible as triager.
        (
            {
                "merged_prs": 69,
                "reviews_given": 50,
                "active_days": 60,
                "activity_complete": True,
            },
            "triager",
        ),
        (
            {
                "merged_prs": 70,
                "reviews_given": 49,
                "active_days": 60,
                "activity_complete": True,
            },
            "triager",
        ),
        (
            {
                "merged_prs": 70,
                "reviews_given": 50,
                "active_days": 59,
                "activity_complete": True,
            },
            "triager",
        ),
        # Maintainer: below its thresholds, but still eligible as admin.
        (
            {
                "merged_prs": 99,
                "reviews_given": 50,
                "active_days": 90,
                "activity_complete": True,
            },
            "admin",
        ),
        (
            {
                "merged_prs": 100,
                "reviews_given": 49,
                "active_days": 90,
                "activity_complete": True,
            },
            "triager",
        ),
        (
            {
                "merged_prs": 100,
                "reviews_given": 50,
                "active_days": 89,
                "activity_complete": True,
            },
            "admin",
        ),
    ],
)
def test_check_eligibility_below_each_default_threshold(stats, expected):
    assert (
        ProgressionWorkflow._check_eligibility(
            stats,
            ProgressionConfig(),
        )
        == expected
    )


def test_check_eligibility_uses_custom_role_requirements():
    cfg = progression_config()

    assert (
        ProgressionWorkflow._check_eligibility(
            {
                "merged_prs": 3,
                "reviews_given": 2,
                "active_days": 1,
                "activity_complete": True,
            },
            cfg,
        )
        == "triager"
    )

    assert (
        ProgressionWorkflow._check_eligibility(
            {
                "merged_prs": 15,
                "reviews_given": 10,
                "active_days": 30,
                "activity_complete": True,
            },
            cfg,
        )
        == "admin"
    )

    assert (
        ProgressionWorkflow._check_eligibility(
            {
                "merged_prs": 50,
                "reviews_given": 30,
                "active_days": 60,
                "activity_complete": True,
            },
            cfg,
        )
        == "maintainer"
    )


def test_check_eligibility_returns_highest_eligible_role():
    cfg = ProgressionConfig()

    stats = {
        "merged_prs": 150,
        "reviews_given": 100,
        "active_days": 120,
        "activity_complete": True,
    }

    assert ProgressionWorkflow._check_eligibility(stats, cfg) == "maintainer"


def test_check_eligibility_does_not_use_github_permissions(mock_gh):
    assert not hasattr(mock_gh, "get_collaborator_role") or (
        not mock_gh.get_collaborator_role.await_count
    )


# ---------------------------------------------------------------------------
# Permanent active-day tracking
# ---------------------------------------------------------------------------


def test_active_day_tracking_records_observed_active_days():
    cfg = ProgressionConfig()
    state = ContributorProgression(
        owner="hiero",
        repo="sdk-js",
        user_id=101,
        highest_announced_role=None,
        max_active_days_seen=0,
    )

    effective = ProgressionWorkflow._effective_active_day_stats(
        {
            "merged_prs": 50,
            "reviews_given": 25,
            "active_days": 30,
            "activity_complete": True,
        },
        state,
        cfg,
    )

    assert state.max_active_days_seen == 30
    assert effective["active_days"] == 30


def test_active_day_tracking_preserves_history_after_rolling_window_changes():
    cfg = ProgressionConfig()
    state = ContributorProgression(
        owner="hiero",
        repo="sdk-js",
        user_id=101,
        highest_announced_role=None,
        max_active_days_seen=0,
    )

    first_stats = {
        "merged_prs": 50,
        "reviews_given": 25,
        "active_days": 30,
        "activity_complete": True,
    }

    ProgressionWorkflow._effective_active_day_stats(
        first_stats,
        state,
        cfg,
    )

    later_stats = {
        "merged_prs": 50,
        "reviews_given": 25,
        "active_days": 10,
        "activity_complete": True,
    }

    effective = ProgressionWorkflow._effective_active_day_stats(
        later_stats,
        state,
        cfg,
    )

    assert state.max_active_days_seen == 30
    assert effective["active_days"] == 30
    assert ProgressionWorkflow._check_eligibility(effective, cfg) == "triager"


def test_active_day_tracking_stores_observed_count_not_configured_threshold():
    cfg = progression_config()

    state = ContributorProgression(
        owner="hiero",
        repo="sdk-js",
        user_id=101,
        highest_announced_role=None,
        max_active_days_seen=0,
    )

    effective = ProgressionWorkflow._effective_active_day_stats(
        {
            "merged_prs": 50,
            "reviews_given": 30,
            "active_days": 35,
            "activity_complete": True,
        },
        state,
        cfg,
    )

    assert state.max_active_days_seen == 35
    assert effective["active_days"] == 35


def test_active_day_tracking_never_reduces_previous_maximum():
    cfg = ProgressionConfig()

    state = ContributorProgression(
        owner="hiero",
        repo="sdk-js",
        user_id=101,
        highest_announced_role=None,
        max_active_days_seen=60,
    )

    effective = ProgressionWorkflow._effective_active_day_stats(
        {
            "merged_prs": 70,
            "reviews_given": 50,
            "active_days": 10,
            "activity_complete": True,
        },
        state,
        cfg,
    )

    assert state.max_active_days_seen == 60
    assert effective["active_days"] == 60


def test_active_day_tracking_rechecks_changed_role_thresholds():
    cfg = ProgressionConfig(
        roles=RoleThresholds(
            triager=RoleRequirements(
                min_merged_prs=50,
                min_reviews=25,
                min_active_days=50,
            ),
            admin=RoleRequirements(
                min_merged_prs=70,
                min_reviews=50,
                min_active_days=75,
            ),
            maintainer=RoleRequirements(
                min_merged_prs=100,
                min_reviews=50,
                min_active_days=100,
            ),
        )
    )

    state = ContributorProgression(
        owner="hiero",
        repo="sdk-js",
        user_id=101,
        highest_announced_role=None,
        max_active_days_seen=60,
    )

    effective = ProgressionWorkflow._effective_active_day_stats(
        {
            "merged_prs": 70,
            "reviews_given": 50,
            "active_days": 10,
            "activity_complete": True,
        },
        state,
        cfg,
    )

    assert effective["active_days"] == 60
    assert ProgressionWorkflow._check_eligibility(effective, cfg) == "triager"


# ---------------------------------------------------------------------------
# Progression state persistence
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_progression_state_creates_state(mock_gh, ctx):
    state = await ProgressionWorkflow._get_progression_state(
        ctx["db"],
        "hiero",
        "sdk-js",
        101,
    )

    assert state.owner == "hiero"
    assert state.repo == "sdk-js"
    assert state.user_id == 101
    assert state.highest_announced_role is None
    assert state.max_active_days_seen == 0


@pytest.mark.asyncio
async def test_get_progression_state_returns_existing_state(mock_gh, ctx):
    first = await ProgressionWorkflow._get_progression_state(
        ctx["db"],
        "hiero",
        "sdk-js",
        101,
    )

    first.highest_announced_role = "triager"
    first.max_active_days_seen = 30
    await ctx["db"].commit()

    second = await ProgressionWorkflow._get_progression_state(
        ctx["db"],
        "hiero",
        "sdk-js",
        101,
    )

    assert second.highest_announced_role == "triager"
    assert second.max_active_days_seen == 30


@pytest.mark.asyncio
async def test_get_progression_state_is_idempotent(mock_gh, ctx):
    first = await ProgressionWorkflow._get_progression_state(
        ctx["db"],
        "hiero",
        "sdk-js",
        101,
    )

    second = await ProgressionWorkflow._get_progression_state(
        ctx["db"],
        "hiero",
        "sdk-js",
        101,
    )

    states = (await ctx["db"].execute(select(ContributorProgression))).scalars().all()

    assert first.user_id == second.user_id
    assert len(states) == 1


# ---------------------------------------------------------------------------
# /check-eligibility report
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_and_report_posts_table(mock_gh, ctx):
    wf = ProgressionWorkflow(mock_gh)

    with patch.object(
        wf,
        "_stored_stats",
        AsyncMock(
            return_value=eligibility_stats(
                merged_prs=10,
                reviews_given=5,
                active_days=4,
            )
        ),
    ):
        await wf.check_and_report(ctx, eligibility_payload())

    mock_gh.post_comment.assert_awaited_once()

    body = all_comments(mock_gh)[0]

    assert "Progression Report" in body
    assert "triager" in body
    assert "admin" in body
    assert "maintainer" in body
    assert "committer" not in body


@pytest.mark.asyncio
async def test_check_and_report_uses_custom_progression_report_template(
    mock_gh,
    ctx,
):
    ctx[
        "config"
    ].messages.progression_report = "CUSTOM PROGRESSION REPORT FOR @{{ login }}"

    wf = ProgressionWorkflow(mock_gh)

    with patch.object(
        wf,
        "_stored_stats",
        AsyncMock(return_value=eligibility_stats()),
    ):
        await wf.check_and_report(ctx, eligibility_payload())

    mock_gh.post_comment.assert_awaited_once()

    assert all_comments(mock_gh)[0] == ("CUSTOM PROGRESSION REPORT FOR @alice")


@pytest.mark.asyncio
async def test_check_and_report_skips_when_progression_disabled(
    mock_gh,
    ctx,
):
    ctx["config"].workflows.progression.enabled = False

    wf = ProgressionWorkflow(mock_gh)
    await wf.check_and_report(ctx, eligibility_payload())

    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_check_and_report_silently_ignored_on_free_tier(
    mock_gh,
    ctx,
):
    ctx["account"] = SimpleNamespace(plan_tier="free")

    wf = ProgressionWorkflow(mock_gh)
    await wf.check_and_report(ctx, eligibility_payload())

    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_check_and_report_requires_numeric_github_user_id(
    mock_gh,
    ctx,
):
    wf = ProgressionWorkflow(mock_gh)

    await wf.check_and_report(
        ctx,
        {
            "issue": {"number": 3},
            "comment": {
                "user": {
                    "login": "alice",
                    "type": "User",
                }
            },
        },
    )

    mock_gh.post_comment.assert_awaited_once()
    assert "unavailable" in all_comments(mock_gh)[0].lower()


@pytest.mark.asyncio
async def test_check_and_report_shows_unavailable_when_backfill_incomplete(
    mock_gh,
    ctx,
):
    wf = ProgressionWorkflow(mock_gh)

    with patch.object(
        wf,
        "_stored_stats",
        AsyncMock(return_value=None),
    ):
        await wf.check_and_report(ctx, eligibility_payload())

    mock_gh.post_comment.assert_awaited_once()
    assert "unavailable" in all_comments(mock_gh)[0].lower()


@pytest.mark.asyncio
async def test_check_and_report_active_days_metric(mock_gh, ctx):
    wf = ProgressionWorkflow(mock_gh)

    with patch.object(
        wf,
        "_stored_stats",
        AsyncMock(
            return_value=eligibility_stats(
                merged_prs=10,
                reviews_given=5,
                active_days=42,
            )
        ),
    ):
        await wf.check_and_report(ctx, eligibility_payload())

    body = all_comments(mock_gh)[0]

    assert "Active days (UTC): **42**" in body


@pytest.mark.asyncio
async def test_check_and_report_does_not_advance_announcement_state(
    mock_gh,
    ctx,
):
    wf = ProgressionWorkflow(mock_gh)

    with patch.object(
        wf,
        "_stored_stats",
        AsyncMock(return_value=eligibility_stats()),
    ):
        await wf.check_and_report(ctx, eligibility_payload())

    state = (await ctx["db"].execute(select(ContributorProgression))).scalars().one()

    assert state.highest_announced_role is None


@pytest.mark.asyncio
async def test_check_and_report_records_workflow_skipped_when_not_eligible(
    mock_gh,
    ctx,
):
    wf = ProgressionWorkflow(mock_gh)

    with patch.object(
        wf,
        "_stored_stats",
        AsyncMock(
            return_value=eligibility_stats(
                merged_prs=0,
                reviews_given=0,
                active_days=0,
            )
        ),
    ):
        await wf.check_and_report(
            ctx,
            eligibility_payload(login="bob"),
        )

    result = await ctx["db"].execute(select(AuditLog))
    entry = result.scalars().one()

    assert entry.action == "workflow.skipped"


# ---------------------------------------------------------------------------
# Full report requirements
# ---------------------------------------------------------------------------


def test_build_full_report_uses_custom_role_requirements():
    cfg = progression_config()

    report = ProgressionWorkflow._build_full_report(
        "alice",
        {
            "merged_prs": 3,
            "reviews_given": 2,
            "active_days": 1,
            "activity_complete": True,
        },
        cfg,
    )

    assert "| **triager** | ✅ Eligible | Meets all requirements! |" in report
    assert "| **admin** | ⏳ Not yet |" in report
    assert "| **maintainer** | ⏳ Not yet |" in report
    assert "Manual assignment" not in report


def test_build_full_report_marks_activity_unavailable():
    report = ProgressionWorkflow._build_full_report(
        "alice",
        {
            "merged_prs": 50,
            "reviews_given": 25,
            "partial": False,
        },
        ProgressionConfig(),
    )

    assert "Active days (UTC): **Unavailable**" in report
    assert "active-day history unavailable" in report


# ---------------------------------------------------------------------------
# Stored contribution statistics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_find_progression_stats_from_stored_contributions(
    mock_gh,
    ctx,
):
    from app.workflows.counters import record_merge, record_review

    db = ctx["db"]

    account = Account(
        github_installation_id=42,
        github_account_id=23,
        org_login="hiero",
    )

    db.add(account)
    await db.flush()

    db.add(
        AccountRepo(
            account_id=account.id,
            repo_name="sdk-js",
            contribution_backfill_page=0,
            activity_backfill_page=0,
        )
    )

    now = datetime.now(UTC)
    merged_at = now - timedelta(days=2)
    reviewed_at = now - timedelta(days=1)

    for number in (2, 5):
        await record_merge(
            db,
            "hiero",
            "sdk-js",
            number,
            101,
            merged_at,
        )

    await record_review(
        db,
        "hiero",
        "sdk-js",
        9,
        101,
        reviewed_at,
    )

    await db.commit()

    ctx.update(
        account=account,
        new_contribution=True,
    )

    stats = await ProgressionWorkflow(mock_gh)._stored_stats(
        ctx,
        {"id": 101, "login": "alice-renamed"},
    )

    assert stats is not None
    assert stats["merged_prs"] == 2
    assert stats["reviews_given"] == 1
    assert stats["active_days"] == 2
    assert stats["activity_complete"] is True
    assert stats["partial"] is False
    assert stats["source"] == "stored"


@pytest.mark.asyncio
async def test_stored_stats_requires_complete_contribution_backfill(
    mock_gh,
    ctx,
):
    db = ctx["db"]

    account = Account(
        github_installation_id=42,
        github_account_id=23,
        org_login="hiero",
    )

    db.add(account)
    await db.flush()

    db.add(
        AccountRepo(
            account_id=account.id,
            repo_name="sdk-js",
            contribution_backfill_page=1,
            activity_backfill_page=0,
        )
    )

    await db.commit()

    ctx["account"] = account

    stats = await ProgressionWorkflow(mock_gh)._stored_stats(
        ctx,
        {"id": 101, "login": "alice"},
    )

    assert stats is None


@pytest.mark.asyncio
async def test_stored_stats_requires_complete_activity_backfill(
    mock_gh,
    ctx,
):
    from app.workflows.counters import record_merge

    db = ctx["db"]

    account = Account(
        github_installation_id=42,
        github_account_id=23,
        org_login="hiero",
    )

    db.add(account)
    await db.flush()

    db.add(
        AccountRepo(
            account_id=account.id,
            repo_name="sdk-js",
            contribution_backfill_page=0,
            activity_backfill_page=1,
        )
    )

    await record_merge(
        db,
        "hiero",
        "sdk-js",
        2,
        101,
        datetime.now(UTC),
    )

    await db.commit()

    ctx["account"] = account

    stats = await ProgressionWorkflow(mock_gh)._stored_stats(
        ctx,
        {"id": 101, "login": "alice"},
    )

    assert stats is None


@pytest.mark.asyncio
async def test_stored_stats_requires_account_id(mock_gh, ctx):
    ctx["account"] = SimpleNamespace(plan_tier="premium")

    stats = await ProgressionWorkflow(mock_gh)._stored_stats(
        ctx,
        {"id": 101, "login": "alice"},
    )

    assert stats is None


@pytest.mark.asyncio
async def test_stored_stats_uses_rolling_365_day_activity_window(
    mock_gh,
    ctx,
):
    from app.workflows.counters import record_activity_day

    db = ctx["db"]

    account = Account(
        github_installation_id=42,
        github_account_id=23,
        org_login="hiero",
    )

    db.add(account)
    await db.flush()

    db.add(
        AccountRepo(
            account_id=account.id,
            repo_name="sdk-js",
            contribution_backfill_page=0,
            activity_backfill_page=0,
        )
    )

    now = datetime.now(UTC)

    await record_activity_day(
        db,
        "hiero",
        "sdk-js",
        101,
        now - timedelta(days=10),
    )

    await record_activity_day(
        db,
        "hiero",
        "sdk-js",
        101,
        now - timedelta(days=400),
    )

    await db.commit()
    ctx["account"] = account

    stats = await ProgressionWorkflow(mock_gh)._stored_stats(
        ctx,
        {"id": 101, "login": "alice"},
    )

    assert stats is not None
    assert stats["active_days"] == 1


# ---------------------------------------------------------------------------
# Concurrent announcement handling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_merges_queue_a_single_eligibility_notice(
    mock_gh,
    base_config,
    tmp_path,
):
    import asyncio

    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from app.db.database import Base

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'progression.db'}"
    )

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    stats = eligibility_stats()

    async def merge(pr_number):
        async with factory() as session:
            ctx = {
                "owner": "hiero",
                "repo": "sdk-js",
                "installation_id": 42,
                "config": base_config,
                "db": session,
            }

            wf = ProgressionWorkflow(mock_gh)

            with patch.object(
                wf,
                "_stored_stats",
                AsyncMock(return_value=stats),
            ):
                await wf.handle_merged_pr(
                    ctx,
                    merged_pr_payload(pr_number=pr_number),
                )

                await session.commit()

    try:
        await asyncio.gather(
            merge(5),
            merge(6),
        )

        async with factory() as session:
            result = await session.execute(
                select(ProgressionNotification).where(
                    ProgressionNotification.owner == "hiero",
                    ProgressionNotification.repo == "sdk-js",
                    ProgressionNotification.user_id == 101,
                    ProgressionNotification.role == "triager",
                )
            )
            notices = list(result.scalars().all())

            state = (
                await session.execute(
                    select(ContributorProgression).where(
                        ContributorProgression.owner == "hiero",
                        ContributorProgression.repo == "sdk-js",
                        ContributorProgression.user_id == 101,
                    )
                )
            ).scalar_one()

            assert len(notices) == 1
            assert notices[0].status == "pending"
            assert state.highest_announced_role == "triager"

        mock_gh.post_comment.assert_not_awaited()

    finally:
        await engine.dispose()
