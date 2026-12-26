"""Restricted WAL backlog monitoring on disposable PostgreSQL instances."""

from unittest.mock import AsyncMock

import psycopg
import pytest

from postgres_mcp.sql import SafeSqlDriver
from postgres_mcp.sql import SqlDriver

OLDEST_READY = """SELECT min(modification) AS oldest_ready
FROM pg_catalog.pg_ls_archive_statusdir()
WHERE name LIKE '%.ready'"""


@pytest.mark.asyncio
async def test_archive_status_readonly():
    driver = AsyncMock(spec=SqlDriver)
    await SafeSqlDriver(driver).execute_query(OLDEST_READY, force_readonly=False)
    driver.execute_query.assert_awaited_once_with("/* crystaldba */ " + OLDEST_READY, params=None, force_readonly=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    [
        "SELECT * FROM pg_catalog.pg_ls_waldir()",
        "SELECT * FROM pg_catalog.pg_ls_dir('.')",
        "SELECT * FROM public.pg_ls_archive_statusdir()",
        "SELECT * FROM pg_ls_archive_statusdir(1)",
        'SELECT * FROM "pg_catalog.pg_ls_archive_statusdir"()',
    ],
)
async def test_archive_status_scope(query):
    driver = AsyncMock(spec=SqlDriver)
    with pytest.raises(ValueError, match="Error validating query"):
        await SafeSqlDriver(driver).execute_query(query)
    driver.execute_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_archive_status_permissions(test_postgres_connection_string):
    uri, _ = test_postgres_connection_string
    async with await psycopg.AsyncConnection.connect(uri, autocommit=True) as conn:
        observer = """SELECT (SELECT floor(extract(epoch FROM min(modification)))::bigint
                      FROM pg_ls_archive_statusdir() WHERE name LIKE '%.ready') AS oldest_ready_epoch
                      FROM pg_stat_archiver"""
        rows = await SafeSqlDriver(SqlDriver(conn)).execute_query(observer)
        assert rows and rows[0].cells == {"oldest_ready_epoch": None}
        await conn.execute("CREATE ROLE archive_observer")
        await conn.execute("SET ROLE archive_observer")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            await SafeSqlDriver(SqlDriver(conn)).execute_query(OLDEST_READY)
        await conn.execute("RESET ROLE")
        await conn.execute("GRANT EXECUTE ON FUNCTION pg_catalog.pg_ls_archive_statusdir() TO archive_observer")
        await conn.execute("SET ROLE archive_observer")
        rows = await SafeSqlDriver(SqlDriver(conn)).execute_query(OLDEST_READY)
        assert rows and [row.cells for row in rows] == [{"oldest_ready": None}]
