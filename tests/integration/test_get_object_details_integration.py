import ast
import os
import secrets
from typing import Any
from unittest.mock import patch
from urllib.parse import urlparse
from urllib.parse import urlunparse

import pytest
from mcp.types import TextContent
from psycopg.sql import Identifier
from psycopg.sql import Literal

import postgres_mcp.server as server
from postgres_mcp.sql import DbConnPool
from postgres_mcp.sql import SafeSqlDriver
from postgres_mcp.sql import SqlDriver

DATABASE_URI = os.environ.get("DATABASE_URI")

VALID_CONSTRAINT_TYPES = {
    "PRIMARY KEY",
    "FOREIGN KEY",
    "UNIQUE",
    "CHECK",
    "EXCLUSION",
    "TRIGGER",
    "NOT NULL",
}


def _parse_details(result: server.ResponseType) -> dict[str, Any]:
    assert len(result) == 1
    first = result[0]
    assert isinstance(first, TextContent)
    assert not first.text.startswith("Error:"), first.text
    parsed = ast.literal_eval(first.text)
    assert isinstance(parsed, dict)
    return parsed


def _with_credentials(connection_string: str, username: str, password: str) -> str:
    parsed = urlparse(connection_string)
    host = parsed.hostname or "localhost"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{username}:{password}@{host}"
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    return urlunparse(parsed._replace(netloc=netloc))


async def _verify_get_object_details(connection_string: str) -> None:
    suffix = secrets.token_hex(4)
    schema_main = f"mcp_283_main_{suffix}"
    schema_alt = f"mcp_283_alt_{suffix}"
    ro_role = f"mcp_283_ro_{suffix}"
    ro_pass = f"ro_pass_{suffix}"

    admin_pool = DbConnPool(connection_string)
    await admin_pool.pool_connect()
    admin_driver = SqlDriver(conn=admin_pool)

    try:
        version_rows = await admin_driver.execute_query("SHOW server_version_num")
        assert version_rows and len(version_rows) == 1
        server_version_num = int(next(iter(version_rows[0].cells.values())))

        main_id = Identifier(schema_main)
        alt_id = Identifier(schema_alt)
        role_id = Identifier(ro_role)

        await SafeSqlDriver.execute_param_query(
            admin_driver,
            """
            CREATE SCHEMA {};
            CREATE SCHEMA {};

            CREATE DOMAIN {}.pos_int AS integer
                CONSTRAINT orders_domain_chk CHECK (VALUE > 0);

            CREATE TABLE {}.customers (
                id integer PRIMARY KEY,
                email text UNIQUE NOT NULL
            );

            CREATE TABLE {}.orders (
                id integer PRIMARY KEY,
                customer_id integer NOT NULL,
                amount numeric NOT NULL,
                a integer,
                b integer,
                window_range int4range,
                CONSTRAINT fk_customer FOREIGN KEY (customer_id) REFERENCES {}.customers(id),
                CONSTRAINT uq_ba UNIQUE (b, a),
                CONSTRAINT chk_amount_pos CHECK (amount > 0),
                CONSTRAINT chk_const CHECK (true),
                CONSTRAINT excl_window EXCLUDE USING gist (window_range WITH &&)
            );

            -- Add and drop a column so attnum has gaps and dropped attributes exist
            ALTER TABLE {}.orders ADD COLUMN dropped_col text;
            ALTER TABLE {}.orders DROP COLUMN dropped_col;

            CREATE TABLE {}.invoices (
                id integer PRIMARY KEY,
                billed_to integer NOT NULL,
                CONSTRAINT fk_customer FOREIGN KEY (billed_to) REFERENCES {}.customers(id)
            );

            CREATE TABLE {}.orders (
                id integer PRIMARY KEY,
                alt_customer_id integer NOT NULL,
                CONSTRAINT fk_customer FOREIGN KEY (alt_customer_id) REFERENCES {}.customers(id)
            );

            CREATE TABLE {}.events (
                id integer NOT NULL,
                created_at date NOT NULL,
                CONSTRAINT events_pk PRIMARY KEY (created_at, id)
            ) PARTITION BY RANGE (created_at);

            CREATE VIEW {}.active_orders AS
                SELECT id, customer_id FROM {}.orders;

            CREATE ROLE {} LOGIN PASSWORD {};
            GRANT USAGE ON SCHEMA {}, {} TO {};
            GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {};
            GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {};
            """,
            [
                main_id,
                alt_id,
                main_id,
                main_id,
                main_id,
                main_id,
                main_id,
                main_id,
                main_id,
                main_id,
                alt_id,
                main_id,
                main_id,
                main_id,
                main_id,
                role_id,
                Literal(ro_pass),
                main_id,
                alt_id,
                role_id,
                main_id,
                role_id,
                alt_id,
                role_id,
            ],
        )

        async def assert_details(pool: DbConnPool, mode: server.AccessMode) -> None:
            with (
                patch.object(server, "db_connection", pool),
                patch.object(server, "current_access_mode", mode),
            ):
                orders = _parse_details(await server.get_object_details(schema_main, "orders", "table"))
                invoices = _parse_details(await server.get_object_details(schema_main, "invoices", "table"))
                alt_orders = _parse_details(await server.get_object_details(schema_alt, "orders", "table"))
                events = _parse_details(await server.get_object_details(schema_main, "events", "table"))
                view = _parse_details(await server.get_object_details(schema_main, "active_orders", "view"))

            assert len(orders["columns"]) == 6
            assert len(orders["indexes"]) >= 2

            orders_by_name = {c["name"]: c for c in orders["constraints"]}
            invoices_by_name = {c["name"]: c for c in invoices["constraints"]}
            alt_orders_by_name = {c["name"]: c for c in alt_orders["constraints"]}
            events_by_name = {c["name"]: c for c in events["constraints"]}

            # Bug 1: same-named fk_customer must stay isolated per table and per schema
            assert orders_by_name["fk_customer"] == {
                "name": "fk_customer",
                "type": "FOREIGN KEY",
                "columns": ["customer_id"],
            }
            assert invoices_by_name["fk_customer"] == {
                "name": "fk_customer",
                "type": "FOREIGN KEY",
                "columns": ["billed_to"],
            }
            assert alt_orders_by_name["fk_customer"] == {
                "name": "fk_customer",
                "type": "FOREIGN KEY",
                "columns": ["alt_customer_id"],
            }

            # Exact multi-column definition order, CHECK (with & without conkey), EXCLUSION, no domain leak
            assert orders_by_name["orders_pkey"] == {"name": "orders_pkey", "type": "PRIMARY KEY", "columns": ["id"]}
            assert orders_by_name["uq_ba"] == {"name": "uq_ba", "type": "UNIQUE", "columns": ["b", "a"]}
            assert orders_by_name["chk_amount_pos"] == {"name": "chk_amount_pos", "type": "CHECK", "columns": ["amount"]}
            assert orders_by_name["chk_const"] == {"name": "chk_const", "type": "CHECK", "columns": []}
            assert orders_by_name["excl_window"] == {"name": "excl_window", "type": "EXCLUSION", "columns": ["window_range"]}
            assert "orders_domain_chk" not in orders_by_name

            # Partitioned table PK preserves definition order (created_at, id)
            assert events_by_name["events_pk"] == {
                "name": "events_pk",
                "type": "PRIMARY KEY",
                "columns": ["created_at", "id"],
            }

            # View has no constraints
            assert view["constraints"] == []

            # Every returned constraint type must be human-readable (never raw 'n' on PG 18+)
            for details in (orders, invoices, alt_orders, events):
                for constraint in details["constraints"]:
                    assert constraint["type"] in VALID_CONSTRAINT_TYPES, constraint

            if server_version_num >= 180000:
                not_null_constraints = [c for c in orders["constraints"] if c["type"] == "NOT NULL"]
                assert not_null_constraints
                assert all(c["columns"] for c in not_null_constraints)

        # Verify as superuser in unrestricted mode
        await assert_details(admin_pool, server.AccessMode.UNRESTRICTED)

        # Bug 2: verify as SELECT-only user in restricted mode (SafeSqlDriver)
        ro_url = _with_credentials(connection_string, ro_role, ro_pass)
        ro_pool = DbConnPool(ro_url)
        await ro_pool.pool_connect()
        try:
            await assert_details(ro_pool, server.AccessMode.RESTRICTED)
        finally:
            await ro_pool.close()
    finally:
        try:
            await SafeSqlDriver.execute_param_query(admin_driver, "DROP SCHEMA IF EXISTS {} CASCADE", [Identifier(schema_main)])
            await SafeSqlDriver.execute_param_query(admin_driver, "DROP SCHEMA IF EXISTS {} CASCADE", [Identifier(schema_alt)])
            await SafeSqlDriver.execute_param_query(admin_driver, "DROP ROLE IF EXISTS {}", [Identifier(ro_role)])
        finally:
            await admin_pool.close()


@pytest.mark.asyncio
async def test_get_object_details_constraints_integration(test_postgres_connection_string):
    """Reproduce and verify both #283 bugs against real Postgres across the CI version matrix."""
    connection_string, _version = test_postgres_connection_string
    await _verify_get_object_details(connection_string)


@pytest.mark.asyncio
@pytest.mark.skipif(not DATABASE_URI, reason="DATABASE_URI is not set")
async def test_get_object_details_constraints_against_database_uri():
    """Run the same real-Postgres #283 integration check against an operator-supplied DATABASE_URI."""
    assert DATABASE_URI is not None
    await _verify_get_object_details(DATABASE_URI)
