from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from app.db.models import AuditLog
from app.workflows.pullrequest import QUALITY_MARKER, PullRequestWorkflow


def make_pr():
    return {
        "number": 1,
        "title": "Fix duplicate comments",
        "body": "Closes #44",
        "user": {"login": "alice"},
        "head": {
            "sha": "abc123",
            "ref": "fix/pr-synchronize-duplicate-comments",
        },
        "changed_files": 1,
        "draft": False,
    }


def make_payload():
    return {"pull_request": make_pr()}


@pytest.mark.asyncio
async def test_opened_then_synchronize_skips_duplicate_reviews(
    mock_gh,
    ctx,
):
    cfg = ctx["config"].workflows.pull_request

    cfg.ai_review.enabled = True
    cfg.reviewer_recommendation = True

    mock_gh.list_pr_files = AsyncMock(
        return_value=[
            {
                "filename": "app/example.py",
                "patch": "+print('test')",
            }
        ]
    )

    wf = PullRequestWorkflow(mock_gh)

    wf._run_ai_review = AsyncMock()
    wf._recommend_reviewers = AsyncMock()

    original_quality_checks = wf._run_quality_checks
    wf._run_quality_checks = AsyncMock(
        wraps=original_quality_checks
    )

    payload = make_payload()

    await wf.handle_pr_opened(
        ctx,
        payload,
        "opened",
    )

    await wf.handle_pr_opened(
        ctx,
        payload,
        "synchronize",
    )

    assert wf._run_quality_checks.await_count == 2

    wf._run_ai_review.assert_awaited_once_with(
        ctx,
        payload["pull_request"],
    )

    wf._recommend_reviewers.assert_awaited_once_with(
        ctx,
        payload["pull_request"],
    )

@pytest.mark.asyncio
async def test_opened_then_synchronize_updates_existing_quality_report(
    mock_gh, ctx, monkeypatch,
):
    monkeypatch.setattr("app.utils.settings.settings.github_app_id", "12345")
    cfg = ctx["config"].workflows.pull_request

    cfg.ai_review.enabled = False
    cfg.reviewer_recommendation = False

    mock_gh.list_pr_files = AsyncMock(
        return_value=[
            {
                "filename": "app/example.py",
                "patch": "+print('test')",
            }
        ]
    )

    wf = PullRequestWorkflow(mock_gh)

    payload = make_payload()

    # First run: no existing Quality Gate comment.
    mock_gh.list_issue_comments = AsyncMock(return_value=[])

    await wf.handle_pr_opened(
        ctx,
        payload,
        "opened",
    )

    mock_gh.post_comment.assert_awaited_once()

    # A legacy report may coexist with other bots quoting a marker.
    mock_gh.list_issue_comments.return_value = [
        {
            "id": 9, "user": {"type": "Bot"},
            "performed_via_github_app": {"id": 999},
            "body": f"Quoted report\n\n{QUALITY_MARKER}",
        },
        {"id": 10, "user": {"type": "Bot"}, "body": QUALITY_MARKER},
        {
            "id": 11, "user": {"type": "Bot"},
            "performed_via_github_app": {"id": 12345},
            "body": f"Quoted: {QUALITY_MARKER} in text",
        },
        {
            "id": 12345,
            "user": {"type": "Bot"},
            "performed_via_github_app": {"id": 12345},
            "body": "## 🔍 Quality Gate Report\n\nPrevious report",
        }
    ]

    # Second run: synchronize.
    await wf.handle_pr_opened(
        ctx,
        payload,
        "synchronize",
    )

    # It must update the existing Quality Gate comment.
    mock_gh.update_comment.assert_awaited_once()

    updated_comment = mock_gh.update_comment.await_args
    assert updated_comment.args[2] == 12345
    assert updated_comment.args[3].startswith("## 🔍 Quality Gate Report")
    assert updated_comment.args[3].endswith(QUALITY_MARKER)

    # It must NOT create another Quality Gate comment.
    assert mock_gh.post_comment.await_count == 1

@pytest.mark.asyncio
async def test_quality_report_ignores_unrelated_comment(mock_gh, ctx):
    cfg = ctx["config"].workflows.pull_request
    cfg.ai_review.enabled = False
    cfg.reviewer_recommendation = False

    mock_gh.list_pr_files = AsyncMock(
        return_value=[
            {
                "filename": "app/example.py",
                "patch": "+print('test')",
            }
        ]
    )

    mock_gh.list_issue_comments.return_value = [
        {
            "id": 999,
            "body": "Someone mentioned the Quality Gate Report here.",
        }
    ]

    wf = PullRequestWorkflow(mock_gh)

    await wf.handle_pr_opened(
        ctx,
        make_payload(),
        "synchronize",
    )

    mock_gh.update_comment.assert_not_awaited()
    mock_gh.post_comment.assert_awaited_once()

@pytest.mark.asyncio
async def test_require_tests_detects_test_file_from_second_page(mock_gh, ctx):
    cfg = ctx["config"].workflows.pull_request.quality_gates
    cfg.require_linked_issue = False
    cfg.require_tests = True
    cfg.require_dco = False
    cfg.require_gpg_signature = False
    cfg.max_files_changed = None
    cfg.allowed_branch_pattern = None
    cfg.require_changelog_entry = False

    first_page = [{"filename": f"src/file_{i}.py"} for i in range(100)]
    second_page = [{"filename": "tests/test_feature.py"}]

    mock_gh.list_pr_files = AsyncMock(
        return_value=first_page + second_page
    )

    wf = PullRequestWorkflow(mock_gh)

    checks = await wf._run_quality_checks(
        ctx,
        make_pr(),
    )

    tests_check = next(
        check for check in checks if check.name == "Tests"
    )

    assert tests_check.passed is True
    assert tests_check.detail == "Changes include test coverage ✅"


@pytest.mark.asyncio
async def test_require_changelog_detects_entry_from_second_page(mock_gh, ctx):
    cfg = ctx["config"].workflows.pull_request.quality_gates
    cfg.require_linked_issue = False
    cfg.require_tests = False
    cfg.require_dco = False
    cfg.require_gpg_signature = False
    cfg.max_files_changed = None
    cfg.allowed_branch_pattern = None
    cfg.require_changelog_entry = True

    first_page = [{"filename": f"src/file_{i}.py"} for i in range(100)]
    second_page = [{"filename": "CHANGELOG.md"}]

    mock_gh.list_pr_files = AsyncMock(
        return_value=first_page + second_page
    )

    wf = PullRequestWorkflow(mock_gh)

    checks = await wf._run_quality_checks(
        ctx,
        make_pr(),
    )

    changelog_check = next(
        check for check in checks if check.name == "Changelog"
    )

    assert changelog_check.passed is True
    assert changelog_check.detail == "CHANGELOG entry included ✅"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filename, expected",
    [
        # Root-level changelog files
        ("CHANGELOG.md", True),
        ("CHANGES.rst", True),
        ("HISTORY.txt", True),
        ("CHANGELOG", True),

        # Nested changelog files
        ("docs/CHANGELOG.md", True),
        ("packages/foo/CHANGES.md", True),
        ("docs/HISTORY.rst", True),
        ("docs/CHANGELOG", True),

        # Changelog directories containing release notes
        ("changelog/v1.2.0.md", True),
        ("CHANGELOG/2026/entry.md", True),
        ("docs/CHANGELOG/2026/entry.md", True),

        # Invalid or unrelated filenames
        ("docs/CHANGELOGUE.md", False),
        ("docs/CHANGELOG-old.md", False),
        ("docs/CHANGES_BACKUP.md", False),
        ("docs/HISTORY_OLD.txt", False),
        ("docs/CHANGELOG.json", False),
        ("CHANGELOG.md/extra.txt", False),
        ("docs/README.md", False),
        ("src/app.py", False),
    ],
)
async def test_changelog_gate_matches_supported_paths(
    mock_gh,
    ctx,
    filename,
    expected,
):
    cfg = ctx["config"].workflows.pull_request.quality_gates
    cfg.require_linked_issue = False
    cfg.require_tests = False
    cfg.require_dco = False
    cfg.require_gpg_signature = False
    cfg.max_files_changed = None
    cfg.allowed_branch_pattern = None
    cfg.require_changelog_entry = True

    mock_gh.list_pr_files = AsyncMock(
        return_value=[{"filename": filename}]
    )

    wf = PullRequestWorkflow(mock_gh)

    checks = await wf._run_quality_checks(
        ctx,
        make_pr(),
    )

    changelog_check = next(
        check for check in checks if check.name == "Changelog"
    )

    assert changelog_check.passed is expected
    assert changelog_check.detail == (
        "CHANGELOG entry included ✅"
        if expected
        else "Please add a CHANGELOG entry ❌"
    )


# ── Issue #64: stale opposite quality-gate label must be removed ───────────

@pytest.mark.asyncio
async def test_missing_quality_label_preserves_opposite_label_and_audits_evaluation(mock_gh, ctx, db):
    labels = ctx["config"].labels
    labels.quality_failed = "configured quality failure"
    mock_gh.add_label = AsyncMock(return_value=False)

    await PullRequestWorkflow(mock_gh).handle_pr_opened(ctx, make_payload(), "synchronize")

    mock_gh.add_label.assert_awaited_once_with(
        "hiero", "sdk-js", 1, labels.quality_failed, 42, create_if_missing=False,
    )
    mock_gh.remove_label.assert_not_awaited()
    assert (await db.scalars(select(AuditLog.action))).all() == ["pr.quality_evaluated"]


@pytest.mark.asyncio
async def test_fail_to_pass_removes_stale_fail_label(mock_gh, ctx):
    """A PR that fails quality gates on open and then passes on a later push
    must end up with the passing label — the stale failing label
    must be removed."""
    wf = PullRequestWorkflow(mock_gh)

    # First pass: no tests, no DCO status -> gates fail -> failing label
    mock_gh.list_pr_files = AsyncMock(return_value=[
        {"filename": "src/example.py", "patch": "+x"}
    ])
    mock_gh.get_combined_status = AsyncMock(return_value={"statuses": []})

    await wf.handle_pr_opened(ctx, make_payload(), "opened")

    assert mock_gh.add_label.call_args[0][3] == ctx["config"].labels.quality_failed
    mock_gh.remove_label.assert_awaited_with(
        "hiero", "sdk-js", 1, ctx["config"].labels.quality_passed, 42
    )

    mock_gh.add_label.reset_mock()
    mock_gh.remove_label.reset_mock()

    # Second pass: author adds tests and signs off -> gates pass -> passing label
    mock_gh.list_pr_files = AsyncMock(return_value=[
        {"filename": "src/example.py", "patch": "+x"},
        {"filename": "tests/test_example.py", "patch": "+def test_x(): pass"},
    ])
    mock_gh.get_combined_status = AsyncMock(return_value={
        "statuses": [{"context": "DCO", "state": "success"}]
    })

    await wf.handle_pr_opened(ctx, make_payload(), "synchronize")

    assert mock_gh.add_label.call_args[0][3] == ctx["config"].labels.quality_passed
    mock_gh.remove_label.assert_awaited_once_with(
        "hiero", "sdk-js", 1, ctx["config"].labels.quality_failed, 42
    )


@pytest.mark.asyncio
async def test_pass_to_fail_removes_stale_pass_label(mock_gh, ctx):
    """The reverse direction: a regression from passing to failing gates must
    also clear the stale passing label."""
    wf = PullRequestWorkflow(mock_gh)

    mock_gh.list_pr_files = AsyncMock(return_value=[
        {"filename": "src/example.py", "patch": "+x"},
        {"filename": "tests/test_example.py", "patch": "+def test_x(): pass"},
    ])
    mock_gh.get_combined_status = AsyncMock(return_value={
        "statuses": [{"context": "DCO", "state": "success"}]
    })

    await wf.handle_pr_opened(ctx, make_payload(), "opened")
    assert mock_gh.add_label.call_args[0][3] == ctx["config"].labels.quality_passed

    mock_gh.add_label.reset_mock()
    mock_gh.remove_label.reset_mock()

    # A later push removes the test file and drops the DCO status.
    mock_gh.list_pr_files = AsyncMock(return_value=[
        {"filename": "src/example.py", "patch": "+x"}
    ])
    mock_gh.get_combined_status = AsyncMock(return_value={"statuses": []})

    await wf.handle_pr_opened(ctx, make_payload(), "synchronize")

    assert mock_gh.add_label.call_args[0][3] == ctx["config"].labels.quality_failed
    mock_gh.remove_label.assert_awaited_once_with(
        "hiero", "sdk-js", 1, ctx["config"].labels.quality_passed, 42
    )


@pytest.mark.asyncio
async def test_no_label_removal_when_auto_label_disabled(mock_gh, ctx):
    """When auto_label is off, neither add_label nor remove_label should fire."""
    ctx["config"].workflows.pull_request.auto_label = False
    wf = PullRequestWorkflow(mock_gh)

    mock_gh.list_pr_files = AsyncMock(return_value=[])
    mock_gh.get_combined_status = AsyncMock(return_value={"statuses": []})

    await wf.handle_pr_opened(ctx, make_payload(), "opened")

    mock_gh.add_label.assert_not_awaited()
    mock_gh.remove_label.assert_not_awaited()


def _only_the_branch_gate(cfg, pattern):
    cfg.require_linked_issue = False
    cfg.require_tests = False
    cfg.require_dco = False
    cfg.require_gpg_signature = False
    cfg.max_files_changed = None
    cfg.require_changelog_entry = False
    cfg.allowed_branch_pattern = pattern


@pytest.mark.asyncio
async def test_branch_pattern_gate_passes_and_fails_as_expected(mock_gh, ctx):
    _only_the_branch_gate(ctx["config"].workflows.pull_request.quality_gates, "^(feat|fix)/")
    wf = PullRequestWorkflow(mock_gh)

    good = await wf._run_quality_checks(ctx, make_pr())  # branch is "fix/..."
    bad_pr = make_pr()
    bad_pr["head"]["ref"] = "docs/readme"
    bad = await wf._run_quality_checks(ctx, bad_pr)

    assert good[0].name == "Branch Name" and good[0].passed is True
    assert bad[0].name == "Branch Name" and bad[0].passed is False


@pytest.mark.asyncio
async def test_catastrophic_branch_pattern_cannot_stall_the_gate(mock_gh, ctx):
    from time import perf_counter

    _only_the_branch_gate(ctx["config"].workflows.pull_request.quality_gates, r"(a|aa)+$")
    pr = make_pr()
    pr["head"]["ref"] = "a" * 45 + "!"

    started = perf_counter()
    checks = await PullRequestWorkflow(mock_gh)._run_quality_checks(ctx, pr)

    assert perf_counter() - started < 1.0
    assert checks[0].name == "Branch Name" and checks[0].passed is False


# ── AI review failure handling (issue #124) ───────────────────


def _http_status_error(code):
    req = httpx.Request("POST", "https://api.github.com/x")
    resp = httpx.Response(code, request=req)
    return httpx.HTTPStatusError("error", request=req, response=resp)


@pytest.mark.asyncio
async def test_failed_ai_review_posts_notice_without_score_and_audits_failure(
    mock_gh,
    ctx,
):
    mock_gh.list_pr_files = AsyncMock(
        return_value=[{"filename": "app/example.py", "patch": "+x = 1"}]
    )
    mock_gh.create_pr_review_comment = AsyncMock()

    wf = PullRequestWorkflow(mock_gh)
    wf._ai.review = AsyncMock(
        return_value={
            "summary": "_AI review unavailable at this time._",
            "verdict": "comment",
            "score": 50,
            "comments": [],
            "failed": True,
        }
    )

    await wf._run_ai_review(ctx, make_pr())

    body = mock_gh.post_comment.await_args.args[3]
    assert "Score:" not in body
    assert "50/100" not in body
    assert "_AI review unavailable at this time._" in body
    mock_gh.create_pr_review_comment.assert_not_awaited()

    rows = (await ctx["db"].execute(select(AuditLog))).scalars().all()
    assert [r.action for r in rows] == ["pr.review_failed"]


@pytest.mark.asyncio
async def test_one_bad_inline_comment_does_not_abort_rest_or_audit(
    mock_gh,
    ctx,
):
    mock_gh.list_pr_files = AsyncMock(
        return_value=[{"filename": "app/example.py", "patch": "+x = 1"}]
    )
    mock_gh.create_pr_review_comment = AsyncMock(
        side_effect=[_http_status_error(422), None]
    )

    wf = PullRequestWorkflow(mock_gh)
    wf._ai.review = AsyncMock(
        return_value={
            "summary": "Looks fine overall.",
            "verdict": "comment",
            "score": 70,
            "comments": [
                {
                    "path": "app/example.py",
                    "line": 9999,
                    "body": "Line outside the diff.",
                    "severity": "info",
                },
                {
                    "path": "app/example.py",
                    "line": 1,
                    "body": "Valid comment.",
                    "severity": "warning",
                },
            ],
            "failed": False,
        }
    )

    await wf._run_ai_review(ctx, make_pr())

    assert mock_gh.create_pr_review_comment.await_count == 2

    rows = (await ctx["db"].execute(select(AuditLog))).scalars().all()
    assert [r.action for r in rows] == ["pr.reviewed"]
    assert rows[0].metadata_json["score"] == 70


@pytest.mark.asyncio
async def test_inline_comment_422_does_not_skip_recommendations_or_commit(
    mock_gh, ctx
):
    cfg = ctx["config"].workflows.pull_request
    cfg.ai_review.enabled = True
    cfg.reviewer_recommendation = True
    mock_gh.list_pr_files = AsyncMock(
        return_value=[{"filename": "app/example.py", "patch": "+x = 1"}]
    )
    mock_gh.create_pr_review_comment = AsyncMock(
        side_effect=[_http_status_error(422), None]
    )

    wf = PullRequestWorkflow(mock_gh)
    wf._ai.review = AsyncMock(
        return_value={
            "summary": "Found two issues.",
            "verdict": "comment",
            "score": 70,
            "comments": [
                {"path": "app/example.py", "line": 9999, "body": "Bad line.", "severity": "info"},
                {"path": "app/example.py", "line": 1, "body": "Valid line.", "severity": "warning"},
            ],
            "failed": False,
        }
    )
    wf._recommend_reviewers = AsyncMock()
    ctx["db"].commit = AsyncMock(wraps=ctx["db"].commit)

    await wf.handle_pr_opened(ctx, make_payload(), "opened")

    assert mock_gh.create_pr_review_comment.await_count == 2
    wf._recommend_reviewers.assert_awaited_once_with(ctx, make_pr())
    ctx["db"].commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_incomplete_ai_response_posts_no_score(mock_gh, ctx):
    from app.ai.reviewer import AIReviewer

    ctx["config"].workflows.pull_request.ai_review.enabled = True
    mock_gh.list_pr_files = AsyncMock(
        return_value=[{"filename": "app/example.py", "patch": "+x = 1"}]
    )
    backend = AsyncMock()
    backend.complete.return_value = "{}"
    wf = PullRequestWorkflow(mock_gh)
    wf._ai = AIReviewer(backend)

    await wf.handle_pr_opened(ctx, make_payload(), "opened")

    bodies = [call.args[3] for call in mock_gh.post_comment.await_args_list]
    assert all("Score:" not in body and "50/100" not in body for body in bodies)
    rows = (await ctx["db"].execute(select(AuditLog))).scalars().all()
    assert "pr.review_failed" in [row.action for row in rows]
    assert "pr.reviewed" not in [row.action for row in rows]


def _disable_all_gates(ctx):
    g = ctx["config"].workflows.pull_request.quality_gates
    g.require_linked_issue = False
    g.require_tests = False
    g.require_dco = False
    g.require_gpg_signature = False
    g.max_files_changed = None
    g.allowed_branch_pattern = None
    g.require_changelog_entry = False
    return g


@pytest.mark.asyncio
async def test_no_gates_enabled_skips_label_and_audit(mock_gh, ctx, monkeypatch):
    _disable_all_gates(ctx)
    recorded = AsyncMock()
    monkeypatch.setattr("app.workflows.pullrequest.audit.record", recorded)

    wf = PullRequestWorkflow(mock_gh)
    await wf.handle_pr_opened(ctx, make_payload(), "opened")

    mock_gh.add_label.assert_not_awaited()
    mock_gh.remove_label.assert_not_awaited()
    mock_gh.post_comment.assert_not_awaited()
    recorded.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filename, expected",
    [
        ("contest_utils.py", False),
        ("src/latest/handler.py", False),
        ("src/contest/app.py", False),
        ("src/attest_test_data.py", False),
        ("test_utils.py", True),
        ("src/test_utils.py", True),
        ("tests/helpers.py", True),
        ("pkg/utils_test.py", True),
        ("web/app.test.ts", True),
        ("web/app.spec.jsx", True),
    ],
)
async def test_test_file_regex_is_anchored(mock_gh, ctx, filename, expected):
    g = _disable_all_gates(ctx)
    g.require_tests = True
    mock_gh.list_pr_files = AsyncMock(return_value=[{"filename": filename}])

    wf = PullRequestWorkflow(mock_gh)
    checks = await wf._run_quality_checks(ctx, make_pr())

    assert next(c for c in checks if c.name == "Tests").passed is expected


def _commit(message, parents=1):
    return {"commit": {"message": message}, "parents": [{}] * parents}


@pytest.mark.asyncio
async def test_dco_passes_when_all_commits_have_signoff_trailer(mock_gh, ctx):
    g = _disable_all_gates(ctx)
    g.require_dco = True
    mock_gh.list_pr_commits = AsyncMock(return_value=[
        _commit("fix: a\n\nSigned-off-by: Alice <alice@example.com>"),
        _commit("fix: b\n\nsigned-off-by: Alice <alice@example.com>"),
        _commit("Merge branch 'main'", parents=2),
    ])

    wf = PullRequestWorkflow(mock_gh)
    checks = await wf._run_quality_checks(ctx, make_pr())

    assert next(c for c in checks if c.name == "DCO Sign-off").passed is True


@pytest.mark.asyncio
async def test_dco_fails_when_a_commit_lacks_signoff_and_no_status(mock_gh, ctx):
    g = _disable_all_gates(ctx)
    g.require_dco = True
    mock_gh.list_pr_commits = AsyncMock(return_value=[
        _commit("fix: a\n\nSigned-off-by: Alice <alice@example.com>"),
        _commit("fix: b"),
    ])
    mock_gh.get_combined_status = AsyncMock(return_value={"statuses": []})

    wf = PullRequestWorkflow(mock_gh)
    checks = await wf._run_quality_checks(ctx, make_pr())

    assert next(c for c in checks if c.name == "DCO Sign-off").passed is False


@pytest.mark.asyncio
async def test_dco_falls_back_to_status_when_trailers_missing(mock_gh, ctx):
    g = _disable_all_gates(ctx)
    g.require_dco = True
    mock_gh.list_pr_commits = AsyncMock(return_value=[_commit("fix: b")])
    mock_gh.get_combined_status = AsyncMock(return_value={
        "statuses": [{"context": "DCO", "state": "success"}]
    })

    wf = PullRequestWorkflow(mock_gh)
    checks = await wf._run_quality_checks(ctx, make_pr())

    assert next(c for c in checks if c.name == "DCO Sign-off").passed is True


@pytest.mark.asyncio
async def test_commits_fetched_once_when_dco_and_gpg_both_enabled(mock_gh, ctx):
    g = _disable_all_gates(ctx)
    g.require_dco = True
    g.require_gpg_signature = True
    mock_gh.list_pr_commits = AsyncMock(return_value=[
        {
            "commit": {
                "message": "fix\n\nSigned-off-by: Alice <alice@example.com>",
                "verification": {"verified": True},
            },
            "parents": [{}],
        }
    ])

    wf = PullRequestWorkflow(mock_gh)
    checks = await wf._run_quality_checks(ctx, make_pr())

    assert mock_gh.list_pr_commits.await_count == 1
    assert next(c for c in checks if c.name == "DCO Sign-off").passed is True
    assert next(c for c in checks if c.name == "GPG Signature").passed is True


@pytest.mark.asyncio
async def test_gpg_signature_fails_when_commits_cannot_be_fetched(mock_gh, ctx):
    g = _disable_all_gates(ctx)
    g.require_gpg_signature = True
    mock_gh.list_pr_commits = AsyncMock(side_effect=Exception("API Error"))

    wf = PullRequestWorkflow(mock_gh)
    checks = await wf._run_quality_checks(ctx, make_pr())

    gpg_check = next(c for c in checks if c.name == "GPG Signature")
    assert gpg_check.passed is False


@pytest.mark.asyncio
async def test_gpg_signature_fails_when_commits_list_empty(mock_gh, ctx):
    g = _disable_all_gates(ctx)
    g.require_gpg_signature = True
    mock_gh.list_pr_commits = AsyncMock(return_value=[])

    wf = PullRequestWorkflow(mock_gh)
    checks = await wf._run_quality_checks(ctx, make_pr())

    gpg_check = next(c for c in checks if c.name == "GPG Signature")
    assert gpg_check.passed is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user_val",
    [
        None,
        {},
        {"login": ""},
    ],
)
async def test_handle_pr_opened_missing_or_ghost_author(
    mock_gh,
    ctx,
    user_val,
):
    ctx["config"].workflows.pull_request.enabled = True

    payload = make_payload()
    payload["pull_request"]["user"] = user_val

    wf = PullRequestWorkflow(mock_gh)
    wf._run_quality_checks = AsyncMock()
    wf._run_ai_review = AsyncMock()
    wf._recommend_reviewers = AsyncMock()

    await wf.handle_pr_opened(ctx, payload)

    wf._run_quality_checks.assert_not_awaited()
    wf._run_ai_review.assert_not_awaited()
    wf._recommend_reviewers.assert_not_awaited()

    mock_gh.list_issue_comments.assert_not_awaited()
    mock_gh.post_comment.assert_not_awaited()
    mock_gh.add_label.assert_not_awaited()
    mock_gh.remove_label.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_pr_opened_missing_user_key(
    mock_gh,
    ctx,
):
    ctx["config"].workflows.pull_request.enabled = True

    payload = make_payload()
    payload["pull_request"].pop("user")

    wf = PullRequestWorkflow(mock_gh)
    wf._run_quality_checks = AsyncMock()
    wf._run_ai_review = AsyncMock()
    wf._recommend_reviewers = AsyncMock()

    await wf.handle_pr_opened(ctx, payload)

    wf._run_quality_checks.assert_not_awaited()
    wf._run_ai_review.assert_not_awaited()
    wf._recommend_reviewers.assert_not_awaited()

    mock_gh.list_issue_comments.assert_not_awaited()
    mock_gh.post_comment.assert_not_awaited()
    mock_gh.add_label.assert_not_awaited()
    mock_gh.remove_label.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user_val",
    [
        None,
        {},
        {"login": ""},
    ],
)
async def test_run_ai_review_handles_missing_author_in_audit(
    mock_gh,
    ctx,
    user_val,
):
    mock_gh.list_pr_files = AsyncMock(
        return_value=[
            {
                "filename": "app/example.py",
                "patch": "+x = 1",
            }
        ]
    )
    mock_gh.create_pr_review_comment = AsyncMock()

    wf = PullRequestWorkflow(mock_gh)
    wf._ai.review = AsyncMock(
        return_value={
            "summary": "_AI review unavailable at this time._",
            "verdict": "comment",
            "score": 50,
            "comments": [],
            "failed": True,
        }
    )

    pr = make_pr()
    pr["user"] = user_val

    await wf._run_ai_review(ctx, pr)

    rows = (
        await ctx["db"].execute(select(AuditLog))
    ).scalars().all()

    assert [row.action for row in rows] == ["pr.review_failed"]
    assert rows[0].target_login == ""


@pytest.mark.asyncio
async def test_custom_quality_report_updates_by_marker_and_renders_failures(mock_gh, ctx, monkeypatch):
    monkeypatch.setattr("app.utils.settings.settings.github_app_id", "12345")
    cfg = ctx["config"].workflows.pull_request
    gates = cfg.quality_gates
    gates.require_linked_issue = gates.require_gpg_signature = gates.require_changelog_entry = True
    gates.max_files_changed = 2
    gates.allowed_branch_pattern = "^feature/"
    messages = ctx["config"].messages
    messages.quality_report = "Results {{ passed_count }}/{{ total_count }}\n{{ checks_table }}"
    messages.quality_linked_issue_failed = "Reference a ticket"
    messages.quality_tests_failed = "Cover the fix"
    messages.quality_dco_failed = "Add signoff"
    messages.quality_gpg_failed = "Verify signature"
    messages.quality_max_files_failed = "Files {{ changed_files }}/{{ max_files_changed }}"
    messages.quality_branch_failed = "{{ branch }} needs {{ allowed_branch_pattern }}"
    messages.quality_changelog_failed = "Document changes"
    mock_gh.list_issue_comments.return_value = []
    mock_gh.list_pr_files.return_value = []
    mock_gh.list_pr_commits.return_value = [{"commit": {"message": "unsigned"}}]
    payload = make_payload()
    payload["pull_request"].update(body="", changed_files=5)
    workflow = PullRequestWorkflow(mock_gh)
    await workflow.handle_pr_opened(ctx, payload, "synchronize")
    body = mock_gh.post_comment.call_args.args[3]
    assert body.startswith("Results 0/7")
    for text in (
        "Reference a ticket", "Cover the fix", "Add signoff", "Verify signature",
        "Files 5/2", "fix/pr-synchronize-duplicate-comments needs ^feature/", "Document changes",
    ):
        assert text in body
    assert body.endswith(QUALITY_MARKER)
    mock_gh.list_issue_comments.return_value = [
        {"id": 11, "user": {"type": "User"}, "body": body},
        {
            "id": 12, "user": {"type": "Bot"}, "body": body,
            "performed_via_github_app": {"id": 12345},
        },
    ]
    messages.quality_dco_failed = "{{ unknown }}"
    await workflow.handle_pr_opened(ctx, payload, "synchronize")
    mock_gh.post_comment.assert_awaited_once()
    mock_gh.update_comment.assert_awaited_once()
    assert mock_gh.update_comment.call_args.args[2] == 12
    updated = mock_gh.update_comment.call_args.args[3]
    assert "https://developercertificate.org/" in updated
    assert updated.count(QUALITY_MARKER) == 1


@pytest.mark.asyncio
async def test_oversized_quality_detail_still_labels_and_recommends(mock_gh, ctx):
    cfg = ctx["config"].workflows.pull_request
    cfg.ai_review.enabled = False
    cfg.reviewer_recommendation = True
    cfg.quality_gates.require_dco = False
    cfg.quality_gates.require_changelog_entry = True
    ctx["config"].messages.quality_tests_failed = "x" * 16_384
    workflow = PullRequestWorkflow(mock_gh)
    workflow._recommend_reviewers = AsyncMock()

    await workflow.handle_pr_opened(ctx, make_payload())

    body = mock_gh.post_comment.call_args.args[3]
    assert "**Tests** | xxx" in body and "… |" in body
    assert "Please add a CHANGELOG entry" in body
    assert body.endswith(QUALITY_MARKER)
    assert mock_gh.add_label.call_args.args[3] == ctx["config"].labels.quality_failed
    workflow._recommend_reviewers.assert_awaited_once()
