"""Tests for how the connection pool behaves after lost connections and failed queries (issues #98 and #136)."""

import asyncio
import os
import uuid
from typing import Any
from typing import Generator
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from utils import create_postgres_container
from utils import selected_postgres_versions

from postgres_mcp.sql.safe_sql import SafeSqlDriver
from postgres_mcp.sql.sql_driver import DbConnPool
from postgres_mcp.sql.sql_driver import SqlDriver

# Optional override: point at an existing database instead of starting a container per version.
DATABASE_URI = os.environ.get("DATABASE_URI")

# Unique per run, so the tests leave other sessions and tables in a shared database alone.
RUN_ID = uuid.uuid4().hex[:8]
APPLICATION_NAME = f"postgres-mcp-pool-recovery-test-{RUN_ID}"
LOCKED_TABLE = sql.Identifier(f"locked_table_{RUN_ID}")


@pytest.fixture(scope="module", params=[None] if DATABASE_URI else selected_postgres_versions())
def database_uri(request) -> Generator[str, None, None]:
    """Connection string for the real-database tests: DATABASE_URI, else one container per Postgres version."""
    if DATABASE_URI:
        yield DATABASE_URI
        return
    for connection_string, _version in create_postgres_container(request.param):
        yield connection_string


async def _value(driver: SqlDriver, query: Any) -> Any:
    rows = await driver.execute_query(query)
    assert rows
    return next(iter(rows[0].cells.values()))


async def _terminate_backends(admin: psycopg.AsyncConnection[Any]) -> None:
    """Disconnect the code under test, as a server restart would, and wait until its backends are gone."""
    for _ in range(100):
        cursor = await admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name = %s",
            [APPLICATION_NAME],
        )
        if not await cursor.fetchall():
            return
        await asyncio.sleep(0.1)
    pytest.fail("backends still connected after 10 seconds")


@pytest.mark.asyncio
async def test_first_query_after_connection_loss_succeeds(database_uri: str):
    """Query, lose every connection as in a Postgres restart, query again on the same pool (issue #136)."""
    pool = DbConnPool(make_conninfo(database_uri, application_name=APPLICATION_NAME))
    driver = SqlDriver(conn=pool)
    async with await psycopg.AsyncConnection.connect(database_uri, autocommit=True) as admin:
        try:
            await _value(driver, "SELECT 1")
            await _terminate_backends(admin)

            assert await _value(driver, "SELECT 1") == 1
        finally:
            await pool.close()


@pytest.mark.asyncio
async def test_restricted_mode_is_read_only_after_connection_loss(database_uri: str):
    pool = DbConnPool(make_conninfo(database_uri, application_name=APPLICATION_NAME))
    driver = SqlDriver(conn=pool)
    async with await psycopg.AsyncConnection.connect(database_uri, autocommit=True) as admin:
        try:
            await _value(driver, "SELECT 1")
            await _terminate_backends(admin)

            assert await _value(SafeSqlDriver(driver, timeout=30), "SELECT current_setting('transaction_read_only')") == "on"
            with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                await driver.execute_query("CREATE TABLE must_not_exist (id int)", force_readonly=True)
        finally:
            await pool.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "error"),
    [
        ("SELECT * FROM no_such_table", psycopg.errors.UndefinedTable),
        # An OperationalError in psycopg, although the connection is fine.
        (f"LOCK TABLE locked_table_{RUN_ID} IN ACCESS SHARE MODE NOWAIT", psycopg.errors.LockNotAvailable),
    ],
)
async def test_query_error_keeps_pool(database_uri: str, query: Any, error: type[Exception]):
    pool = DbConnPool(database_uri)
    driver = SqlDriver(conn=pool)
    async with await psycopg.AsyncConnection.connect(database_uri) as admin:
        try:
            await admin.execute(sql.SQL("CREATE TABLE {} (id int)").format(LOCKED_TABLE))
            await admin.commit()
            await admin.execute(sql.SQL("LOCK TABLE {}").format(LOCKED_TABLE))
            await _value(driver, "SELECT 1")
            pool_before = pool.pool

            with pytest.raises(error):
                await driver.execute_query(query)

            assert await _value(driver, "SELECT 1") == 1
            assert pool.pool is pool_before
        finally:
            await pool.close()
            await admin.rollback()
            await admin.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(LOCKED_TABLE))
            await admin.commit()


@pytest.mark.asyncio
async def test_late_error_from_replaced_pool_keeps_new_pool(database_uri: str):
    pool = DbConnPool(make_conninfo(database_uri, application_name=APPLICATION_NAME))
    driver = SqlDriver(conn=pool)
    async with await psycopg.AsyncConnection.connect(database_uri, autocommit=True) as admin:
        try:
            await _value(driver, "SELECT 1")
            late = asyncio.create_task(driver.execute_query("SELECT pg_sleep(60)"))
            for _ in range(100):
                cursor = await admin.execute(
                    "SELECT pid FROM pg_stat_activity WHERE application_name = %s AND query = 'SELECT pg_sleep(60)' AND state = 'active'",
                    [APPLICATION_NAME],
                )
                backend = await cursor.fetchone()
                if backend:
                    break
                await asyncio.sleep(0.1)
            else:
                pytest.fail("query did not start within 10 seconds")

            await pool.close()
            await _value(driver, "SELECT 1")
            new_pool = pool.pool

            await admin.execute("SELECT pg_terminate_backend(%s)", [backend[0]])
            with pytest.raises(psycopg.OperationalError):
                await late

            assert await _value(driver, "SELECT 1") == 1
            assert pool.pool is new_pool
        finally:
            await pool.close()


@pytest.mark.asyncio
async def test_concurrent_first_queries_succeed(database_uri: str):
    pool = DbConnPool(database_uri)
    driver = SqlDriver(conn=pool)
    try:
        assert await asyncio.gather(*(_value(driver, "SELECT 1") for _ in range(10))) == [1] * 10
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_concurrent_callers_share_failed_attempt():
    """With the database down an attempt takes 30 seconds, so waiting callers must not repeat it in turn."""

    async def failing_open():
        await asyncio.sleep(0)
        raise psycopg.OperationalError("database is down")

    mock_pool = MagicMock(open=AsyncMock(side_effect=failing_open), close=AsyncMock())
    with patch("postgres_mcp.sql.sql_driver.AsyncConnectionPool", return_value=mock_pool) as pool_class:
        pool = DbConnPool("postgresql://localhost/db")
        errors = await asyncio.gather(*(pool.pool_connect() for _ in range(5)), return_exceptions=True)
        assert [str(error) for error in errors] == ["Connection attempt failed: database is down"] * 5
        assert pool_class.call_count == 1

        # A later call tries again.
        with pytest.raises(ValueError):
            await pool.pool_connect()
        assert pool_class.call_count == 2


@pytest.mark.asyncio
async def test_reconnect_backoff_is_limited(database_uri: str):
    """psycopg_pool's default lets the wait between reconnection attempts grow to minutes."""
    pool = DbConnPool(database_uri)
    try:
        assert (await pool.pool_connect()).reconnect_timeout <= 30
    finally:
        await pool.close()
