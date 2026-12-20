from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from app.config.schema import PrSizeConfig, RepoConfig, find_unknown_keys
from app.github.client import GitHubClient
from app.github.webhooks import WebhookRouter
from app.workflows.pr_size import PRSizeWorkflow


async def _label(gh, ctx, **pr):
    gh.get.return_value = {"state": "open", **pr}
    await PRSizeWorkflow(gh).label_pr(ctx, 7)


@pytest.fixture
def gh():
    client = AsyncMock(spec=GitHubClient)
    client.add_label.return_value = True
    return client


@pytest.fixture
def ctx():
    return {
        "owner": "org",
        "repo": "project",
        "installation_id": 42,
        "config": RepoConfig.model_validate({
            "repo": "org/project",
            "workflows": {"pr_size": {"enabled": True}},
        }),
    }


@pytest.mark.parametrize(("total", "label"), [
    (0, "size: S"), (49, "size: S"), (50, "size: M"), (199, "size: M"),
    (200, "size: L"), (499, "size: L"), (500, "size: XL"),
])
async def test_default_boundaries_sum_added_and_deleted_lines(gh, ctx, total, label):
    await _label(gh, ctx, additions=total // 2, deletions=total - total // 2)

    gh.get.assert_awaited_once_with("/repos/org/project/pulls/7", 42)
    gh.add_label.assert_awaited_once_with("org", "project", 7, label, 42, create_if_missing=False)
    gh.list_pr_files.assert_not_awaited()


async def test_custom_buckets_and_path_filter_replace_only_size_labels(gh, ctx):
    ctx["config"].workflows.pr_size = PrSizeConfig.model_validate({
        "enabled": True,
        "buckets": {"s": 5, "m": 10, "l": 15},
        "ignore_paths": ["docs/**", "package-lock.json"],
    })
    ctx["config"].labels.size_m = "medium diff"
    gh.list_pr_files.return_value = [
        {"filename": "src/main.py", "additions": 3, "deletions": 3},
        {"filename": "docs/guides/setup.md", "additions": 80, "deletions": 25},
        {"filename": "package-lock.json", "additions": 500, "deletions": 10},
    ]
    await _label(
        gh, ctx, additions=583, deletions=38, changed_files=3,
        labels=[{"name": "SIZE: S"}, {"name": "size: XL"}, {"name": "needs review"}],
    )

    gh.list_pr_files.assert_awaited_once_with("org", "project", 7, 42)
    gh.add_label.assert_awaited_once_with("org", "project", 7, "medium diff", 42, create_if_missing=False)
    assert [call.args[3] for call in gh.remove_label.await_args_list] == ["SIZE: S", "size: XL"]


@pytest.mark.parametrize(("pattern", "label"), [
    ("docs/*.md", "size: L"),
    ("docs/**/*.md", "size: M"),
    ("**/docs/**/*.md", "size: S"),
])
async def test_ignore_paths_respect_directory_boundaries(gh, ctx, pattern, label):
    ctx["config"].workflows.pr_size.ignore_paths = [pattern]
    gh.list_pr_files.return_value = [
        {"filename": "docs/setup.md", "additions": 500, "deletions": 0},
        {"filename": "docs/guides/setup.md", "additions": 200, "deletions": 0},
        {"filename": "src/docs/setup.md", "additions": 45, "deletions": 0},
        {"filename": "src/main.py", "additions": 10, "deletions": 0},
    ]
    await _label(gh, ctx, changed_files=4)

    gh.add_label.assert_awaited_once_with("org", "project", 7, label, 42, create_if_missing=False)


async def test_missing_target_label_preserves_existing_labels(gh, ctx):
    gh.add_label.return_value = False
    await _label(gh, ctx, additions=201, deletions=0, labels=[{"name": "size: S"}])

    gh.add_label.assert_awaited_once_with("org", "project", 7, "size: L", 42, create_if_missing=False)
    gh.remove_label.assert_not_awaited()


async def test_existing_target_is_kept_while_stale_size_is_removed(gh, ctx):
    await _label(gh, ctx, additions=5, deletions=5, labels=[{"name": "SIZE: S"}, {"name": "size: L"}])

    gh.add_label.assert_not_awaited()
    gh.remove_label.assert_awaited_once_with("org", "project", 7, "size: L", 42)


async def test_incomplete_file_listing_skips_label_changes(gh, ctx):
    gh.list_pr_files.return_value = [{"filename": "small.py", "additions": 5, "deletions": 5}]
    await _label(gh, ctx, changed_files=2)

    gh.list_pr_files.assert_awaited_once_with("org", "project", 7, 42)
    gh.add_label.assert_not_awaited()
    gh.remove_label.assert_not_awaited()


async def test_missing_diff_totals_use_complete_file_listing(gh, ctx):
    gh.list_pr_files.return_value = [{"filename": "small.py", "additions": 45, "deletions": 5}]
    await _label(gh, ctx, changed_files=1)

    gh.add_label.assert_awaited_once_with("org", "project", 7, "size: M", 42, create_if_missing=False)


async def test_file_limit_without_expected_count_cannot_be_verified(gh, ctx):
    gh.list_pr_files.return_value = [{"filename": "file.py", "additions": 1, "deletions": 0}] * 3000
    await _label(gh, ctx)

    gh.add_label.assert_not_awaited()
    gh.remove_label.assert_not_awaited()


@pytest.mark.parametrize("pr", [{"state": "closed"}, {"draft": True}])
async def test_live_pr_must_still_be_open_and_not_draft(gh, ctx, pr):
    await _label(gh, ctx, additions=5, deletions=5, **pr)

    gh.add_label.assert_not_awaited()
    gh.remove_label.assert_not_awaited()


async def test_disabled_workflow_skips_api(gh, ctx):
    ctx["config"].workflows.pr_size.enabled = False
    await PRSizeWorkflow(gh).label_pr(ctx, 7)

    gh.get.assert_not_awaited()
    gh.list_pr_files.assert_not_awaited()
    gh.add_label.assert_not_awaited()


@pytest.mark.parametrize(("action", "draft", "labels_pr"), [
    ("opened", False, True), ("reopened", False, True), ("synchronize", False, True),
    ("ready_for_review", False, True), ("opened", True, False), ("synchronize", True, False),
    ("closed", False, False), ("labeled", False, False),
])
async def test_dispatch_size_label_independent_of_quality_and_health(gh, ctx, action, draft, labels_pr):
    ctx["config"].workflows.pull_request.enabled = False
    ctx["config"].workflows.pr_health.enabled = False
    router = WebhookRouter(gh, MagicMock())
    with patch.object(PRSizeWorkflow, "label_pr", new_callable=AsyncMock) as label_pr:
        pr = {"number": 7, "state": "open", "draft": draft}
        await router._dispatch("pull_request", {"action": action, "pull_request": pr}, ctx)

    if labels_pr:
        label_pr.assert_awaited_once_with(ctx, 7)
    else:
        label_pr.assert_not_awaited()


def test_config_validates_bucket_order_and_measure():
    assert not RepoConfig(repo="org/project").workflows.pr_size.enabled
    assert find_unknown_keys({"workflows": {"pr_size": {"buckets": {"s": 8}}}}, RepoConfig) == []
    with pytest.raises(ValidationError, match="must increase"):
        PrSizeConfig.model_validate({"buckets": {"s": 199}})
    with pytest.raises(ValidationError, match="total"):
        PrSizeConfig.model_validate({"measure": "file_count"})
