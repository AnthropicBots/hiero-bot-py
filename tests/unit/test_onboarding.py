# tests/unit/test_onboarding.py

import asyncio
import base64
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.utils import audit
from app.workflows.onboarding import (
    BoundedLockRegistry,
    OnboardingWorkflow,
    _get_contributor_assign_lock,
    looks_like_bot,
)


def make_payload(
    login="alice",
    issue_number=1,
    sender_type="User",
    assignees=None,
    author_association="NONE",
):
    return {
        "sender": {"login": login, "type": sender_type},
        "issue": {
            "number": issue_number,
            "user": {"login": login},
            "assignees": assignees or [],
            "author_association": author_association,
        },
        "comment": {"user": {"login": login}, "body": "/assign"},
    }


def encode(document):
    return base64.b64encode(json.dumps(document).encode()).decode()


def only_own_issue(issue_number=1):
    """GitHub issue-history response containing just the issue being handled."""
    return AsyncMock(return_value=[{"number": issue_number}])


# ── Welcome flow ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_welcomes_first_time_contributor(mock_gh, ctx):
    mock_gh.get = only_own_issue()
    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_new_contributor(ctx, make_payload())
    mock_gh.post_comment.assert_awaited_once()
    body = mock_gh.post_comment.call_args.args[3]
    assert "Welcome to this project, @alice" in body
    assert "hiero" not in body.lower()


@pytest.mark.asyncio
async def test_welcome_uses_repository_brand_and_template(mock_gh, ctx):
    mock_gh.get = only_own_issue()
    config = ctx["config"]
    config.branding.name = "Hiero"
    config.workflows.onboarding.welcome_message = "Welcome aboard"
    config.workflows.onboarding.onboarding_checklist = ["Read the guide"]
    config.messages.welcome = "{{ project_name }} @{{ login }} {{ welcome_message }} {{ checklist }}"
    await OnboardingWorkflow(mock_gh).handle_new_contributor(ctx, make_payload())
    assert mock_gh.post_comment.call_args.args[3] == "Hiero @alice Welcome aboard - [ ] Read the guide"


@pytest.mark.asyncio
async def test_skips_contributor_with_earlier_issues(mock_gh, ctx):
    """Regression for #40 — every issue-opener used to get a welcome."""
    mock_gh.get = AsyncMock(return_value=[{"number": 1}, {"number": 7}])
    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_new_contributor(ctx, make_payload(issue_number=1))
    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_skips_established_author_association(mock_gh, ctx):
    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_new_contributor(
        ctx, make_payload(author_association="COLLABORATOR")
    )
    mock_gh.post_comment.assert_not_awaited()
    mock_gh.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_skips_contributor_welcomed_before(mock_gh, ctx, db):
    await audit.record(
        db,
        action="contributor.welcomed",
        owner="hiero",
        repo="sdk-js",
        target_login="alice",
        target_number=99,
        reason="Earlier welcome",
    )
    await db.commit()

    mock_gh.get = only_own_issue()
    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_new_contributor(ctx, make_payload())
    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_welcomes_everyone_when_first_time_only_disabled(mock_gh, ctx):
    ctx["config"].workflows.onboarding.welcome_first_time_only = False
    mock_gh.get = AsyncMock(return_value=[{"number": 1}, {"number": 7}])
    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_new_contributor(ctx, make_payload())
    mock_gh.post_comment.assert_awaited_once()


@pytest.mark.asyncio
async def test_skips_when_issue_history_lookup_fails(mock_gh, ctx):
    mock_gh.get = AsyncMock(side_effect=RuntimeError("api down"))
    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_new_contributor(ctx, make_payload())
    mock_gh.post_comment.assert_not_awaited()


# ── Bot detection (#42: check_human_contributors) ─────────────


@pytest.mark.asyncio
async def test_skips_bot_sender(mock_gh, ctx):
    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_new_contributor(ctx, make_payload(sender_type="Bot"))
    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_skips_dependabot_login(mock_gh, ctx):
    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_new_contributor(ctx, make_payload(login="dependabot[bot]"))
    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_bot_type_still_skipped_when_human_check_disabled(mock_gh, ctx):
    ctx["config"].workflows.onboarding.check_human_contributors = False
    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_new_contributor(ctx, make_payload(sender_type="Bot"))
    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_heuristic_bot_match_off_when_human_check_disabled(mock_gh, ctx):
    """`check_human_contributors: false` must actually change behaviour (#42)."""
    ctx["config"].workflows.onboarding.check_human_contributors = False
    mock_gh.get = only_own_issue()
    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_new_contributor(ctx, make_payload(login="renovate"))
    mock_gh.post_comment.assert_awaited_once()


@pytest.mark.parametrize(
    "login",
    ["dependabot[bot]", "renovate", "github-actions", "MERGIFY", "snyk-bot"],
)
def test_known_bot_logins_detected(login):
    assert looks_like_bot(login)


@pytest.mark.parametrize("login", ["talbot", "abbot", "robotics-sam", "botany-dev"])
def test_human_logins_containing_bot_are_not_bots(login):
    assert not looks_like_bot(login)


def test_account_type_bot_wins_over_login():
    assert looks_like_bot("alice", account_type="Bot")


# ── Config / mentors ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_skips_when_disabled(mock_gh, ctx):
    ctx["config"].workflows.onboarding.enabled = False
    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_new_contributor(ctx, make_payload())
    mock_gh.post_comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_oversized_welcome_still_assigns_mentor(mock_gh, ctx):
    mock_gh.get = only_own_issue()
    onboarding = ctx["config"].workflows.onboarding
    onboarding.welcome_message = "x" * 16_385
    onboarding.onboarding_checklist = ["Read the guide"]
    onboarding.auto_assign_mentor = True
    ctx["config"].teams.mentors = "mentors"

    await OnboardingWorkflow(mock_gh).handle_new_contributor(ctx, make_payload())

    body = mock_gh.post_comment.await_args_list[0].args[3]
    assert "x" * 16_383 + "…" in body
    assert "- [ ] Read the guide" in body
    assert "mentor1" in mock_gh.add_assignees.call_args.args[3]


@pytest.mark.asyncio
async def test_assigns_mentor_when_enabled(mock_gh, ctx):
    mock_gh.get = only_own_issue()
    ctx["config"].workflows.onboarding.auto_assign_mentor = True
    ctx["config"].teams.mentors = "mentors"
    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_new_contributor(ctx, make_payload())
    mock_gh.add_assignees.assert_awaited()
    assert "mentor1" in mock_gh.add_assignees.call_args[0][3]


@pytest.mark.asyncio
async def test_redelivery_completes_mentor_assignment_without_reposting_welcome(
    mock_gh, ctx
):
    """Simulates a GitHub redelivery of the same issues:opened event after an
    earlier attempt posted the welcome comment and committed its audit
    record, but then failed during mentor assignment (e.g. the delivery
    claim release path in app.github.webhooks._dispatch). The redelivery
    must complete mentor assignment without posting a second welcome."""
    mock_gh.get = only_own_issue()
    ctx["config"].workflows.onboarding.auto_assign_mentor = True
    ctx["config"].teams.mentors = "mentors"
    wf = OnboardingWorkflow(mock_gh)
    payload = make_payload()

    mock_gh.add_assignees = AsyncMock(side_effect=RuntimeError("GitHub 500"))
    with pytest.raises(RuntimeError):
        await wf.handle_new_contributor(ctx, payload)

    # First attempt: welcome posted and committed, mentor assignment failed.
    mock_gh.post_comment.assert_awaited_once()
    mock_gh.add_assignees.assert_awaited_once()

    # Redelivery of the identical event.
    mock_gh.add_assignees = AsyncMock()
    await wf.handle_new_contributor(ctx, payload)

    # Mentor assignment now completes (add_assignees + its own
    # mentor-announcement comment), but the *welcome* is not reposted: only
    # one of the two post_comment calls contains the welcome text, the
    # other is _assign_mentor's own "mentor assigned" announcement.
    mock_gh.add_assignees.assert_awaited_once()
    assert "mentor1" in mock_gh.add_assignees.call_args[0][3]
    assert mock_gh.post_comment.await_count == 2
    welcome_calls = [
        call
        for call in mock_gh.post_comment.await_args_list
        if "Thanks for your first contribution" in call.args[3]
    ]
    assert len(welcome_calls) == 1


# ── Self-assignment ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_self_assign_success(mock_gh, ctx):
    mock_gh.get = AsyncMock(return_value={"number": 1, "assignees": []})
    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_self_assign(ctx, make_payload(assignees=[]))
    mock_gh.add_assignees.assert_awaited_once()
    assert mock_gh.add_assignees.call_args[0][3] == ["alice"]


@pytest.mark.asyncio
async def test_self_assign_blocked_at_assignment_limit(mock_gh, ctx):
    ctx["config"].workflows.onboarding.max_concurrent_assignments = 3
    mock_gh.get = AsyncMock(return_value={"number": 1, "assignees": []})
    mock_gh.count_assigned_open_issues = AsyncMock(return_value=3)

    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_self_assign(ctx, make_payload(assignees=[]))
    mock_gh.add_assignees.assert_not_awaited()
    mock_gh.count_assigned_open_issues.assert_awaited_once_with(
        "hiero",
        "sdk-js",
        "alice",
        42,
    )
    body = mock_gh.post_comment.call_args[0][3]
    assert "already have 3 open issue(s)" in body


@pytest.mark.asyncio
async def test_self_assign_allowed_under_assignment_limit(mock_gh, ctx):
    ctx["config"].workflows.onboarding.max_concurrent_assignments = 3
    mock_gh.get = AsyncMock(return_value={"number": 1, "assignees": []})
    mock_gh.count_assigned_open_issues = AsyncMock(return_value=2)

    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_self_assign(ctx, make_payload(assignees=[]))
    mock_gh.count_assigned_open_issues.assert_awaited_once_with(
        "hiero",
        "sdk-js",
        "alice",
        42,
    )
    mock_gh.add_assignees.assert_awaited_once()


@pytest.mark.asyncio
async def test_self_assign_skips_assignment_limit_when_unset(mock_gh, ctx):
    ctx["config"].workflows.onboarding.max_concurrent_assignments = None
    mock_gh.get = AsyncMock(return_value={"number": 1, "assignees": []})
    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_self_assign(ctx, make_payload(assignees=[]))

    mock_gh.count_assigned_open_issues.assert_not_awaited()
    mock_gh.add_assignees.assert_awaited_once()


@pytest.mark.asyncio
async def test_self_assign_fails_closed_when_assignment_count_lookup_fails(
    mock_gh, ctx
):
    ctx["config"].workflows.onboarding.max_concurrent_assignments = 3
    mock_gh.get = AsyncMock(return_value={"number": 1, "assignees": []})
    mock_gh.count_assigned_open_issues = AsyncMock(
        side_effect=RuntimeError("GitHub API down")
    )

    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_self_assign(ctx, make_payload(assignees=[]))
    mock_gh.add_assignees.assert_not_awaited()
    body = mock_gh.post_comment.call_args[0][3]
    assert "couldn't verify your current issue assignments" in body


@pytest.mark.asyncio
async def test_self_assign_concurrent_requests_respect_assignment_limit(mock_gh, ctx):
    ctx["config"].workflows.onboarding.max_concurrent_assignments = 3

    mock_gh.get = AsyncMock(
        side_effect=[
            {"number": 1, "assignees": []},
            {"number": 2, "assignees": []},
        ]
    )
    assignment_count = 2

    async def count_assigned_open_issues(*args):
        return assignment_count

    mock_gh.count_assigned_open_issues = AsyncMock(
        side_effect=count_assigned_open_issues
    )

    async def add_assignee(*args):
        nonlocal assignment_count
        assignment_count += 1

    mock_gh.add_assignees = AsyncMock(side_effect=add_assignee)

    wf = OnboardingWorkflow(mock_gh)
    payload_one = make_payload(issue_number=1, assignees=[])
    payload_two = make_payload(issue_number=2, assignees=[])

    await asyncio.gather(
        wf.handle_self_assign(ctx, payload_one),
        wf.handle_self_assign(ctx, payload_two),
    )

    assert mock_gh.add_assignees.await_count == 1
    assert mock_gh.count_assigned_open_issues.await_count == 2


@pytest.mark.asyncio
async def test_self_assign_already_assigned(mock_gh, ctx):
    mock_gh.get = AsyncMock(
        return_value={"number": 1, "assignees": [{"login": "alice"}]}
    )
    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_self_assign(ctx, make_payload(assignees=[{"login": "alice"}]))
    mock_gh.add_assignees.assert_not_awaited()
    assert "already assigned" in mock_gh.post_comment.call_args[0][3]


@pytest.mark.asyncio
async def test_self_assign_blocked_by_min_age(mock_gh, ctx):
    ctx["config"].workflows.onboarding.minimum_account_age_days = 90

    # Create a dynamic date that is exactly 10 days ago so this test never expires
    recent_date = (datetime.now(UTC) - timedelta(days=10)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    mock_gh.get = AsyncMock(return_value={"number": 1, "assignees": []})
    mock_gh.get_user = AsyncMock(
        return_value={
            "login": "newbie",
            "type": "User",
            "created_at": recent_date,
            "public_repos": 5,
        }
    )
    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_self_assign(ctx, make_payload(login="newbie", assignees=[]))
    mock_gh.add_assignees.assert_not_awaited()
    assert "90 days old" in mock_gh.post_comment.call_args[0][3]


@pytest.mark.asyncio
async def test_account_check_failure_does_not_block_assignment(mock_gh, ctx):
    mock_gh.get = AsyncMock(return_value={"number": 1, "assignees": []})
    mock_gh.get_user = AsyncMock(side_effect=RuntimeError("api down"))
    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_self_assign(ctx, make_payload())
    mock_gh.add_assignees.assert_awaited_once()


# ── Bounded lock registry (#101) ──────────────────────────────


def test_bounded_lock_registry_rejects_invalid_capacity():
    with pytest.raises(ValueError, match="max_capacity must be at least 1"):
        BoundedLockRegistry(max_capacity=0)


def test_bounded_lock_registry_reuses_lock_for_same_key():
    registry = BoundedLockRegistry(max_capacity=4)

    first = registry.get(("hiero", "sdk-js", 1))
    second = registry.get(("hiero", "sdk-js", 1))

    assert first is second
    assert len(registry._locks) == 1


def test_bounded_lock_registry_evicts_oldest_unused_entry():
    registry = BoundedLockRegistry(max_capacity=2)

    first = registry.get(("hiero", "sdk-js", 1))
    second = registry.get(("hiero", "sdk-js", 2))

    third = registry.get(("hiero", "sdk-js", 3))

    assert len(registry._locks) == 2
    assert ("hiero", "sdk-js", 1) not in registry._locks
    assert registry.get(("hiero", "sdk-js", 2)) is second
    assert registry.get(("hiero", "sdk-js", 3)) is third
    assert registry.get(("hiero", "sdk-js", 1)) is not first


@pytest.mark.asyncio
async def test_bounded_lock_registry_does_not_evict_held_lock():
    registry = BoundedLockRegistry(max_capacity=2)

    async with registry.get(("hiero", "sdk-js", 1)).acquire():
        held = registry.get(("hiero", "sdk-js", 1))
        registry.get(("hiero", "sdk-js", 2))
        replacement = registry.get(("hiero", "sdk-js", 3))

        assert len(registry._locks) == 2
        assert registry.get(("hiero", "sdk-js", 1)) is held
        assert ("hiero", "sdk-js", 2) not in registry._locks
        assert registry.get(("hiero", "sdk-js", 3)) is replacement
        assert held.users == 1


@pytest.mark.asyncio
async def test_bounded_lock_registry_does_not_evict_lock_with_waiter():
    registry = BoundedLockRegistry(max_capacity=2)

    first_key = ("hiero", "sdk-js", 1)
    second_key = ("hiero", "sdk-js", 2)
    third_key = ("hiero", "sdk-js", 3)

    async with registry.get(first_key).acquire():
        first = registry.get(first_key)
        registry.get(second_key)

        waiter_ready = asyncio.Event()
        waiter_acquired = asyncio.Event()

        async def wait_for_first():
            waiter_ready.set()
            async with registry.get(first_key).acquire():
                waiter_acquired.set()

        waiter = asyncio.create_task(wait_for_first())
        await waiter_ready.wait()

        while first.users != 2:
            await asyncio.sleep(0)

        replacement = registry.get(third_key)

        assert len(registry._locks) == 2
        assert registry.get(first_key) is first
        assert second_key not in registry._locks
        assert registry.get(third_key) is replacement
        assert not waiter_acquired.is_set()
        assert first.users == 2

        await asyncio.sleep(0)
        assert first.users == 2

    await waiter

    assert waiter_acquired.is_set()
    assert first.users == 0


@pytest.mark.asyncio
async def test_bounded_lock_registry_removes_cancelled_waiter():
    registry = BoundedLockRegistry(max_capacity=2)

    first_key = ("hiero", "sdk-js", 1)
    second_key = ("hiero", "sdk-js", 2)
    third_key = ("hiero", "sdk-js", 3)

    async with registry.get(first_key).acquire():
        first = registry.get(first_key)
        registry.get(second_key)

        waiter_started = asyncio.Event()

        async def wait_for_first():
            waiter_started.set()
            async with registry.get(first_key).acquire():
                pass

        waiter = asyncio.create_task(wait_for_first())
        await waiter_started.wait()

        while first.users != 2:
            await asyncio.sleep(0)

        waiter.cancel()

        with pytest.raises(asyncio.CancelledError):
            await waiter

        assert first.users == 1

        replacement = registry.get(third_key)

        assert len(registry._locks) == 2
        assert registry.get(first_key) is first
        assert second_key not in registry._locks
        assert registry.get(third_key) is replacement

    assert first.users == 0


@pytest.mark.asyncio
async def test_bounded_lock_registry_releases_usage_after_exception():
    registry = BoundedLockRegistry(max_capacity=1)

    with pytest.raises(RuntimeError, match="boom"):
        async with registry.get(("hiero", "sdk-js", 1)).acquire():
            first = registry.get(("hiero", "sdk-js", 1))
            assert first.users == 1
            raise RuntimeError("boom")

    assert first.users == 0

    replacement = registry.get(("hiero", "sdk-js", 2))

    assert replacement is registry.get(("hiero", "sdk-js", 2))
    assert ("hiero", "sdk-js", 1) not in registry._locks


@pytest.mark.asyncio
async def test_bounded_lock_registry_raises_when_all_locks_are_in_use():
    registry = BoundedLockRegistry(max_capacity=2)

    async with (
        registry.get(("hiero", "sdk-js", 1)).acquire(),
        registry.get(("hiero", "sdk-js", 2)).acquire(),
    ):
        with pytest.raises(
            RuntimeError,
            match="registry is at capacity and all locks are currently in use",
        ):
            registry.get(("hiero", "sdk-js", 3))


def test_bounded_lock_registry_refreshes_lru_order():
    registry = BoundedLockRegistry(max_capacity=2)

    first = registry.get(("hiero", "sdk-js", 1))
    registry.get(("hiero", "sdk-js", 2))

    assert registry.get(("hiero", "sdk-js", 1)) is first

    third = registry.get(("hiero", "sdk-js", 3))

    assert len(registry._locks) == 2
    assert ("hiero", "sdk-js", 2) not in registry._locks
    assert registry.get(("hiero", "sdk-js", 1)) is first
    assert registry.get(("hiero", "sdk-js", 3)) is third


def test_contributor_assign_lock_is_case_insensitive():
    first = _get_contributor_assign_lock("hiero", "sdk-js", "Alice")
    second = _get_contributor_assign_lock("hiero", "sdk-js", "alice")

    assert first is second


def test_bounded_lock_registry_stays_within_capacity_for_many_keys():
    registry = BoundedLockRegistry(max_capacity=32)

    for issue_number in range(5000):
        registry.get(("hiero", "sdk-js", issue_number))

    assert len(registry._locks) <= 32


# ── CLA gate (#42: require_signed_cla) ────────────────────────


@pytest.mark.asyncio
async def test_cla_gate_blocks_unsigned_contributor(mock_gh, ctx):
    """Regression for #42 — require_signed_cla used to be inert."""
    ctx["config"].workflows.onboarding.require_signed_cla = True
    ctx["config"].workflows.onboarding.cla_document_url = "https://example.org/cla"
    mock_gh.get = AsyncMock(return_value={"number": 1, "assignees": []})
    mock_gh.get_file_content = AsyncMock(
        return_value=encode({"signedContributors": [{"name": "bob"}]})
    )
    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_self_assign(ctx, make_payload())

    mock_gh.add_assignees.assert_not_awaited()
    body = mock_gh.post_comment.call_args[0][3]
    assert "Contributor License Agreement" in body
    assert "https://example.org/cla" in body


@pytest.mark.asyncio
async def test_cla_gate_allows_signed_contributor(mock_gh, ctx):
    ctx["config"].workflows.onboarding.require_signed_cla = True
    mock_gh.get = AsyncMock(return_value={"number": 1, "assignees": []})
    mock_gh.get_file_content = AsyncMock(
        return_value=encode({"signedContributors": [{"name": "Alice"}]})
    )

    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_self_assign(ctx, make_payload())
    mock_gh.add_assignees.assert_awaited_once()


@pytest.mark.asyncio
async def test_cla_gate_fails_closed_when_file_missing(mock_gh, ctx):
    ctx["config"].workflows.onboarding.require_signed_cla = True
    mock_gh.get = AsyncMock(return_value={"number": 1, "assignees": []})
    mock_gh.get_file_content = AsyncMock(return_value=None)

    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_self_assign(ctx, make_payload())

    mock_gh.add_assignees.assert_not_awaited()


@pytest.mark.asyncio
async def test_cla_gate_fails_closed_when_file_lookup_fails(mock_gh, ctx):
    ctx["config"].workflows.onboarding.require_signed_cla = True
    mock_gh.get = AsyncMock(return_value={"number": 1, "assignees": []})
    mock_gh.get_file_content = AsyncMock(
        side_effect=RuntimeError("GitHub API down")
    )

    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_self_assign(ctx, make_payload())

    mock_gh.add_assignees.assert_not_awaited()


@pytest.mark.asyncio
async def test_cla_gate_fails_closed_on_invalid_json(mock_gh, ctx):
    ctx["config"].workflows.onboarding.require_signed_cla = True
    mock_gh.get = AsyncMock(return_value={"number": 1, "assignees": []})
    mock_gh.get_file_content = AsyncMock(
        return_value=base64.b64encode(b"not json at all").decode()
    )

    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_self_assign(ctx, make_payload())

    mock_gh.add_assignees.assert_not_awaited()


@pytest.mark.asyncio
async def test_cla_not_checked_when_not_required(mock_gh, ctx):
    mock_gh.get = AsyncMock(return_value={"number": 1, "assignees": []})
    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_self_assign(ctx, make_payload())
    mock_gh.get_file_content.assert_not_awaited()
    mock_gh.add_assignees.assert_awaited_once()


@pytest.mark.parametrize(
    "document",
    [
        ["alice", "bob"],
        [{"login": "alice"}],
        [{"username": "alice"}],
        {"signatures": [{"name": "alice"}]},
        {"signedContributors": [{"name": "alice"}]},
    ],
)
def test_signatory_formats_supported(document):
    assert "alice" in OnboardingWorkflow._signatory_logins(document)


def test_signatory_extraction_ignores_unknown_shapes():
    assert OnboardingWorkflow._signatory_logins({"totally": "different"}) == set()


# ── Welcome body ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_welcome_includes_checklist(mock_gh, ctx):
    mock_gh.get = only_own_issue()
    ctx["config"].workflows.onboarding.onboarding_checklist = [
        "Read CONTRIBUTING.md",
        "Sign DCO",
    ]
    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_new_contributor(ctx, make_payload())
    body = mock_gh.post_comment.call_args[0][3]
    assert "Read CONTRIBUTING.md" in body
    assert "Sign DCO" in body


@pytest.mark.asyncio
async def test_welcome_includes_custom_message(mock_gh, ctx):
    mock_gh.get = only_own_issue()
    ctx["config"].workflows.onboarding.welcome_message = "Extra special welcome!"
    wf = OnboardingWorkflow(mock_gh)
    await wf.handle_new_contributor(ctx, make_payload())
    assert "Extra special welcome!" in mock_gh.post_comment.call_args[0][3]

# ── Mentor rotation (#148) ────────────────────────────────────

MENTORS = [{"login": "mentor-c"}, {"login": "mentor-a"}, {"login": "mentor-b"}]


def assigned_mentors(mock_gh):
    return [call.args[3][0] for call in mock_gh.add_assignees.await_args_list]


async def assign_mentors(mock_gh, ctx, contributors):
    wf = OnboardingWorkflow(mock_gh)
    for number, login in enumerate(contributors, start=1):
        await wf._assign_mentor(ctx, number, login)


@pytest.mark.asyncio
async def test_consecutive_contributors_rotate_across_mentors(mock_gh, ctx):
    mock_gh.list_team_members = AsyncMock(return_value=MENTORS)

    await assign_mentors(mock_gh, ctx, ["alice", "bob", "carol", "dave"])

    # Everyone gets a turn before anyone gets a second contributor.
    assert assigned_mentors(mock_gh) == ["mentor-a", "mentor-b", "mentor-c", "mentor-a"]


@pytest.mark.asyncio
async def test_anagram_logins_get_different_mentors(mock_gh, ctx):
    """The old ASCII-sum hash sent "alice" and "celia" to the same mentor."""
    mock_gh.list_team_members = AsyncMock(return_value=MENTORS)

    await assign_mentors(mock_gh, ctx, ["alice", "celia"])

    first, second = assigned_mentors(mock_gh)
    assert first != second


@pytest.mark.asyncio
async def test_mentor_with_fewest_past_assignments_is_chosen(mock_gh, ctx):
    for mentor in ["mentor-a", "mentor-a", "Mentor-B"]:
        await audit.record(
            ctx["db"], action="contributor.mentor_assigned",
            owner="hiero", repo="sdk-js", target_number=1, target_login="someone",
            reason="seed", metadata={"mentor": mentor},
        )
    # Assignments in another repo don't count here.
    await audit.record(
        ctx["db"], action="contributor.mentor_assigned",
        owner="hiero", repo="other", target_number=1, target_login="someone",
        reason="seed", metadata={"mentor": "mentor-c"},
    )
    mock_gh.list_team_members = AsyncMock(return_value=MENTORS)

    await assign_mentors(mock_gh, ctx, ["alice"])

    assert assigned_mentors(mock_gh) == ["mentor-c"]


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["least-busy", "expertise-match"])
async def test_unimplemented_strategies_do_not_pile_onto_first_member(
    mock_gh, ctx, strategy
):
    ctx["config"].workflows.onboarding.mentor_assignment_strategy = strategy
    mock_gh.list_team_members = AsyncMock(return_value=MENTORS)

    await assign_mentors(mock_gh, ctx, ["alice", "bob", "carol"])

    assert sorted(assigned_mentors(mock_gh)) == ["mentor-a", "mentor-b", "mentor-c"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "strategy",
    ["round-robin", "least-busy", "expertise-match"],
)
async def test_mentor_assignment_records_effective_strategy(
    mock_gh, ctx, strategy
):
    from sqlalchemy import select

    from app.db.models import AuditLog

    ctx["config"].workflows.onboarding.mentor_assignment_strategy = strategy
    mock_gh.list_team_members = AsyncMock(return_value=MENTORS)

    await assign_mentors(mock_gh, ctx, ["alice"])

    entry = (
        await ctx["db"].execute(
            select(AuditLog).where(
                AuditLog.action == "contributor.mentor_assigned"
            )
        )
    ).scalars().one()

    assert entry.reason == "Mentor @mentor-a assigned via least-assigned"
    assert entry.metadata_json == {"mentor": "mentor-a"}


@pytest.mark.asyncio
async def test_concurrent_new_contributors_get_different_mentors(
    mock_gh, base_config, tmp_path
):
    """Two first-time contributors handled at once, each webhook with its own
    DB session, must not both read the same counts and pick the same mentor."""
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

    async def slow_assign(*args, **kwargs):
        # Let the other webhook interleave between reading counts and committing.
        await asyncio.sleep(0.05)

    mock_gh.add_assignees = AsyncMock(side_effect=slow_assign)
    mock_gh.list_team_members = AsyncMock(return_value=MENTORS)

    async def onboard(number, login):
        async with factory() as session:
            ctx = {
                "owner": "hiero", "repo": "sdk-js", "installation_id": 42,
                "config": base_config, "db": session,
            }
            await OnboardingWorkflow(mock_gh)._assign_mentor(ctx, number, login)

    try:
        await asyncio.gather(onboard(1, "alice"), onboard(2, "bob"))
    finally:
        await engine.dispose()

    first, second = assigned_mentors(mock_gh)
    assert first != second
