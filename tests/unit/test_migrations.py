
# tests/unit/test_migrations.py
import asyncio

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import MetaData, inspect, text
from sqlalchemy.ext.asyncio import create_async_engine

import app.db.models  # noqa: F401
from alembic import command
from app.db.database import Base, init_db, make_alembic_config


def _check_sync(connection, cfg) -> None:
    cfg.attributes["connection"] = connection
    command.check(cfg)


def _upgrade_to_revision(connection, cfg, revision: str) -> None:
    cfg.attributes["connection"] = connection
    command.upgrade(cfg, revision)


def _downgrade_to_revision(connection, cfg, revision: str) -> None:
    cfg.attributes["connection"] = connection
    command.downgrade(cfg, revision)


async def test_alembic_upgrade_head_and_models_in_sync(tmp_path):
    """Ensure clean migration from scratch creates every model table with zero drift."""
    db_path = tmp_path / "migrated.db"
    url = f"sqlite+aiosqlite:///{db_path}"
    test_engine = create_async_engine(url, future=True)
    try:
        await init_db(target_engine=test_engine)

        cfg = make_alembic_config(url)
        async with test_engine.connect() as conn:
            await conn.run_sync(_check_sync, cfg)

            def _inspect_schema(sync_conn):
                inspector = inspect(sync_conn)
                tables = set(inspector.get_table_names())
                assert "alembic_version" in tables
                assert set(Base.metadata.tables).issubset(tables)

            await conn.run_sync(_inspect_schema)
    finally:
        await test_engine.dispose()


async def test_init_db_is_idempotent_at_head(tmp_path):
    """Repeated startup calls via init_db() remain safe once already at Alembic head."""
    db_path = tmp_path / "idempotent.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", future=True)
    try:
        await init_db(target_engine=test_engine)
        await init_db(target_engine=test_engine)
    finally:
        await test_engine.dispose()


async def test_concurrent_init_db_serializes_migrations(tmp_path):
    """Concurrent startup calls serialize before inspecting or migrating the DB."""
    db_path = tmp_path / "concurrent_startup.db"
    url = f"sqlite+aiosqlite:///{db_path}"
    test_engine = create_async_engine(
        url,
        future=True,
        connect_args={"timeout": 30},
    )

    try:
        await asyncio.gather(
            init_db(target_engine=test_engine),
            init_db(target_engine=test_engine),
        )

        cfg = make_alembic_config(url)
        async with test_engine.connect() as conn:
            await conn.run_sync(_check_sync, cfg)

            tables = await conn.run_sync(
                lambda sync_conn: set(inspect(sync_conn).get_table_names())
            )

        assert "alembic_version" in tables
        assert set(Base.metadata.tables).issubset(tables)
    finally:
        await test_engine.dispose()


async def test_upgrade_preserves_existing_account_and_oauth_token(tmp_path):
    """Upgrading a populated legacy database preserves account and OAuth data."""
    db_path = tmp_path / "populated_legacy.db"
    url = f"sqlite+aiosqlite:///{db_path}"
    test_engine = create_async_engine(url, future=True)
    cfg = make_alembic_config(url)

    try:
        # Create the schema at the revision immediately before the migration
        # that introduces account_type and user_oauth_tokens.
        async with test_engine.begin() as conn:
            await conn.run_sync(
                _upgrade_to_revision,
                cfg,
                "0154725d6a01",
            )

        # Seed records that must survive the next migration.
        async with test_engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO accounts (
                        github_installation_id,
                        org_login,
                        created_at
                    )
                    VALUES (
                        987654,
                        'existing-org',
                        CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    """
                    INSERT INTO users (
                        github_user_id,
                        github_login,
                        encrypted_oauth_token,
                        created_at
                    )
                    VALUES (
                        123456,
                        'existing-user',
                        'encrypted-existing-token',
                        CURRENT_TIMESTAMP
                    )
                    """
                )
            )

        # Upgrade the populated database through the migration under test.
        async with test_engine.begin() as conn:
            await conn.run_sync(
                _upgrade_to_revision,
                cfg,
                "head",
            )

        async with test_engine.connect() as conn:
            account_type = await conn.scalar(
                text(
                    """
                    SELECT account_type
                    FROM accounts
                    WHERE github_installation_id = 987654
                    """
                )
            )
            assert account_type == "Organization"

            token_row = (
                await conn.execute(
                    text(
                        """
                        SELECT encrypted_access_token, scope
                        FROM user_oauth_tokens
                        WHERE user_id = (
                            SELECT id
                            FROM users
                            WHERE github_user_id = 123456
                        )
                        """
                    )
                )
            ).one()

            assert token_row.encrypted_access_token == "encrypted-existing-token"
            assert token_row.scope == "read:org"

            user_columns = await conn.run_sync(
                lambda sync_conn: {
                    column["name"]
                    for column in inspect(sync_conn).get_columns("users")
                }
            )
            assert "encrypted_oauth_token" not in user_columns

        # Downgrade and verify that the legacy OAuth token is restored.
        async with test_engine.begin() as conn:
            await conn.run_sync(
                _downgrade_to_revision,
                cfg,
                "0154725d6a01",
            )

        async with test_engine.connect() as conn:
            restored_token = await conn.scalar(
                text(
                    """
                    SELECT encrypted_oauth_token
                    FROM users
                    WHERE github_user_id = 123456
                    """
                )
            )

            assert restored_token == "encrypted-existing-token"

    finally:
        await test_engine.dispose()


async def test_legacy_create_all_db_matching_schema_stamps_head(tmp_path):
    """Existing unversioned DB matching current models stamps to head cleanly."""
    db_path = tmp_path / "legacy_ok.db"
    url = f"sqlite+aiosqlite:///{db_path}"
    test_engine = create_async_engine(url, future=True)
    try:
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        await init_db(target_engine=test_engine)

        cfg = make_alembic_config(url)
        async with test_engine.connect() as conn:
            await conn.run_sync(_check_sync, cfg)
    finally:
        await test_engine.dispose()


async def test_legacy_db_missing_server_default_is_not_stamped(tmp_path):
    """An unversioned DB missing a migration-defined server default is rejected."""
    db_path = tmp_path / "legacy_missing_default.db"
    test_engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        future=True,
    )

    try:
        legacy_metadata = MetaData()

        for table in Base.metadata.sorted_tables:
            table.to_metadata(legacy_metadata)

        # Simulate a legacy schema that lacks a default defined by Alembic.
        legacy_metadata.tables["accounts"].c.plan_tier.server_default = None

        async with test_engine.begin() as conn:
            await conn.run_sync(legacy_metadata.create_all)

        with pytest.raises(
            RuntimeError,
            match="Unversioned database schema differs",
        ):
            await init_db(target_engine=test_engine)

        async with test_engine.connect() as conn:
            tables = await conn.run_sync(
                lambda sync_conn: set(inspect(sync_conn).get_table_names())
            )

        assert "alembic_version" not in tables
    finally:
        await test_engine.dispose()


async def test_legacy_unversioned_db_with_drift_raises_explicit_error(tmp_path):
    """Existing unversioned DB with incomplete schema fails loudly rather than stamping blindly."""
    db_path = tmp_path / "legacy_drift.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", future=True)
    try:
        async with test_engine.begin() as conn:
            await conn.execute(text("CREATE TABLE accounts (id INTEGER PRIMARY KEY)"))

        with pytest.raises(RuntimeError, match="Unversioned database schema differs") as exc:
            await init_db(target_engine=test_engine)

        assert "Back up the database" in str(exc.value)
        assert "do not stamp head" in str(exc.value)
    finally:
        await test_engine.dispose()


def test_alembic_history_has_single_head():
    """Verify migration graph has a single linear head without unmerged branches."""
    script = ScriptDirectory.from_config(make_alembic_config())
    heads = script.get_heads()
    assert len(heads) == 1


def test_make_alembic_config_preserves_percent_encoded_database_url():
    """Ensure percent-encoded credentials survive Alembic Config interpolation."""
    database_url = (
        "postgresql+asyncpg://user:p%40ss%25word@localhost:5432/hiero"
    )

    config = make_alembic_config(database_url)

    assert config.get_main_option("sqlalchemy.url") == database_url


async def test_webhook_delivery_event_migration_preserves_existing_records(tmp_path):
    """Existing delivery claims survive upgrading and downgrading the event column."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'webhook_deliveries.db'}"
    test_engine = create_async_engine(url, future=True)
    cfg = make_alembic_config(url)
    previous_revision = "a0c58b3d7e24"
    try:
        async with test_engine.begin() as conn:
            await conn.run_sync(_upgrade_to_revision, cfg, previous_revision)
            await conn.execute(text(
                "INSERT INTO webhook_deliveries (id, received_at) "
                "VALUES ('legacy-delivery', '2026-01-20 00:00:00')"
            ))

        # Exercise the same automatic migration path used by app startup.
        await init_db(target_engine=test_engine)
        async with test_engine.connect() as conn:
            row = (await conn.execute(text(
                "SELECT id, received_at, event FROM webhook_deliveries"
            ))).one()
            assert tuple(row) == ("legacy-delivery", "2026-01-20 00:00:00", None)

        async with test_engine.begin() as conn:
            await conn.run_sync(_downgrade_to_revision, cfg, previous_revision)
            row = (await conn.execute(text(
                "SELECT id, received_at FROM webhook_deliveries"
            ))).one()
            assert tuple(row) == ("legacy-delivery", "2026-01-20 00:00:00")

        await init_db(target_engine=test_engine)
        async with test_engine.connect() as conn:
            await conn.run_sync(_check_sync, cfg)
            row = (await conn.execute(text(
                "SELECT id, received_at, event FROM webhook_deliveries"
            ))).one()
            assert tuple(row) == ("legacy-delivery", "2026-01-20 00:00:00", None)
    finally:
        await test_engine.dispose()
