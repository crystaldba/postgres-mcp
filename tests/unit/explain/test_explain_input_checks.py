"""Tests for how ExplainPlanTool handles the SQL text and index specifications it is given."""

from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import MagicMock

import pglast
import pytest

from postgres_mcp.artifacts import ErrorResult
from postgres_mcp.artifacts import ExplainPlanArtifact
from postgres_mcp.explain import ExplainPlanTool

PLAN = {"Plan": {"Node Type": "Seq Scan", "Relation Name": "t", "Startup Cost": 0.0, "Total Cost": 1.0, "Plan Rows": 1, "Plan Width": 4}}


class Row:
    def __init__(self, cells):
        self.cells = cells


@pytest.fixture
def driver():
    driver = MagicMock()
    driver.execute_query = AsyncMock(return_value=[Row({"QUERY PLAN": [PLAN]})])
    driver.execute_query_and_roll_back = AsyncMock(return_value=[Row({"QUERY PLAN": [PLAN]})])
    return driver


def sent_texts(driver) -> list[str]:
    calls = driver.execute_query.call_args_list + driver.execute_query_and_roll_back.call_args_list
    return [call.args[0] for call in calls]


@pytest.mark.asyncio
@pytest.mark.parametrize("analyze", [False, True])
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1; INSERT INTO t VALUES (1)",
        "SELECT * FROM t; DELETE FROM t",
        "SELECT 1;;UPDATE t SET a = 1",
    ],
)
async def test_explain_rejects_multiple_statements_without_sending_anything(driver, sql, analyze):
    result = await ExplainPlanTool(driver).explain(sql, do_analyze=analyze)
    assert isinstance(result, ErrorResult)
    assert "statements; pass exactly one statement" in result.to_text()
    assert sent_texts(driver) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE t2 (a int)",
        "DROP TABLE t",
        "EXPLAIN ANALYZE DELETE FROM t",
        "SELECT * INTO t2 FROM t",
        "COMMIT",
    ],
)
async def test_explain_rejects_statements_that_are_not_explainable(driver, sql):
    result = await ExplainPlanTool(driver).explain(sql)
    assert isinstance(result, ErrorResult)
    assert sent_texts(driver) == []


@pytest.mark.asyncio
async def test_plain_explain_runs_read_only(driver):
    result = await ExplainPlanTool(driver).explain("DELETE FROM t WHERE a = 1;")
    assert isinstance(result, ExplainPlanArtifact)
    driver.execute_query.assert_called_once_with("EXPLAIN (FORMAT JSON) DELETE FROM t WHERE a = 1", force_readonly=True)
    driver.execute_query_and_roll_back.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sql,read_only",
    [
        ("SELECT * FROM t", True),
        ("VALUES (1)", True),
        ("INSERT INTO t VALUES (1)", False),
        ("UPDATE t SET a = 2", False),
        ("DELETE FROM t", False),
    ],
)
async def test_explain_analyze_runs_in_rolled_back_transaction(driver, sql, read_only):
    result = await ExplainPlanTool(driver).explain_analyze(sql)
    assert isinstance(result, ExplainPlanArtifact)
    driver.execute_query.assert_not_called()
    driver.execute_query_and_roll_back.assert_called_once_with(f"EXPLAIN (FORMAT JSON, ANALYZE) {sql}", read_only=read_only)


@pytest.mark.asyncio
async def test_parameter_replacement_result_is_checked_again(driver, monkeypatch):
    class ReplacingBindParams:
        def __init__(self, sql_driver):
            pass

        async def replace_parameters(self, query):
            return "SELECT * FROM t WHERE a = 1; DELETE FROM t"

    monkeypatch.setattr("postgres_mcp.explain.explain_plan.SqlBindParams", ReplacingBindParams)
    tool = ExplainPlanTool(driver)
    monkeypatch.setattr(tool, "_has_like_expressions", lambda q: True)

    async def version_ok(*args, **kwargs):
        return True, ""

    monkeypatch.setattr("postgres_mcp.explain.explain_plan.check_postgres_version_requirement", version_ok)
    result = await tool.explain("SELECT * FROM t WHERE a LIKE $1")
    assert isinstance(result, ErrorResult)
    assert "after bind parameters were replaced" in result.to_text()
    assert sent_texts(driver) == []


@pytest.mark.asyncio
async def test_hypothetical_index_explain_rejects_multiple_statements(driver):
    result = await ExplainPlanTool(driver).explain_with_hypothetical_indexes(
        "SELECT * FROM t WHERE a = 1; DELETE FROM t", [{"table": "t", "columns": ["a"]}]
    )
    assert isinstance(result, ErrorResult)
    assert "statements; pass exactly one statement" in result.to_text()
    assert sent_texts(driver) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "index,message",
    [
        ({"table": "t", "columns": ["a"], "using": "btree (a); SELECT 1; --"}, "Unsupported index method"),
        ({"table": "t", "columns": ["a) WHERE (true"]}, "not a column name or a single index expression"),
        ({"table": "a.b.c", "columns": ["a"]}, "has 3 parts"),
        ({"table": "t", "columns": ["a"], "unique": True}, "unknown keys: unique"),
        ({"table": "t", "columns": "a"}, "'columns' must be a non-empty list"),
    ],
)
async def test_hypothetical_index_specs_are_validated(driver, index, message):
    result = await ExplainPlanTool(driver).explain_with_hypothetical_indexes("SELECT * FROM t", [index])
    assert isinstance(result, ErrorResult)
    assert message in result.to_text()
    assert sent_texts(driver) == []


@pytest.mark.asyncio
async def test_hypothetical_index_text_quotes_identifiers(driver):
    result = await ExplainPlanTool(driver).explain_with_hypothetical_indexes(
        'SELECT * FROM "Sales"."OrderItems" WHERE "OrderId" = 1',
        [{"schema": "Sales", "table": "OrderItems", "columns": ["OrderId"], "using": "hash"}],
    )
    assert isinstance(result, ExplainPlanArtifact)
    (sent,) = sent_texts(driver)
    assert driver.execute_query.call_args.kwargs == {"force_readonly": True}

    statements: Any = pglast.parse_sql(sent)
    assert len(statements) == 3
    create_call = statements[1].stmt.targetList[0].val
    assert create_call.funcname[-1].sval == "hypopg_create_index"
    index_text = create_call.args[0].val.sval
    assert index_text == 'CREATE INDEX "crystaldba_idx_OrderItems_OrderId_1_hash" ON "Sales"."OrderItems" USING hash ("OrderId")'
    index_stmt: Any = pglast.parse_sql(index_text)[0].stmt
    assert (index_stmt.relation.schemaname, index_stmt.relation.relname) == ("Sales", "OrderItems")
    assert index_stmt.indexParams[0].name == "OrderId"
