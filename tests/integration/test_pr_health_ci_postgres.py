import asyncio
import os

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.workflows.pr_health_ci import locked_pr_session


@pytest.mark.asyncio
async def test_postgres_advisory_lock_serializes_same_pr():
    database_url = os.getenv("TEST_POSTGRES_URL")
    if not database_url:
        pytest.skip("TEST_POSTGRES_URL is not configured")

    engine = create_async_engine(database_url, pool_size=5)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    second_lock_requested = asyncio.Event()
    second_lock_acquired = asyncio.Event()
    lock_attempts = 0

    def observe_lock_attempt(
        conn, cursor, statement, parameters, execution_context, executemany
    ):
        nonlocal lock_attempts

        if "pg_advisory_xact_lock" in statement:
            lock_attempts += 1
            if lock_attempts == 2:
                second_lock_requested.set()

    event.listen(
        engine.sync_engine,
        "before_cursor_execute",
        observe_lock_attempt,
    )

    second_task = None

    async def acquire_second_lock():
        async with factory() as source_db:
            ctx = {
                "owner": "hiero",
                "repo": "sdk-js",
                "db": source_db,
            }

            async with locked_pr_session(ctx, 266):
                second_lock_acquired.set()

    try:
        async with factory() as source_db:
            ctx = {
                "owner": "hiero",
                "repo": "sdk-js",
                "db": source_db,
            }

            async with locked_pr_session(ctx, 266):
                second_task = asyncio.create_task(acquire_second_lock())

                await asyncio.wait_for(
                    second_lock_requested.wait(),
                    timeout=5,
                )

                assert not second_lock_acquired.is_set()

            await asyncio.wait_for(
                second_lock_acquired.wait(),
                timeout=5,
            )

        await asyncio.wait_for(second_task, timeout=5)

    finally:
        if second_task is not None and not second_task.done():
            second_task.cancel()
            await asyncio.gather(second_task, return_exceptions=True)

        event.remove(
            engine.sync_engine,
            "before_cursor_execute",
            observe_lock_attempt,
        )
        await engine.dispose()
