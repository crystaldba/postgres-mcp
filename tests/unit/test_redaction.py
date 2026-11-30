"""Tests that the server's database credentials stay out of logs, error messages and tool results."""

import asyncio
import io
import logging
import socket
import sys
from unittest.mock import AsyncMock
from unittest.mock import patch

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import TextContent
from psycopg.conninfo import conninfo_to_dict
from psycopg_pool import AsyncConnectionPool
from psycopg_pool import PoolTimeout

import postgres_mcp.redaction as redaction
import postgres_mcp.server as server
from postgres_mcp.redaction import REDACTED
from postgres_mcp.redaction import RedactingFilter
from postgres_mcp.redaction import connection_secrets
from postgres_mcp.redaction import install_log_redaction
from postgres_mcp.redaction import redact
from postgres_mcp.redaction import redact_log_record
from postgres_mcp.redaction import redact_secrets
from postgres_mcp.redaction import redact_value
from postgres_mcp.redaction import register_connection_secrets
from postgres_mcp.sql import DbConnPool


def libpq_error(conninfo: str) -> str:
    """The message libpq's parser gives for a malformed connection string."""
    with pytest.raises(Exception) as exc_info:
        conninfo_to_dict(conninfo)
    return str(exc_info.value)


def closed_port() -> int:
    """A local TCP port with nothing listening on it."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_record(msg, *args, exc_info=None, stack_info=None) -> logging.LogRecord:
    return logging.LogRecord("psycopg.pool", logging.WARNING, __file__, 1, msg, args, exc_info, sinfo=stack_info)


# --- extracting and redacting secrets ---------------------------------------------------------


def test_uri_password_is_redacted_and_other_parts_kept():
    register_connection_secrets("postgresql://alice:Tr0ub4dor-3@db.example.com:5432/sales")
    text = "connect to db.example.com as alice with Tr0ub4dor-3 failed"
    assert redact(text) == f"connect to db.example.com as alice with {REDACTED} failed"


def test_keyword_value_password_including_quotes_and_escapes():
    conninfo = r"host=db user=alice password='my sec\'ret pw' dbname=sales"
    assert conninfo_to_dict(conninfo)["password"] == "my sec'ret pw"
    register_connection_secrets(conninfo)
    assert "sec" not in redact("password is my sec'ret pw")
    # The quoted raw form, as it appears in the connection string itself, is covered too.
    assert "sec" not in redact(r"bad string: 'my sec\'ret pw'")


def test_percent_encoded_password_decoded_and_encoded_forms():
    conninfo = "postgresql://alice:p%40ss%2Fw0rd%21@localhost/db"
    assert conninfo_to_dict(conninfo)["password"] == "p@ss/w0rd!"
    register_connection_secrets(conninfo)
    # As given, decoded, fully encoded, and encoded with "/" kept (urllib.parse.quote default).
    for form in ("p@ss/w0rd!", "p%40ss%2Fw0rd%21", "p%40ss/w0rd%21"):
        assert form not in redact(f"value: {form} end"), form


def test_special_characters_unencoded_in_uri():
    # '@' is not percent-encoded; libpq takes the first '@' as the end of the password, so it then
    # reports part of the password as the host name.
    conninfo = "postgresql://alice:Pw8a@Pw8b@127.0.0.1:1/db"
    assert conninfo_to_dict(conninfo)["host"] == "Pw8b@127.0.0.1"
    register_connection_secrets(conninfo)
    out = redact("failed to resolve host 'Pw8b@127.0.0.1': Name or service not known (Pw8a@Pw8b)")
    assert "Pw8a" not in out
    assert "Pw8b" not in out
    assert "127.0.0.1" in out


def test_regex_metacharacters_in_password():
    register_connection_secrets("host=h user=u password=a.b*c+(d)[e]$")
    assert redact("x a.b*c+(d)[e]$ y") == f"x {REDACTED} y"
    assert redact("x aXbbbc+(d)[e]$ y") == "x aXbbbc+(d)[e]$ y"


@pytest.mark.parametrize(
    "conninfo",
    [
        "postgresql://u:p@localhost/db?sslpassword=Key-Passphrase-1",
        "host=localhost user=u sslpassword=Key-Passphrase-1",
    ],
)
def test_sslpassword(conninfo):
    register_connection_secrets(conninfo)
    assert "Key-Passphrase-1" not in redact("the key passphrase Key-Passphrase-1 was rejected")


@pytest.mark.parametrize(
    "conninfo, secret",
    [
        # libpq quotes the undecodable password.
        ("postgresql://u:Sec%zzRet99@127.0.0.1:1/db", "Sec%zzRet99"),
        # libpq quotes the whole URI.
        ("postgresql://u:SecretPw1@[::1/db", "SecretPw1"),
        # A password given as a query parameter.
        ("postgresql://u@127.0.0.1:1/db?password=Pw10%zz", "Pw10%zz"),
        # libpq quotes the word that lacks '='.
        ("host=127.0.0.1 port=1 user=u passwordSecretPw12 dbname=x", "SecretPw12"),
        ("postgresql://u@127.0.0.1:1/db?sslpassword=SslPw15%zz", "SslPw15"),
    ],
)
def test_malformed_connection_strings_libpq_errors_are_redacted(conninfo, secret):
    message = libpq_error(conninfo)
    assert secret in message  # libpq really quotes it
    register_connection_secrets(conninfo)
    assert secret not in redact(message)


def obfuscate_only(text: str) -> str:
    return redaction.obfuscate_password(text) or ""


def test_pattern_layer_alone_misses_percent_token():
    """The reason value-based redaction exists: the pattern layer cannot recognise this message."""
    message = libpq_error("postgresql://u:Sec%zzRet99@127.0.0.1:1/db")
    assert "Sec%zzRet99" in obfuscate_only(message)


def test_whole_malformed_string_is_secret():
    conninfo = "postgresql://u:SecretPw1@[::1/db"
    assert conninfo in connection_secrets(conninfo)


def test_no_password():
    assert connection_secrets("postgresql://alice@localhost/db") == set()
    assert connection_secrets("host=localhost dbname=db") == set()
    assert connection_secrets("") == set()
    assert connection_secrets(None) == set()
    register_connection_secrets("postgresql://alice@localhost/db")
    assert redact_secrets("alice localhost db") == "alice localhost db"


def test_password_from_environment(monkeypatch):
    monkeypatch.setenv("PGPASSWORD", "EnvPassw0rd!")
    register_connection_secrets("postgresql://alice@localhost/db")
    assert redact("it was EnvPassw0rd!") == f"it was {REDACTED}"


def test_short_password_only_replaced_at_word_boundaries():
    register_connection_secrets("postgresql://u:ab@localhost/db")
    # Not inside words or identifiers...
    assert redact_secrets("table abc has a column tab_ab") == "table abc has a column tab_ab"
    # ...but wherever libpq or psycopg would quote or delimit it.
    assert redact_secrets('token: "ab"') == f'token: "{REDACTED}"'
    assert redact_secrets("u:ab@localhost") == f"u:{REDACTED}@localhost"
    assert redact_secrets("ab") == REDACTED


def test_one_character_password():
    register_connection_secrets("host=localhost user=u password=x")
    assert redact_secrets("max(x) for 'x' in index_x") == f"max({REDACTED}) for '{REDACTED}' in index_x"


def test_long_password_replaced_inside_words():
    register_connection_secrets("postgresql://u:LongSecret99@localhost/db")
    assert redact_secrets("xLongSecret99x") == f"x{REDACTED}x"


def test_password_equal_to_user_name_is_not_registered():
    register_connection_secrets("postgresql://postgres:postgres@localhost/postgres")
    text = 'password authentication failed for user "postgres"'
    assert redact_secrets(text) == text


def test_longest_secret_replaced_first():
    conninfo = "postgresql://u:SecretPw1@[::1/db"
    register_connection_secrets(conninfo)
    assert redact_secrets(f'URI: "{conninfo}"') == f'URI: "{REDACTED}"'


def test_redact_value_handles_tool_results():
    register_connection_secrets("postgresql://u:LongSecret99@localhost/db")
    content = [TextContent(type="text", text="Error: LongSecret99")]
    result = redact_value((content, {"result": ["LongSecret99", 1]}))
    assert result[0][0].text == f"Error: {REDACTED}"
    assert result[1] == {"result": [REDACTED, 1]}
    # Unchanged content is returned as is.
    plain = [TextContent(type="text", text="fine")]
    assert redact_value(plain)[0] is plain[0]


# --- log records ------------------------------------------------------------------------------


def test_filter_scrubs_message_and_arguments():
    register_connection_secrets("postgresql://u:Sec%zzRet99@127.0.0.1:1/db")
    record = make_record("error connecting in %r: %s", "pool-1", 'invalid percent-encoded token: "Sec%zzRet99"')
    assert RedactingFilter().filter(record) is True
    assert "Sec%zzRet99" not in logging.Formatter().format(record)
    assert "pool-1" in record.getMessage()


def test_record_without_secret_is_left_intact():
    register_connection_secrets("postgresql://u:LongSecret99@localhost/db")
    record = make_record("%s - %s", "a", "b")
    redact_log_record(record)
    assert record.msg == "%s - %s"
    assert record.args == ("a", "b")


def test_filter_scrubs_chained_exception_traceback_and_stack():
    register_connection_secrets("postgresql://u:LongSecret99@localhost/db")
    try:
        try:
            raise RuntimeError("inner LongSecret99")
        except RuntimeError as inner:
            raise ValueError("outer") from inner
    except ValueError:
        exc_info = sys.exc_info()
    record = make_record("failed", exc_info=exc_info, stack_info="Stack: LongSecret99")
    RedactingFilter().filter(record)
    output = logging.Formatter().format(record)
    assert "LongSecret99" not in output
    assert "inner" in output and "outer" in output


def test_filter_scrubs_record_whose_arguments_do_not_format():
    register_connection_secrets("postgresql://u:LongSecret99@localhost/db")
    record = make_record("value %d", "LongSecret99")
    RedactingFilter().filter(record)
    assert "LongSecret99" not in str(record.msg)
    assert "LongSecret99" not in record.getMessage()


def test_filter_failure_never_drops_record_or_raises(monkeypatch):
    register_connection_secrets("postgresql://u:LongSecret99@localhost/db")

    def broken(text):
        raise RuntimeError("redaction bug")

    monkeypatch.setattr(redaction, "redact", broken)
    record = make_record("LongSecret99")
    assert RedactingFilter().filter(record) is True
    assert "LongSecret99" not in record.getMessage()
    assert "withheld" in record.getMessage()


def test_installed_redaction_covers_any_logger_and_late_handlers():
    """Records are scrubbed when created, so a handler added later on a logger that does not
    propagate to the root logger (as uvicorn's are) is covered too."""
    install_log_redaction()
    register_connection_secrets("postgresql://u:LongSecret99@localhost/db")
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    log = logging.getLogger("test_redaction.isolated")
    log.propagate = False
    log.addHandler(handler)
    try:
        log.warning("failed with %s", "LongSecret99")
        log.error("boom", exc_info=RuntimeError("LongSecret99"))
    finally:
        log.removeHandler(handler)
    output = stream.getvalue()
    assert "LongSecret99" not in output
    assert f"failed with {REDACTED}" in output


def test_install_is_idempotent():
    install_log_redaction()
    factory = logging.getLogRecordFactory()
    hook = sys.excepthook
    install_log_redaction()
    assert logging.getLogRecordFactory() is factory
    assert sys.excepthook is hook
    for handler in logging.getLogger().handlers:
        assert sum(isinstance(f, RedactingFilter) for f in handler.filters) <= 1


def test_excepthook_scrubs_uncaught_exception(capsys):
    install_log_redaction()
    register_connection_secrets("postgresql://u:LongSecret99@localhost/db")
    try:
        raise RuntimeError("LongSecret99")
    except RuntimeError as e:
        sys.excepthook(type(e), e, e.__traceback__)
    err = capsys.readouterr().err
    assert "RuntimeError" in err
    assert "LongSecret99" not in err


# --- the real connection pool -----------------------------------------------------------------


@pytest.fixture
def stderr_capture():
    """A plain stream handler on the root logger, as an operator's stderr would see records."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    install_log_redaction()
    yield stream
    root.removeHandler(handler)


@pytest.mark.asyncio
async def test_psycopg_pool_logger_does_not_leak_malformed_uri_password(caplog, stderr_capture):
    """psycopg_pool logs libpq's error on each connection attempt; for this URI libpq quotes the
    password. The pool is driven directly, bypassing DbConnPool's up-front validation."""
    conninfo = "postgresql://u:Sec%zzRet99@127.0.0.1:1/db"
    register_connection_secrets(conninfo)
    caplog.set_level(logging.WARNING, logger="psycopg.pool")
    pool = AsyncConnectionPool(conninfo, min_size=1, open=False, timeout=0.5)
    await pool.open(wait=False)
    try:
        with pytest.raises(PoolTimeout) as exc_info:
            async with pool.connection(timeout=0.5):
                pass
    finally:
        await pool.close()

    pool_records = [r for r in caplog.records if r.name == "psycopg.pool" and "error connecting" in r.getMessage()]
    assert pool_records, "the pool should have logged its connection error"
    assert "percent-encoded token" in pool_records[0].getMessage()
    assert "Sec%zzRet99" not in caplog.text
    assert "Sec%zzRet99" not in stderr_capture.getvalue()
    assert "Sec%zzRet99" not in redact(str(exc_info.value))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "conninfo, secret",
    [
        ("postgresql://u:Sec%zzRet99@127.0.0.1:1/db", "Sec%zzRet99"),
        ("postgresql://u:SecretPw1@[::1/db", "SecretPw1"),
        ("host=127.0.0.1 port=1 user=u passwordSecretPw12 dbname=x", "SecretPw12"),
    ],
)
async def test_pool_connect_rejects_malformed_string_quickly_and_redacted(caplog, stderr_capture, conninfo, secret):
    caplog.set_level(logging.DEBUG)
    db = DbConnPool(conninfo)
    loop = asyncio.get_running_loop()
    start = loop.time()
    with pytest.raises(ValueError) as exc_info:
        await db.pool_connect()
    assert loop.time() - start < 2, "a malformed string should fail without waiting for the pool"
    message = str(exc_info.value)
    assert message.startswith("Invalid connection string:")
    assert secret not in message
    assert exc_info.value.__cause__ is None
    assert secret not in (db.last_error or "")
    assert db.pool is None
    assert secret not in caplog.text
    assert secret not in stderr_capture.getvalue()


@pytest.mark.asyncio
async def test_pool_connect_closed_port(caplog, stderr_capture):
    secret = "Closed-Port-Pw9"
    db = DbConnPool(f"postgresql://u:{secret}@127.0.0.1:{closed_port()}/db", timeout=0.5)
    caplog.set_level(logging.WARNING, logger="psycopg.pool")
    with pytest.raises(ValueError) as exc_info:
        await db.pool_connect()
    assert str(exc_info.value).startswith("Connection attempt failed:")
    assert secret not in str(exc_info.value)
    assert secret not in (db.last_error or "")
    assert any(r.name == "psycopg.pool" for r in caplog.records)
    assert secret not in caplog.text
    assert secret not in stderr_capture.getvalue()


# --- tool results -----------------------------------------------------------------------------


def test_format_error_response_redacts():
    register_connection_secrets("postgresql://u:Sec%zzRet99@127.0.0.1:1/db")
    response = server.format_error_response('invalid percent-encoded token: "Sec%zzRet99"')
    assert "Sec%zzRet99" not in _content_text(response)
    # The pattern layer applies too, for credentials the server was not told about.
    response = server.format_error_response("postgresql://bob:OtherPw@host/db")
    assert "OtherPw" not in _content_text(response)


def _content_text(content) -> str:
    return " ".join(c.text for c in content if isinstance(c, TextContent))


def _texts(result) -> str:
    return _content_text(result.content)


@pytest.mark.asyncio
async def test_every_tool_call_is_redacted_centrally():
    """Tools that raise without catching (as analyze_db_health does) and tools that put error
    text into a normal result are both covered by RedactingFastMCP.call_tool."""
    register_connection_secrets("postgresql://u:Sec%zzRet99@127.0.0.1:1/db")
    app = server.RedactingFastMCP("test")

    async def raises() -> str:
        raise RuntimeError('invalid percent-encoded token: "Sec%zzRet99"')

    async def returns() -> str:
        return 'Error calculating database health: "Sec%zzRet99"'

    app.add_tool(raises)
    app.add_tool(returns)
    app.add_tool(server.analyze_db_health)

    driver_error = AsyncMock(side_effect=ValueError('Connection attempt failed: "Sec%zzRet99"'))
    with patch("postgres_mcp.server.get_sql_driver", driver_error):
        async with create_connected_server_and_client_session(app) as client:
            raised = await client.call_tool("raises", {})
            returned = await client.call_tool("returns", {})
            health = await client.call_tool("analyze_db_health", {})

    assert raised.isError is True
    assert health.isError is True
    assert "percent-encoded token" in _texts(raised)
    for result in (raised, returned, health):
        assert "Sec%zzRet99" not in _texts(result)
        assert REDACTED in _texts(result)


@pytest.mark.asyncio
async def test_execute_sql_error_is_redacted_without_central_layer():
    register_connection_secrets("postgresql://u:Sec%zzRet99@127.0.0.1:1/db")
    app = FastMCP("plain")
    app.add_tool(server.execute_sql, description="Execute SQL")
    driver = AsyncMock()
    driver.execute_query = AsyncMock(side_effect=ValueError('invalid percent-encoded token: "Sec%zzRet99"'))
    with patch("postgres_mcp.server.get_sql_driver", AsyncMock(return_value=driver)):
        async with create_connected_server_and_client_session(app) as client:
            result = await client.call_tool("execute_sql", {"sql": "SELECT 1"})
    assert result.isError is True
    assert "Sec%zzRet99" not in _texts(result)


@pytest.mark.asyncio
async def test_tools_with_malformed_server_uri_do_not_leak(caplog):
    """End to end: the server's own pool, a malformed URI, every tool through an MCP session."""
    conninfo = "postgresql://u:Sec%zzRet99@127.0.0.1:1/db"
    pool = DbConnPool(conninfo, timeout=0.5)
    app = server.RedactingFastMCP("test")
    for tool in (server.list_schemas, server.execute_sql, server.analyze_db_health, server.get_top_queries):
        app.add_tool(tool)
    caplog.set_level(logging.DEBUG)
    with patch.object(server, "db_connection", pool):
        async with create_connected_server_and_client_session(app) as client:
            results = [
                await client.call_tool("list_schemas", {}),
                await client.call_tool("execute_sql", {"sql": "SELECT 1"}),
                await client.call_tool("analyze_db_health", {"health_type": "connection"}),
                await client.call_tool("get_top_queries", {}),
            ]
    for result in results:
        text = _texts(result)
        assert "Invalid connection string" in text
        assert "Sec%zzRet99" not in text
    assert "Sec%zzRet99" not in caplog.text
    assert "Sec%zzRet99" not in (pool.last_error or "")
