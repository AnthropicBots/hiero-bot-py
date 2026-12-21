# tests/unit/test_installation_webhooks.py — Installation webhook unit tests

import base64
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.auth.sync import get_user_authorized_accounts
from app.config.loader import ConfigInvalid, ConfigLoader
from app.db.database import Base
from app.db.models import Account, AccountRepo, AccountUser, User
from app.github.webhooks import WebhookRouter
from app.utils.access import get_authorized_access


@pytest.mark.asyncio
async def test_handle_installation_created_and_deleted(db):
    gh = MagicMock()
    config_loader = MagicMock()
    router = WebhookRouter(gh, config_loader)

    created_payload = {
        "action": "created",
        "installation": {
            "id": 8888,
            "created_at": "2026-12-15T12:00:00Z",
            "account": {
                "id": 7777,
                "login": "testorg",
                "type": "Organization",
            },
        },
        "repositories": [{"name": "repo1"}, {"name": "repo2"}],
    }

    res = await router._handle_installation(created_payload, db)
    assert res == {"ok": True, "action": "created"}

    acc = await db.scalar(
        select(Account).where(Account.github_installation_id == 8888)
    )
    assert acc is not None
    assert acc.org_login == "testorg"
    assert acc.installed_at == datetime(2026, 12, 15, 12, tzinfo=UTC)

    deleted_payload = {
        "action": "deleted",
        "installation": {"id": 8888},
    }

    res_del = await router._handle_installation(deleted_payload, db)
    assert res_del == {"ok": True, "action": "deleted"}


@pytest.mark.asyncio
async def test_installation_webhook_corrects_oauth_timestamps_and_initial_repo_boundary(
    db,
):
    router = WebhookRouter(MagicMock(), MagicMock())
    account = Account(
        github_installation_id=18889,
        github_account_id=17778,
        org_login="timestamporg",
        installed_at=datetime(2026, 12, 19, tzinfo=UTC),
    )
    db.add(account)
    await db.flush()
    existing_repo = AccountRepo(
        account_id=account.id,
        repo_name="existing-repo",
        created_at=datetime(2026, 12, 19, tzinfo=UTC),
    )
    db.add(existing_repo)
    await db.commit()

    installed_at = datetime(2026, 12, 14, 12, tzinfo=UTC)
    result = await router._handle_installation(
        {
            "action": "created",
            "installation": {
                "id": 18889,
                "created_at": installed_at.isoformat(),
                "account": {
                    "id": 17778,
                    "login": "timestamporg",
                    "type": "Organization",
                },
            },
            "repositories": [
                {"name": "existing-repo"},
                {"name": "new-repo"},
            ],
        },
        db,
    )

    assert result == {"ok": True, "action": "created"}
    account = await db.scalar(
        select(Account).where(Account.github_installation_id == 18889)
    )
    assert account is not None
    assert account.installed_at == installed_at

    repos = (
        await db.scalars(
            select(AccountRepo)
            .where(AccountRepo.account_id == account.id)
            .order_by(AccountRepo.repo_name)
            .execution_options(populate_existing=True)
        )
    ).all()
    assert [(repo.repo_name, repo.created_at) for repo in repos] == [
        ("existing-repo", installed_at),
        ("new-repo", installed_at),
    ]


@pytest.mark.asyncio
async def test_handle_installation_repositories_added_and_removed(db):
    gh = MagicMock()
    config_loader = MagicMock()
    router = WebhookRouter(gh, config_loader)

    acc = Account(
        github_installation_id=9999,
        org_login="repoorg",
        plan_tier="free",
    )
    db.add(acc)
    await db.commit()
    await db.refresh(acc)

    added_payload = {
        "action": "added",
        "installation": {"id": 9999},
        "repositories_added": [{"name": "repo-added"}],
    }

    res_add = await router._handle_installation_repositories(added_payload, db)
    assert res_add == {"ok": True, "action": "added"}

    removed_payload = {
        "action": "removed",
        "installation": {"id": 9999},
        "repositories_removed": [{"name": "repo-added"}],
    }

    res_rem = await router._handle_installation_repositories(removed_payload, db)
    assert res_rem == {"ok": True, "action": "removed"}


@pytest.mark.asyncio
async def test_repository_addition_recovers_missing_installation_account(db):
    router = WebhookRouter(MagicMock(), MagicMock())

    payload = {
        "action": "added",
        "installation": {
            "id": 39997,
            "account": {
                "id": 38887,
                "login": "added-org",
                "type": "Organization",
            },
        },
        "repositories_added": [{"name": "added-repo"}],
    }

    result = await router._handle_installation_repositories(payload, db)

    assert result == {"ok": True, "action": "added"}

    account = await db.scalar(
        select(Account).where(
            Account.github_installation_id == 39997
        )
    )

    assert account is not None
    assert account.org_login == "added-org"

    repo = await db.scalar(
        select(AccountRepo).where(
            AccountRepo.account_id == account.id,
            AccountRepo.repo_name == "added-repo",
        )
    )

    assert repo is not None


@pytest.mark.asyncio
async def test_repository_removal_recovers_missing_installation_account(db):
    router = WebhookRouter(MagicMock(), MagicMock())

    payload = {
        "action": "removed",
        "installation": {
            "id": 39998,
            "account": {
                "id": 38888,
                "login": "removed-org",
                "type": "Organization",
            },
        },
        "repositories_removed": [{"name": "removed-repo"}],
    }

    result = await router._handle_installation_repositories(payload, db)

    assert result == {"ok": True, "action": "removed"}

    account = await db.scalar(
        select(Account).where(
            Account.github_installation_id == 39998
        )
    )

    assert account is not None
    assert account.org_login == "removed-org"

    repo = await db.scalar(
        select(AccountRepo).where(
            AccountRepo.account_id == account.id,
            AccountRepo.repo_name == "removed-repo",
        )
    )

    assert repo is None


@pytest.mark.asyncio
async def test_config_change_invalidates_cache_before_loading(db):
    gh = MagicMock()
    config_loader = MagicMock()
    invalidated = False

    def invalidate(owner, repo):
        nonlocal invalidated
        invalidated = True

    async def load(owner, repo, installation_id):
        assert invalidated is True
        return {"enabled": True}

    config_loader.invalidate.side_effect = invalidate
    config_loader.load.side_effect = load

    router = WebhookRouter(gh, config_loader)

    payload = {
        "repository": {
            "owner": {"login": "testorg"},
            "name": "testrepo",
        },
        "installation": {"id": 8888},
        "commits": [
            {
                "added": [".github/hiero-bot.yml"],
                "modified": [],
                "removed": [],
            }
        ],
    }

    request = MagicMock()
    request.body = AsyncMock(return_value=b"")
    router._verify_signature = MagicMock()
    request.headers = {
        "X-GitHub-Event": "push",
        "X-GitHub-Delivery": "config-change",
    }
    request.json = AsyncMock(return_value=payload)

    result = await router.handle(request, db)

    assert result == {"ok": True}
    config_loader.invalidate.assert_called_once_with("testorg", "testrepo")
    config_loader.load.assert_called_once_with("testorg", "testrepo", 8888)


@pytest.mark.asyncio
async def test_invalid_config_is_acknowledged_without_retrying(db, monkeypatch):
    from app.github import webhooks as webhooks_module

    webhook_log = Mock()
    monkeypatch.setattr(webhooks_module, "log", webhook_log)

    gh = MagicMock()
    config_loader = MagicMock()

    async def load(owner, repo, installation_id):
        raise ConfigInvalid(
            f"{owner}/{repo}",
            "workflows.pull_request.enabled: Input should be a valid boolean",
        )

    config_loader.load = AsyncMock(side_effect=load)
    router = WebhookRouter(gh, config_loader)

    payload = {
        "repository": {
            "owner": {"login": "testorg"},
            "name": "testrepo",
        },
        "installation": {"id": 8888},
    }

    request = MagicMock()
    request.body = AsyncMock(return_value=b"")
    router._verify_signature = MagicMock()
    request.json = AsyncMock(return_value=payload)

    for index in range(3):
        request.headers = {
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": f"invalid-config-{index}",
        }
        result = await router.handle(request, db)
        assert result == {"ok": True, "skipped": "invalid config"}

    assert config_loader.load.await_count == 3
    webhook_log.error.assert_not_called()


@pytest.mark.asyncio
async def test_push_config_change_invalidates_real_invalid_config_cache(db):
    invalid_content = base64.b64encode(b"- invalid\n").decode()
    valid_content = base64.b64encode(
        b'repo: "testorg/testrepo"\nworkflows: {}\n'
    ).decode()

    gh = MagicMock()
    gh.get_file_content = AsyncMock(
        side_effect=[invalid_content, valid_content]
    )
    config_loader = ConfigLoader(gh)
    router = WebhookRouter(gh, config_loader)

    # Prime the real loader with an invalid configuration.
    with pytest.raises(ConfigInvalid):
        await config_loader.load("testorg", "testrepo", 8888)

    # A second load should use the cached invalid result.
    with pytest.raises(ConfigInvalid):
        await config_loader.load("testorg", "testrepo", 8888)

    assert gh.get_file_content.await_count == 1

    payload = {
        "repository": {
            "owner": {"login": "testorg"},
            "name": "testrepo",
        },
        "installation": {"id": 8888},
        "commits": [
            {
                "added": [],
                "modified": [".github/hiero-bot.yml"],
                "removed": [],
            }
        ],
    }

    request = MagicMock()
    request.body = AsyncMock(return_value=b"")
    request.headers = {
        "X-GitHub-Event": "push",
        "X-GitHub-Delivery": "recover-invalid-config",
    }
    request.json = AsyncMock(return_value=payload)
    router._verify_signature = MagicMock()

    result = await router.handle(request, db)

    assert result == {"ok": True}
    assert gh.get_file_content.await_count == 2

    # The valid configuration should now be cached.
    cached = await config_loader.load("testorg", "testrepo", 8888)

    assert cached is not None
    assert cached.repo == "testorg/testrepo"
    assert gh.get_file_content.await_count == 2


@pytest.mark.asyncio
async def test_repository_removal_webhook_revokes_dashboard_access_with_stale_cache(db):
    router = WebhookRouter(MagicMock(), MagicMock())

    user = User(github_user_id=9901, github_login="webhook-test-user")
    db.add(user)
    await db.commit()
    await db.refresh(user)

    account = Account(
        github_installation_id=9901,
        org_login="webhook-org",
        plan_tier="free",
    )
    db.add(account)
    await db.commit()
    await db.refresh(account)

    db.add(
        AccountUser(
            account_id=account.id,
            user_id=user.id,
            authorized=True,
        )
    )
    db.add(
        AccountRepo(
            account_id=account.id,
            repo_name="private-repo",
        )
    )
    await db.commit()

    # Populate the authorization cache before the webhook arrives.
    cached = await get_user_authorized_accounts(user, db)
    assert cached[0]["repos"] == ["private-repo"]

    result = await router._handle_installation_repositories(
        {
            "action": "removed",
            "installation": {"id": 9901},
            "repositories_removed": [{"name": "private-repo"}],
        },
        db,
    )

    assert result == {"ok": True, "action": "removed"}

    # The existing cache must still contain the old repository.
    cached = await get_user_authorized_accounts(user, db)
    assert cached[0]["repos"] == ["private-repo"]

    # Dashboard authorization must reflect the database update.
    access = await get_authorized_access(user, db)

    assert access.owners == {"webhook-org"}
    assert access.repos == {}


@pytest.mark.asyncio
async def test_installation_deletion_webhook_revokes_dashboard_access_with_stale_cache(
    db,
):
    router = WebhookRouter(MagicMock(), MagicMock())

    user = User(github_user_id=9902, github_login="deletion-test-user")
    db.add(user)
    await db.commit()
    await db.refresh(user)

    account = Account(
        github_installation_id=9902,
        org_login="deleted-org",
        plan_tier="free",
    )
    db.add(account)
    await db.commit()
    await db.refresh(account)

    db.add(
        AccountUser(
            account_id=account.id,
            user_id=user.id,
            authorized=True,
        )
    )
    db.add(
        AccountRepo(
            account_id=account.id,
            repo_name="private-repo",
        )
    )
    await db.commit()

    # Populate the authorization cache before installation deletion.
    cached = await get_user_authorized_accounts(user, db)
    assert cached[0]["repos"] == ["private-repo"]

    result = await router._handle_installation(
        {
            "action": "deleted",
            "installation": {"id": 9902},
        },
        db,
    )

    assert result == {"ok": True, "action": "deleted"}

    # The existing cache must still contain the old installation.
    cached = await get_user_authorized_accounts(user, db)
    assert cached[0]["repos"] == ["private-repo"]

    # Dashboard authorization must reject the deleted installation.
    access = await get_authorized_access(user, db)

    assert access.owners == set()
    assert access.repos == {}


@pytest.mark.asyncio
async def test_repository_addition_is_persisted_after_session_closes(tmp_path):
    database_path = tmp_path / "repository-persistence.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{database_path}",
    )

    router = WebhookRouter(MagicMock(), MagicMock())

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with AsyncSession(
            engine,
            expire_on_commit=False,
        ) as setup_session:
            account = Account(
                github_installation_id=29999,
                org_login="persistedorg",
                plan_tier="free",
            )
            setup_session.add(account)
            await setup_session.commit()
            await setup_session.refresh(account)

        payload = {
            "action": "added",
            "installation": {"id": 29999},
            "repositories_added": [{"name": "persisted-repo"}],
        }

        async with AsyncSession(
            engine,
            expire_on_commit=False,
        ) as session:
            result = await router._handle_installation_repositories(
                payload,
                session,
            )

            assert result == {"ok": True, "action": "added"}

        async with AsyncSession(engine) as verification_session:
            account = await verification_session.scalar(
                select(Account).where(
                    Account.github_installation_id == 29999
                )
            )
            assert account is not None

            repo = await verification_session.scalar(
                select(AccountRepo).where(
                    AccountRepo.account_id == account.id,
                    AccountRepo.repo_name == "persisted-repo",
                )
            )

            assert repo is not None

    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_installation_creation_supports_active_transaction(db):
    router = WebhookRouter(MagicMock(), MagicMock())

    payload = {
        "action": "created",
        "installation": {
            "id": 18888,
            "account": {
                "id": 17777,
                "login": "activeorg",
                "type": "Organization",
            },
        },
        "repositories": [{"name": "active-repo"}],
    }

    async with db.begin():
        result = await router._handle_installation(payload, db)

        assert result == {"ok": True, "action": "created"}
        assert db.in_transaction()

        account = await db.scalar(
            select(Account).where(Account.github_installation_id == 18888)
        )
        assert account is not None

        repo = await db.scalar(
            select(AccountRepo).where(
                AccountRepo.account_id == account.id,
                AccountRepo.repo_name == "active-repo",
            )
        )
        assert repo is not None


@pytest.mark.asyncio
async def test_repository_addition_does_not_commit_outer_transaction(db):
    router = WebhookRouter(MagicMock(), MagicMock())

    account = Account(
        github_installation_id=19999,
        org_login="transactionorg",
        plan_tier="free",
    )
    db.add(account)
    await db.commit()
    await db.refresh(account)

    account_id = account.id

    payload = {
        "action": "added",
        "installation": {"id": 19999},
        "repositories_added": [{"name": "transaction-repo"}],
    }

    outer_transaction = await db.begin_nested()

    result = await router._handle_installation_repositories(payload, db)

    assert result == {"ok": True, "action": "added"}

    repo = await db.scalar(
        select(AccountRepo).where(
            AccountRepo.account_id == account_id,
            AccountRepo.repo_name == "transaction-repo",
        )
    )
    assert repo is not None

    await outer_transaction.rollback()
    await db.rollback()

    repo = await db.scalar(
        select(AccountRepo).where(
            AccountRepo.account_id == account_id,
            AccountRepo.repo_name == "transaction-repo",
        )
    )
    assert repo is None


@pytest.mark.asyncio
async def test_installation_creation_preserves_external_transaction(tmp_path):
    database_path = tmp_path / "external-transaction.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{database_path}",
    )

    router = WebhookRouter(MagicMock(), MagicMock())

    payload = {
        "action": "created",
        "installation": {
            "id": 38888,
            "account": {
                "id": 37777,
                "login": "externaltransactionorg",
                "type": "Organization",
            },
        },
        "repositories": [{"name": "external-transaction-repo"}],
    }

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with engine.connect() as connection:
            outer_transaction = await connection.begin()

            async with AsyncSession(
                bind=connection,
                expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            ) as session:
                await session.execute(select(1))

                assert session.in_transaction()
                assert outer_transaction.is_active

                result = await router._handle_installation(payload, session)

                assert result == {"ok": True, "action": "created"}
                assert outer_transaction.is_active

                account = await session.scalar(
                    select(Account).where(
                        Account.github_installation_id == 38888
                    )
                )
                assert account is not None

                repo = await session.scalar(
                    select(AccountRepo).where(
                        AccountRepo.account_id == account.id,
                        AccountRepo.repo_name == "external-transaction-repo",
                    )
                )
                assert repo is not None

            assert outer_transaction.is_active

            await outer_transaction.rollback()

        async with AsyncSession(engine) as verification_session:
            account = await verification_session.scalar(
                select(Account).where(
                    Account.github_installation_id == 38888
                )
            )

            assert account is None

    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_installation_creation_rejects_invalid_payload(db):
    router = WebhookRouter(MagicMock(), MagicMock())

    payload = {
        "action": "created",
        "installation": {
            "id": 48888,
            "account": {
                "id": 47777,
                "login": "invalidorg",
                "type": "Organization",
            },
        },
        "repositories": [{"name": ""}],
    }

    with pytest.raises(HTTPException) as exc_info:
        await router._handle_installation(payload, db)

    assert exc_info.value.status_code == 400
    assert "repository name is empty or too long" in exc_info.value.detail


@pytest.mark.asyncio
async def test_handle_installation_suspend_and_unsuspend(db):
    gh = MagicMock()
    config_loader = MagicMock()
    router = WebhookRouter(gh, config_loader)

    # 1. Created installation
    created_payload = {
        "action": "created",
        "installation": {
            "id": 12345,
            "account": {
                "id": 54321,
                "login": "suspension-org",
                "type": "Organization",
            },
        },
        "repositories": [{"name": "repo1"}],
    }
    res_created = await router._handle_installation(created_payload, db)
    assert res_created == {"ok": True, "action": "created"}

    acc = await db.scalar(
        select(Account).where(Account.github_installation_id == 12345)
    )
    assert acc is not None
    assert acc.suspended_at is None

    # 2. Suspend action sets suspended_at timestamp
    suspend_payload = {
        "action": "suspend",
        "installation": {"id": 12345},
    }
    res_suspend = await router._handle_installation(suspend_payload, db)
    assert res_suspend == {"ok": True, "action": "suspend"}

    await db.refresh(acc)
    assert acc.suspended_at is not None

    # 3. GitHub's official 'unsuspend' action clears suspended_at
    unsuspend_payload = {
        "action": "unsuspend",
        "installation": {
            "id": 12345,
            "account": {
                "id": 54321,
                "login": "suspension-org",
                "type": "Organization",
            },
        },
        "repositories": [{"name": "repo1"}],
    }
    res_unsuspend = await router._handle_installation(unsuspend_payload, db)
    assert res_unsuspend == {"ok": True, "action": "unsuspend"}

    await db.refresh(acc)
    assert acc.suspended_at is None
