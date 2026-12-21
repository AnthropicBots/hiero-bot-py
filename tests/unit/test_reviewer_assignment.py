from __future__ import annotations

import base64
from unittest.mock import AsyncMock

import pytest
import yaml

from app.workflows.reviewerassignment import Reviewer, ReviewerAssignmentWorkflow


def make_pr(number=1, author="alice"):
    return {
        "number": number,
        "title": "feat: add feature",
        "body": "",
        "user": {"login": author},
        "head": {"sha": "abc123"},
        "draft": False,
    }


def make_payload(pr=None):
    return {"pull_request": pr or make_pr()}


def reviewers_file(reviewers):
    return base64.b64encode(
        yaml.safe_dump({"reviewers": reviewers}).encode()
    ).decode()


@pytest.mark.asyncio
async def test_skips_when_disabled(mock_gh, ctx):
    ctx["config"].workflows.reviewer_assignment.enabled = False

    wf = ReviewerAssignmentWorkflow(mock_gh)
    await wf.handle_pr_opened(ctx, make_payload())

    mock_gh.request_reviewers.assert_not_awaited()


@pytest.mark.asyncio
async def test_assigns_available_reviewer(mock_gh, ctx):
    ctx["config"].workflows.reviewer_assignment.enabled = True

    mock_gh.get_file_content = AsyncMock(
        return_value=reviewers_file(
            [
                {"login": "bob", "available": True},
            ]
        )
    )

    wf = ReviewerAssignmentWorkflow(mock_gh)

    await wf.handle_pr_opened(ctx, make_payload())

    mock_gh.request_reviewers.assert_awaited_once()

    reviewers = mock_gh.request_reviewers.call_args.args[3]

    assert reviewers == ["bob"]


@pytest.mark.asyncio
async def test_custom_reviewer_notification_preserves_mentions(mock_gh, ctx):
    cfg = ctx["config"].workflows.reviewer_assignment
    cfg.enabled = True
    cfg.notify_comment = "mention"
    ctx["config"].messages.reviewer_assignment_notice = "Review requested from {{ reviewers }}"
    mock_gh.get_file_content.return_value = reviewers_file([{"login": "bob", "available": True}])
    await ReviewerAssignmentWorkflow(mock_gh).handle_pr_opened(ctx, make_payload())
    assert mock_gh.post_comment.call_args.args[3] == "Review requested from @bob"


@pytest.mark.asyncio
async def test_skips_unavailable_reviewers(mock_gh, ctx):
    ctx["config"].workflows.reviewer_assignment.enabled = True

    mock_gh.get_file_content = AsyncMock(
        return_value=reviewers_file(
            [
                {"login": "bob", "available": False},
                {"login": "charlie", "available": True},
            ]
        )
    )

    wf = ReviewerAssignmentWorkflow(mock_gh)

    await wf.handle_pr_opened(ctx, make_payload())

    reviewers = mock_gh.request_reviewers.call_args.args[3]

    assert reviewers == ["charlie"]


@pytest.mark.asyncio
async def test_excludes_pr_author(mock_gh, ctx):
    ctx["config"].workflows.reviewer_assignment.enabled = True

    mock_gh.get_file_content = AsyncMock(
        return_value=reviewers_file(
            [
                {"login": "Alice", "available": True},
                {"login": "bob", "available": True},
            ]
        )
    )

    wf = ReviewerAssignmentWorkflow(mock_gh)

    await wf.handle_pr_opened(ctx, make_payload())

    reviewers = mock_gh.request_reviewers.call_args.args[3]

    assert reviewers == ["bob"]


def test_round_robin_prefers_reviewer_with_fewer_assignments():
    reviewers = [
        Reviewer(login="alice"),
        Reviewer(login="bob"),
    ]

    result = ReviewerAssignmentWorkflow._select_reviewers(
        reviewers,
        reviewers_count=1,
        strategy="round-robin",
        assignment_counts={"alice": 3, "bob": 1},
    )

    assert result == ["bob"]


def test_round_robin_rotates_by_assignment_count():
    reviewers = [
        Reviewer(login="alice"),
        Reviewer(login="bob"),
    ]

    assignment_counts = {}

    first = ReviewerAssignmentWorkflow._select_reviewers(
        reviewers,
        reviewers_count=1,
        strategy="round-robin",
        assignment_counts=assignment_counts,
    )
    assignment_counts[first[0]] = assignment_counts.get(first[0], 0) + 1

    second = ReviewerAssignmentWorkflow._select_reviewers(
        reviewers,
        reviewers_count=1,
        strategy="round-robin",
        assignment_counts=assignment_counts,
    )
    assignment_counts[second[0]] = assignment_counts.get(second[0], 0) + 1

    third = ReviewerAssignmentWorkflow._select_reviewers(
        reviewers,
        reviewers_count=1,
        strategy="round-robin",
        assignment_counts=assignment_counts,
    )

    assert first == ["alice"]
    assert second == ["bob"]
    assert third == ["alice"]


@pytest.mark.asyncio
async def test_get_assignment_counts_reads_reviewer_assignment_audits(db):
    from app.db.models import AuditLog

    db.add_all(
        [
            AuditLog(
                action="pr.reviewer_assigned",
                owner="hiero",
                repo="sdk-js",
                reason="Automatically assigned reviewers",
                metadata_json={"reviewers": ["alice", "bob"]},
            ),
            AuditLog(
                action="pr.reviewer_assigned",
                owner="hiero",
                repo="sdk-js",
                reason="Automatically assigned reviewers",
                metadata_json={"reviewers": ["Alice"]},
            ),
            AuditLog(
                action="pr.reviewer_assigned",
                owner="other-owner",
                repo="sdk-js",
                reason="Automatically assigned reviewers",
                metadata_json={"reviewers": ["charlie"]},
            ),
            AuditLog(
                action="pr.reviewed",
                owner="hiero",
                repo="sdk-js",
                reason="Review completed",
                metadata_json={"reviewers": ["charlie"]},
            ),
        ]
    )
    await db.commit()

    wf = ReviewerAssignmentWorkflow(AsyncMock())

    counts = await wf._get_assignment_counts(
        db,
        owner="hiero",
        repo="sdk-js",
    )

    assert counts == {
        "alice": 2,
        "bob": 1,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("user_val", [None, {}, {"login": ""}])
async def test_reviewer_assignment_missing_or_ghost_author(mock_gh, ctx, user_val):
    wf = ReviewerAssignmentWorkflow(mock_gh)
    payload = make_payload()
    payload["pull_request"]["user"] = user_val

    await wf.handle_pr_opened(ctx, payload)
    mock_gh.request_reviewers.assert_not_awaited()


@pytest.mark.asyncio
async def test_redelivery_does_not_repeat_reviewer_assignment(mock_gh, ctx):
    """A webhook redelivery of the same pull_request#opened event (e.g. one
    triggered by _handle_pull_request releasing the delivery claim because a
    *later* PR substep failed) must not re-run a reviewer assignment that
    already completed: unlike quality gates / health scoring / labeling,
    this step has no natural re-sync behavior, so repeating it would
    request reviewers a second time, post a second "please review" mention,
    and double-count the PR in the round-robin assignment counts."""
    ctx["config"].workflows.reviewer_assignment.enabled = True

    mock_gh.get_file_content = AsyncMock(
        return_value=reviewers_file(
            [
                {"login": "bob", "available": True},
            ]
        )
    )

    wf = ReviewerAssignmentWorkflow(mock_gh)
    payload = make_payload()

    await wf.handle_pr_opened(ctx, payload)
    mock_gh.request_reviewers.assert_awaited_once()

    # Redelivery of the identical event for the same PR.
    await wf.handle_pr_opened(ctx, payload)
    mock_gh.request_reviewers.assert_awaited_once()


@pytest.mark.asyncio
async def test_notification_failure_after_assignment_does_not_duplicate_on_retry(
    mock_gh, ctx
):
    """request_reviewers() succeeding and then the notification comment (or
    anything after it) failing must not cause a redelivery to repeat
    request_reviewers() or post a second mention comment. The audit record
    is committed right after request_reviewers() succeeds — before the
    notify comment — specifically so this failure window leaves the
    idempotency guard already armed."""
    ctx["config"].workflows.reviewer_assignment.enabled = True
    ctx["config"].workflows.reviewer_assignment.notify_comment = "mention"

    mock_gh.get_file_content = AsyncMock(
        return_value=reviewers_file(
            [
                {"login": "bob", "available": True},
            ]
        )
    )
    mock_gh.post_comment = AsyncMock(side_effect=RuntimeError("GitHub 500"))

    wf = ReviewerAssignmentWorkflow(mock_gh)
    payload = make_payload()

    with pytest.raises(RuntimeError):
        await wf.handle_pr_opened(ctx, payload)

    mock_gh.request_reviewers.assert_awaited_once()
    mock_gh.post_comment.assert_awaited_once()

    # Redelivery of the identical event: the assignment already succeeded
    # and was recorded, so this must not call request_reviewers again, and
    # — since the notification is not independently recoverable (see the
    # comment in handle_pr_opened) — must not retry the comment either.
    mock_gh.post_comment = AsyncMock()
    await wf.handle_pr_opened(ctx, payload)

    mock_gh.request_reviewers.assert_awaited_once()
    mock_gh.post_comment.assert_not_awaited()
