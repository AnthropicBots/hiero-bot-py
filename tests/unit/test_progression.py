# tests/unit/test_progression.py

import types
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from app.workflows.progression import (
    MAX_REVIEW_PAGES_PER_PR,
    MAX_REVIEWED_PRS_INSPECTED,
    ProgressionWorkflow,
    _months_since,
    _parse_ts,
    clear_stats_cache,
)


@pytest.fixture(autouse=True)
def _isolate_progression(mock_gh):
    # Stats are cached per (repo, login) at module level; start each test cold.
    clear_stats_cache()
    # The shared fixture grants write access, which now means "already a
    # committer". Progression tests default to an ordinary contributor.
    mock_gh.get_collaborator_role = AsyncMock(return_value="read")
    yield
    clear_stats_cache()


def merged_pr_payload(login="alice", pr_number=5):
    return {
        "pull_request": {
            "number": pr_number,
            "user": {"login": login},
            "merged_at": "2025-01-10T12:00:00Z",
        }
    }


def all_comments(mock_gh):
    """Return list of all post_comment bodies."""
    return [c[0][3] for c in mock_gh.post_comment.call_args_list]


@pytest.mark.asyncio
async def test_recommends_issues_after_merge(mock_gh, ctx):
    stats = {"merged_prs": 3, "reviews_given": 2, "months_active": 1, "login": "alice"}
    mock_gh.list_issues = AsyncMock(return_value=[
        {"number": 10, "title": "Fix X",
         "html_url": "https://github.com/hiero/sdk/issues/10",
         "assignees": [], "pull_request": None},
    ])
    wf = ProgressionWorkflow(mock_gh)
    with patch.object(wf, "_collect_stats", AsyncMock(return_value=stats)):
        await wf.handle_merged_pr(ctx, merged_pr_payload())
    assert any("suggested next issues" in c for c in all_comments(mock_gh))


@pytest.mark.asyncio
async def test_skips_when_not_merged(mock_gh, ctx):
    wf = ProgressionWorkflow(mock_gh)
    await wf.handle_merged_pr(ctx, {
        "pull_request": {"number": 1, "user": {"login": "alice"}, "merged_at": None}
    })
    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_skips_when_disabled(mock_gh, ctx):
    ctx["config"].workflows.progression.enabled = False
    wf = ProgressionWorkflow(mock_gh)
    await wf.handle_merged_pr(ctx, merged_pr_payload())
    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_check_and_report_posts_table(mock_gh, ctx):
    stats = {
        "merged_prs": 10,
        "reviews_given": 5,
        "active_days": 4,
        "activity_complete": True,
        "months_active": 4,
        "login": "alice",
    }
    wf = ProgressionWorkflow(mock_gh)
    payload = {"issue": {"number": 3}, "comment": {"user": {"login": "alice"}}}
    with patch.object(wf, "_collect_stats", AsyncMock(return_value=stats)):
        await wf.check_and_report(ctx, payload)

    mock_gh.post_comment.assert_awaited_once()
    body = mock_gh.post_comment.call_args[0][3]
    assert "Progression Report" in body
    assert "triager" in body
    assert "committer" in body


@pytest.mark.asyncio
async def test_check_and_report_uses_custom_progression_report_template(
    mock_gh, ctx
):
    custom_template = "CUSTOM PROGRESSION REPORT FOR @{{ login }}"
    ctx["config"].messages.progression_report = custom_template

    stats = {
        "merged_prs": 10,
        "reviews_given": 5,
        "active_days": 4,
        "activity_complete": True,
        "months_active": 4,
        "login": "alice",
    }
    wf = ProgressionWorkflow(mock_gh)
    payload = {
        "issue": {"number": 3},
        "comment": {"user": {"login": "alice"}},
    }

    with patch.object(wf, "_collect_stats", AsyncMock(return_value=stats)):
        await wf.check_and_report(ctx, payload)

    mock_gh.post_comment.assert_awaited_once()
    body = mock_gh.post_comment.call_args[0][3]

    assert body == "CUSTOM PROGRESSION REPORT FOR @alice"


@pytest.mark.asyncio
async def test_check_and_report_skips_when_progression_disabled(mock_gh, ctx):
    ctx["config"].workflows.progression.enabled = False

    wf = ProgressionWorkflow(mock_gh)
    payload = {
        "issue": {"number": 3},
        "comment": {"user": {"login": "alice"}},
    }

    await wf.check_and_report(ctx, payload)

    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_check_and_report_records_role_suggested_when_eligible(mock_gh, ctx):
    """Issue #92 — /check-eligibility must only log contributor.role_suggested
    when the contributor is actually eligible for a role."""
    from sqlalchemy import select

    from app.db.models import AuditLog

    stats = {
        "merged_prs": 10,
        "reviews_given": 5,
        "active_days": 1,
        "activity_complete": True,
        "login": "alice",
    }
    wf = ProgressionWorkflow(mock_gh)
    payload = {"issue": {"number": 3}, "comment": {"user": {"login": "alice"}}}
    with patch.object(wf, "_collect_stats", AsyncMock(return_value=stats)):
        await wf.check_and_report(ctx, payload)

    result = await ctx["db"].execute(select(AuditLog))
    entry = result.scalars().one()
    assert entry.action == "contributor.role_suggested"


@pytest.mark.asyncio
async def test_check_and_report_records_workflow_skipped_when_not_eligible(mock_gh, ctx):
    """A contributor nowhere near eligible must not be logged as
    contributor.role_suggested — that was the bug in issue #92."""
    from sqlalchemy import select

    from app.db.models import AuditLog

    stats = {"merged_prs": 0, "reviews_given": 0, "months_active": 0, "login": "bob"}
    wf = ProgressionWorkflow(mock_gh)
    payload = {"issue": {"number": 4}, "comment": {"user": {"login": "bob"}}}
    with patch.object(wf, "_collect_stats", AsyncMock(return_value=stats)):
        await wf.check_and_report(ctx, payload)

    result = await ctx["db"].execute(select(AuditLog))
    entry = result.scalars().one()
    assert entry.action == "workflow.skipped"


@pytest.mark.asyncio
async def test_check_and_report_silently_ignored_on_free_tier(mock_gh, ctx):
    ctx["account"] = types.SimpleNamespace(plan_tier="free")
    wf = ProgressionWorkflow(mock_gh)
    payload = {"issue": {"number": 5}, "comment": {"user": {"login": "alice"}}}
    await wf.check_and_report(ctx, payload)

    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_check_and_report_active_days_metric(mock_gh, ctx):
    stats = {
        "merged_prs": 10,
        "reviews_given": 5,
        "active_days": 42,
        "activity_complete": True,
        "login": "alice",
    }
    wf = ProgressionWorkflow(mock_gh)
    payload = {"issue": {"number": 6}, "comment": {"user": {"login": "alice"}}}
    with patch.object(wf, "_collect_stats", AsyncMock(return_value=stats)):
        await wf.check_and_report(ctx, payload)

    mock_gh.post_comment.assert_awaited_once()
    body = mock_gh.post_comment.call_args[0][3]
    assert "Active days (UTC): **42**" in body


@pytest.mark.asyncio
async def test_eligible_role_announced_after_merge(mock_gh, ctx):
    stats = {
        "merged_prs": 5,
        "reviews_given": 3,
        "active_days": 1,
        "activity_complete": True,
        "months_active": 3,
        "login": "alice",
    }
    mock_gh.list_issues = AsyncMock(return_value=[])
    wf = ProgressionWorkflow(mock_gh)
    with patch.object(wf, "_collect_stats", AsyncMock(return_value=stats)):
        await wf.handle_merged_pr(ctx, merged_pr_payload())
    assert any("triager" in c for c in all_comments(mock_gh))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("plan_tier", "command_available"),
    [
        ("free", False),
        ("premium", True),
    ],
)
async def test_eligibility_notice_respects_account_tier(
    mock_gh, ctx, plan_tier, command_available
):
    ctx["account"] = types.SimpleNamespace(plan_tier=plan_tier)
    stats = {
        "merged_prs": 5,
        "reviews_given": 3,
        "active_days": 1,
        "activity_complete": True,
        "months_active": 3,
        "login": "alice",
    }
    mock_gh.list_issues = AsyncMock(return_value=[])

    wf = ProgressionWorkflow(mock_gh)
    with patch.object(wf, "_collect_stats", AsyncMock(return_value=stats)):
        await wf.handle_merged_pr(ctx, merged_pr_payload())

    notices = eligibility_notices(mock_gh)
    assert len(notices) == 1
    assert ("/check-eligibility" in notices[0]) is command_available


@pytest.mark.asyncio
async def test_eligibility_notice_uses_custom_template_and_real_stats(
    mock_gh, ctx
):
    ctx["config"].messages.eligibility_notice = (
        "@{{ login }}: {{ role }}; "
        "merged={{ merged_prs }}; reviews={{ reviews }}"
    )
    ctx["account"] = types.SimpleNamespace(plan_tier="premium")

    stats = {
        "merged_prs": 5,
        "reviews_given": 3,
        "active_days": 1,
        "activity_complete": True,
        "months_active": 3,
        "login": "alice",
    }
    mock_gh.list_issues = AsyncMock(return_value=[])

    wf = ProgressionWorkflow(mock_gh)
    with patch.object(wf, "_collect_stats", AsyncMock(return_value=stats)):
        await wf.handle_merged_pr(ctx, merged_pr_payload())

    mock_gh.post_comment.assert_awaited_once()
    body = mock_gh.post_comment.call_args[0][3]

    assert body == "@alice: triager; merged=5; reviews=3"


@pytest.mark.asyncio
async def test_no_issue_recommendations_when_disabled(mock_gh, ctx):
    ctx["config"].workflows.progression.recommend_issues_after_merge = False
    stats = {"merged_prs": 3, "reviews_given": 2, "months_active": 2, "login": "alice"}
    wf = ProgressionWorkflow(mock_gh)
    with patch.object(wf, "_collect_stats", AsyncMock(return_value=stats)):
        await wf.handle_merged_pr(ctx, merged_pr_payload())
    assert not any("suggested next issues" in c for c in all_comments(mock_gh))


def test_check_eligibility_not_eligible():
    from app.config.schema import ProgressionConfig

    cfg = ProgressionConfig()
    assert ProgressionWorkflow._check_eligibility(
        {
            "merged_prs": 1,
            "reviews_given": 0,
            "active_days": 0,
            "activity_complete": True,
        },
        cfg,
    ) is None


def test_check_eligibility_requires_complete_activity_history():
    from app.config.schema import ProgressionConfig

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
    from app.config.schema import ProgressionConfig

    cfg = ProgressionConfig()
    assert ProgressionWorkflow._check_eligibility(
        {
            "merged_prs": 10,
            "reviews_given": 20,
            "active_days": 30,
            "activity_complete": True,
        },
        cfg,
    ) == "triager"


def test_check_eligibility_committer():
    from app.config.schema import ProgressionConfig

    cfg = ProgressionConfig()
    assert ProgressionWorkflow._check_eligibility(
        {
            "merged_prs": 20,
            "reviews_given": 30,
            "active_days": 60,
            "activity_complete": True,
        },
        cfg,
    ) == "committer"


def test_check_eligibility_maintainer():
    from app.config.schema import ProgressionConfig

    cfg = ProgressionConfig()
    assert ProgressionWorkflow._check_eligibility(
        {
            "merged_prs": 100,
            "reviews_given": 150,
            "active_days": 90,
            "activity_complete": True,
        },
        cfg,
    ) == "maintainer"


@pytest.mark.parametrize(
    ("stats", "expected"),
    [
        # Triager: one below each default requirement.
        (
            {
                "merged_prs": 9,
                "reviews_given": 20,
                "active_days": 30,
                "activity_complete": True,
            },
            None,
        ),
        (
            {
                "merged_prs": 10,
                "reviews_given": 19,
                "active_days": 30,
                "activity_complete": True,
            },
            None,
        ),
        (
            {
                "merged_prs": 10,
                "reviews_given": 20,
                "active_days": 29,
                "activity_complete": True,
            },
            None,
        ),
        # Committer: below its threshold, but still eligible as triager.
        (
            {
                "merged_prs": 19,
                "reviews_given": 30,
                "active_days": 60,
                "activity_complete": True,
            },
            "triager",
        ),
        (
            {
                "merged_prs": 20,
                "reviews_given": 29,
                "active_days": 60,
                "activity_complete": True,
            },
            "triager",
        ),
        (
            {
                "merged_prs": 20,
                "reviews_given": 30,
                "active_days": 59,
                "activity_complete": True,
            },
            "triager",
        ),
        # Maintainer: below its threshold, but still eligible as committer.
        (
            {
                "merged_prs": 99,
                "reviews_given": 150,
                "active_days": 90,
                "activity_complete": True,
            },
            "committer",
        ),
        (
            {
                "merged_prs": 100,
                "reviews_given": 149,
                "active_days": 90,
                "activity_complete": True,
            },
            "committer",
        ),
        (
            {
                "merged_prs": 100,
                "reviews_given": 150,
                "active_days": 89,
                "activity_complete": True,
            },
            "committer",
        ),
    ],
)
def test_check_eligibility_below_each_default_threshold(stats, expected):
    from app.config.schema import ProgressionConfig

    assert ProgressionWorkflow._check_eligibility(
        stats,
        ProgressionConfig(),
    ) == expected


def test_check_eligibility_uses_custom_role_requirements():
    from app.config.schema import ProgressionConfig, RoleRequirements

    cfg = ProgressionConfig(
        requirements_for_triager=RoleRequirements(
            min_merged_prs=2,
            min_reviews_given=1,
            min_active_days=1,
        ),
        requirements_for_committer=RoleRequirements(
            min_merged_prs=4,
            min_reviews_given=2,
            min_active_days=2,
        ),
        requirements_for_maintainer=RoleRequirements(
            min_merged_prs=6,
            min_reviews_given=3,
            min_active_days=3,
        ),
    )

    assert ProgressionWorkflow._check_eligibility(
        {
            "merged_prs": 2,
            "reviews_given": 1,
            "active_days": 1,
            "activity_complete": True,
        },
        cfg,
    ) == "triager"

    assert ProgressionWorkflow._check_eligibility(
        {
            "merged_prs": 4,
            "reviews_given": 2,
            "active_days": 2,
            "activity_complete": True,
        },
        cfg,
    ) == "committer"

    assert ProgressionWorkflow._check_eligibility(
        {
            "merged_prs": 6,
            "reviews_given": 3,
            "active_days": 3,
            "activity_complete": True,
        },
        cfg,
    ) == "maintainer"


def test_check_eligibility_supports_legacy_months_active():
    from app.config.schema import ProgressionConfig

    cfg = ProgressionConfig.model_validate(
        {
            "requirements_for_junior_committer": {
                "min_merged_prs": 3,
                "min_reviews_given": 2,
                "min_months_active": 1,
            },
            "requirements_for_committer": {
                "min_merged_prs": 15,
                "min_reviews_given": 10,
                "min_months_active": 6,
            },
            "requirements_for_maintainer": {
                "min_merged_prs": 50,
                "min_reviews_given": 30,
                "min_months_active": 12,
            },
        }
    )

    stats = {
        "merged_prs": 3,
        "reviews_given": 2,
        "months_active": 1,
    }

    assert ProgressionWorkflow._check_eligibility(stats, cfg) == "triager"

    stats["months_active"] = 0
    assert ProgressionWorkflow._check_eligibility(stats, cfg) is None


def test_build_full_report_uses_custom_role_requirements():
    from app.config.schema import ProgressionConfig, RoleRequirements

    cfg = ProgressionConfig(
        requirements_for_triager=RoleRequirements(
            min_merged_prs=2,
            min_reviews_given=1,
            min_active_days=1,
        ),
    )

    report = ProgressionWorkflow._build_full_report(
        "alice",
        {
            "merged_prs": 2,
            "reviews_given": 1,
            "active_days": 1,
            "activity_complete": True,
        },
        cfg,
    )

    assert "| **triager** | ✅ Eligible | Meets all requirements! |" in report
    assert "| **committer** | ⏳ Not yet |" in report
    assert "| **maintainer** | ⏳ Not yet |" in report
    assert "| **admin** | Manual assignment |" in report


# ── Stats collection (#41) ────────────────────────────────────


def iso_days_ago(days):
    return (
        datetime.now(UTC) - timedelta(days=days)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")


def search_result(total, first_closed_at=None):
    items = [{"closed_at": first_closed_at}] if first_closed_at else []
    return {"total_count": total, "items": items}


@pytest.mark.asyncio
async def test_search_stats_use_search_for_candidates(mock_gh):
    mock_gh.search_issues = AsyncMock(
        side_effect=[
            search_result(137, iso_days_ago(400)),
            {"total_count": 2, "items": [{"number": 101}, {"number": 102}]},
        ]
    )
    mock_gh.list_pr_reviews = AsyncMock(
        side_effect=[
            [
                {"user": {"login": "alice"}, "state": "APPROVED"},
                {"user": {"login": "alice"}, "state": "COMMENTED"},
            ],
            [
                {"user": {"login": "alice"}, "state": "APPROVED"},
            ],
        ]
    )

    wf = ProgressionWorkflow(mock_gh)

    stats = await wf._collect_stats("hiero", "sdk-js", "alice", 42)

    assert stats["merged_prs"] == 137
    assert stats["reviews_given"] == 2
    assert stats["months_active"] == 13
    assert stats["source"] == "search"
    assert stats["partial"] is False
    assert mock_gh.list_pr_reviews.await_count == 2


@pytest.mark.asyncio
async def test_search_stats_query_shape(mock_gh):
    mock_gh.search_issues = AsyncMock(
        return_value=search_result(0)
    )
    mock_gh.list_pr_reviews = AsyncMock(return_value=[])

    wf = ProgressionWorkflow(mock_gh)

    await wf._collect_stats("hiero", "sdk-js", "alice", 42)

    queries = [
        call.args[0] for call in mock_gh.search_issues.await_args_list
    ]
    assert queries == [
        "repo:hiero/sdk-js type:pr author:alice is:merged",
        "repo:hiero/sdk-js type:pr reviewed-by:alice",
    ]
    reviewed_call = mock_gh.search_issues.await_args_list[1]
    assert reviewed_call.kwargs["per_page"] == MAX_REVIEWED_PRS_INSPECTED


@pytest.mark.asyncio
async def test_no_merged_prs_means_zero_months(mock_gh):
    mock_gh.search_issues = AsyncMock(return_value=search_result(0))
    wf = ProgressionWorkflow(mock_gh)

    stats = await wf._collect_stats("hiero", "sdk-js", "alice", 42)

    assert stats["merged_prs"] == 0
    assert stats["months_active"] == 0


@pytest.mark.asyncio
async def test_falls_back_to_rest_when_search_fails(mock_gh):
    mock_gh.search_issues = AsyncMock(side_effect=RuntimeError("rate limited"))

    mock_gh.paginate = AsyncMock(
        side_effect=[
            [
                {"number": 1, "user": {"login": "alice"}, "merged_at": iso_days_ago(200)},
                {"number": 2, "user": {"login": "alice"}, "merged_at": iso_days_ago(90)},
                {"number": 3, "user": {"login": "bob"}, "merged_at": iso_days_ago(10)},
                {"number": 4, "user": {"login": "alice"}, "merged_at": None},
            ],
            [
                {"number": 1},
                {"number": 2},
                {"number": 3},
                {"number": 4},
            ],
        ]
    )

    mock_gh.list_pr_reviews = AsyncMock(
        side_effect=[
            [{"user": {"login": "alice"}, "state": "APPROVED"}],
            [{"user": {"login": "bob"}, "state": "APPROVED"}],
            [{"user": {"login": "alice"}, "state": "COMMENTED"}],
            [],
        ]
    )

    wf = ProgressionWorkflow(mock_gh)

    stats = await wf._collect_stats("hiero", "sdk-js", "alice", 42)

    assert stats["source"] == "rest"
    assert stats["merged_prs"] == 2
    assert stats["reviews_given"] == 2
    assert stats["months_active"] == 6


@pytest.mark.asyncio
async def test_rest_fallback_uses_paginated_pr_history(mock_gh):
    """Regression for #41 — contributor PRs outside page one are included."""
    mock_gh.search_issues = AsyncMock(side_effect=RuntimeError("no search"))

    recent_prs = [
        {
            "number": number,
            "user": {"login": "bob"},
            "merged_at": iso_days_ago(10),
        }
        for number in range(1, 101)
    ]
    older_pr = {
        "number": 101,
        "user": {"login": "alice"},
        "merged_at": iso_days_ago(200),
    }

    mock_gh.paginate = AsyncMock(
        side_effect=[
            recent_prs + [older_pr],
            recent_prs + [older_pr],
        ]
    )
    mock_gh.list_pr_reviews = AsyncMock(return_value=[])

    wf = ProgressionWorkflow(mock_gh)

    stats = await wf._collect_stats("hiero", "sdk-js", "alice", 42)

    assert stats["merged_prs"] == 1
    assert stats["months_active"] == 6


@pytest.mark.asyncio
async def test_rest_reviews_count_distinct_prs_including_approval_only(mock_gh):
    """Count each PR once when the contributor submitted one or more reviews."""
    mock_gh.search_issues = AsyncMock(side_effect=RuntimeError("no search"))
    mock_gh.paginate = AsyncMock(
        return_value=[
            {"number": 1, "user": {"login": "bob"}},
            {"number": 2, "user": {"login": "bob"}},
            {"number": 3, "user": {"login": "alice"}},
        ]
    )
    mock_gh.list_pr_reviews = AsyncMock(
        side_effect=[
            [
                {"user": {"login": "alice"}, "state": "APPROVED"},
            ],
            [
                {"user": {"login": "alice"}, "state": "COMMENTED"},
                {"user": {"login": "alice"}, "state": "APPROVED"},
            ],
            [
                {"user": {"login": "bob"}, "state": "APPROVED"},
            ],
        ]
    )

    wf = ProgressionWorkflow(mock_gh)

    stats = await wf._collect_stats("hiero", "sdk-js", "alice", 42)

    assert stats["reviews_given"] == 2
    assert mock_gh.list_pr_reviews.await_count == 3


@pytest.mark.asyncio
async def test_rest_fallback_survives_pr_listing_failure(mock_gh):
    mock_gh.search_issues = AsyncMock(side_effect=RuntimeError("no search"))
    mock_gh.paginate = AsyncMock(side_effect=[RuntimeError("boom"), []])
    wf = ProgressionWorkflow(mock_gh)

    stats = await wf._collect_stats("hiero", "sdk-js", "alice", 42)

    assert stats["merged_prs"] == 0
    assert stats["reviews_given"] == 0


@pytest.mark.asyncio
async def test_rest_fallback_keeps_reviews_found_before_partial_failure(mock_gh):
    mock_gh.search_issues = AsyncMock(side_effect=RuntimeError("no search"))
    mock_gh.paginate = AsyncMock(
        return_value=[
            {"number": 1, "user": {"login": "bob"}},
            {"number": 2, "user": {"login": "bob"}},
        ]
    )
    mock_gh.list_pr_reviews = AsyncMock(
        side_effect=[
            [{"user": {"login": "alice"}, "state": "APPROVED"}],
            RuntimeError("boom"),
        ]
    )

    wf = ProgressionWorkflow(mock_gh)

    stats = await wf._collect_stats("hiero", "sdk-js", "alice", 42)

    assert stats["reviews_given"] == 1
    assert mock_gh.list_pr_reviews.await_count == 2


@pytest.mark.asyncio
async def test_malformed_merge_timestamp_is_ignored(mock_gh):
    mock_gh.search_issues = AsyncMock(side_effect=RuntimeError("no search"))
    mock_gh.paginate = AsyncMock(
        side_effect=[
            [{"user": {"login": "alice"}, "merged_at": "not-a-date"}],
            [],
        ]
    )
    wf = ProgressionWorkflow(mock_gh)

    stats = await wf._collect_stats("hiero", "sdk-js", "alice", 42)

    assert stats["merged_prs"] == 1
    assert stats["months_active"] == 0


# ── Date helpers ──────────────────────────────────────────────


def test_parse_ts_handles_z_suffix():
    assert _parse_ts("2025-01-10T12:00:00Z") is not None


@pytest.mark.parametrize("value", [None, "", "yesterday", "2025-13-45"])
def test_parse_ts_rejects_junk(value):
    assert _parse_ts(value) is None


def test_months_since_counts_whole_months():
    assert _months_since(datetime.now(UTC) - timedelta(days=95)) == 3


def test_months_since_never_negative():
    assert _months_since(datetime.now(UTC) + timedelta(days=5)) == 0


def test_months_since_of_none_is_zero():
    assert _months_since(None) == 0


def test_months_since_assumes_utc_for_naive_datetimes():
    naive = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=60)
    assert _months_since(naive) == 2


# ── Bounded GitHub calls (#122) ───────────────────────────────


@pytest.mark.asyncio
async def test_search_path_bounds_calls_for_a_large_review_history(mock_gh):
    """A reviewer of ~300 PRs used to cost ~300 review fetches."""
    reviewed = [{"number": n} for n in range(1, MAX_REVIEWED_PRS_INSPECTED + 1)]
    mock_gh.search_issues = AsyncMock(
        side_effect=[
            search_result(40, iso_days_ago(400)),
            {"total_count": 300, "items": reviewed},
        ]
    )
    mock_gh.list_pr_reviews = AsyncMock(
        return_value=[{"user": {"login": "alice"}, "state": "APPROVED"}] * 2
    )

    wf = ProgressionWorkflow(mock_gh)
    stats = await wf._collect_stats("hiero", "sdk-js", "alice", 42)

    assert mock_gh.search_issues.await_count == 2
    assert mock_gh.list_pr_reviews.await_count == MAX_REVIEWED_PRS_INSPECTED
    # Each of the 300 distinct PRs counts once, even when a PR has
    # multiple submitted reviews.
    assert stats["reviews_given"] == 300
    assert stats["partial"] is True


@pytest.mark.asyncio
async def test_search_path_counts_unreadable_reviewed_pr_once(mock_gh):
    mock_gh.search_issues = AsyncMock(
        side_effect=[
            search_result(1, iso_days_ago(40)),
            {"total_count": 2, "items": [{"number": 1}, {"number": 2}]},
        ]
    )
    mock_gh.list_pr_reviews = AsyncMock(
        side_effect=[
            [{"user": {"login": "alice"}, "state": "APPROVED"}] * 3,
            RuntimeError("boom"),
        ]
    )

    wf = ProgressionWorkflow(mock_gh)
    stats = await wf._collect_stats("hiero", "sdk-js", "alice", 42)

    assert stats["source"] == "search"
    assert stats["reviews_given"] == 2
    # The unreadable PR is included in the search candidate count, but
    # the result is flagged as incomplete because its reviews were not inspected.
    assert stats["partial"] is True


@pytest.mark.asyncio
async def test_rest_fallback_is_bounded_on_a_large_history(mock_gh):
    """The REST fallback on a 2,000-PR repo used to cost ~2,000 calls."""
    from app.workflows.progression import MAX_REST_PR_PAGES

    mock_gh.search_issues = AsyncMock(side_effect=RuntimeError("rate limited"))
    history = [
        {"number": n, "user": {"login": "bob"}, "merged_at": iso_days_ago(10)}
        for n in range(1, 2001)
    ]

    async def paginate(path, inst, *, params=None, per_page=100, max_pages=50, **_):
        return history[: per_page * max_pages]

    mock_gh.paginate = AsyncMock(side_effect=paginate)
    mock_gh.list_pr_reviews = AsyncMock(return_value=[])

    wf = ProgressionWorkflow(mock_gh)
    stats = await wf._collect_stats("hiero", "sdk-js", "alice", 42)

    for call in mock_gh.paginate.await_args_list:
        assert call.kwargs["max_pages"] <= MAX_REST_PR_PAGES
    assert mock_gh.list_pr_reviews.await_count <= MAX_REVIEWED_PRS_INSPECTED
    assert stats["source"] == "rest"
    assert stats["partial"] is True


@pytest.mark.asyncio
async def test_repeated_check_eligibility_uses_cached_stats(mock_gh, ctx):
    mock_gh.search_issues = AsyncMock(
        side_effect=[
            search_result(3, iso_days_ago(60)),
            {"total_count": 1, "items": [{"number": 7}]},
        ]
    )
    mock_gh.list_pr_reviews = AsyncMock(
        return_value=[{"user": {"login": "alice"}, "state": "APPROVED"}]
    )
    payload = {"issue": {"number": 3}, "comment": {"user": {"login": "alice"}}}

    wf = ProgressionWorkflow(mock_gh)
    await wf.check_and_report(ctx, payload)
    await ProgressionWorkflow(mock_gh).check_and_report(ctx, payload)

    assert mock_gh.search_issues.await_count == 2
    assert mock_gh.list_pr_reviews.await_count == 1
    assert mock_gh.post_comment.await_count == 2


@pytest.mark.asyncio
async def test_merge_does_not_reuse_cached_stats(mock_gh, ctx):
    """Cached counts would repeat or miss milestones on back-to-back merges."""
    wf = ProgressionWorkflow(mock_gh)
    collect = AsyncMock(return_value={
        "merged_prs": 2, "reviews_given": 0, "months_active": 0, "login": "alice",
    })
    with patch.object(wf, "_collect_stats", collect):
        await wf.handle_merged_pr(ctx, merged_pr_payload())
    assert collect.await_args.kwargs["use_cache"] is False


def test_partial_stats_are_flagged_in_report():
    from app.config.schema import ProgressionConfig

    stats = {"merged_prs": 1, "reviews_given": 400, "months_active": 2, "partial": True}
    report = ProgressionWorkflow._build_full_report("alice", stats, ProgressionConfig())
    assert "lower bound" in report


# ── Bot authors and repeated notices (#122) ───────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("user", [
    {"login": "dependabot[bot]", "type": "Bot"},
    {"login": "dependabot[bot]"},
    {"login": "some-app", "type": "Bot"},
])
async def test_bot_authored_merge_gets_no_comment_or_snapshot(mock_gh, ctx, user):
    from sqlalchemy import select

    from app.db.models import AuditLog, ContributorSnapshot

    payload = merged_pr_payload()
    payload["pull_request"]["user"] = user
    wf = ProgressionWorkflow(mock_gh)
    collect = AsyncMock()
    with patch.object(wf, "_collect_stats", collect):
        await wf.handle_merged_pr(ctx, payload)

    collect.assert_not_awaited()
    mock_gh.post_comment.assert_not_awaited()
    db = ctx["db"]
    assert (await db.execute(select(ContributorSnapshot))).scalars().all() == []
    assert (await db.execute(select(AuditLog))).scalars().all() == []


def eligibility_notices(mock_gh):
    return [c for c in all_comments(mock_gh) if "may now be eligible" in c]


@pytest.mark.asyncio
async def test_second_qualifying_merge_does_not_repeat_notice(mock_gh, ctx):
    stats = {
        "merged_prs": 5,
        "reviews_given": 3,
        "active_days": 1,
        "activity_complete": True,
        "months_active": 3,
        "login": "alice",
    }
    wf = ProgressionWorkflow(mock_gh)
    with patch.object(wf, "_collect_stats", AsyncMock(return_value=stats)):
        await wf.handle_merged_pr(ctx, merged_pr_payload(pr_number=5))
        await wf.handle_merged_pr(ctx, merged_pr_payload(pr_number=6))

    assert len(eligibility_notices(mock_gh)) == 1


@pytest.mark.asyncio
async def test_next_role_is_still_announced_after_an_earlier_one(mock_gh, ctx):
    wf = ProgressionWorkflow(mock_gh)

    triager = {
        "merged_prs": 5,
        "reviews_given": 3,
        "active_days": 1,
        "activity_complete": True,
        "months_active": 3,
        "login": "alice",
    }
    committer = {
        "merged_prs": 20,
        "reviews_given": 12,
        "active_days": 30,
        "activity_complete": True,
        "months_active": 8,
        "login": "alice",
    }

    with patch.object(wf, "_collect_stats", AsyncMock(side_effect=[triager, committer])):
        await wf.handle_merged_pr(ctx, merged_pr_payload(pr_number=5))
        await wf.handle_merged_pr(ctx, merged_pr_payload(pr_number=6))

    notices = eligibility_notices(mock_gh)
    assert len(notices) == 2
    assert "**committer**" in notices[1]


@pytest.mark.asyncio
async def test_notice_deduplicated_against_legacy_audit_entry(mock_gh, ctx):
    """Existing audit entries for the same suggested role prevent duplicate notices."""
    from app.utils import audit

    await audit.record(
        ctx["db"],
        action="contributor.role_suggested",
        owner="hiero",
        repo="sdk-js",
        target_login="alice",
        target_number=1,
        reason="Post-merge check: eligible_for=triager",
        metadata={"merged_prs": 5, "eligible_for": "triager"},
    )
    stats = {
        "merged_prs": 5,
        "reviews_given": 3,
        "active_days": 1,
        "activity_complete": True,
        "months_active": 3,
        "login": "alice",
    }
    wf = ProgressionWorkflow(mock_gh)
    with patch.object(wf, "_collect_stats", AsyncMock(return_value=stats)):
        await wf.handle_merged_pr(ctx, merged_pr_payload())

    assert eligibility_notices(mock_gh) == []


@pytest.mark.asyncio
async def test_notice_deduplicated_against_renamed_junior_committer_audit_entry(
    mock_gh, ctx
):
    """A historical junior-committer suggestion suppresses a triager notice."""
    from app.utils import audit

    await audit.record(
        ctx["db"],
        action="contributor.role_suggested",
        owner="hiero",
        repo="sdk-js",
        target_login="alice",
        target_number=1,
        reason="Post-merge check: eligible_for=junior-committer",
        metadata={
            "merged_prs": 5,
            "eligible_for": "junior-committer",
        },
    )
    stats = {
        "merged_prs": 5,
        "reviews_given": 3,
        "active_days": 1,
        "activity_complete": True,
        "months_active": 3,
        "login": "alice",
    }
    wf = ProgressionWorkflow(mock_gh)
    with patch.object(wf, "_collect_stats", AsyncMock(return_value=stats)):
        await wf.handle_merged_pr(ctx, merged_pr_payload())

    assert eligibility_notices(mock_gh) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("permission, role", [
    ("admin", "admin"),
    ("maintain", "maintainer"),
    ("write", "committer"),
])
async def test_existing_role_holder_is_not_told_they_are_eligible(
    mock_gh, ctx, permission, role
):
    from sqlalchemy import select

    from app.db.models import ContributorSnapshot

    mock_gh.get_collaborator_role = AsyncMock(return_value=permission)
    stats = {"merged_prs": 20, "reviews_given": 12, "months_active": 8, "login": "alice"}
    wf = ProgressionWorkflow(mock_gh)
    with patch.object(wf, "_collect_stats", AsyncMock(return_value=stats)):
        await wf.handle_merged_pr(ctx, merged_pr_payload())

    assert eligibility_notices(mock_gh) == []
    snapshot = (await ctx["db"].execute(select(ContributorSnapshot))).scalars().one()
    assert snapshot.current_role == role
    assert snapshot.eligible_for is None


@pytest.mark.asyncio
async def test_permission_lookup_failure_skips_recognition(mock_gh, ctx):
    from sqlalchemy import select

    from app.db.models import AuditLog, ContributorSnapshot

    mock_gh.get_collaborator_role = AsyncMock(
        side_effect=RuntimeError("404")
    )
    stats = {
        "merged_prs": 5,
        "reviews_given": 3,
        "active_days": 1,
        "activity_complete": True,
        "months_active": 3,
        "login": "alice",
    }
    wf = ProgressionWorkflow(mock_gh)
    with patch.object(wf, "_collect_stats", AsyncMock(return_value=stats)):
        await wf.handle_merged_pr(ctx, merged_pr_payload())

    assert eligibility_notices(mock_gh) == []
    assert not any("5 merged PRs" in comment for comment in all_comments(mock_gh))

    snapshots = (
        await ctx["db"].execute(select(ContributorSnapshot))
    ).scalars().all()
    assert snapshots == []

    audit_rows = (
        await ctx["db"].execute(select(AuditLog))
    ).scalars().all()
    assert len(audit_rows) == 1
    assert audit_rows[0].metadata_json["current_role"] is None


# ── Review feedback on #122 ───────────────────────────────────


@pytest.mark.asyncio
async def test_review_pages_per_pr_are_capped(mock_gh):
    """Each PR's review listing is bounded, not just the number of PRs."""
    mock_gh.search_issues = AsyncMock(
        side_effect=[
            search_result(1, iso_days_ago(40)),
            {"total_count": 1, "items": [{"number": 1}]},
        ]
    )
    mock_gh.list_pr_reviews = AsyncMock(return_value=[])

    wf = ProgressionWorkflow(mock_gh)
    await wf._collect_stats("hiero", "sdk-js", "alice", 42)

    assert mock_gh.list_pr_reviews.await_args.kwargs["max_pages"] == MAX_REVIEW_PAGES_PER_PR


@pytest.mark.asyncio
async def test_pr_with_reviews_past_the_page_cap_marks_stats_partial(mock_gh):
    mock_gh.search_issues = AsyncMock(
        side_effect=[
            search_result(1, iso_days_ago(40)),
            {"total_count": 1, "items": [{"number": 1}]},
        ]
    )
    mock_gh.list_pr_reviews = AsyncMock(
        return_value=[{"user": {"login": "bob"}}] * (MAX_REVIEW_PAGES_PER_PR * 100)
    )

    wf = ProgressionWorkflow(mock_gh)
    stats = await wf._collect_stats("hiero", "sdk-js", "alice", 42)

    assert stats["partial"] is True


@pytest.mark.asyncio
async def test_rest_fallback_marks_partial_when_a_review_fetch_fails(mock_gh):
    mock_gh.search_issues = AsyncMock(side_effect=RuntimeError("no search"))
    mock_gh.paginate = AsyncMock(side_effect=[[], [{"number": 1}, {"number": 2}]])
    mock_gh.list_pr_reviews = AsyncMock(
        side_effect=[
            [{"user": {"login": "alice"}, "state": "APPROVED"}],
            RuntimeError("boom"),
        ]
    )

    wf = ProgressionWorkflow(mock_gh)
    stats = await wf._collect_stats("hiero", "sdk-js", "alice", 42)

    assert stats["reviews_given"] == 1
    assert stats["partial"] is True


@pytest.mark.asyncio
async def test_stats_cache_never_grows_past_its_limit(mock_gh, monkeypatch):
    from app.workflows import progression

    monkeypatch.setattr(progression, "_MAX_STATS_CACHE_ENTRIES", 3)
    mock_gh.search_issues = AsyncMock(return_value=search_result(0))

    wf = ProgressionWorkflow(mock_gh)
    for login in ["alice", "bob", "carol", "dave", "erin"]:
        await wf._collect_stats("hiero", "sdk-js", login, 42)

    # Only the three most recent logins are kept; the oldest were evicted.
    assert [key[2] for key in progression._stats_cache] == ["carol", "dave", "erin"]


@pytest.mark.asyncio
async def test_concurrent_merges_post_a_single_eligibility_notice(
    mock_gh, base_config, tmp_path
):
    """Two merge webhooks for one contributor run at once, each with its own
    DB session, as they would in production."""
    import asyncio

    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from app.db.database import Base

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'bot.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def slow_comment(*args, **kwargs):
        # Give the other webhook a chance to interleave between the audit-log
        # check and the audit-row commit.
        await asyncio.sleep(0.05)

    mock_gh.post_comment = AsyncMock(side_effect=slow_comment)
    stats = {
        "merged_prs": 5,
        "reviews_given": 3,
        "active_days": 1,
        "activity_complete": True,
        "months_active": 3,
        "login": "alice",
    }

    async def merge(pr_number):
        async with factory() as session:
            ctx = {
                "owner": "hiero", "repo": "sdk-js", "installation_id": 42,
                "config": base_config, "db": session,
            }
            wf = ProgressionWorkflow(mock_gh)
            with patch.object(wf, "_collect_stats", AsyncMock(return_value=stats)):
                await wf.handle_merged_pr(ctx, merged_pr_payload(pr_number=pr_number))

    try:
        await asyncio.gather(merge(5), merge(6))
    finally:
        await engine.dispose()

    assert len(eligibility_notices(mock_gh)) == 1


# ── Search indexing lag and login case (#149) ─────────────────


def lagging_search(merged_total, indexed_numbers=(), index_check_error=None):
    """Answer each search query the way GitHub would shortly after a merge."""

    async def search(query, inst, **kwargs):
        if "merged:>=" in query:
            if index_check_error:
                raise index_check_error
            return {"total_count": len(indexed_numbers),
                    "items": [{"number": n} for n in indexed_numbers]}
        if "is:merged" in query:
            return search_result(merged_total, iso_days_ago(90) if merged_total else None)
        return {"total_count": 0, "items": []}  # reviewed-by

    return AsyncMock(side_effect=search)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "indexed_total, indexed_numbers, verify_error, expected_total",
    [(0, [], None, 1), (4, [], None, 5), (5, [5], None, 5), (0, [], RuntimeError("rate limited"), 1)],
)
async def test_progression_stats_account_for_search_index_lag(
    mock_gh, indexed_total, indexed_numbers, verify_error, expected_total,
):
    mock_gh.search_issues = lagging_search(indexed_total, indexed_numbers, verify_error)
    pr = merged_pr_payload(pr_number=5)["pull_request"]

    stats = await ProgressionWorkflow(mock_gh)._collect_stats("hiero", "sdk-js", "alice", 42, merged_pr=pr)

    assert stats["merged_prs"] == expected_total


@pytest.mark.asyncio
async def test_index_check_query_shape(mock_gh):
    mock_gh.search_issues = lagging_search(merged_total=0)
    pr = merged_pr_payload(pr_number=5)["pull_request"]

    wf = ProgressionWorkflow(mock_gh)
    stats = await wf._collect_stats("hiero", "sdk-js", "alice", 42, merged_pr=pr)

    queries = [c.args[0] for c in mock_gh.search_issues.await_args_list]
    assert (
        "repo:hiero/sdk-js type:pr author:alice is:merged merged:>=2025-01-10T12:00:00Z"
        in queries
    )
    assert stats["merged_prs"] == 1


@pytest.mark.asyncio
async def test_check_eligibility_does_not_run_index_check(mock_gh):
    """Only a merge has a just-merged PR to account for."""
    mock_gh.search_issues = lagging_search(merged_total=3)

    wf = ProgressionWorkflow(mock_gh)
    stats = await wf._collect_stats("hiero", "sdk-js", "alice", 42)

    queries = [c.args[0] for c in mock_gh.search_issues.await_args_list]
    assert not any("merged:>=" in q for q in queries)
    assert stats["merged_prs"] == 3


@pytest.mark.asyncio
async def test_already_suggested_matches_login_case_insensitively(mock_gh, ctx):
    from app.utils import audit

    await audit.record(
        ctx["db"],
        action="contributor.role_suggested",
        owner="hiero",
        repo="sdk-js",
        target_login="Alice",
        target_number=1,
        reason="Post-merge check: eligible_for=triager",
        metadata={"eligible_for": "triager"},
    )
    stats = {
        "merged_prs": 5,
        "reviews_given": 3,
        "active_days": 1,
        "activity_complete": True,
        "months_active": 3,
        "login": "alice",
    }
    wf = ProgressionWorkflow(mock_gh)
    with patch.object(wf, "_collect_stats", AsyncMock(return_value=stats)):
        await wf.handle_merged_pr(ctx, merged_pr_payload(login="alice"))

    assert eligibility_notices(mock_gh) == []


@pytest.mark.asyncio
async def test_find_progression_stats_from_stored_contributions(mock_gh, ctx):
    from app.db.models import Account, AccountRepo
    from app.workflows.counters import record_merge, record_review

    db = ctx["db"]
    account = Account(github_installation_id=42, github_account_id=23, org_login="hiero")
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

    merged_at = datetime(2025, 1, 10, 12, tzinfo=UTC)
    reviewed_at = datetime(2025, 1, 11, 12, tzinfo=UTC)

    for number in (2, 5):
        await record_merge(db, "hiero", "sdk-js", number, 101, merged_at)

    await record_review(db, "hiero", "sdk-js", 9, 101, reviewed_at)

    await db.commit()
    ctx.update(account=account, new_contribution=True)
    user = {"id": 101, "login": "alice-renamed"}

    stats = await ProgressionWorkflow(mock_gh)._stored_stats(ctx, user)

    assert stats["merged_prs"] == 2
    assert stats["reviews_given"] == 1
    assert stats["active_days"] == 2
    assert stats["activity_complete"] is True


@pytest.mark.asyncio
async def test_stored_stats_marks_incomplete_activity_history(
    mock_gh, ctx
):
    from app.db.models import Account, AccountRepo
    from app.workflows.counters import record_merge

    db = ctx["db"]
    account = Account(github_installation_id=42, github_account_id=23, org_login="hiero")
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
        datetime(2025, 1, 10, 12, tzinfo=UTC),
    )

    await db.commit()
    ctx.update(account=account, new_contribution=True)

    stats = await ProgressionWorkflow(mock_gh)._stored_stats(
        ctx, {"id": 101, "login": "alice"}
    )

    assert stats["merged_prs"] == 1
    assert stats["activity_complete"] is False
    assert "active_days" not in stats


@pytest.mark.asyncio
@pytest.mark.parametrize("permission, role, can_progress", [
    ("triage", "triager", True),
    ("write", "committer", False),
    ("maintain", "maintainer", False),
    ("admin", "admin", False),
])
async def test_check_eligibility_reports_current_role(
    mock_gh, ctx, permission, role, can_progress
):
    from sqlalchemy import select

    from app.db.models import AuditLog

    mock_gh.get_collaborator_role.return_value = permission
    wf = ProgressionWorkflow(mock_gh)
    stats = {
        "merged_prs": 20,
        "reviews_given": 12,
        "active_days": 30,
        "activity_complete": True,
    }
    payload = {"issue": {"number": 3}, "comment": {"user": {"login": "alice"}}}
    with patch.object(wf, "_collect_stats", AsyncMock(return_value=stats)):
        await wf.check_and_report(ctx, payload)

    mock_gh.get_collaborator_role.assert_awaited_once_with("hiero", "sdk-js", "alice", 42)
    report = all_comments(mock_gh)[0]
    assert f"**Current repository role:** {role}\n" in report
    assert ("| **committer** | ✅ Eligible" in report) is can_progress
    audit_row = (await ctx["db"].execute(select(AuditLog))).scalars().one()
    assert (audit_row.action == "contributor.role_suggested") is can_progress


@pytest.mark.asyncio
async def test_check_eligibility_reports_unavailable_when_role_lookup_fails(mock_gh, ctx):
    mock_gh.get_collaborator_role.side_effect = RuntimeError("GitHub temporarily unavailable")
    workflow = ProgressionWorkflow(mock_gh)
    payload = {"issue": {"number": 3}, "comment": {"user": {"login": "alice"}}}
    with patch.object(workflow, "_collect_stats", AsyncMock()) as fallback:
        await workflow.check_and_report(ctx, payload)
    fallback.assert_not_awaited()
    assert "temporarily unavailable" in all_comments(mock_gh)[0]
    assert "Eligible" not in all_comments(mock_gh)[0]
