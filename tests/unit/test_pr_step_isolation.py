
"""A failing PR step must not silently skip the steps after it."""

import types
from contextlib import asynccontextmanager
from unittest.mock import MagicMock, patch

import httpx
import pytest
import yaml

from app.billing.tiers import clear_tier_map_cache
from app.config.schema import RepoConfig
from app.github import webhooks
from app.github.webhooks import WebhookRouter
from app.workflows.prhealth import PRHealthWorkflow
from app.workflows.pullrequest import PullRequestWorkflow
from app.workflows.reviewerassignment import ReviewerAssignmentWorkflow


@pytest.fixture(autouse=True)
def _billing_enabled_with_reviewer_assignment_premium(monkeypatch, tmp_path):
    """This module's test_free_account_still_gets_health_scoring asserts the
    free/premium boundary for reviewer_assignment (issue #249: can_use()'s
    master switch defaults off = everything free, so that boundary only
    exists once an operator opts in)."""
    tier_file = tmp_path / "billing-tiers.yml"
    tier_file.write_text(yaml.safe_dump({"features": {"reviewer_assignment": {"tier": "premium"}}}))
    monkeypatch.setattr("app.billing.gating.settings.billing_enabled", True)
    monkeypatch.setattr("app.billing.tiers.settings.billing_tier_map_file", str(tier_file))
    clear_tier_map_cache()
    yield
    clear_tier_map_cache()

PAYLOAD = {
    "action": "opened",
    "pull_request": {
        "number": 1,
        "state": "open",
        "draft": False,
        "head": {"sha": "a" * 40},
        "user": {"login": "author"},
    },
}

# Include a premium account so the gating check allows reviewer and health steps.
CTX = {
    "owner": "o",
    "repo": "r",
    "installation_id": 1,
    "config": RepoConfig.model_validate({
        "repo": "o/r",
        "workflows": {"pr_health": {"signals": {"ci_passing": {"enabled": False}}}},
    }),
    "db": None,
    "account": types.SimpleNamespace(plan_tier="premium"),
}


@asynccontextmanager
async def _unlocked_pr_session(ctx, number):
    """Skip database locking in tests that only exercise webhook step isolation."""
    yield ctx["db"]


def _http_422() -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://api.github.com/x")
    return httpx.HTTPStatusError("422", request=req, response=httpx.Response(422, request=req))


async def _run(failing: str) -> list[str]:
    calls: list[str] = []

    def step(name: str):
        async def _step(*_a, **_k):
            calls.append(name)
            if name == failing:
                raise _http_422()

        return _step

    router = WebhookRouter(MagicMock(), MagicMock())
    with (
        patch.object(webhooks, "locked_pr_session", _unlocked_pr_session),
        patch.object(PullRequestWorkflow, "handle_pr_opened", step("quality")),
        patch.object(ReviewerAssignmentWorkflow, "handle_pr_opened", step("reviewer")),
        patch.object(PRHealthWorkflow, "score_pr", step("health")),
    ):
        await router._dispatch("pull_request", PAYLOAD, CTX)
    return calls


async def test_reviewer_failure_does_not_skip_health_scoring():
    assert await _run("reviewer") == ["quality", "reviewer", "health"]


async def test_quality_failure_does_not_skip_later_steps():
    assert await _run("quality") == ["quality", "reviewer", "health"]


async def test_no_failure_runs_all_steps_in_order():
    assert await _run("none") == ["quality", "reviewer", "health"]


async def test_free_account_still_gets_health_scoring():
    """Free accounts must receive PR health scoring — it is not a Premium feature."""
    calls: list[str] = []

    async def _step(name):
        async def _inner(*_a, **_k):
            calls.append(name)
        return _inner

    free_ctx = {**CTX, "account": types.SimpleNamespace(plan_tier="free")}
    router = WebhookRouter(MagicMock(), MagicMock())
    with (
        patch.object(webhooks, "locked_pr_session", _unlocked_pr_session),
        patch.object(PullRequestWorkflow, "handle_pr_opened", await _step("quality")),
        patch.object(ReviewerAssignmentWorkflow, "handle_pr_opened", await _step("reviewer")),
        patch.object(PRHealthWorkflow, "score_pr", await _step("health")),
    ):
        await router._dispatch("pull_request", PAYLOAD, free_ctx)

    assert "health" in calls
    assert "reviewer" not in calls
    assert "quality" in calls
