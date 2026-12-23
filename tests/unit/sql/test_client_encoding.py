"""Pooled connections must run with client_encoding UTF8.

SafeSqlDriver validates SQL with pglast as Unicode text, and psycopg then encodes the text with
the connection's client encoding. With EUC_JP, SJIS or SHIFT_JIS_2004, Python's codecs encode
U+00A5 (yen sign) as a backslash byte and U+203E (overline) as a tilde byte, so the server would
read characters the validator never saw. The product therefore forces client_encoding to UTF8 for
every pooled connection (when it is opened and after every DISCARD ALL reset), and
restricted-mode execution refuses a connection that does not report it. SQL_ASCII databases are the
exception: they convert nothing, so their sessions stay SQL_ASCII and queries are sent as UTF-8 bytes.
"""

import logging
import os
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import MagicMock

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from postgres_mcp.sql.safe_sql import SafeSqlDriver
from postgres_mcp.sql.sql_driver import DbConnPool
from postgres_mcp.sql.sql_driver import SqlDriver
from postgres_mcp.sql.sql_driver import configure_pooled_connection
from postgres_mcp.sql.sql_driver import reports_utf8_client_encoding
from postgres_mcp.sql.sql_driver import reset_pooled_connection

logger = logging.getLogger(__name__)
DATABASE_URI = os.environ.get("DATABASE_URI")
SET_UTF8 = "SET client_encoding = 'UTF8'"
JAPANESE_ENCODINGS = {"EUC_JP": "euc_jp", "SJIS": "shift_jis", "SHIFT_JIS_2004": "shift_jis_2004"}


def _mock_connection(client_encoding: str | None = "UTF8", encoding: str = "utf-8") -> tuple[MagicMock, list[object]]:
    conn = MagicMock()
    conn.autocommit = False
    conn.set_autocommit = AsyncMock()
    conn.close = AsyncMock()
    conn.info.parameter_status = MagicMock(side_effect={"standard_conforming_strings": "on", "client_encoding": client_encoding}.get)
    conn.info.encoding = encoding
    calls: list[object] = []

    async def execute(query: object, *args: Any, **kwargs: Any) -> AsyncMock:
        calls.append(query)
        cursor = AsyncMock()
        cursor.fetchone = AsyncMock(return_value=None)
        return cursor

    conn.execute = AsyncMock(side_effect=execute)
    return conn, calls


# --- reporting -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("client_encoding", "encoding", "expected"),
    [("UTF8", "utf-8", True), ("EUC_JP", "euc_jp", False), ("SJIS", "shift_jis", False), (None, "utf-8", False), ("UTF8", "euc_jp", False)],
)
def test_reports_utf8_client_encoding(client_encoding: str | None, encoding: str, expected: bool):
    conn, _ = _mock_connection(client_encoding, encoding)
    assert reports_utf8_client_encoding(conn) is expected


def test_japanese_codecs_turn_non_ascii_characters_into_ascii_bytes():
    """Documents why UTF8 is forced: these codecs map a non-ASCII character to an ASCII byte."""
    for codec in JAPANESE_ENCODINGS.values():
        assert "¥".encode(codec) == b"\\"
        assert "‾".encode(codec) == b"~"
    assert "¥‾".encode() == b"\xc2\xa5\xe2\x80\xbe"


# --- configure and reset callbacks ------------------------------------------------------------


@pytest.mark.asyncio
async def test_configure_sets_utf8_client_encoding_in_autocommit():
    conn, calls = _mock_connection()

    await configure_pooled_connection(conn)

    assert SET_UTF8 in calls
    assert [c.args for c in conn.set_autocommit.await_args_list] == [(True,), (False,)]
    conn.close.assert_not_awaited()


@pytest.mark.parametrize(("client_encoding", "encoding"), [("SJIS", "shift_jis"), ("EUC_JP", "euc_jp"), (None, "utf-8")])
@pytest.mark.asyncio
async def test_configure_closes_connection_when_utf8_not_reported(client_encoding: str | None, encoding: str):
    conn, _ = _mock_connection(client_encoding, encoding)

    with pytest.raises(RuntimeError, match="client_encoding"):
        await configure_pooled_connection(conn)

    conn.close.assert_awaited_once()
    conn.set_autocommit.assert_awaited_with(False)


@pytest.mark.asyncio
async def test_reset_sets_utf8_client_encoding_after_discard_all():
    conn, calls = _mock_connection()

    await reset_pooled_connection(conn)

    assert calls.index("DISCARD ALL") < calls.index(SET_UTF8)


@pytest.mark.asyncio
async def test_reset_fails_when_utf8_not_reported():
    conn, _ = _mock_connection("EUC_JP", "euc_jp")

    with pytest.raises(RuntimeError, match="client_encoding"):
        await reset_pooled_connection(conn)

    conn.set_autocommit.assert_awaited_with(False)


@pytest.mark.asyncio
async def test_configure_keeps_sql_ascii_only_for_sql_ascii_database():
    for server_encoding, accepted in (("SQL_ASCII", True), ("EUC_JP", False)):
        conn, calls = _mock_connection("SQL_ASCII", "ascii")
        conn.info.parameter_status.side_effect = {
            "standard_conforming_strings": "on",
            "client_encoding": "SQL_ASCII",
            "server_encoding": server_encoding,
        }.get
        if accepted:
            await configure_pooled_connection(conn)
            assert calls[-1] == "SET client_encoding = 'SQL_ASCII'"
        else:
            with pytest.raises(RuntimeError, match="client_encoding"):
                await configure_pooled_connection(conn)
            assert calls[-1] == SET_UTF8


# --- fail-closed check for read-only (restricted mode) execution ------------------------------


@pytest.mark.parametrize(
    ("client_encoding", "encoding"), [("SJIS", "shift_jis"), ("EUC_JP", "euc_jp"), ("SHIFT_JIS_2004", "shift_jis_2004"), (None, "utf-8")]
)
@pytest.mark.asyncio
async def test_readonly_execution_refuses_connection_without_utf8_client_encoding(client_encoding: str | None, encoding: str):
    connection, _ = _mock_connection(client_encoding, encoding)
    # Fail fast if the check regresses: the mock cursor would otherwise loop in nextset().
    connection.cursor = MagicMock(side_effect=AssertionError("cursor opened"))
    driver = SqlDriver(conn=MagicMock())

    with pytest.raises(ValueError, match="client_encoding"):
        await driver._execute_with_connection(connection, "SELECT 1", None, force_readonly=True)  # type: ignore[reportPrivateUsage]

    connection.cursor.assert_not_called()


@pytest.mark.asyncio
async def test_readonly_execution_runs_on_utf8_connection():
    connection, _ = _mock_connection("UTF8", "utf-8")
    cursor = AsyncMock()
    cursor.nextset = MagicMock(return_value=None)
    cursor.description = None
    cursor_cm = MagicMock()
    cursor_cm.__aenter__ = AsyncMock(return_value=cursor)
    cursor_cm.__aexit__ = AsyncMock(return_value=None)
    connection.cursor = MagicMock(return_value=cursor_cm)
    driver = SqlDriver(conn=MagicMock())

    result = await driver._execute_with_connection(connection, "SELECT 1", None, force_readonly=True)  # type: ignore[reportPrivateUsage]

    assert result is None
    connection.cursor.assert_called_once()
    executed = [c.args[0] for c in cursor.execute.await_args_list]
    assert executed[0] == "BEGIN TRANSACTION READ ONLY"
    assert "SELECT 1" in executed


# --- real database ----------------------------------------------------------------------------

# The validator reads each payload as one harmless SELECT. A server that reads U+00A5 as a
# backslash would instead see an escaped quote, end the literal early and run the INSERT; one
# that reads U+203E as a tilde would see a regular-expression match that returns true.
YEN_PAYLOAD = "SELECT E'¥' AS a -- '; COMMIT; INSERT INTO audit_marker(note) VALUES ($$yen$$); SELECT 1 AS done"
OVERLINE_PAYLOAD = "SELECT 'abc'::text‾lower($$B$$) AS t"


async def _drop_database(admin: psycopg.AsyncConnection, dbname: str) -> None:
    """Drop a database this test created, never raising over the test's own result.

    A pooled connection can outlive DbConnPool.close() (after a failed query SqlDriver replaces
    its pool, and psycopg_pool may drop a pending connection return), and a failing test keeps
    such a connection alive through its traceback. Like the standard_conforming_strings test,
    terminate the sessions on this test's own database first, then drop it.
    """
    try:
        await admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
            [dbname],
        )
        await admin.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(dbname)))
    except Exception as e:
        logger.warning("could not drop test database %s: %s", dbname, e)


async def _create_database(admin: psycopg.AsyncConnection, admin_url: str, dbname: str, encoding: str, created: list[str]) -> str:
    await admin.execute(
        sql.SQL("CREATE DATABASE {} ENCODING {} TEMPLATE template0 LC_COLLATE 'C' LC_CTYPE 'C'").format(sql.Identifier(dbname), sql.Literal(encoding))
    )
    created.append(dbname)
    url = make_conninfo(admin_url, dbname=dbname)
    async with await psycopg.AsyncConnection.connect(url, autocommit=True, client_encoding="UTF8") as setup:
        await setup.execute("CREATE TABLE audit_marker (note text)")
        await setup.execute('CREATE TABLE "日本" ("列" text)')
        await setup.execute("INSERT INTO \"日本\" VALUES ('値')")
    return url


async def _marker_count(url: str) -> int:
    async with await psycopg.AsyncConnection.connect(url, autocommit=True, client_encoding="UTF8") as conn:
        row = await (await conn.execute("SELECT count(*) FROM audit_marker")).fetchone()
        assert row is not None
        return int(row[0])


async def _check_case(url: str, expected_default: str) -> None:
    # Precondition: without the product's pool, the connection uses a Japanese client encoding
    # and the server reads U+00A5 as a backslash and U+203E as a tilde.
    async with await psycopg.AsyncConnection.connect(url, autocommit=True) as raw:
        assert raw.info.parameter_status("client_encoding") == expected_default
        assert raw.info.encoding == JAPANESE_ENCODINGS[expected_default]
        # ascii() reports what the server read; decoding the text back is codec-dependent
        # (shift_jis_2004 decodes 0x5C as U+00A5).
        row = await (await raw.execute("SELECT ascii('¥'), ascii('‾')")).fetchone()
        assert row == (ord("\\"), ord("~"))

    db_pool = DbConnPool(url)
    try:
        pool = await db_pool.pool_connect()
        seen: dict[int, int] = {}
        for _ in range(10):
            async with pool.connection() as conn:
                assert conn.info.parameter_status("client_encoding") == "UTF8"
                assert conn.info.encoding == "utf-8"
                row = await (await conn.execute("SELECT pg_backend_pid()")).fetchone()
                assert row is not None
                if seen:
                    # Change it on a checked-out connection; the reset that runs when the
                    # connection is returned must set it back to UTF8.
                    await conn.execute(sql.SQL("SET client_encoding = {}").format(sql.Literal(expected_default)))
                    await conn.commit()
            seen[row[0]] = seen.get(row[0], 0) + 1
        assert max(seen.values()) > 1, f"no pooled connection was reused through a reset: {seen}"

        driver = SafeSqlDriver(sql_driver=SqlDriver(conn=db_pool))
        # Through the restricted-mode path the payloads either fail (the character cannot be
        # converted to the database encoding, or the odd type name does not exist) or run as the
        # validator read them. They never run what a backslash or tilde would have produced.
        for payload in (YEN_PAYLOAD, OVERLINE_PAYLOAD):
            try:
                rows = await driver.execute_query(payload)
            except Exception:
                continue
            assert rows is not None
            assert rows[0].cells.get("a") == "¥"
            assert "done" not in rows[0].cells and "t" not in rows[0].cells
        assert await _marker_count(url) == 0

        # Ordinary Japanese text in literals and quoted identifiers keeps working.
        rows = await driver.execute_query("SELECT 'こんにちは' AS greeting, length('日本語') AS n")
        assert rows is not None
        assert rows[0].cells == {"greeting": "こんにちは", "n": 3}
        rows = await driver.execute_query('SELECT "列" FROM "日本"')
        assert rows is not None
        assert rows[0].cells == {"列": "値"}
    finally:
        await db_pool.close()


async def _check_sql_ascii_legacy_bytes(url: str) -> None:
    """Text that is not valid UTF-8 is readable in both modes, and the server reads what the validator read."""
    async with await psycopg.AsyncConnection.connect(url, autocommit=True, client_encoding="SQL_ASCII") as raw:
        await raw.execute(b"DROP TABLE IF EXISTS legacy")
        await raw.execute(b"DROP TYPE IF EXISTS mood")
        await raw.execute(b"CREATE TYPE mood AS ENUM ('ok')")
        await raw.execute('CREATE TABLE legacy (id int, "名" text, tags text[], doc jsonb, m mood)'.encode())
        await raw.execute(b"INSERT INTO legacy VALUES (1, 'caf\xe9', ARRAY['caf\xe9'], '{\"k\": \"caf\xe9\"}', 'ok'), (2, 'plain', '{}', '{}', NULL)")

    db_pool = DbConnPool(url)
    try:
        base = SqlDriver(conn=db_pool)
        for driver in (base, SafeSqlDriver(sql_driver=base)):
            for _ in range(3):  # reused connections go through the reset callback
                rows = await driver.execute_query("SELECT * FROM legacy ORDER BY id")
                assert rows is not None
                assert rows[0].cells == {"id": 1, "名": "caf\\xe9", "tags": ["caf\\xe9"], "doc": {"k": "caf\ufffd"}, "m": "ok"}
                assert rows[1].cells["名"] == "plain"
            rows = await SafeSqlDriver.execute_param_query(driver, "SELECT {} AS v", ["日本"])
            assert rows is not None
            assert rows[0].cells == {"v": "日本"}
            rows = await driver.execute_query(YEN_PAYLOAD)
            assert rows is not None
            assert rows[0].cells == {"a": "¥"}
            with pytest.raises(psycopg.Error):
                await driver.execute_query(OVERLINE_PAYLOAD)
        assert await base.execute_query("CREATE TEMP TABLE no_rows (a int)") is None
        rows = await base.execute_query("SELECT %s::text AS v", ["日本"])  # server-side parameters
        assert rows is not None
        assert rows[0].cells == {"v": "日本"}
        assert await _marker_count(url) == 0
    finally:
        await db_pool.close()


async def _check_pooled_connections_force_utf8(admin_url: str) -> None:
    suffix = os.urandom(4).hex()
    created: list[str] = []
    admin = await psycopg.AsyncConnection.connect(admin_url, autocommit=True)
    try:
        # A database whose encoding is EUC_JP: libpq sends no client_encoding, so it defaults to EUC_JP.
        eucjp_url = await _create_database(admin, admin_url, f"audit_enc_eucjp_{suffix}", "EUC_JP", created)
        await _check_case(eucjp_url, "EUC_JP")

        # A UTF8 database with a client_encoding default of SJIS.
        sjis_db = f"audit_enc_sjis_{suffix}"
        sjis_url = await _create_database(admin, admin_url, sjis_db, "UTF8", created)
        await admin.execute(sql.SQL("ALTER DATABASE {} SET client_encoding = 'SJIS'").format(sql.Identifier(sjis_db)))
        await _check_case(sjis_url, "SJIS")

        # The client encoding given in the connection string.
        await _check_case(make_conninfo(sjis_url, client_encoding="SHIFT_JIS_2004"), "SHIFT_JIS_2004")

        # A SQL_ASCII database performs no conversion; with a UTF8 client, non-ASCII text round-trips as str.
        ascii_url = await _create_database(admin, admin_url, f"audit_enc_ascii_{suffix}", "SQL_ASCII", created)
        db_pool = DbConnPool(ascii_url)
        try:
            await db_pool.pool_connect()
            driver = SafeSqlDriver(sql_driver=SqlDriver(conn=db_pool))
            rows = await driver.execute_query("SELECT '日本語' AS word")
            assert rows is not None
            assert rows[0].cells == {"word": "日本語"}
        finally:
            await db_pool.close()
        await _check_sql_ascii_legacy_bytes(ascii_url)
        # A client encoding given by the operator is replaced here too.
        await _check_sql_ascii_legacy_bytes(make_conninfo(ascii_url, client_encoding="SJIS"))
    finally:
        try:
            for dbname in created:
                await _drop_database(admin, dbname)
        finally:
            await admin.close()


@pytest.mark.asyncio
async def test_pooled_connections_force_utf8_client_encoding(test_postgres_connection_string):
    connection_string, _version = test_postgres_connection_string
    await _check_pooled_connections_force_utf8(connection_string)


@pytest.mark.asyncio
@pytest.mark.skipif(not DATABASE_URI, reason="DATABASE_URI is not set")
async def test_pooled_connections_force_utf8_client_encoding_database_uri():
    assert DATABASE_URI is not None
    await _check_pooled_connections_force_utf8(DATABASE_URI)
