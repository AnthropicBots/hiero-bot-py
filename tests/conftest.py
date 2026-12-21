# tests/conftest.py

import logging
import types
from datetime import UTC, datetime
from unittest.mock import DEFAULT, AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.auth.sync import clear_sync_cache
from app.config.schema import RepoConfig
from app.db.database import Base
from app.utils.settings import settings


@pytest_asyncio.fixture
async def db():
    clear_sync_cache()
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()
    clear_sync_cache()


@pytest.fixture
def mock_gh():
    gh = AsyncMock()
    gh.post_comment = AsyncMock()
    gh.request_reviewers = AsyncMock()
    gh.list_issue_comments = AsyncMock(return_value=[])
    gh.update_comment = AsyncMock()
    own_events: dict[int, list[dict]] = {}

    def own_event(number, kind, **extra):
        own_events.setdefault(number, []).append(
            {
                "event": kind,
                "created_at": datetime.now(UTC).isoformat(),
                "actor": {"login": "hiero-bot[bot]", "type": "Bot"},
                "performed_via_github_app": {"id": settings.github_app_id},
                **extra,
            }
        )

    async def add_label(
        owner, repo, number, label, installation_id, *, create_if_missing=False
    ):
        assert not create_if_missing
        own_event(number, "labeled", label={"name": label})
        return True

    async def remove_assignees(owner, repo, number, logins, installation_id):
        for login in logins:
            own_event(number, "unassigned", assignee={"login": login})

    async def timeline(owner, repo, number, installation_id):
        if number not in own_events:
            return DEFAULT  # fall back to whatever the test configured
        return [*gh.list_issue_timeline.return_value, *own_events[number]]

    gh.list_issue_timeline = AsyncMock(return_value=[], side_effect=timeline)
    gh.add_label = AsyncMock(side_effect=add_label)
    gh.remove_label = AsyncMock()
    gh.add_assignees = AsyncMock()
    gh.count_assigned_open_issues = AsyncMock(return_value=0)
    gh.remove_assignees = AsyncMock(side_effect=remove_assignees)
    gh.close_issue = AsyncMock()
    gh.list_issues = AsyncMock(return_value=[])
    gh.list_labels = AsyncMock(return_value=[])
    gh.list_pr_files = AsyncMock(return_value=[])
    gh.list_pr_commits = AsyncMock(return_value=[])
    gh.list_pr_reviews = AsyncMock(return_value=[])
    gh.get_combined_status = AsyncMock(return_value={"statuses": []})
    gh.get_user = AsyncMock(
        return_value={
            "login": "alice",
            "type": "User",
            "created_at": "2020-01-01T00:00:00Z",
            "public_repos": 10,
        }
    )
    gh.get_collaborator_permission = AsyncMock(return_value="write")
    gh.list_team_members = AsyncMock(return_value=[{"login": "mentor1"}])
    gh.get_file_content = AsyncMock(return_value=None)
    gh.get = AsyncMock(return_value=[])

    async def get_issue(owner, repo, number, installation_id):
        # By default an issue is whatever the (possibly re-stubbed) listing says.
        for issue in await gh.list_issues(owner, repo, installation_id):
            if issue.get("number") == number:
                return issue
        return {"number": number}

    gh.get_issue = AsyncMock(side_effect=get_issue)

    return gh


@pytest.fixture
def base_config():
    return RepoConfig.model_validate(
        {
            "repo": "hiero/sdk-js",
            "workflows": {
                "onboarding": {
                    "enabled": True,
                    "check_human_contributors": True,
                    "minimum_account_age_days": 0,
                    "minimum_public_contributions": 0,
                    "auto_assign_mentor": False,
                    "mentor_assignment_strategy": "round-robin",
                },
                "pull_request": {"enabled": True},
                "progression": {
                    "enabled": True,
                    "recommend_issues_after_merge": True,
                    "recommendation_count": 3,
                    "roles": {
                        "triager": {
                            "min_merged_prs": 3,
                            "min_reviews": 2,
                            "min_active_days": 1,
                        },
                        "admin": {
                            "min_merged_prs": 15,
                            "min_reviews": 10,
                            "min_active_days": 30,
                        },
                        "maintainer": {
                            "min_merged_prs": 50,
                            "min_reviews": 30,
                            "min_active_days": 60,
                        },
                    },
                    "celebrate_milestones": True,
                },
                "issue_management": {
                    "enabled": True,
                    "stale_issue_days": 60,
                    "close_stale_after_days": 7,
                    "stale_label": "stale",
                    "exempt_labels": ["pinned", "security"],
                    "auto_unassign_inactive_days": 14,
                    "count_bot_comments_as_activity": False,
                    "label_escalation_rules": [],
                },
                "pr_health": {"enabled": True},
            },
        }
    )


@pytest.fixture
def ctx(base_config, db):
    # Provide a premium account so that premium-gated steps (reviewer assignment,
    # health scoring) run in unit tests that exercise the full dispatch path.
    premium_account = types.SimpleNamespace(plan_tier="premium")
    return {
        "owner": "hiero",
        "repo": "sdk-js",
        "installation_id": 42,
        "config": base_config,
        "db": db,
        "account": premium_account,
    }


@pytest.fixture
def hiero_caplog(caplog):
    """Capture hiero logs without enabling propagation to the root logger."""
    hiero_logger = logging.getLogger("hiero")
    hiero_logger.addHandler(caplog.handler)

    try:
        yield caplog
    finally:
        hiero_logger.removeHandler(caplog.handler)
