"""Real-database tests: the analysis tools do not change data, in either access mode.

They run against DATABASE_URI when it is set, and otherwise against the Docker fixture
``test_postgres_connection_string`` (skipped when Docker is not available). Tests that need HypoPG
are skipped when the extension is not available on the server.
"""

import os
from typing import Any
from unittest.mock import patch

import psycopg
import pytest
import pytest_asyncio

from postgres_mcp import server
from postgres_mcp.index.dta_calc import DatabaseTuningAdvisor
from postgres_mcp.index.index_opt_base import IndexRecommendation
from postgres_mcp.server import AccessMode
from postgres_mcp.sql import DbConnPool
from postgres_mcp.sql import IndexDefinition
from postgres_mcp.sql import SafeSqlDriver
from postgres_mcp.sql import SqlDriver

DATABASE_URI = os.environ.get("DATABASE_URI")

MODES = [AccessMode.UNRESTRICTED, AccessMode.RESTRICTED]


if DATABASE_URI:

    @pytest.fixture
    def pg_uri() -> str:
        assert DATABASE_URI is not None
        return DATABASE_URI

else:

    @pytest.fixture
    def pg_uri(test_postgres_connection_string) -> str:
        return test_postgres_connection_string[0]


async def run(uri: str, sql: str) -> list[tuple[Any, ...]]:
    async with await psycopg.AsyncConnection.connect(uri, autocommit=True) as conn:
        cur = await conn.execute(sql)  # type: ignore[arg-type]
        return await cur.fetchall() if cur.description else []


async def snapshot(uri: str) -> dict[str, Any]:
    """Everything the tests' statements could change."""
    items = await run(uri, "SELECT id, note FROM sqlinput_items ORDER BY id")
    mixed = await run(uri, 'SELECT count(*) FROM "SqlInputMixed"')
    tables = await run(uri, "SELECT relname FROM pg_class WHERE relname LIKE 'sqlinput%' OR relname LIKE 'SqlInput%' ORDER BY relname")
    indexes = await run(uri, "SELECT indexname FROM pg_indexes WHERE tablename IN ('sqlinput_items', 'SqlInputMixed') ORDER BY indexname")
    return {"items": items, "mixed": mixed, "tables": tables, "indexes": indexes}


async def hypopg_available(uri: str) -> bool:
    rows = await run(uri, "SELECT count(*) FROM pg_available_extensions WHERE name = 'hypopg'")
    if rows[0][0] == 0:
        return False
    await run(uri, "CREATE EXTENSION IF NOT EXISTS hypopg")
    return True


@pytest_asyncio.fixture
async def database(pg_uri):
    await run(pg_uri, 'DROP TABLE IF EXISTS sqlinput_items, sqlinput_other, "SqlInputMixed"')
    await run(pg_uri, "CREATE TABLE sqlinput_items (id int PRIMARY KEY, note text)")
    await run(pg_uri, "INSERT INTO sqlinput_items SELECT i, 'note ' || i FROM generate_series(1, 3) i")
    await run(pg_uri, 'CREATE TABLE "SqlInputMixed" ("ItemId" int, "Label" text)')
    await run(pg_uri, "INSERT INTO \"SqlInputMixed\" SELECT i, 'label ' || i FROM generate_series(1, 20000) i")
    await run(pg_uri, 'ANALYZE sqlinput_items, "SqlInputMixed"')
    try:
        yield pg_uri
    finally:
        await run(pg_uri, 'DROP TABLE IF EXISTS sqlinput_items, sqlinput_other, "SqlInputMixed"')


@pytest_asyncio.fixture
async def server_pool(database):
    pool = DbConnPool(database)
    await pool.pool_connect()
    with patch.object(server, "db_connection", pool):
        try:
            yield pool
        finally:
            await pool.close()


def response_text(response) -> str:
    return "".join(item.text for item in response)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("analyze", [False, True])
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1; INSERT INTO sqlinput_items VALUES (100, 'added')",
        "SELECT * FROM sqlinput_items; DELETE FROM sqlinput_items",
        "SELECT 1; CREATE TABLE sqlinput_other (a int)",
    ],
)
async def test_explain_query_multi_statement_changes_nothing(database, server_pool, mode, analyze, sql):
    before = await snapshot(database)
    with patch.object(server, "current_access_mode", mode):
        response = await server.explain_query(sql=sql, analyze=analyze, hypothetical_indexes=[])
    text = response_text(response)
    assert text.startswith("Error:")
    assert "2 statements" in text
    assert await snapshot(database) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "queries",
    [
        ["SELECT * FROM sqlinput_items WHERE id = 1; DELETE FROM sqlinput_items"],
        ["SELECT * FROM sqlinput_items WHERE id = 1", "UPDATE sqlinput_items SET note = 'changed'"],
        ['SELECT * FROM "SqlInputMixed" WHERE "ItemId" = 1; DROP TABLE sqlinput_items'],
    ],
)
async def test_analyze_query_indexes_multi_statement_changes_nothing(database, server_pool, mode, queries):
    has_hypopg = await hypopg_available(database)
    before = await snapshot(database)
    with patch.object(server, "current_access_mode", mode):
        response = await server.analyze_query_indexes(queries=queries, max_index_size_mb=10000, method="dta")
    text = response_text(response)
    if has_hypopg:
        assert "statements" in text or "must be a SELECT statement" in text
    assert await snapshot(database) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM sqlinput_items",
        "UPDATE sqlinput_items SET note = 'changed'",
        "INSERT INTO sqlinput_items VALUES (100, 'added')",
        "INSERT INTO sqlinput_items SELECT 200, 'x' RETURNING *",
    ],
)
async def test_explain_analyze_of_dml_is_rolled_back_in_unrestricted_mode(database, server_pool, sql):
    before = await snapshot(database)
    with patch.object(server, "current_access_mode", AccessMode.UNRESTRICTED):
        response = await server.explain_query(sql=sql, analyze=True, hypothetical_indexes=[])
    text = response_text(response)
    assert not text.startswith("Error:"), text
    assert "Execution Time" in text or "Actual" in text
    assert await snapshot(database) == before


@pytest.mark.asyncio
async def test_explain_analyze_of_select_runs_read_only_in_unrestricted_mode(database, server_pool):
    before = await snapshot(database)
    with patch.object(server, "current_access_mode", AccessMode.UNRESTRICTED):
        ok = await server.explain_query(sql="SELECT * FROM sqlinput_items WHERE id = 2", analyze=True, hypothetical_indexes=[])
        refused = await server.explain_query(
            sql="WITH d AS (DELETE FROM sqlinput_items RETURNING *) SELECT * FROM d", analyze=True, hypothetical_indexes=[]
        )
    assert not response_text(ok).startswith("Error:")
    assert "read-only transaction" in response_text(refused)
    assert await snapshot(database) == before


@pytest.mark.asyncio
async def test_explain_analyze_is_refused_in_restricted_mode(database, server_pool):
    before = await snapshot(database)
    with patch.object(server, "current_access_mode", AccessMode.RESTRICTED):
        response = await server.explain_query(sql="DELETE FROM sqlinput_items", analyze=True, hypothetical_indexes=[])
    assert response_text(response).startswith("Error:")
    assert await snapshot(database) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES)
async def test_plain_explain_of_dml_changes_nothing(database, server_pool, mode):
    before = await snapshot(database)
    with patch.object(server, "current_access_mode", mode):
        response = await server.explain_query(sql="DELETE FROM sqlinput_items WHERE id = 1", analyze=False, hypothetical_indexes=[])
    if mode == AccessMode.UNRESTRICTED:
        assert not response_text(response).startswith("Error:")
    assert await snapshot(database) == before


@pytest.mark.asyncio
async def test_recommended_index_definition_runs_on_mixed_case_table(database):
    """The CREATE INDEX text the tools recommend is valid for mixed-case and schema-qualified names."""
    definitions = [
        IndexDefinition("SqlInputMixed", ("ItemId", "Label")),
        IndexDefinition("SqlInputMixed", ("ItemId",), using="hash", schema="public"),
        IndexDefinition.from_spec('public."SqlInputMixed"', ['lower("Label")', '"ItemId" DESC']),
    ]
    async with await psycopg.AsyncConnection.connect(database) as conn:
        for definition in definitions:
            await conn.execute(definition.definition)  # type: ignore[arg-type]
            cur = await conn.execute("SELECT 1 FROM pg_indexes WHERE tablename = 'SqlInputMixed' AND indexname = %s", [definition.name[:63]])
            assert await cur.fetchone() is not None, definition.definition
        await conn.rollback()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES)
async def test_hypothetical_index_on_mixed_case_table(database, server_pool, mode):
    if not await hypopg_available(database):
        pytest.skip("HypoPG is not available")
    before = await snapshot(database)
    with patch.object(server, "current_access_mode", mode):
        response = await server.explain_query(
            sql='SELECT * FROM "SqlInputMixed" WHERE "ItemId" = 5',
            analyze=False,
            hypothetical_indexes=[{"table": "SqlInputMixed", "columns": ["ItemId"]}],
        )
    text = response_text(response)
    assert not text.startswith("Error:"), text
    assert "Index" in text and "SqlInputMixed" in text, text
    assert await snapshot(database) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES)
async def test_index_recommendation_for_mixed_case_table_is_runnable(database, server_pool, mode):
    if not await hypopg_available(database):
        pytest.skip("HypoPG is not available")
    before = await snapshot(database)
    with patch.object(server, "current_access_mode", mode):
        response = await server.analyze_query_indexes(
            queries=['SELECT * FROM "SqlInputMixed" WHERE "ItemId" = 5'], max_index_size_mb=10000, method="dta"
        )
    text = response_text(response)
    assert '"SqlInputMixed"' in text and '"ItemId"' in text, text
    assert await snapshot(database) == before

    # The recommended statement can be run as given.
    definition = IndexDefinition("SqlInputMixed", ("ItemId",)).definition
    assert definition.replace('"', '\\"') in text or definition in text
    async with await psycopg.AsyncConnection.connect(database) as conn:
        await conn.execute(definition)  # type: ignore[arg-type]
        await conn.rollback()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES)
async def test_index_advisor_catalog_lookups_handle_mixed_case_names(database, mode):
    """Catalog queries the advisor builds from table and column names bind them as literals or identifiers."""
    pool = DbConnPool(database)
    await pool.pool_connect()
    base_driver = SqlDriver(conn=pool)
    driver = SafeSqlDriver(sql_driver=base_driver) if mode == AccessMode.RESTRICTED else base_driver
    try:
        dta = DatabaseTuningAdvisor(driver)
        candidates = [IndexRecommendation("SqlInputMixed", ("Label",)), IndexRecommendation("SqlInputMixed", ("ItemId",))]
        kept = await dta._filter_long_text_columns(candidates)  # type: ignore
        assert {c.columns for c in kept} == {("Label",), ("ItemId",)}
        assert next(c for c in kept if c.columns == ("Label",)).potential_problematic_reason == "long_text_column"

        assert await dta._get_table_size("SqlInputMixed") > 0  # type: ignore
        assert await dta._estimate_table_size("SqlInputMixed") == 20000 * 1024  # type: ignore
    finally:
        await pool.close()
