"""Tests for how index analysis handles the query text it analyzes."""

from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import patch

import pytest

from postgres_mcp.index.dta_calc import DatabaseTuningAdvisor
from postgres_mcp.index.presentation import TextPresentation


class Row:
    def __init__(self, cells: dict[str, Any]):
        self.cells = cells


class RecordingDriver:
    """Fake driver that records every SQL text it is asked to run."""

    def __init__(self, stat_statements: list[dict[str, Any]] | None = None):
        self.sent: list[str] = []
        self.stat_statements = stat_statements or []

    async def execute_query(self, query, params=None, force_readonly=False):
        self.sent.append(query)
        if "pg_stat_user_tables" in query:
            return [Row({"last_analyze": "2024-01-01"})]
        if "pg_stat_statements" in query:
            return [Row(entry) for entry in self.stat_statements]
        if "EXPLAIN" in query:
            return [Row({"QUERY PLAN": [{"Plan": {"Total Cost": 10.0}}]})]
        return []


@pytest.fixture(autouse=True)
def hypopg_installed():
    with patch("postgres_mcp.index.index_opt_base.check_hypopg_installation_status", AsyncMock(return_value=(True, ""))):
        yield


def make_dta(driver: RecordingDriver) -> DatabaseTuningAdvisor:
    return DatabaseTuningAdvisor(sql_driver=driver, budget_mb=10, max_runtime_seconds=60)  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "queries,message",
    [
        (["SELECT * FROM t WHERE a = 1; DELETE FROM t"], "Query #1 contains 2 statements"),
        (["SELECT * FROM t WHERE a = 1", "UPDATE t SET a = 2"], "Query #2 must be a SELECT statement; got UPDATE"),
        (["SELECT * FROM t WHERE a = 1", "SELEC oops"], "Query #2 could not be parsed"),
        (["SELECT * INTO t2 FROM t"], "SELECT ... INTO"),
    ],
)
async def test_caller_queries_must_each_be_one_select(queries, message):
    driver = RecordingDriver()
    session = await make_dta(driver).analyze_workload(query_list=queries, max_index_size_mb=10)
    assert session.error is not None
    assert message in session.error
    assert not any("EXPLAIN" in text for text in driver.sent)


@pytest.mark.asyncio
async def test_rejection_reaches_the_tool_result():
    driver = RecordingDriver()
    presentation = TextPresentation(driver, make_dta(driver))  # type: ignore[arg-type]
    result = await presentation.analyze_queries(queries=["SELECT 1 FROM t; DROP TABLE t"], max_index_size_mb=10)
    assert isinstance(result, dict)
    assert "Query #1 contains 2 statements" in result["error"]
    assert not any("DROP" in text for text in driver.sent)


@pytest.mark.asyncio
async def test_stat_statements_entries_that_are_not_one_select_are_skipped():
    driver = RecordingDriver(
        stat_statements=[
            {"queryid": 1, "query": "SELECT * FROM t WHERE a = $1", "calls": 100, "avg_exec_time": 10.0},
            {"queryid": 2, "query": "SELECT * FROM t WHERE a = 1; DELETE FROM t", "calls": 100, "avg_exec_time": 10.0},
            {"queryid": 3, "query": "DELETE FROM t WHERE a = $1", "calls": 100, "avg_exec_time": 10.0},
            {"queryid": 4, "query": "not sql at all", "calls": 100, "avg_exec_time": 10.0},
        ]
    )
    dta = make_dta(driver)
    session = await dta.analyze_workload(min_calls=50, min_avg_time_ms=5.0)
    assert session.error is None
    assert not any("DELETE" in text for text in driver.sent)
    explains = [text for text in driver.sent if "EXPLAIN" in text]
    assert explains
    assert {text.split("EXPLAIN (FORMAT JSON) ")[-1] for text in explains} == {"SELECT * FROM t WHERE a = 44"}


@pytest.mark.asyncio
async def test_only_the_statement_text_is_kept():
    dta = make_dta(RecordingDriver())
    workload = await dta._validate_and_parse_workload([{"queryid": 1, "query": "  SELECT * FROM t WHERE a = 1;  -- note\n"}], reject_invalid=True)  # type: ignore
    assert [q["query"] for q in workload] == ["SELECT * FROM t WHERE a = 1"]


@pytest.mark.asyncio
async def test_query_text_is_not_case_folded():
    dta = make_dta(RecordingDriver())
    query = 'SELECT * FROM "MyTable" WHERE "MyCol" = \'Abc\''
    workload = await dta._validate_and_parse_workload([{"queryid": 1, "query": query}], reject_invalid=True)  # type: ignore
    assert [q["query"] for q in workload] == [query]
