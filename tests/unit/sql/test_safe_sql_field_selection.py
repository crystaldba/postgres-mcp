"""Restricted mode must apply the function allowlist to implicit function-call syntax.

PostgreSQL reads the field selection ``(expr).name`` as the call ``name(expr)`` when ``name`` is
not a field of ``expr``'s type, so ``SELECT ('/etc/hostname'::text).pg_read_file`` calls
``pg_read_file``. For a function in FROM that returns a scalar, the alias stands for that scalar,
so ``SELECT f.pg_read_file FROM concat('/etc/hostname') f`` is the same call. SafeSqlDriver
collects such names while validating and rejects those that pg_proc has but ALLOWED_FUNCTIONS
does not.
"""

import asyncio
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
    "path",
    "Evil",
    "lower",
    "length",
    "name",
    "oid",
    "aclexplode",
    "pg_options_to_table",
}

# Stand-in for 1-arg composite/polymorphic functions in pg_proc (e.g. f(users) or f(anyelement)).
COMPOSITE_ARG_FUNCTIONS = {
    "custom_row_fn",
}

PROBE_PREFIX = "SELECT DISTINCT proname FROM pg_catalog.pg_proc"


def _is_probe(query: str) -> bool:
    return query.startswith(PROBE_PREFIX)


def _is_composite_probe(query: str) -> bool:
    return _is_probe(query) and "proargtypes[0]" in query


def _driver(probe):
    async def execute_query(query, params=None, force_readonly=False):
        if _is_probe(query):
            if _is_composite_probe(query):
                return [SqlDriver.RowResult(cells={"proname": name}) for name in (params or [[]])[0] if name in COMPOSITE_ARG_FUNCTIONS]
            return await probe((params or [[]])[0])
        return []

    driver = Mock(spec=SqlDriver)
    driver.execute_query = AsyncMock(side_effect=execute_query)
    return driver


async def _catalog(names):
    return [SqlDriver.RowResult(cells={"proname": name}) for name in names if name in CATALOG_FUNCTIONS]


@pytest.fixture
def mock_sql_driver():
    return _driver(_catalog)


def _executed_user_queries(driver) -> list[str]:
    return [c.args[0] for c in driver.execute_query.await_args_list if not _is_probe(c.args[0])]


FIELD_SELECTION_REJECTS = [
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
]

# alias.fn where a function in FROM returns a scalar. These run on PostgreSQL without the fix.
FUNCTION_ALIAS_REJECTS = [
    ("SELECT f.pg_read_file FROM concat('/etc/hostname') AS f", "pg_read_file"),
    ("SELECT f.ts_stat FROM concat('SELECT to_tsvector(''a b'')') AS f", "ts_stat"),
    ("SELECT concat.pg_read_file FROM concat('/etc/hostname')", "pg_read_file"),
    ("SELECT coalesce.pg_read_file FROM COALESCE('/etc/hostname')", "pg_read_file"),
    ("SELECT text.pg_read_file FROM CAST('/etc/hostname' AS text)", "pg_read_file"),
    ("SELECT f.pg_ls_dir FROM unnest(ARRAY['/etc']) AS f(x)", "pg_ls_dir"),
    ("SELECT f.pg_read_file FROM ROWS FROM (concat('/etc/hostname')) f", "pg_read_file"),
    ("SELECT x.pg_read_file FROM (SELECT '/etc/hostname' AS p) s, LATERAL concat(s.p) x", "pg_read_file"),
    ("SELECT f.pg_read_file FROM jsonb_array_elements_text('[\"/etc/hostname\"]') f", "pg_read_file"),
    ("SELECT 1 FROM concat('/etc/hostname') f WHERE f.pg_stat_file IS NOT NULL", "pg_stat_file"),
    ("SELECT 1 FROM concat('/etc/hostname') f ORDER BY f.pg_read_file", "pg_read_file"),
    ("SELECT (SELECT f.pg_read_file FROM concat('/etc/hostname') f)", "pg_read_file"),
    ("SELECT (SELECT f.pg_read_file) FROM concat('/etc/hostname') f", "pg_read_file"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("query, function", FIELD_SELECTION_REJECTS + FUNCTION_ALIAS_REJECTS)
async def test_implicit_call_of_disallowed_function_is_rejected(mock_sql_driver, query, function):
    driver = SafeSqlDriver(mock_sql_driver)
    with pytest.raises(ValueError, match=f"Function {function} is not allowed"):
        await driver.execute_query(query)
    assert _executed_user_queries(mock_sql_driver) == []


@pytest.mark.asyncio
async def test_qualified_column_is_checked_when_any_function_is_in_from(mock_sql_driver):
    # Deliberate over-approximation: with a function anywhere in FROM, every qualified column is
    # checked, so a real column named like a disallowed function must be read unqualified.
    driver = SafeSqlDriver(mock_sql_driver)
    with pytest.raises(ValueError, match="Function path is not allowed"):
        await driver.execute_query("SELECT t.path FROM t, generate_series(1, 2) g")
    await driver.execute_query("SELECT path FROM t, generate_series(1, 2) g")
    await driver.execute_query("SELECT t.path FROM t")
    assert len(_executed_user_queries(mock_sql_driver)) == 2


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
        "SELECT (c).oid FROM (SELECT c FROM pg_class c) s",
        "SELECT (x).name, (x).setting FROM (SELECT x FROM pg_settings x) s",
        "SELECT c.oid, c.relname FROM pg_class c",
        "SELECT s.name FROM (SELECT name FROM pg_settings) s",
        "SELECT c.relname, a.grantee FROM pg_class c, LATERAL aclexplode(c.relacl) a",
        "SELECT g.g FROM generate_series(1, 3) g",
        # Quoted names are compared exactly: "PG_READ_FILE" is not pg_read_file.
        'SELECT (x)."PG_READ_FILE" FROM t',
    ],
)
async def test_ordinary_field_and_column_references_still_run(mock_sql_driver, query):
    driver = SafeSqlDriver(mock_sql_driver)
    await driver.execute_query(query)
    assert _executed_user_queries(mock_sql_driver) == ["/* crystaldba */ " + query]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    [
        "SELECT (x).lower FROM t",
        "SELECT (arr)[1] FROM t",
        "SELECT (x).* FROM t",
        "SELECT f.* FROM generate_series(1, 2) f",
    ],
)
async def test_allowed_or_nameless_reference_needs_no_probe(mock_sql_driver, query):
    driver = SafeSqlDriver(mock_sql_driver)
    await driver.execute_query(query)
    mock_sql_driver.execute_query.assert_awaited_once_with("/* crystaldba */ " + query, params=None, force_readonly=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    [
        "SELECT u.custom_row_fn FROM users u",
        "SELECT public.users.custom_row_fn FROM users",
        "SELECT s.custom_row_fn FROM (SELECT id FROM users) s",
    ],
)
async def test_composite_arg_implicit_call_on_table_alias_is_rejected(mock_sql_driver, query):
    driver = SafeSqlDriver(mock_sql_driver)
    with pytest.raises(ValueError, match="Function custom_row_fn is not allowed"):
        await driver.execute_query(query)
    assert _executed_user_queries(mock_sql_driver) == []


@pytest.mark.asyncio
async def test_probe_bytes_are_decoded_in_the_message():
    async def probe(names):
        return [SqlDriver.RowResult(cells={"proname": b"pg_read_file"})]

    driver = SafeSqlDriver(_driver(probe))
    with pytest.raises(ValueError, match=r"^Function pg_read_file is not allowed"):
        await driver.execute_query("SELECT ('/etc/hostname'::text).pg_read_file")


@pytest.mark.asyncio
async def test_long_non_ascii_name_is_rejected_without_probe(mock_sql_driver):
    # pglast truncates to 63 UTF-8 bytes; a server in another encoding may keep a different name.
    name = "audit_" + "a" * 54 + "ééé"
    driver = SafeSqlDriver(mock_sql_driver)
    with pytest.raises(ValueError, match="too long to check"):
        await driver.execute_query(f"SELECT ('x'::text).\"{name}\"")
    assert mock_sql_driver.execute_query.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("probe_result", [RuntimeError("connection lost"), None])
async def test_probe_failure_rejects_query(probe_result):
    async def probe(names):
        if isinstance(probe_result, Exception):
            raise probe_result
        return probe_result

    sql_driver = _driver(probe)
    driver = SafeSqlDriver(sql_driver)
    with pytest.raises(ValueError, match="Could not check names"):
        await driver.execute_query("SELECT (c).relname FROM t")
    assert _executed_user_queries(sql_driver) == []


@pytest.mark.asyncio
async def test_probe_runs_under_the_query_timeout():
    async def probe(names):
        await asyncio.sleep(5)
        return []

    sql_driver = _driver(probe)
    driver = SafeSqlDriver(sql_driver, timeout=0.05)
    with pytest.raises(ValueError, match="timed out"):
        await driver.execute_query("SELECT (c).relname FROM t")
    assert _executed_user_queries(sql_driver) == []


def _text(value: object) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


async def _check_against_server(connection_string: str) -> None:
    pool = DbConnPool(connection_string)
    await pool.pool_connect()
    try:
        raw = SqlDriver(conn=pool)
        driver = SafeSqlDriver(sql_driver=raw, timeout=30)
        rejects = [
            ("SELECT ('/etc/hostname'::text).pg_read_file", "pg_read_file"),
            ("SELECT ('SELECT to_tsvector(pg_read_file(''/etc/hostname''))'::text).ts_stat", "ts_stat"),
            ("SELECT c.hash_record FROM pg_catalog.pg_class c LIMIT 1", "hash_record"),
        ] + [(q, f) for q, f in FUNCTION_ALIAS_REJECTS if "pg_read_file" in q or "ts_stat" in q]
        for query, function in rejects:
            with pytest.raises(ValueError, match=f"Function {function} is not allowed"):
                await driver.execute_query(query)  # type: ignore[arg-type]

        keep = {
            "SELECT (c).relname FROM (SELECT c FROM pg_catalog.pg_class c WHERE c.relname = 'pg_class') s": ("relname", ["pg_class"]),
            "SELECT (pg_options_to_table('{fillfactor=70}'::text[])).option_name": ("option_name", ["fillfactor"]),
            "SELECT (c).oid::text AS oid FROM (SELECT c FROM pg_catalog.pg_class c WHERE c.relname = 'pg_class') s": ("oid", ["1259"]),
            "SELECT (x).name FROM (SELECT x FROM pg_catalog.pg_settings x WHERE x.name = 'search_path') s": ("name", ["search_path"]),
            "SELECT c.oid::text AS oid FROM pg_catalog.pg_class c WHERE c.relname = 'pg_class'": ("oid", ["1259"]),
            "SELECT s.name FROM (SELECT name FROM pg_catalog.pg_settings WHERE name = 'search_path') s": ("name", ["search_path"]),
            "SELECT a.privilege_type FROM pg_catalog.pg_class c, LATERAL aclexplode(acldefault('r', c.relowner)) a "
            "WHERE c.relname = 'pg_class' AND a.privilege_type = 'SELECT'": ("privilege_type", ["SELECT"]),
        }
        for query, (column, expected) in keep.items():
            rows = await driver.execute_query(query)  # type: ignore[arg-type]
            assert rows is not None, query
            assert [_text(r.cells[column]) for r in rows] == expected, query

        # name and oid are allowlisted as field-selection names: every overload is an immutable,
        # one-argument internal cast in pg_catalog (SAFE-5).
        rows = await raw.execute_query(
            "SELECT p.proname::text AS proname, p.prosrc FROM pg_catalog.pg_proc p "
            "WHERE p.proname IN ('name', 'oid') AND NOT (p.pronamespace = 'pg_catalog'::regnamespace AND p.provolatile = 'i' "
            "AND NOT p.prosecdef AND NOT p.proretset AND p.pronargs = 1 AND p.prolang = 12 "
            "AND p.prosrc IN ('text_name', 'bpchar_name', 'i8tooid'))"
        )
        assert rows == [], rows
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_implicit_calls_against_server(test_postgres_connection_string):
    connection_string, _version = test_postgres_connection_string
    await _check_against_server(connection_string)


@pytest.mark.asyncio
@pytest.mark.skipif(not DATABASE_URI, reason="DATABASE_URI is not set")
async def test_implicit_calls_against_server_database_uri():
    assert DATABASE_URI is not None
    await _check_against_server(DATABASE_URI)
