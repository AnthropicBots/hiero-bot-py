# app/db/database.py — SQLAlchemy async engine + session factory

from __future__ import annotations

from pathlib import Path

from alembic.autogenerate import compare_metadata
from alembic.command import stamp, upgrade
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import event, inspect
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.utils.settings import settings

_is_sqlite = "sqlite" in settings.database_url
_engine_kwargs: dict = {
    "echo": False,
    "future": True,
    "pool_pre_ping": True,
}

if _is_sqlite:
    _engine_kwargs["connect_args"] = {"timeout": 30}
else:
    _engine_kwargs["pool_size"] = 10
    _engine_kwargs["max_overflow"] = 20

engine = create_async_engine(settings.database_url, **_engine_kwargs)


@event.listens_for(engine.sync_engine, "connect")
def _set_sqlite_pragma(dbapi_connection, connection_record):
    if engine.dialect.name == "sqlite":
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    pass


_REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def make_alembic_config(database_url: str | None = None) -> Config:
    """Build an Alembic Config pointing at this repository's migration scripts."""
    cfg = Config(str(_REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_REPO_ROOT / "alembic"))
    if database_url is not None:
        cfg.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    return cfg


def _acquire_migration_lock(connection: Connection) -> None:
    """Serialize startup migrations across application processes."""
    dialect = connection.dialect.name

    if dialect == "postgresql":
        # Transaction-scoped lock shared by all Hiero application instances.
        connection.exec_driver_sql(
            "SELECT pg_advisory_xact_lock(1212764242, 1330003796)"
        )
    elif dialect == "sqlite":
        # Acquire the write reservation before inspecting or changing the schema.
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    else:
        raise RuntimeError(
            f"Automatic migration locking is not supported for {dialect!r}."
        )


def _upgrade_head(connection: Connection, cfg: Config) -> None:
    import app.db.models  # noqa: F401  # ensure Base.metadata is populated

    # Acquire the lock before inspecting the schema. The lock remains held
    # until init_db() commits or rolls back the surrounding transaction.
    _acquire_migration_lock(connection)

    cfg.attributes["connection"] = connection
    tables = set(inspect(connection).get_table_names())
    if "alembic_version" not in tables and (tables & set(Base.metadata.tables)):
        mig_ctx = MigrationContext.configure(
            connection,
            opts={"compare_server_default": True},
        )
        diff = compare_metadata(mig_ctx, Base.metadata)
        if diff:
            raise RuntimeError(
                "Unversioned database schema differs from current models. "
                "Back up the database and reconcile it with the Alembic migration "
                "history before stamping a verified revision; do not stamp head "
                "to bypass unapplied migrations."
            )
        stamp(cfg, "head")
        return
    upgrade(cfg, "head")


async def init_db(target_engine: AsyncEngine = engine) -> None:
    """Run Alembic migrations to head on startup instead of Base.metadata.create_all."""
    cfg = make_alembic_config(target_engine.url.render_as_string(hide_password=False))
    async with target_engine.begin() as conn:
        await conn.run_sync(_upgrade_head, cfg)


async def get_db():
    async with AsyncSessionLocal() as session:
        yield session
