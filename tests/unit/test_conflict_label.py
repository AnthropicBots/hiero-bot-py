# tests/unit/test_conflict_label.py

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.schema import RepoConfig, find_unknown_keys
from app.github.client import GitHubClient
from app.github.webhooks import WebhookRouter
from app.workflows.conflict_label import ConflictLabelWorkflow


def _make_ctx(
    *,
    enabled: bool = True,
    pr_enabled: bool = True,
    conflict_label: str = "conflict",
) -> dict:
    cfg = RepoConfig.model_validate(
        {
            "repo": "hiero/bot",
            "workflows": {
                "pull_request": {
                    "enabled": pr_enabled,
                    "conflict_label": {"enabled": enabled},
                }
            },
            "labels": {"conflict": conflict_label},
        }
    )
    return {
        "owner": "hiero",
        "repo": "bot",
        "installation_id": 42,
        "config": cfg,
    }


def test_conflict_label_schema_defaults_and_unknown_keys():
    default_cfg = RepoConfig.model_validate({"repo": "hiero/bot", "workflows": {}})
    assert default_cfg.workflows.pull_request.conflict_label.enabled is False

    raw = {
        "repo": "hiero/bot",
        "workflows": {"pull_request": {"conflict_label": {"enabled": True}}},
    }
    assert find_unknown_keys(raw, RepoConfig) == []
    enabled_cfg = RepoConfig.model_validate(raw)
    assert enabled_cfg.workflows.pull_request.conflict_label.enabled is True


@pytest.mark.asyncio
async def test_dirty_pr_applies_configured_conflict_label(mock_gh):
    ctx = _make_ctx(conflict_label="merge-conflict")
    wf = ConflictLabelWorkflow(mock_gh, retry_delays=(0.0,))
    payload = {
        "action": "synchronize",
        "pull_request": {
            "number": 12,
            "draft": False,
            "mergeable": False,
            "mergeable_state": "dirty",
            "labels": [],
        },
    }

    await wf.handle_pr_event(ctx, payload, action="synchronize")

    mock_gh.add_label.assert_awaited_once_with(
        "hiero", "bot", 12, "merge-conflict", 42, create_if_missing=False
    )
    mock_gh.remove_label.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolved_pr_removes_existing_conflict_label(mock_gh):
    ctx = _make_ctx()
    wf = ConflictLabelWorkflow(mock_gh, retry_delays=(0.0,))
    payload = {
        "action": "synchronize",
        "pull_request": {
            "number": 15,
            "draft": False,
            "mergeable": True,
            "mergeable_state": "clean",
            "labels": [{"name": "conflict"}],
        },
    }

    await wf.handle_pr_event(ctx, payload, action="synchronize")

    mock_gh.remove_label.assert_awaited_once_with("hiero", "bot", 15, "conflict", 42)
    mock_gh.add_label.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_redundant_api_calls_when_label_already_matches_state(mock_gh):
    ctx = _make_ctx()
    wf = ConflictLabelWorkflow(mock_gh, retry_delays=(0.0,))

    await wf.handle_pr_event(
        ctx,
        {
            "pull_request": {
                "number": 16,
                "draft": False,
                "mergeable": False,
                "mergeable_state": "dirty",
                "labels": [{"name": "conflict"}],
            }
        },
        action="opened",
    )
    await wf.handle_pr_event(
        ctx,
        {
            "pull_request": {
                "number": 17,
                "draft": False,
                "mergeable": True,
                "mergeable_state": "clean",
                "labels": [],
            }
        },
        action="opened",
    )

    mock_gh.add_label.assert_not_awaited()
    mock_gh.remove_label.assert_not_awaited()


@pytest.mark.asyncio
async def test_null_mergeable_refetches_and_applies_label_after_resolution(mock_gh):
    ctx = _make_ctx()
    wf = ConflictLabelWorkflow(mock_gh, retry_delays=(0.0, 0.0))
    mock_gh.get_pull_request = AsyncMock(
        side_effect=[
            {"number": 20, "draft": False, "mergeable": None, "mergeable_state": "unknown", "labels": []},
            {"number": 20, "draft": False, "mergeable": False, "mergeable_state": "dirty", "labels": []},
        ]
    )

    await wf.handle_pr_event(
        ctx,
        {
            "pull_request": {
                "number": 20,
                "draft": False,
                "mergeable": None,
                "mergeable_state": "unknown",
                "labels": [],
            }
        },
        action="opened",
    )

    assert mock_gh.get_pull_request.await_count == 2
    mock_gh.add_label.assert_awaited_once_with(
        "hiero", "bot", 20, "conflict", 42, create_if_missing=False
    )


@pytest.mark.asyncio
async def test_still_unknown_mergeable_after_retries_does_not_mutate_labels(mock_gh):
    ctx = _make_ctx()
    wf = ConflictLabelWorkflow(mock_gh, retry_delays=(0.0, 0.0))
    mock_gh.get_pull_request = AsyncMock(
        return_value={
            "number": 21,
            "draft": False,
            "mergeable": None,
            "mergeable_state": "unknown",
            "labels": [{"name": "conflict"}],
        }
    )

    await wf.handle_pr_event(
        ctx,
        {
            "pull_request": {
                "number": 21,
                "draft": False,
                "mergeable": None,
                "mergeable_state": "unknown",
                "labels": [{"name": "conflict"}],
            }
        },
        action="synchronize",
    )

    assert mock_gh.get_pull_request.await_count == 2
    mock_gh.add_label.assert_not_awaited()
    mock_gh.remove_label.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_repo_label_skips_without_creating(mock_gh):
    import httpx

    gh = GitHubClient()
    req = httpx.Request("GET", "https://api.github.com/repos/hiero/bot/labels/conflict")
    resp = httpx.Response(404, request=req)
    gh.get = AsyncMock(side_effect=httpx.HTTPStatusError("Not Found", request=req, response=resp))
    gh.post = AsyncMock()
    wf = ConflictLabelWorkflow(gh, retry_delays=(0.0,))

    await wf.handle_pr_event(
        _make_ctx(),
        {
            "pull_request": {
                "number": 22,
                "draft": False,
                "mergeable": False,
                "mergeable_state": "dirty",
                "labels": [],
            }
        },
        action="opened",
    )

    gh.post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["edited", "labeled", "unlabeled", "closed", "converted_to_draft"])
async def test_non_actionable_pr_actions_are_skipped(mock_gh, action):
    wf = ConflictLabelWorkflow(mock_gh, retry_delays=(0.0,))
    await wf.handle_pr_event(
        _make_ctx(),
        {
            "pull_request": {
                "number": 23,
                "draft": False,
                "mergeable": False,
                "mergeable_state": "dirty",
                "labels": [],
            }
        },
        action=action,
    )

    mock_gh.add_label.assert_not_awaited()
    mock_gh.get_pull_request.assert_not_awaited()


@pytest.mark.asyncio
async def test_draft_pr_and_disabled_config_are_skipped(mock_gh):
    wf = ConflictLabelWorkflow(mock_gh, retry_delays=(0.0,))

    await wf.handle_pr_event(
        _make_ctx(enabled=True),
        {
            "pull_request": {
                "number": 24,
                "draft": True,
                "mergeable": False,
                "mergeable_state": "dirty",
                "labels": [],
            }
        },
        action="synchronize",
    )
    await wf.handle_pr_event(
        _make_ctx(enabled=False),
        {
            "pull_request": {
                "number": 25,
                "draft": False,
                "mergeable": False,
                "mergeable_state": "dirty",
                "labels": [],
            }
        },
        action="opened",
    )

    mock_gh.add_label.assert_not_awaited()


@pytest.mark.asyncio
async def test_base_branch_push_reevaluates_open_non_draft_prs(mock_gh):
    ctx = _make_ctx()
    wf = ConflictLabelWorkflow(mock_gh, retry_delays=(0.0,))
    mock_gh.list_open_pull_requests = AsyncMock(
        return_value=[
            {"number": 30, "draft": False, "labels": []},
            {"number": 31, "draft": True, "labels": []},
            {"number": 32, "draft": False, "labels": [{"name": "conflict"}]},
        ]
    )
    mock_gh.get_pull_request = AsyncMock(
        side_effect=[
            {"number": 30, "draft": False, "mergeable": False, "mergeable_state": "dirty", "labels": []},
            {"number": 32, "draft": False, "mergeable": True, "mergeable_state": "clean", "labels": [{"name": "conflict"}]},
        ]
    )

    await wf.handle_push(ctx, {"ref": "refs/heads/main", "deleted": False})

    mock_gh.list_open_pull_requests.assert_awaited_once_with("hiero", "bot", 42, base="main")
    assert mock_gh.get_pull_request.await_count == 2
    mock_gh.add_label.assert_awaited_once_with(
        "hiero", "bot", 30, "conflict", 42, create_if_missing=False
    )
    mock_gh.remove_label.assert_awaited_once_with("hiero", "bot", 32, "conflict", 42)


@pytest.mark.asyncio
async def test_tag_and_deleted_branch_pushes_are_ignored(mock_gh):
    ctx = _make_ctx()
    wf = ConflictLabelWorkflow(mock_gh, retry_delays=(0.0,))
    mock_gh.list_open_pull_requests = AsyncMock(return_value=[])

    await wf.handle_push(ctx, {"ref": "refs/tags/v1.0.0", "deleted": False})
    await wf.handle_push(ctx, {"ref": "refs/heads/feature", "deleted": True})

    mock_gh.list_open_pull_requests.assert_not_awaited()


@pytest.mark.asyncio
async def test_webhook_router_dispatches_pr_and_push_to_conflict_workflow(mock_gh):
    ctx = _make_ctx(enabled=True)
    router = WebhookRouter(mock_gh, MagicMock())

    with (
        patch("app.github.webhooks.PullRequestWorkflow") as mock_pr,
        patch("app.github.webhooks.PRHealthWorkflow") as mock_health,
        patch("app.github.webhooks.ConflictLabelWorkflow") as mock_conflict,
    ):
        mock_pr.return_value.handle_pr_opened = AsyncMock()
        mock_health.return_value.score_pr = AsyncMock()
        mock_conflict.return_value.handle_pr_event = AsyncMock()
        mock_conflict.return_value.handle_push = AsyncMock()

        await router._dispatch(
            "pull_request",
            {"action": "synchronize", "pull_request": {"number": 9, "draft": False}},
            ctx,
        )
        await router._dispatch("push", {"ref": "refs/heads/main"}, ctx)

        mock_conflict.return_value.handle_pr_event.assert_awaited_once()
        mock_conflict.return_value.handle_push.assert_awaited_once()
