# tests/unit/test_pr_health.py

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, text

from app.config.schema import PRHealthConfig
from app.db.models import PRHealthScore
from app.workflows.prhealth import HEALTH_MARKER, PRHealthWorkflow
from app.workflows.pullrequest import PullRequestWorkflow


def make_pr(number=1, author="alice", additions=100, deletions=50, body="Closes #1"):
    return {
        "number": number,
        "title": "feat: add feature",
        "body": body,
        "user": {"login": author},
        "head": {"sha": "abc123", "ref": "feat/thing"},
        "additions": additions,
        "deletions": deletions,
        "draft": False,
    }


def make_payload(pr=None):
    return {"pull_request": pr or make_pr()}


@pytest.mark.asyncio
async def test_missing_health_label_preserves_opposite_label_and_saves_no_applied_label(mock_gh, ctx, db):
    labels = ctx["config"].labels
    labels.health_needs_work = "configured health warning"
    mock_gh.add_label = AsyncMock(return_value=False)

    await PRHealthWorkflow(mock_gh).score_pr(ctx, make_payload())

    mock_gh.add_label.assert_awaited_once_with(
        "hiero", "sdk-js", 1, labels.health_needs_work, 42, create_if_missing=False,
    )
    mock_gh.remove_label.assert_not_awaited()
    assert (await db.scalars(select(PRHealthScore))).one().label_applied is None


@pytest.mark.asyncio
async def test_score_persisted_to_db(mock_gh, ctx):
    mock_gh.list_pr_files = AsyncMock(return_value=[
        {"filename": "src/foo.ts", "patch": "+const x = 1;"},
        {"filename": "tests/foo.test.ts", "patch": "+it('works', () => {});"},
    ])
    mock_gh.get_combined_status = AsyncMock(return_value={
        "statuses": [{"context": "DCO", "state": "success"}]
    })
    mock_gh.list_pr_reviews = AsyncMock(return_value=[
        {"user": {"login": "reviewer1"}, "state": "APPROVED"}
    ])

    wf = PRHealthWorkflow(mock_gh)
    await wf.score_pr(ctx, make_payload())

    result = await ctx["db"].execute(select(PRHealthScore))
    rows = result.scalars().all()
    assert len(rows) == 1
    assert rows[0].pr_number == 1
    assert rows[0].pr_author == "alice"
    assert rows[0].score > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("patterns, files, expected", [
    (["checks/**/*.scenario"], ["checks/payments/card.scenario"], True),
    (["checks/**/*.scenario"], ["tests/test_feature.py"], False),
    ([], ["tests/test_feature.py"], False),
])
async def test_both_workflows_use_shared_test_file_patterns(mock_gh, ctx, db, patterns, files, expected):
    gates = ctx["config"].workflows.pull_request.quality_gates
    gates.require_tests = True
    gates.require_dco = False
    gates.test_file_patterns = patterns
    mock_gh.list_pr_files = AsyncMock(return_value=[{"filename": name} for name in files])

    pr = make_pr()
    checks = await PullRequestWorkflow(mock_gh)._run_quality_checks(ctx, pr)
    assert next(check.passed for check in checks if check.name == "Tests") is expected

    await PRHealthWorkflow(mock_gh).score_pr(ctx, make_payload(pr))
    assert (await db.scalars(select(PRHealthScore))).one().has_tests is expected


@pytest.mark.asyncio
async def test_healthy_label_applied_for_high_score(mock_gh, ctx):
    mock_gh.list_pr_files = AsyncMock(return_value=[
        {"filename": "src/foo.ts", "patch": "+x"},
        {"filename": "tests/foo.test.ts", "patch": "+it()"},
    ])
    mock_gh.get_combined_status = AsyncMock(return_value={
        "statuses": [{"context": "DCO", "state": "success"}]
    })
    mock_gh.list_pr_reviews = AsyncMock(return_value=[
        {"user": {"login": "reviewer1"}, "state": "APPROVED"},
        {"user": {"login": "reviewer2"}, "state": "APPROVED"},
    ])

    wf = PRHealthWorkflow(mock_gh)
    await wf.score_pr(ctx, make_payload(make_pr(body="Closes #10")))
    mock_gh.add_label.assert_awaited()
    label = mock_gh.add_label.call_args[0][3]
    assert "healthy" in label


@pytest.mark.asyncio
async def test_low_score_posts_comment(mock_gh, ctx):
    mock_gh.list_pr_files = AsyncMock(return_value=[
        {"filename": "src/foo.ts", "patch": "+x"}
    ])
    mock_gh.get_combined_status = AsyncMock(return_value={"statuses": []})
    mock_gh.list_pr_reviews = AsyncMock(return_value=[])

    wf = PRHealthWorkflow(mock_gh)
    # PR with no tests, no linked issue, no DCO, short body
    await wf.score_pr(ctx, make_payload(make_pr(body="fix stuff")))
    mock_gh.post_comment.assert_awaited()
    body = mock_gh.post_comment.call_args[0][3]
    assert "Health Score" in body


@pytest.mark.asyncio
async def test_no_comment_above_threshold(mock_gh, ctx):
    mock_gh.list_pr_files = AsyncMock(return_value=[
        {"filename": "src/x.ts", "patch": "+x"},
        {"filename": "tests/x.test.ts", "patch": "+it()"},
    ])
    mock_gh.get_combined_status = AsyncMock(return_value={
        "statuses": [{"context": "DCO", "state": "success"}]
    })
    mock_gh.list_pr_reviews = AsyncMock(return_value=[
        {"user": {"login": "reviewer1"}, "state": "APPROVED"},
        {"user": {"login": "reviewer2"}, "state": "APPROVED"},
    ])

    ctx["config"].workflows.pr_health.comment_below = 0  # never comment
    wf = PRHealthWorkflow(mock_gh)
    await wf.score_pr(ctx, make_payload(make_pr(body="Closes #5")))
    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_needs_work_label_without_comment_between_thresholds(mock_gh, ctx):
    """
    Boundary behavior after decoupling comment and label thresholds: a PR
    scoring between comment_threshold and label_healthy_above gets the
    needs-work label without a comment. Comments follow
    comment_threshold only so operators can quiet them independently.
    """
    files = [
        {"filename": "tests/test_feature.py", "patch": "+def test_case(): pass"}
    ]
    reviews = []
    status = {"statuses": []}

    mock_gh.list_pr_files = AsyncMock(return_value=files)
    mock_gh.get_combined_status = AsyncMock(return_value=status)
    mock_gh.list_pr_reviews = AsyncMock(return_value=reviews)

    wf = PRHealthWorkflow(mock_gh)
    body = (
        "Closes #5\n\nThis PR adds the requested feature and includes "
        "enough detail for reviewers to understand the scope."
    )
    pr = make_pr(body=body)
    cfg = ctx["config"].workflows.pr_health
    cfg.healthy_at_or_above = 80
    await wf.score_pr(ctx, make_payload(pr))

    row = (await ctx["db"].scalars(select(PRHealthScore))).one()
    assert cfg.comment_below <= row.score < cfg.healthy_at_or_above

    label = mock_gh.add_label.call_args[0][3]
    assert label == ctx["config"].labels.health_needs_work
    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_skips_when_disabled(mock_gh, ctx):
    ctx["config"].workflows.pr_health.enabled = False
    wf = PRHealthWorkflow(mock_gh)
    await wf.score_pr(ctx, make_payload())
    mock_gh.list_pr_files.assert_not_awaited()


def test_compute_signals_detects_tests():
    files = [{"filename": "tests/test_foo.py"}]
    pr = {"body": "Closes #1", "additions": 50, "deletions": 20}
    signals = PRHealthWorkflow._compute_signals(pr, files, [], {})
    assert signals["has_tests"] is True
    assert signals["has_linked_issue"] is True


@pytest.mark.parametrize(
    ("reviews", "expected"),
    [
        (["alice:APPROVED", "alice:APPROVED"], 1),
        (["alice:APPROVED", "bob:APPROVED"], 2),
        (["alice:APPROVED", "alice:CHANGES_REQUESTED"], 0),
        (["alice:APPROVED", "alice:COMMENTED"], 1),
        (["alice:CHANGES_REQUESTED", "alice:APPROVED"], 1),
        (["alice:APPROVED", "alice:DISMISSED"], 0),
        (["alice:APPROVED", "bob:APPROVED", "alice:CHANGES_REQUESTED"], 1),
        (["Alice:APPROVED", "alice:APPROVED"], 1),
    ],
)
def test_compute_signals_counts_current_distinct_approvals(reviews, expected):
    review_objects = [
        {"user": {"login": login}, "state": state}
        for login, state in (review.split(":") for review in reviews)
    ]
    signals = PRHealthWorkflow._compute_signals(make_pr(), [], review_objects, {})
    assert signals["review_count"] == expected


@pytest.mark.asyncio
async def test_score_pr_detects_test_file_from_second_page(mock_gh, ctx):
    first_page = [{"filename": f"src/file_{i}.py"} for i in range(100)]
    second_page = [{"filename": "tests/test_feature.py"}]

    mock_gh.list_pr_files = AsyncMock(
        return_value=first_page + second_page
    )
    mock_gh.get_combined_status = AsyncMock(return_value={})
    mock_gh.list_pr_reviews = AsyncMock(return_value=[])

    wf = PRHealthWorkflow(mock_gh)
    await wf.score_pr(ctx, make_payload())

    from sqlalchemy import select

    from app.db.models import PRHealthScore

    result = await ctx["db"].execute(select(PRHealthScore))
    row = result.scalars().one()

    assert row.files_changed == 101
    assert row.has_tests is True


@pytest.mark.parametrize("value,expected", [(True, 100), (False, 0), (None, None)])
def test_compute_score_boundaries(value, expected):
    weights = {name: signal.weight for name, signal in PRHealthConfig().signals}
    assert PRHealthWorkflow._compute_score(dict.fromkeys(weights, value), weights) == expected


def test_compute_score_with_large_relative_weights_does_not_overflow():
    weights = {"tests": 1e308, "dco": 1e308}
    assert PRHealthWorkflow._compute_score({"tests": True, "dco": False}, weights) == 50


@pytest.mark.asyncio
async def test_disabled_signals_reweight_and_hide_comment_rows(mock_gh, ctx, db):
    cfg = ctx["config"].workflows.pr_health
    cfg.signals.tests.enabled = False
    await PRHealthWorkflow(mock_gh).score_pr(ctx, make_payload(), ci_passing=False)

    row = (await db.scalars(select(PRHealthScore))).one()
    assert row.score == pytest.approx(28.6)
    comment = mock_gh.post_comment.call_args.args[3]
    assert "Test coverage" not in comment
    assert "| ❌ | Passing CI |" in comment
    assert "| ✅ | Linked issue |" in comment
    assert "Approvals" not in comment


@pytest.mark.asyncio
@pytest.mark.parametrize(("filenames", "expected", "test_status", "stored"), [
    (["README.md", "docs/install.rst"], 28.6, "N/A (docs-only)", None),
    (["docs/install.rst", "app/setup.py"], 20, "❌", False),
    ([], 20, "❌", False),
])
async def test_docs_only_skip_and_score_renormalization(
    mock_gh, ctx, db, filenames, expected, test_status, stored,
):
    mock_gh.list_pr_files.return_value = [{"filename": name} for name in filenames]
    await PRHealthWorkflow(mock_gh).score_pr(ctx, make_payload(), ci_passing=False)

    row = (await db.scalars(select(PRHealthScore))).one()
    assert row.score == pytest.approx(expected)
    assert row.has_tests is stored
    assert f"| {test_status} | Test coverage |" in mock_gh.post_comment.call_args.args[3]


@pytest.mark.asyncio
async def test_health_test_patterns_override_quality_gate_patterns(mock_gh, ctx, db):
    ctx["config"].workflows.pr_health.signals.tests.test_file_patterns = ["checks/**/*.scenario"]
    mock_gh.list_pr_files.return_value = [{"filename": "checks/payment/card.scenario"}]
    await PRHealthWorkflow(mock_gh).score_pr(ctx, make_payload())
    assert (await db.scalars(select(PRHealthScore))).one().has_tests


@pytest.mark.asyncio
async def test_all_signals_disabled_skips_scoring_without_requests(mock_gh, ctx, db):
    for _, signal in ctx["config"].workflows.pr_health.signals:
        signal.enabled = False
    await PRHealthWorkflow(mock_gh).score_pr(ctx, make_payload())

    mock_gh.list_pr_files.assert_not_called()
    mock_gh.add_label.assert_not_called()
    assert (await db.scalars(select(PRHealthScore))).all() == []


@pytest.mark.asyncio
async def test_no_applicable_signal_skips_score_and_comment(mock_gh, ctx, db):
    cfg = ctx["config"].workflows.pr_health
    cfg.signals.dco.enabled = False
    cfg.signals.linked_issue.enabled = False
    cfg.signals.tests.skip_when_only = ["notes/**"]
    mock_gh.list_pr_files.return_value = [{"filename": "notes/setup.txt"}]
    await PRHealthWorkflow(mock_gh).score_pr(ctx, make_payload())

    mock_gh.add_label.assert_not_called()
    mock_gh.post_comment.assert_not_called()
    assert (await db.scalars(select(PRHealthScore))).all() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("disable_tests", [False, True])
async def test_unscorable_pr_clears_the_old_score_label_and_comment(mock_gh, ctx, db, disable_tests):
    config = ctx["config"].workflows.pr_health
    config.signals.ci_passing.enabled = False
    config.signals.dco.enabled = False
    config.signals.linked_issue.enabled = False
    workflow = PRHealthWorkflow(mock_gh)
    payload = make_payload(make_pr(number=42))

    mock_gh.list_pr_files.return_value = [{"filename": "src/implementation.py"}]
    await workflow.score_pr(ctx, payload)
    old = (await db.scalars(select(PRHealthScore))).one()
    assert old.label_applied is not None
    label = old.label_applied
    comment = mock_gh.post_comment.call_args.args[3]

    mock_gh.list_issue_comments.return_value = [
        {"id": 11, "user": {"type": "User"}, "body": comment},
        {"id": 12, "user": {"type": "Bot"}, "body": comment},
    ]
    mock_gh.get_issue.side_effect = [{"labels": [{"name": label}]}, {"labels": []}]

    async def apply_comment_update(_owner, _repo, comment_id, body, _installation_id):
        for entry in mock_gh.list_issue_comments.return_value:
            if entry["id"] == comment_id:
                entry["body"] = body

    mock_gh.update_comment.side_effect = apply_comment_update
    mock_gh.list_pr_files.return_value = [{"filename": "docs/guide.md"}]
    mock_gh.remove_label.reset_mock()
    mock_gh.post_comment.reset_mock()
    config.signals.tests.enabled = not disable_tests

    await workflow.score_pr(ctx, payload)
    await workflow.score_pr(ctx, payload)

    assert (await db.scalars(select(PRHealthScore))).all() == []
    mock_gh.remove_label.assert_awaited_once_with("hiero", "sdk-js", 42, label, 42)
    mock_gh.update_comment.assert_awaited_once()
    assert mock_gh.update_comment.call_args.args[2] == 12
    assert "PR Health Score: N/A" in mock_gh.update_comment.call_args.args[3]
    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_unscorable_rescore_clears_artifacts_after_scoring_rollback(mock_gh, ctx, db):
    config = ctx["config"].workflows.pr_health
    config.signals.ci_passing.enabled = False
    config.signals.dco.enabled = False
    config.signals.linked_issue.enabled = False
    workflow = PRHealthWorkflow(mock_gh)
    payload = make_payload(make_pr(number=42))
    mock_gh.list_pr_files.return_value = [{"filename": "src/implementation.py"}]

    # Explicitly start the SQLite transaction so releasing the upsert savepoint
    # does not commit the row before the simulated outer commit failure.
    await db.execute(text("BEGIN"))
    with (
        patch.object(db, "commit", side_effect=RuntimeError("score commit failed")),
        pytest.raises(RuntimeError, match="score commit failed"),
    ):
        await workflow.score_pr(ctx, payload)
    await db.rollback()
    assert (await db.scalars(select(PRHealthScore))).all() == []

    applied_label = mock_gh.add_label.call_args.args[3]
    posted_body = mock_gh.post_comment.call_args.args[3]
    assert HEALTH_MARKER in posted_body
    mock_gh.get_issue.side_effect = None
    mock_gh.get_issue.return_value = {
        "labels": [{"name": applied_label.upper()}, {"name": "triage"}],
    }
    mock_gh.list_issue_comments.return_value = [
        {"id": 12, "user": {"type": "Bot"}, "body": posted_body},
    ]
    mock_gh.list_pr_files.return_value = [{"filename": "docs/guide.md"}]
    mock_gh.remove_label.reset_mock()

    await workflow.score_pr(ctx, payload)

    mock_gh.remove_label.assert_awaited_once_with("hiero", "sdk-js", 42, applied_label.upper(), 42)
    mock_gh.update_comment.assert_awaited_once()
    assert mock_gh.update_comment.call_args.args[2] == 12
    assert "PR Health Score: N/A" in mock_gh.update_comment.call_args.args[3]
    mock_gh.post_comment.assert_awaited_once()
    assert (await db.scalars(select(PRHealthScore))).all() == []


@pytest.mark.asyncio
async def test_rescoring_same_pr_updates_the_existing_row_instead_of_inserting(
    mock_gh, ctx
):
    from sqlalchemy import select

    from app.db.models import PRHealthScore

    mock_gh.list_pr_files = AsyncMock(return_value=[
        {"filename": "src/foo.ts", "patch": "+const x = 1;"},
    ])
    mock_gh.get_combined_status = AsyncMock(return_value={"statuses": []})
    mock_gh.list_pr_reviews = AsyncMock(return_value=[])

    wf = PRHealthWorkflow(mock_gh)

    await wf.score_pr(ctx, make_payload(make_pr(number=42, body="")))

    mock_gh.list_pr_files = AsyncMock(return_value=[
        {"filename": "src/foo.ts", "patch": "+const x = 1;"},
        {"filename": "tests/foo.test.ts", "patch": "+it('works', () => {});"},
    ])
    for _ in range(5):
        await wf.score_pr(ctx, make_payload(make_pr(number=42, body="Closes #1")))

    result = await ctx["db"].execute(
        select(PRHealthScore).where(PRHealthScore.pr_number == 42)
    )
    rows = result.scalars().all()

    assert len(rows) == 1
    assert rows[0].has_tests is True
    assert rows[0].has_linked_issue is True


@pytest.mark.asyncio
async def test_different_prs_each_get_their_own_row(mock_gh, ctx):
    from sqlalchemy import select

    from app.db.models import PRHealthScore

    mock_gh.list_pr_files = AsyncMock(return_value=[])
    mock_gh.get_combined_status = AsyncMock(return_value={"statuses": []})
    mock_gh.list_pr_reviews = AsyncMock(return_value=[])

    wf = PRHealthWorkflow(mock_gh)

    await wf.score_pr(ctx, make_payload(make_pr(number=1)))
    await wf.score_pr(ctx, make_payload(make_pr(number=2)))
    await wf.score_pr(ctx, make_payload(make_pr(number=1)))

    result = await ctx["db"].execute(select(PRHealthScore))
    rows = result.scalars().all()

    assert sorted(r.pr_number for r in rows) == [1, 2]


@pytest.mark.asyncio
async def test_upsert_helper_updates_fields_in_place(db):
    from app.workflows.prhealth import PRHealthWorkflow

    await PRHealthWorkflow._upsert_score(
        db, "hiero", "sdk-js", 7,
        {
            "pr_author": "alice", "score": 10.0, "has_tests": False,
            "has_linked_issue": False, "has_description": False,
            "dco_signed": False, "review_count": 0, "files_changed": 1,
            "label_applied": "health: 🔧 needs work",
        },
    )
    await db.commit()

    await PRHealthWorkflow._upsert_score(
        db, "hiero", "sdk-js", 7,
        {
            "pr_author": "alice", "score": 90.0, "has_tests": True,
            "has_linked_issue": True, "has_description": True,
            "dco_signed": True, "review_count": 2, "files_changed": 3,
            "label_applied": "health: 💚 healthy",
        },
    )
    await db.commit()

    from sqlalchemy import select

    from app.db.models import PRHealthScore

    result = await db.execute(
        select(PRHealthScore).where(
            PRHealthScore.owner == "hiero",
            PRHealthScore.repo == "sdk-js",
            PRHealthScore.pr_number == 7,
        )
    )
    rows = result.scalars().all()

    assert len(rows) == 1
    assert rows[0].score == 90.0
    assert rows[0].has_tests is True


# ── Issue #64: stale opposite label must be removed on every swap ──────────

@pytest.mark.asyncio
async def test_needs_work_to_healthy_removes_stale_needs_work_label(mock_gh, ctx):
    """A PR that flips from needs-work to healthy must end up with exactly
    one health label — the stale needs-work label must be removed."""
    low_signal_files = [{"filename": "src/foo.ts", "patch": "+x"}]
    mock_gh.list_pr_files = AsyncMock(return_value=low_signal_files)
    mock_gh.get_combined_status = AsyncMock(return_value={"statuses": []})
    mock_gh.list_pr_reviews = AsyncMock(return_value=[])

    wf = PRHealthWorkflow(mock_gh)
    pr = make_pr(number=99, body="fix stuff")
    await wf.score_pr(ctx, make_payload(pr))

    # First pass should score low and apply the needs-work label.
    assert mock_gh.add_label.call_args[0][3] == ctx["config"].labels.health_needs_work
    mock_gh.remove_label.assert_awaited_with(
        "hiero", "sdk-js", 99, ctx["config"].labels.health_healthy, 42
    )

    mock_gh.add_label.reset_mock()
    mock_gh.remove_label.reset_mock()

    # Second pass: author adds tests, links an issue, gets DCO + approvals —
    # score should now cross the healthy threshold.
    high_signal_files = [
        {"filename": "src/foo.ts", "patch": "+x"},
        {"filename": "tests/foo.test.ts", "patch": "+it('works', () => {})"},
    ]
    mock_gh.list_pr_files = AsyncMock(return_value=high_signal_files)
    mock_gh.get_combined_status = AsyncMock(return_value={
        "statuses": [{"context": "DCO", "state": "success"}]
    })
    mock_gh.list_pr_reviews = AsyncMock(return_value=[
        {"user": {"login": "reviewer1"}, "state": "APPROVED"},
        {"user": {"login": "reviewer2"}, "state": "APPROVED"},
    ])

    pr2 = make_pr(number=99, body="Closes #10 " + "x" * 50)
    await wf.score_pr(ctx, make_payload(pr2))

    assert mock_gh.add_label.call_args[0][3] == ctx["config"].labels.health_healthy
    # The stale "needs work" label from the first pass must be removed.
    mock_gh.remove_label.assert_awaited_once_with(
        "hiero", "sdk-js", 99, ctx["config"].labels.health_needs_work, 42
    )


@pytest.mark.asyncio
async def test_healthy_to_needs_work_removes_stale_healthy_label(mock_gh, ctx):
    """The reverse direction: a regression from healthy to needs-work must
    also clear the stale healthy label."""
    mock_gh.list_pr_files = AsyncMock(return_value=[
        {"filename": "src/foo.ts", "patch": "+x"},
        {"filename": "tests/foo.test.ts", "patch": "+it()"},
    ])
    mock_gh.get_combined_status = AsyncMock(return_value={
        "statuses": [{"context": "DCO", "state": "success"}]
    })
    mock_gh.list_pr_reviews = AsyncMock(return_value=[
        {"user": {"login": "reviewer1"}, "state": "APPROVED"},
        {"user": {"login": "reviewer2"}, "state": "APPROVED"},
    ])

    wf = PRHealthWorkflow(mock_gh)
    pr = make_pr(number=100, body="Closes #10 " + "x" * 50)
    await wf.score_pr(ctx, make_payload(pr))
    assert mock_gh.add_label.call_args[0][3] == ctx["config"].labels.health_healthy

    mock_gh.add_label.reset_mock()
    mock_gh.remove_label.reset_mock()

    # A later push regresses: tests removed, reviews reset.
    mock_gh.list_pr_files = AsyncMock(return_value=[
        {"filename": "src/foo.ts", "patch": "+x"}
    ])
    mock_gh.get_combined_status = AsyncMock(return_value={"statuses": []})
    mock_gh.list_pr_reviews = AsyncMock(return_value=[])

    pr2 = make_pr(number=100, body="fix stuff")
    await wf.score_pr(ctx, make_payload(pr2))

    assert mock_gh.add_label.call_args[0][3] == ctx["config"].labels.health_needs_work
    mock_gh.remove_label.assert_awaited_once_with(
        "hiero", "sdk-js", 100, ctx["config"].labels.health_healthy, 42
    )


# ── Shared test-file / DCO logic with PullRequestWorkflow (issue #123) ──


def _commit(message, parents=1):
    return {"commit": {"message": message}, "parents": [{}] * parents}


def test_compute_signals_ignores_unanchored_test_lookalikes():
    pr = make_pr()
    files = [{"filename": "contest/app.py"}, {"filename": "src/latest/handler.py"}]
    assert PRHealthWorkflow._compute_signals(pr, files, [], {})["has_tests"] is False


def test_compute_signals_dco_from_signoff_trailer_without_status():
    commits = [_commit("fix\n\nSigned-off-by: Alice <alice@example.com>")]
    signals = PRHealthWorkflow._compute_signals(make_pr(), [], [], {}, commits)
    assert signals["dco_signed"] is True


def test_compute_signals_dco_falls_back_to_status():
    status = {"statuses": [{"context": "DCO", "state": "success"}]}
    signals = PRHealthWorkflow._compute_signals(
        make_pr(), [], [], status, [_commit("fix: no trailer")]
    )
    assert signals["dco_signed"] is True


def test_compute_signals_dco_fails_without_trailer_or_status():
    signals = PRHealthWorkflow._compute_signals(
        make_pr(), [], [], {}, [_commit("fix: no trailer")]
    )
    assert signals["dco_signed"] is False


@pytest.mark.asyncio
async def test_score_pr_counts_signoff_trailer_as_dco(mock_gh, ctx):
    """Regression: a properly signed-off PR must not lose DCO points just because
    no legacy DCO status bot is installed."""
    mock_gh.list_pr_commits = AsyncMock(return_value=[
        _commit("fix\n\nSigned-off-by: Alice <alice@example.com>"),
    ])

    wf = PRHealthWorkflow(mock_gh)
    await wf.score_pr(ctx, make_payload())

    from sqlalchemy import select

    from app.db.models import PRHealthScore
    row = (await ctx["db"].execute(select(PRHealthScore))).scalars().one()
    assert row.dco_signed is True


@pytest.mark.asyncio
async def test_score_pr_survives_commit_fetch_failure(mock_gh, ctx):
    mock_gh.list_pr_commits = AsyncMock(side_effect=RuntimeError("boom"))

    wf = PRHealthWorkflow(mock_gh)
    await wf.score_pr(ctx, make_payload())

    mock_gh.add_label.assert_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("user_val", [None, {}, {"login": ""}])
async def test_score_pr_missing_or_ghost_author(mock_gh, ctx, user_val):
    wf = PRHealthWorkflow(mock_gh)
    payload = make_payload()
    payload["pull_request"]["user"] = user_val

    await wf.score_pr(ctx, payload)
    mock_gh.list_pr_files.assert_not_awaited()
    mock_gh.add_label.assert_not_awaited()


@pytest.mark.asyncio
async def test_unchanged_score_does_not_update_existing_comment(mock_gh, ctx, db):
    config = ctx["config"].workflows.pr_health
    config.signals.tests.enabled = False
    config.signals.ci_passing.enabled = False
    config.signals.dco.enabled = False

    workflow = PRHealthWorkflow(mock_gh)
    payload = make_payload(make_pr(number=201, body="fix stuff"))

    mock_gh.list_pr_files.return_value = [{"filename": "src/app.py"}]

    await workflow.score_pr(ctx, payload)

    original_comment = mock_gh.post_comment.call_args.args[3]

    original_score = (
        await db.scalars(
            select(PRHealthScore).where(PRHealthScore.pr_number == 201)
        )
    ).one().score

    mock_gh.list_issue_comments.return_value = [
        {
            "id": 501,
            "user": {"type": "Bot"},
            "body": original_comment,
        }
    ]
    mock_gh.post_comment.reset_mock()
    mock_gh.update_comment.reset_mock()

    await workflow.score_pr(ctx, payload)

    updated_score = (
        await db.scalars(
            select(PRHealthScore).where(PRHealthScore.pr_number == 201)
        )
    ).one().score

    assert updated_score == original_score
    assert mock_gh.update_comment.await_count == 0
    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_unchanged_score_restores_missing_health_comment(mock_gh, ctx, db):
    config = ctx["config"].workflows.pr_health
    config.signals.tests.enabled = False
    config.signals.ci_passing.enabled = False
    config.signals.dco.enabled = False

    workflow = PRHealthWorkflow(mock_gh)
    payload = make_payload(make_pr(number=204, body="fix stuff"))

    mock_gh.list_pr_files.return_value = [{"filename": "src/app.py"}]

    await workflow.score_pr(ctx, payload)

    original_score = (
        await db.scalars(
            select(PRHealthScore).where(PRHealthScore.pr_number == 204)
        )
    ).one().score

    mock_gh.list_issue_comments.return_value = []
    mock_gh.post_comment.reset_mock()
    mock_gh.update_comment.reset_mock()

    await workflow.score_pr(ctx, payload)

    updated_score = (
        await db.scalars(
            select(PRHealthScore).where(PRHealthScore.pr_number == 204)
        )
    ).one().score

    assert updated_score == original_score
    mock_gh.post_comment.assert_awaited_once()
    assert "Health Score" in mock_gh.post_comment.call_args.args[3]
    mock_gh.update_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_changed_score_updates_existing_health_comment(mock_gh, ctx, db):
    config = ctx["config"].workflows.pr_health

    config.signals.tests.enabled = False
    config.signals.ci_passing.enabled = False
    config.signals.dco.enabled = False

    workflow = PRHealthWorkflow(mock_gh)
    payload = make_payload(make_pr(number=202, body="fix stuff"))

    mock_gh.list_pr_files.return_value = [{"filename": "src/app.py"}]

    await workflow.score_pr(ctx, payload)

    old_comment = mock_gh.post_comment.call_args.args[3]
    old_score = (
        await db.scalars(
            select(PRHealthScore).where(PRHealthScore.pr_number == 202)
        )
    ).one().score

    mock_gh.list_issue_comments.return_value = [
        {
            "id": 502,
            "user": {"type": "Bot"},
            "body": old_comment,
        }
    ]

    mock_gh.post_comment.reset_mock()
    mock_gh.update_comment.reset_mock()

    updated_payload = make_payload(
        make_pr(number=202, body="This fixes the issue. Closes #10")
    )

    await workflow.score_pr(ctx, updated_payload)

    updated_score = (
        await db.scalars(
            select(PRHealthScore).where(PRHealthScore.pr_number == 202)
        )
    ).one().score

    assert updated_score > old_score
    mock_gh.update_comment.assert_awaited_once()
    assert mock_gh.update_comment.call_args.args[2] == 502
    assert "PR Health Score" in mock_gh.update_comment.call_args.args[3]
    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_changed_healthy_score_without_comment_does_not_post_comment(
    mock_gh, ctx, db
):
    config = ctx["config"].workflows.pr_health

    config.signals.tests.enabled = False
    config.signals.ci_passing.enabled = False
    config.signals.dco.enabled = False
    config.comment_below = 0

    workflow = PRHealthWorkflow(mock_gh)
    payload = make_payload(make_pr(number=203, body="fix stuff"))

    mock_gh.list_pr_files.return_value = [{"filename": "src/app.py"}]

    await workflow.score_pr(ctx, payload)

    old_score = (
        await db.scalars(
            select(PRHealthScore).where(PRHealthScore.pr_number == 203)
        )
    ).one().score

    mock_gh.post_comment.reset_mock()
    mock_gh.update_comment.reset_mock()

    updated_payload = make_payload(
        make_pr(number=203, body="This fixes the issue. Closes #10")
    )

    await workflow.score_pr(ctx, updated_payload)

    updated_score = (
        await db.scalars(
            select(PRHealthScore).where(PRHealthScore.pr_number == 203)
        )
    ).one().score

    assert updated_score > old_score
    mock_gh.post_comment.assert_not_awaited()
    mock_gh.update_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_custom_health_states_keep_one_bot_comment(mock_gh, ctx):
    config = ctx["config"]
    cfg = config.workflows.pr_health
    cfg.comment_below = 60
    cfg.healthy_at_or_above = 80
    config.messages.pr_health = "{{ score }} {{ grade }} {{ signals_table }}"
    config.messages.health_cleared = "Recovered {{ score }}/{{ comment_threshold }} {{ healthy }}"
    config.messages.health_no_signals = "No applicable signals"
    workflow = PRHealthWorkflow(mock_gh)
    mock_gh.list_issue_comments.return_value = []
    await workflow._sync_health_comment(ctx, 42, 45, {"tests": False}, cfg, due=True)
    body = mock_gh.post_comment.call_args.args[3]
    assert body.startswith(f"{HEALTH_MARKER}\n45 needs_work ")
    assert "❌" in body
    mock_gh.list_issue_comments.return_value = [
        {"id": 12, "user": {"type": "Bot"}, "body": body},
    ]
    await workflow._sync_health_comment(ctx, 42, 65, {}, cfg, due=False)
    recovered = mock_gh.update_comment.call_args.args[3]
    assert recovered == f"{HEALTH_MARKER}\nRecovered 65/60 False"
    mock_gh.get_issue.return_value = {"labels": []}
    await workflow._clear_score(ctx, 42)
    cleared = mock_gh.update_comment.call_args.args[3]
    assert cleared == f"{HEALTH_MARKER}\nNo applicable signals"
    mock_gh.list_issue_comments.return_value[0]["body"] = cleared
    await workflow._clear_score(ctx, 42)
    assert mock_gh.update_comment.await_count == 2
    mock_gh.post_comment.assert_awaited_once()
