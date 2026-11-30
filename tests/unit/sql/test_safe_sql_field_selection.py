"""Restricted mode must apply the function allowlist to field-selection calls.

PostgreSQL reads the field selection ``(expr).name`` as the call ``name(expr)`` when ``name`` is
not a field of ``expr``'s type, so ``SELECT ('/etc/hostname'::text).pg_read_file`` calls
``pg_read_file``. SafeSqlDriver collects such names while validating and rejects those that
pg_proc has but ALLOWED_FUNCTIONS does not.
"""

import os
from unittest.mock import AsyncMock
from unittest.mock import Mock

import pytest

from postgres_mcp.sql import SafeSqlDriver
from postgres_mcp.sql import SqlDriver
from postgres_mcp.sql.sql_driver import DbConnPool

DATABASE_URI = os.environ.get("DATABASE_URI")

# Stand-in for pg_proc.proname in the mock catalog probe. "Evil" stands for a function created
# with a quoted mixed-case name.
CATALOG_FUNCTIONS = {
    "pg_read_file",
    "pg_ls_dir",
    "pg_stat_file",
    "ts_stat",
    "pg_terminate_backend",
    "pg_advisory_lock",
    "pg_sleep",
    "Evil",
    "lower",
    "length",
    "aclexplode",
    "pg_options_to_table",
}

PROBE_PREFIX = "SELECT DISTINCT proname::text AS proname FROM pg_catalog.pg_proc"


def _is_probe(query: str) -> bool:
    return query.startswith(PROBE_PREFIX)


@pytest.fixture
def mock_sql_driver():
    async def execute_query(query, params=None, force_readonly=False):
        if _is_probe(query):
            return [SqlDriver.RowResult(cells={"proname": name}) for name in (params or [[]])[0] if name in CATALOG_FUNCTIONS]
        return []

    driver = Mock(spec=SqlDriver)
    driver.execute_query = AsyncMock(side_effect=execute_query)
    return driver


def _executed_user_queries(driver) -> list[str]:
    return [c.args[0] for c in driver.execute_query.await_args_list if not _is_probe(c.args[0])]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query, function",
    [
        ("SELECT ('/etc/hostname'::text).pg_read_file", "pg_read_file"),
        ("SELECT ('SELECT 1'::text).ts_stat", "ts_stat"),
        ("SELECT (pid).pg_terminate_backend FROM pg_stat_activity", "pg_terminate_backend"),
        ("SELECT (424242::bigint).pg_advisory_lock", "pg_advisory_lock"),
        ("SELECT (p).pg_catalog.pg_read_file FROM t", "pg_read_file"),
        ("SELECT ((p).pg_read_file).length FROM t", "pg_read_file"),
        ("SELECT * FROM (SELECT ('/etc'::text).pg_ls_dir AS f) s", "pg_ls_dir"),
        ("WITH w AS (SELECT (1.5::float8).pg_sleep) SELECT * FROM w", "pg_sleep"),
        ("VALUES ((1::bigint).pg_advisory_lock)", "pg_advisory_lock"),
        ("SELECT ((p).pg_read_file)::text FROM t", "pg_read_file"),
        ("SELECT length((p).pg_read_file) FROM t", "pg_read_file"),
        ("SELECT 1 FROM t WHERE (p).pg_stat_file IS NOT NULL", "pg_stat_file"),
        ('SELECT (x)."Evil" FROM t', "Evil"),
    ],
)
async def test_field_selection_calling_disallowed_function_is_rejected(mock_sql_driver, query, function):
    driver = SafeSqlDriver(mock_sql_driver)
    with pytest.raises(ValueError, match=f"Function {function} is not allowed"):
        await driver.execute_query(query)
    assert _executed_user_queries(mock_sql_driver) == []


@pytest.mark.asyncio
async def test_probe_is_read_only_with_bound_names(mock_sql_driver):
    driver = SafeSqlDriver(mock_sql_driver)
    with pytest.raises(ValueError, match="Function pg_read_file, ts_stat is not allowed"):
        await driver.execute_query("SELECT (a).ts_stat, (b).pg_read_file, (c).relname FROM t")
    probe = mock_sql_driver.execute_query.await_args_list[0]
    assert _is_probe(probe.args[0])
    assert probe.kwargs == {"params": [["pg_read_file", "relname", "ts_stat"]], "force_readonly": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    [
        "SELECT (c).relname FROM (SELECT c FROM pg_class c) s",
        "SELECT (aclexplode(relacl)).grantee FROM pg_class",
        "SELECT (pg_options_to_table(reloptions)).option_name FROM pg_class",
        "SELECT (j).a FROM (SELECT jsonb_populate_record(NULL::t, '{}') AS j) s",
        # Quoted names are compared exactly: "PG_READ_FILE" is not pg_read_file.
        'SELECT (x)."PG_READ_FILE" FROM t',
    ],
)
async def test_ordinary_field_selection_still_runs(mock_sql_driver, query):
    driver = SafeSqlDriver(mock_sql_driver)
    await driver.execute_query(query)
    assert _executed_user_queries(mock_sql_driver) == ["/* crystaldba */ " + query]


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["SELECT (x).lower FROM t", "SELECT (arr)[1] FROM t", "SELECT (x).* FROM t"])
async def test_allowed_or_nameless_selection_needs_no_probe(mock_sql_driver, query):
    driver = SafeSqlDriver(mock_sql_driver)
    await driver.execute_query(query)
    mock_sql_driver.execute_query.assert_awaited_once_with("/* crystaldba */ " + query, params=None, force_readonly=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("probe_result", [RuntimeError("connection lost"), None])
async def test_probe_failure_rejects_query(probe_result):
    async def execute_query(query, params=None, force_readonly=False):
        if _is_probe(query):
            if isinstance(probe_result, Exception):
                raise probe_result
            return probe_result
        return []

    sql_driver = Mock(spec=SqlDriver)
    sql_driver.execute_query = AsyncMock(side_effect=execute_query)
    driver = SafeSqlDriver(sql_driver)
    with pytest.raises(ValueError, match="Could not check field selections"):
        await driver.execute_query("SELECT (c).relname FROM t")
    assert _executed_user_queries(sql_driver) == []


def _text(value: object) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


async def _check_against_server(connection_string: str) -> None:
    pool = DbConnPool(connection_string)
    await pool.pool_connect()
    try:
        driver = SafeSqlDriver(sql_driver=SqlDriver(conn=pool))
        with pytest.raises(ValueError, match="Function pg_read_file is not allowed"):
            await driver.execute_query("SELECT ('/etc/hostname'::text).pg_read_file")
        with pytest.raises(ValueError, match="Function ts_stat is not allowed"):
            await driver.execute_query("SELECT ('SELECT to_tsvector(pg_read_file(''/etc/hostname''))'::text).ts_stat")

        rows = await driver.execute_query("SELECT (c).relname FROM (SELECT c FROM pg_catalog.pg_class c WHERE c.relname = 'pg_class') s")
        assert rows is not None
        assert [_text(r.cells["relname"]) for r in rows] == ["pg_class"]
        rows = await driver.execute_query("SELECT (pg_options_to_table('{fillfactor=70}'::text[])).option_name")
        assert rows is not None
        assert [_text(r.cells["option_name"]) for r in rows] == ["fillfactor"]
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_field_selection_against_server(test_postgres_connection_string):
    connection_string, _version = test_postgres_connection_string
    await _check_against_server(connection_string)


@pytest.mark.asyncio
@pytest.mark.skipif(not DATABASE_URI, reason="DATABASE_URI is not set")
async def test_field_selection_against_server_database_uri():
    assert DATABASE_URI is not None
    await _check_against_server(DATABASE_URI)
