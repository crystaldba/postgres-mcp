import ast
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import Mock
from unittest.mock import patch

import pytest
from mcp.types import TextContent

import postgres_mcp.server as server
from postgres_mcp.sql import SafeSqlDriver
from postgres_mcp.sql import SqlDriver


def _parse_response(result: server.ResponseType) -> dict[str, Any]:
    assert len(result) == 1
    first = result[0]
    assert isinstance(first, TextContent)
    assert not first.text.startswith("Error:"), first.text
    parsed = ast.literal_eval(first.text)
    assert isinstance(parsed, dict)
    return parsed


def _make_mock_driver(
    columns_by_table: dict[tuple[str, str], list[dict[str, Any]]],
    constraints_by_table: dict[tuple[str, str], list[dict[str, Any]]],
    indexes_by_table: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
) -> tuple[Mock, list[str]]:
    """Build a mock SqlDriver that captures executed queries and returns canned rows per table."""
    executed_queries: list[str] = []
    indexes_by_table = indexes_by_table or {}

    async def execute_query(query: str, params: list[Any] | None = None, force_readonly: bool = False):
        executed_queries.append(query)
        for (schema, table), rows in columns_by_table.items():
            if "information_schema.columns" in query and f"'{schema}'" in query and f"'{table}'" in query:
                return [SqlDriver.RowResult(cells=r) for r in rows]
        for (schema, table), rows in constraints_by_table.items():
            if "pg_catalog.pg_constraint" in query and f"'{schema}'" in query and f"'{table}'" in query:
                return [SqlDriver.RowResult(cells=r) for r in rows]
        for (schema, table), rows in indexes_by_table.items():
            if "pg_indexes" in query and f"'{schema}'" in query and f"'{table}'" in query:
                return [SqlDriver.RowResult(cells=r) for r in rows]
        return []

    raw_driver = Mock(spec=SqlDriver)
    raw_driver.execute_query = AsyncMock(side_effect=execute_query)
    return raw_driver, executed_queries


@pytest.mark.asyncio
async def test_same_named_constraint_isolated_per_table():
    """Same-named constraints on different tables in the same schema must not merge columns (#283)."""
    raw_driver, executed = _make_mock_driver(
        columns_by_table={
            ("public", "orders"): [
                {"column_name": "id", "data_type": "integer", "is_nullable": "NO", "column_default": None},
                {"column_name": "customer_id", "data_type": "integer", "is_nullable": "NO", "column_default": None},
            ],
            ("public", "invoices"): [
                {"column_name": "id", "data_type": "integer", "is_nullable": "NO", "column_default": None},
                {"column_name": "billed_to", "data_type": "integer", "is_nullable": "NO", "column_default": None},
            ],
        },
        constraints_by_table={
            ("public", "orders"): [
                {"constraint_name": "fk_customer", "constraint_type": "FOREIGN KEY", "column_name": "customer_id"},
                {"constraint_name": "orders_pkey", "constraint_type": "PRIMARY KEY", "column_name": "id"},
            ],
            ("public", "invoices"): [
                {"constraint_name": "fk_customer", "constraint_type": "FOREIGN KEY", "column_name": "billed_to"},
                {"constraint_name": "invoices_pkey", "constraint_type": "PRIMARY KEY", "column_name": "id"},
            ],
        },
    )
    safe_driver = SafeSqlDriver(raw_driver, timeout=30)

    with patch("postgres_mcp.server.get_sql_driver", AsyncMock(return_value=safe_driver)):
        orders = _parse_response(await server.get_object_details("public", "orders", "table"))
        invoices = _parse_response(await server.get_object_details("public", "invoices", "table"))

    assert orders["constraints"] == [
        {"name": "fk_customer", "type": "FOREIGN KEY", "columns": ["customer_id"]},
        {"name": "orders_pkey", "type": "PRIMARY KEY", "columns": ["id"]},
    ]
    assert invoices["constraints"] == [
        {"name": "fk_customer", "type": "FOREIGN KEY", "columns": ["billed_to"]},
        {"name": "invoices_pkey", "type": "PRIMARY KEY", "columns": ["id"]},
    ]

    constraint_queries = [q for q in executed if "pg_catalog.pg_constraint" in q]
    assert len(constraint_queries) == 2
    for query in constraint_queries:
        assert "information_schema.table_constraints" not in query
        assert "information_schema.key_column_usage" not in query
        assert "c.oid = con.conrelid" in query
        assert "a.attrelid = con.conrelid" in query
        assert "con.conrelid <> 0" in query
        assert "NOT a.attisdropped" in query


@pytest.mark.asyncio
async def test_multicolumn_constraint_preserves_conkey_order():
    """Multi-column constraints must preserve exact conkey definition order rather than alphabetical or attnum order."""
    raw_driver, executed = _make_mock_driver(
        columns_by_table={
            ("public", "items"): [
                {"column_name": "a", "data_type": "integer", "is_nullable": "NO", "column_default": None},
                {"column_name": "b", "data_type": "integer", "is_nullable": "NO", "column_default": None},
            ],
        },
        constraints_by_table={
            ("public", "items"): [
                {"constraint_name": "items_uq_ba", "constraint_type": "UNIQUE", "column_name": "b"},
                {"constraint_name": "items_uq_ba", "constraint_type": "UNIQUE", "column_name": "a"},
            ],
        },
    )
    safe_driver = SafeSqlDriver(raw_driver, timeout=30)

    with patch("postgres_mcp.server.get_sql_driver", AsyncMock(return_value=safe_driver)):
        details = _parse_response(await server.get_object_details("public", "items", "table"))

    assert details["constraints"] == [
        {"name": "items_uq_ba", "type": "UNIQUE", "columns": ["b", "a"]},
    ]
    constraint_query = next(q for q in executed if "pg_catalog.pg_constraint" in q)
    assert "ORDER BY con.conname, array_position(con.conkey, a.attnum)" in constraint_query


@pytest.mark.asyncio
async def test_constraint_without_columns_returns_empty_list():
    """Constraints with NULL/empty conkey (e.g. column-less CHECK) must produce columns: [], not [None]."""
    raw_driver, _executed = _make_mock_driver(
        columns_by_table={("public", "orders"): []},
        constraints_by_table={
            ("public", "orders"): [
                {"constraint_name": "chk_const", "constraint_type": "CHECK", "column_name": None},
            ],
        },
    )
    safe_driver = SafeSqlDriver(raw_driver, timeout=30)

    with patch("postgres_mcp.server.get_sql_driver", AsyncMock(return_value=safe_driver)):
        details = _parse_response(await server.get_object_details("public", "orders", "table"))

    assert details["constraints"] == [
        {"name": "chk_const", "type": "CHECK", "columns": []},
    ]


@pytest.mark.asyncio
async def test_all_constraint_types_mapped_including_pg18_not_null():
    """SQL CASE expression and result assembly must cover every pg_constraint.contype including PG 18+ NOT NULL."""
    raw_driver, executed = _make_mock_driver(
        columns_by_table={("public", "t"): []},
        constraints_by_table={
            ("public", "t"): [
                {"constraint_name": "c_check", "constraint_type": "CHECK", "column_name": "amount"},
                {"constraint_name": "c_excl", "constraint_type": "EXCLUSION", "column_name": "window_range"},
                {"constraint_name": "c_fk", "constraint_type": "FOREIGN KEY", "column_name": "parent_id"},
                {"constraint_name": "c_nn", "constraint_type": "NOT NULL", "column_name": "email"},
                {"constraint_name": "c_pk", "constraint_type": "PRIMARY KEY", "column_name": "id"},
                {"constraint_name": "c_trig", "constraint_type": "TRIGGER", "column_name": None},
                {"constraint_name": "c_uniq", "constraint_type": "UNIQUE", "column_name": "email"},
            ],
        },
    )
    safe_driver = SafeSqlDriver(raw_driver, timeout=30)

    with patch("postgres_mcp.server.get_sql_driver", AsyncMock(return_value=safe_driver)):
        details = _parse_response(await server.get_object_details("public", "t", "table"))

    assert details["constraints"] == [
        {"name": "c_check", "type": "CHECK", "columns": ["amount"]},
        {"name": "c_excl", "type": "EXCLUSION", "columns": ["window_range"]},
        {"name": "c_fk", "type": "FOREIGN KEY", "columns": ["parent_id"]},
        {"name": "c_nn", "type": "NOT NULL", "columns": ["email"]},
        {"name": "c_pk", "type": "PRIMARY KEY", "columns": ["id"]},
        {"name": "c_trig", "type": "TRIGGER", "columns": []},
        {"name": "c_uniq", "type": "UNIQUE", "columns": ["email"]},
    ]

    constraint_query = next(q for q in executed if "pg_catalog.pg_constraint" in q)
    for mapping in (
        "WHEN 'p' THEN 'PRIMARY KEY'",
        "WHEN 'u' THEN 'UNIQUE'",
        "WHEN 'f' THEN 'FOREIGN KEY'",
        "WHEN 'c' THEN 'CHECK'",
        "WHEN 'x' THEN 'EXCLUSION'",
        "WHEN 't' THEN 'TRIGGER'",
        "WHEN 'n' THEN 'NOT NULL'",
        "ELSE con.contype::text",
    ):
        assert mapping in constraint_query


@pytest.mark.asyncio
async def test_restricted_mode_validates_all_queries_without_implicit_call_probe():
    """All queries emitted by get_object_details must pass SafeSqlDriver without triggering a pg_proc probe."""
    raw_driver, executed = _make_mock_driver(
        columns_by_table={("public", "orders"): []},
        constraints_by_table={("public", "orders"): []},
        indexes_by_table={("public", "orders"): []},
    )
    safe_driver = SafeSqlDriver(raw_driver, timeout=30)

    with patch("postgres_mcp.server.get_sql_driver", AsyncMock(return_value=safe_driver)):
        details = _parse_response(await server.get_object_details("public", "orders", "table"))

    assert details["basic"] == {"schema": "public", "name": "orders", "type": "table"}
    # Exactly 3 queries: columns, constraints, indexes — no extra pg_proc implicit-call probe
    assert len(executed) == 3
    assert not any("pg_proc" in q for q in executed)
    for call in raw_driver.execute_query.await_args_list:
        assert call.kwargs["force_readonly"] is True


@pytest.mark.asyncio
async def test_view_object_details_returns_empty_constraints():
    """Views return empty constraints cleanly in restricted mode."""
    raw_driver, _executed = _make_mock_driver(
        columns_by_table={
            ("public", "active_orders"): [
                {"column_name": "id", "data_type": "integer", "is_nullable": "YES", "column_default": None},
            ],
        },
        constraints_by_table={("public", "active_orders"): []},
    )
    safe_driver = SafeSqlDriver(raw_driver, timeout=30)

    with patch("postgres_mcp.server.get_sql_driver", AsyncMock(return_value=safe_driver)):
        details = _parse_response(await server.get_object_details("public", "active_orders", "view"))

    assert details["basic"] == {"schema": "public", "name": "active_orders", "type": "view"}
    assert details["constraints"] == []
    assert len(details["columns"]) == 1
