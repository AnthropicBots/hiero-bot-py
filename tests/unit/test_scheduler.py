# tests/unit/test_scheduler.py — scheduled stale scan

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from app.db.models import WebhookDelivery
from app.scheduler.jobs import BotScheduler, ScanSummary


def make_loader(config=None, side_effect=None):
    loader = MagicMock()
    if side_effect is not None:
        loader.load = AsyncMock(side_effect=side_effect)
    else:
        loader.load = AsyncMock(return_value=config)
    loader.clear = MagicMock()
    return loader


@pytest.fixture
def gh_with_one_repo():
    gh = AsyncMock()
    gh.list_installations = AsyncMock(return_value=[{"id": 42}])
    gh.list_installation_repos = AsyncMock(
        return_value=[{"full_name": "hiero/sdk-js"}]
    )
    gh.list_issues = AsyncMock(return_value=[])
    return gh


@pytest.mark.asyncio
async def test_config_is_loaded_with_installation_id(gh_with_one_repo, base_config):
    """Regression for #39 — the scan authenticated as the app and always 404'd."""
    loader = make_loader(base_config)
    scheduler = BotScheduler(gh_with_one_repo, loader)

    await scheduler.run_stale_scan()

    loader.load.assert_awaited_once_with("hiero", "sdk-js", 42)


@pytest.mark.asyncio
async def test_scan_reports_scanned_repos(gh_with_one_repo, base_config):
    scheduler = BotScheduler(gh_with_one_repo, make_loader(base_config))

    summary = await scheduler.run_stale_scan()

    assert summary.installations == 1
    assert summary.repos_scanned == 1
    assert summary.repos_failed == 0


@pytest.mark.asyncio
async def test_repo_without_config_is_skipped(gh_with_one_repo):
    scheduler = BotScheduler(gh_with_one_repo, make_loader(None))

    summary = await scheduler.run_stale_scan()

    assert summary.repos_skipped == 1
    assert summary.repos_scanned == 0


@pytest.mark.asyncio
async def test_repo_with_issue_management_disabled_is_skipped(
    gh_with_one_repo, base_config
):
    base_config.workflows.issue_management.enabled = False
    scheduler = BotScheduler(gh_with_one_repo, make_loader(base_config))

    summary = await scheduler.run_stale_scan()

    assert summary.repos_skipped == 1


@pytest.mark.asyncio
async def test_one_failing_repo_does_not_abort_the_scan(base_config):
    gh = AsyncMock()
    gh.list_installations = AsyncMock(return_value=[{"id": 42}])
    gh.list_installation_repos = AsyncMock(
        return_value=[{"full_name": "hiero/broken"}, {"full_name": "hiero/sdk-js"}]
    )
    gh.list_issues = AsyncMock(return_value=[])

    loader = make_loader(side_effect=[RuntimeError("boom"), base_config])
    scheduler = BotScheduler(gh, loader)

    summary = await scheduler.run_stale_scan()

    assert summary.repos_failed == 1
    assert summary.repos_scanned == 1


@pytest.mark.asyncio
async def test_malformed_repo_entry_is_skipped(base_config):
    gh = AsyncMock()
    gh.list_installations = AsyncMock(return_value=[{"id": 42}])
    gh.list_installation_repos = AsyncMock(return_value=[{"name": "no-full-name"}])

    loader = make_loader(base_config)
    scheduler = BotScheduler(gh, loader)

    summary = await scheduler.run_stale_scan()

    assert summary.repos_skipped == 1
    loader.load.assert_not_awaited()


@pytest.mark.asyncio
async def test_installation_listing_failure_returns_empty_summary():
    gh = AsyncMock()
    gh.list_installations = AsyncMock(side_effect=RuntimeError("api down"))

    scheduler = BotScheduler(gh, make_loader(None))
    summary = await scheduler.run_stale_scan()

    assert summary.installations == 0
    assert summary.repos_scanned == 0


@pytest.mark.asyncio
async def test_repo_listing_failure_skips_that_installation(base_config):
    gh = AsyncMock()
    gh.list_installations = AsyncMock(return_value=[{"id": 1}, {"id": 2}])
    gh.list_installation_repos = AsyncMock(
        side_effect=[RuntimeError("no access"), [{"full_name": "hiero/sdk-js"}]]
    )
    gh.list_issues = AsyncMock(return_value=[])

    scheduler = BotScheduler(gh, make_loader(base_config))
    summary = await scheduler.run_stale_scan()

    assert summary.installations == 2
    assert summary.repos_scanned == 1


@pytest.mark.asyncio
async def test_installation_without_id_is_ignored(base_config):
    gh = AsyncMock()
    gh.list_installations = AsyncMock(return_value=[{"account": "orphan"}])
    gh.list_installation_repos = AsyncMock(return_value=[])

    scheduler = BotScheduler(gh, make_loader(base_config))
    summary = await scheduler.run_stale_scan()

    gh.list_installation_repos.assert_not_awaited()
    assert summary.repos_scanned == 0


def test_summary_accumulates_counts():
    summary = ScanSummary()
    summary.add({"stale_marked": 2, "closed": 1, "unassigned": 0})
    summary.add({"stale_marked": 3, "closed": 0, "unassigned": 4})

    assert summary.as_dict()["stale_marked"] == 5
    assert summary.as_dict()["closed"] == 1
    assert summary.as_dict()["unassigned"] == 4


def test_flush_config_cache_clears_loader():
    loader = make_loader(None)
    scheduler = BotScheduler(AsyncMock(), loader)

    import asyncio

    asyncio.run(scheduler._flush_config_cache())

    loader.clear.assert_called_once()


def test_start_registers_scheduler_jobs():
    scheduler = BotScheduler(AsyncMock(), make_loader(None))

    with (
        patch.object(scheduler._scheduler, "add_job") as mock_add_job,
        patch.object(scheduler._scheduler, "start") as mock_start,
    ):
        scheduler.start()

    assert mock_add_job.call_count == 9
    mock_start.assert_called_once()

    stale_job = mock_add_job.call_args_list[0].kwargs
    cache_job = mock_add_job.call_args_list[1].kwargs
    session_gc_job = mock_add_job.call_args_list[2].kwargs
    contribution_backfill_job = mock_add_job.call_args_list[3].kwargs
    activity_reconcile_job = mock_add_job.call_args_list[4].kwargs
    milestone_notice_job = mock_add_job.call_args_list[5].kwargs
    progression_notification_job = mock_add_job.call_args_list[6].kwargs
    pr_health_ci_job = mock_add_job.call_args_list[7].kwargs

    assert progression_notification_job["id"] == "progression_notifications"
    assert progression_notification_job["minutes"] == 1
    assert progression_notification_job["coalesce"] is True
    assert progression_notification_job["max_instances"] == 1

    assert pr_health_ci_job["id"] == "pr_health_ci"
    assert pr_health_ci_job["seconds"] == 30
    assert pr_health_ci_job["coalesce"] is True
    assert pr_health_ci_job["max_instances"] == 1

    assert stale_job["id"] == "stale_scan"
    assert stale_job["coalesce"] is True
    assert stale_job["max_instances"] == 1
    assert stale_job["misfire_grace_time"] == 3600

    assert cache_job["id"] == "config_cache_flush"
    assert cache_job["coalesce"] is True
    assert cache_job["max_instances"] == 1

    assert session_gc_job["id"] == "session_gc"
    assert session_gc_job["coalesce"] is True
    assert contribution_backfill_job["id"] == "contribution_backfill"
    assert contribution_backfill_job["coalesce"] is True
    assert contribution_backfill_job["max_instances"] == 1
    assert activity_reconcile_job["id"] == "active_days_reconcile"
    assert activity_reconcile_job["hours"] == 1
    assert activity_reconcile_job["coalesce"] is True
    assert activity_reconcile_job["max_instances"] == 1
    assert milestone_notice_job["id"] == "milestone_notices"
    assert milestone_notice_job["coalesce"] is True
    assert milestone_notice_job["max_instances"] == 1
    assert session_gc_job["max_instances"] == 1

    session_gc_call = mock_add_job.call_args_list[2]
    assert session_gc_call.args[0] == scheduler.run_session_gc

    trigger = session_gc_call.args[1]
    fields = {field.name: field for field in trigger.fields}
    assert fields["hour"].expressions[0].first == 3
    assert fields["minute"].expressions[0].first == 0
    assert str(trigger.timezone) == "UTC"

    stale_call = mock_add_job.call_args_list[0]
    assert stale_call.args[0] == scheduler.run_stale_scan

    stale_trigger = stale_call.args[1]
    stale_fields = {field.name: field for field in stale_trigger.fields}
    assert stale_fields["hour"].expressions[0].first == 2
    assert stale_fields["minute"].expressions[0].first == 0
    assert str(stale_trigger.timezone) == "UTC"

    delivery_gc_call = mock_add_job.call_args_list[8]
    assert delivery_gc_call.kwargs["id"] == "webhook_delivery_gc"
    assert delivery_gc_call.kwargs["coalesce"] is True
    assert delivery_gc_call.kwargs["max_instances"] == 1
    assert delivery_gc_call.args[0] == scheduler.run_webhook_delivery_gc
    delivery_trigger = delivery_gc_call.args[1]
    assert str(delivery_trigger) == "cron[hour='4', minute='0']"
    assert str(delivery_trigger.timezone) == "UTC"


async def test_webhook_delivery_gc_removes_only_expired_records(db):
    scheduler = BotScheduler(AsyncMock(), make_loader(None))
    now = datetime(2026, 1, 20, tzinfo=UTC)
    cutoff = now - timedelta(days=7)
    db.add_all(
        [
            WebhookDelivery(id="expired", received_at=cutoff - timedelta(microseconds=1)),
            WebhookDelivery(id="boundary", received_at=cutoff),
            WebhookDelivery(id="recent", event="issues", received_at=now),
        ]
    )
    await db.commit()

    with (
        patch("app.scheduler.jobs.AsyncSessionLocal", return_value=db),
        patch("app.scheduler.jobs.datetime") as clock,
    ):
        clock.now.return_value = now
        assert await scheduler.run_webhook_delivery_gc() == 1
        assert await scheduler.run_webhook_delivery_gc() == 0

    remaining = await db.scalars(select(WebhookDelivery.id))
    assert set(remaining) == {"boundary", "recent"}


def test_summary_reports_errors():
    summary = ScanSummary()

    assert summary.as_dict()["errors"] == 0

    summary.add({"stale_marked": 1, "errors": 2})
    summary.add({"errors": 1})

    assert summary.as_dict()["errors"] == 3
