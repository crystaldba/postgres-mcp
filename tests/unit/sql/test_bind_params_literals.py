"""Tests that sample values taken from pg_stats are written into queries as literals."""

from unittest.mock import AsyncMock
from unittest.mock import MagicMock

import pglast
import pytest

from postgres_mcp.sql.bind_params import SqlBindParams
from postgres_mcp.sql.bind_params import sql_value


@pytest.mark.parametrize(
    "value,expected",
    [
        (5, "5"),
        (-5, "(-5)"),
        (2.5, "2.5"),
        ("42", "42"),
        ("abc", "'abc'"),
        ("it's", "'it''s'"),
        (True, "true"),
        (float("nan"), "'nan'"),
    ],
)
def test_sql_value(value, expected):
    assert sql_value(value) == expected


def bind_params_with_stats(stats) -> SqlBindParams:
    params = SqlBindParams(MagicMock())
    params._get_column_statistics = AsyncMock(return_value=stats)  # type: ignore[method-assign]
    return params


@pytest.mark.asyncio
async def test_common_value_with_quote_stays_a_literal():
    params = bind_params_with_stats({"data_type": "text", "common_vals": ["x'); DELETE FROM users; --"], "histogram_bounds": None})
    result = await params.replace_parameters("SELECT * FROM users WHERE name = $1")
    statements = pglast.parse_sql(result)
    assert len(statements) == 1
    assert result == "SELECT * FROM users WHERE name = 'x''); DELETE FROM users; --'"


@pytest.mark.asyncio
async def test_between_bounds_from_stats_stay_literals():
    params = bind_params_with_stats({"data_type": "text", "common_vals": ["a' OR '1'='1"], "common_freqs": [0.5], "histogram_bounds": None})
    result = await params.replace_parameters("SELECT * FROM users WHERE name BETWEEN $1 AND $2")
    assert len(pglast.parse_sql(result)) == 1
    assert "'a'' OR ''1''=''1'" in result


@pytest.mark.asyncio
async def test_replacement_is_case_insensitive_and_keeps_spelling():
    params = bind_params_with_stats(None)
    params.extract_columns = MagicMock(return_value={})  # type: ignore[method-assign]
    result = await params.replace_parameters("SELECT * FROM Users WHERE UserId = $1 AND Name LIKE $2")
    assert "$" not in result
    assert "UserId = 46" in result
    assert "name like '%'" in result.lower()
