"""Keep the server's database credentials out of logs, error messages and tool results.

Two layers are applied:

1. Value-based redaction. The server knows its own connection string, so it registers the
   secrets in it (see ``register_connection_secrets``) and every log record, error message and
   tool result is scrubbed of those exact strings. This does not depend on recognising the shape
   of the surrounding text: libpq quotes fragments of a malformed connection string in its error
   messages (for example ``invalid percent-encoded token: "<password>"``), and psycopg_pool logs
   those messages at WARNING on every reconnection attempt.
2. Pattern-based redaction (``obfuscate_password``), which masks passwords in text shaped like a
   connection URL or a ``password=...`` parameter, including credentials the server was not told
   about.

Matching rule for short secrets: a registered secret of fewer than ``MIN_SUBSTRING_SECRET_LENGTH``
characters is replaced only where it is not directly preceded or followed by an ASCII letter,
digit or underscore. Replacing a one- or two-character secret everywhere would corrupt unrelated
text, while libpq and psycopg quote or delimit the values they echo. Longer secrets are replaced
wherever they occur. A secret that equals the value of a non-secret parameter of the same
connection string (for example a password equal to the user name) is not registered, because the
user name and database name appear legitimately in messages and results.
"""

import logging
import os
import re
import sys
import threading
import traceback
from typing import Any
from typing import Iterable
from urllib.parse import quote
from urllib.parse import quote_plus
from urllib.parse import unquote
from urllib.parse import urlparse
from urllib.parse import urlunparse

from psycopg.conninfo import conninfo_to_dict

REDACTED = "****"

# Secrets shorter than this are only replaced at word boundaries; see the module docstring.
MIN_SUBSTRING_SECRET_LENGTH = 8

# Connection parameters whose values are secret.
SECRET_KEYWORDS = ("password", "sslpassword", "oauth_client_secret", "scram_client_key", "scram_server_key")

_WORD_CHAR = "A-Za-z0-9_"
_URI_PREFIX = re.compile(r"\s*postgres(?:ql)?://", re.IGNORECASE)
_URI_QUERY_SECRET = re.compile(r"[?&](?:" + "|".join(SECRET_KEYWORDS) + r")=([^&#]*)", re.IGNORECASE)
_KV_SECRET = re.compile(r"(?:^|\s)(?:" + "|".join(SECRET_KEYWORDS) + r")\s*=\s*('(?:[^'\\]|\\.)*'?|\S+)", re.IGNORECASE)
_URI_DELIMITERS = re.compile(r"[@/:?#]")

_lock = threading.Lock()
_secrets: frozenset[str] = frozenset()
_pattern: "re.Pattern[str] | None" = None


def obfuscate_password(text: str | None) -> str | None:
    """
    Obfuscate password in any text containing connection information.
    Works on connection URLs, error messages, and other strings.
    """
    if text is None:
        return None

    if not text:
        return text

    # Try first as a proper URL
    try:
        parsed = urlparse(text)
        if parsed.scheme and parsed.netloc and parsed.password:
            # Replace password with asterisks in proper URL
            netloc = parsed.netloc.replace(parsed.password, "****")
            return urlunparse(parsed._replace(netloc=netloc))
    except Exception:
        pass

    # Handle strings that contain connection strings but aren't proper URLs
    # Match postgres://user:password@host:port/dbname pattern
    url_pattern = re.compile(r"(postgres(?:ql)?:\/\/[^:]+:)([^@]+)(@[^\/\s]+)")
    text = re.sub(url_pattern, r"\1****\3", text)

    # Match connection string parameters (password=xxx)
    # This simpler pattern captures password without quotes
    param_pattern = re.compile(r'(password=)([^\s&;"\']+)', re.IGNORECASE)
    text = re.sub(param_pattern, r"\1****", text)

    # Match password in DSN format with single quotes
    dsn_single_quote = re.compile(r"(password\s*=\s*')([^']+)(')", re.IGNORECASE)
    text = re.sub(dsn_single_quote, r"\1****\3", text)

    # Match password in DSN format with double quotes
    dsn_double_quote = re.compile(r'(password\s*=\s*")([^"]+)(")', re.IGNORECASE)
    text = re.sub(dsn_double_quote, r"\1****\3", text)

    return text


def _variants(value: str) -> set[str]:
    """The forms in which a secret value may appear: as given, percent-decoded and percent-encoded,
    and escaped as in a quoted key=value string."""
    forms = {value, unquote(value), quote(value, safe=""), quote(value), quote_plus(value)}
    forms.add(value.replace("\\", "\\\\").replace("'", "\\'"))
    return {f for f in forms if f}


def _raw_uri_passwords(conninfo: str) -> set[str]:
    """Extract the password text of a URI without parsing it, so that it is found even when libpq
    cannot parse the URI.

    libpq ends the user information at the first ``@`` or ``/``; people who forget to
    percent-encode those characters in a password mean the last ``@`` before the query string.
    Both readings are returned, and when they differ, the pieces of the intended password between
    those delimiters are returned too, because libpq then echoes the pieces as host or port names.
    """
    match = _URI_PREFIX.match(conninfo)
    if not match:
        return set()
    rest = conninfo[match.end() :]
    found: set[str] = set()

    libpq_end = re.search(r"[@/]", rest)
    libpq_password = None
    if libpq_end and rest[libpq_end.start()] == "@":
        userinfo = rest[: libpq_end.start()]
        if ":" in userinfo:
            libpq_password = userinfo.split(":", 1)[1]
            found.add(libpq_password)

    authority = re.split(r"[?#]", rest, maxsplit=1)[0]
    if "@" in authority:
        userinfo = authority[: authority.rfind("@")]
        if ":" in userinfo:
            intended = userinfo.split(":", 1)[1]
            found.add(intended)
            if intended != libpq_password:
                found.update(piece for piece in _URI_DELIMITERS.split(intended) if piece)

    found.update(m.group(1) for m in _URI_QUERY_SECRET.finditer(rest))
    return found


def _raw_keyword_passwords(conninfo: str) -> set[str]:
    """Extract ``password=...`` values from key=value text without parsing it."""
    found: set[str] = set()
    for m in _KV_SECRET.finditer(conninfo):
        raw = m.group(1)
        found.add(raw)
        if raw.startswith("'"):
            inner = raw[1:-1] if len(raw) > 1 and raw.endswith("'") else raw[1:]
            found.add(inner)
            found.add(re.sub(r"\\(.)", r"\1", inner))
    return found


def _libpq_keywords() -> set[str]:
    try:
        from psycopg import pq

        return {opt.keyword.decode() for opt in pq.Conninfo.get_defaults()}
    except Exception:
        return set()


def connection_secrets(conninfo: str | None) -> set[str]:
    """Return the strings that must not be disclosed for this connection string.

    The string is parsed with libpq's own parser (``conninfo_to_dict``). Raw extraction is applied
    as well, so that the password is found when the string is malformed. When libpq cannot parse
    the string at all, the whole string and each of its whitespace-separated words that is not a
    connection keyword are treated as secret too: libpq quotes such words in its error messages,
    and a malformed string can never be used to connect, so over-redaction costs nothing.
    """
    if not conninfo:
        return set()

    values: set[str] = set()
    public: set[str] = set()
    try:
        params = conninfo_to_dict(conninfo)
    except Exception:
        params = None

    if params is not None:
        for key, value in params.items():
            if value is None or value == "":
                continue
            if key in SECRET_KEYWORDS:
                values.add(str(value))
            else:
                public.add(str(value))

    values.update(_raw_uri_passwords(conninfo))
    values.update(_raw_keyword_passwords(conninfo))

    env_password = os.environ.get("PGPASSWORD")
    if env_password:
        values.add(env_password)

    secrets: set[str] = set()
    for value in values:
        secrets.update(_variants(value))

    if params is None:
        stripped = conninfo.strip()
        if stripped:
            secrets.add(stripped)
        keywords = _libpq_keywords()
        for word in stripped.split():
            if len(word) >= 4 and word not in keywords and re.search(r"[A-Za-z0-9]", word):
                secrets.add(word)

    return {s for s in secrets if s and s not in public}


def _compile(secrets: Iterable[str]) -> "re.Pattern[str] | None":
    alternatives = []
    # Longest first, so that a secret is replaced as a whole before any shorter secret inside it.
    for secret in sorted(set(secrets), key=lambda s: (-len(s), s)):
        escaped = re.escape(secret)
        if len(secret) < MIN_SUBSTRING_SECRET_LENGTH:
            escaped = f"(?<![{_WORD_CHAR}]){escaped}(?![{_WORD_CHAR}])"
        alternatives.append(escaped)
    if not alternatives:
        return None
    return re.compile("|".join(alternatives))


def register_secrets(secrets: Iterable[str]) -> None:
    """Add strings to the set that is removed from logs, errors and tool results."""
    global _secrets, _pattern
    new = {s for s in secrets if s}
    with _lock:
        if new <= _secrets:
            return
        combined = _secrets | new
        _pattern = _compile(combined)
        _secrets = frozenset(combined)


def register_connection_secrets(conninfo: str | None) -> None:
    """Register the secrets of a connection string the server uses (see ``connection_secrets``)."""
    register_secrets(connection_secrets(conninfo))


def clear_registered_secrets() -> None:
    """Forget all registered secrets. Intended for tests."""
    global _secrets, _pattern
    with _lock:
        _secrets = frozenset()
        _pattern = None


def redact_secrets(text: str) -> str:
    """Replace the registered secrets in ``text``. No pattern-based masking is applied, so text that
    does not contain a registered secret is returned unchanged."""
    pattern = _pattern
    if pattern is None or not text:
        return text
    return pattern.sub(REDACTED, text)


def redact(text: Any) -> str:
    """Remove registered secrets from ``text``, then mask anything shaped like a password in a
    connection string. Use this for error messages and log text."""
    if text is None:
        return ""
    text = redact_secrets(str(text))
    return obfuscate_password(text) or text


def redact_exception(exc: BaseException) -> str:
    """Return ``str(exc)`` with credentials removed."""
    try:
        return redact(str(exc))
    except Exception:
        return f"{type(exc).__name__} (message withheld: it could not be checked for credentials)"


def redact_value(value: Any) -> Any:
    """Return a copy of a tool result with registered secrets removed from its text.

    Strings, pydantic models with a ``text`` attribute (``TextContent``), lists, tuples and dicts are
    handled; other values are returned unchanged. Only value-based redaction is applied, so query
    results that merely look like connection strings are not altered.
    """
    if _pattern is None:
        return value
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, list):
        return [redact_value(v) for v in value]
    if isinstance(value, tuple):
        return tuple(redact_value(v) for v in value)
    if isinstance(value, dict):
        return {k: redact_value(v) for k, v in value.items()}
    text = getattr(value, "text", None)
    if isinstance(text, str) and hasattr(value, "model_copy"):
        redacted = redact_secrets(text)
        if redacted != text:
            return value.model_copy(update={"text": redacted})
    return value


_WITHHELD = "[log message withheld: it could not be checked for credentials]"


def redact_log_record(record: logging.LogRecord) -> logging.LogRecord:
    """Remove credentials from a log record in place and return it.

    The formatted message, the exception traceback (including chained exceptions) and the stack
    information are checked. A record is changed only if it contains something to redact, so the
    ``msg``/``args`` of ordinary records are left intact for formatters that use them. This never
    raises: if checking fails, the message and exception are replaced with a notice.
    """
    try:
        try:
            message = record.getMessage()
        except Exception:
            # Formatting fails for this record (wrong arguments), and logging's error report would
            # print msg and args verbatim. Check that text instead.
            message = f"{record.msg} (log arguments: {record.args!r})"
        redacted = redact(message)
        if redacted != message:
            record.msg, record.args = redacted, None

        if record.exc_info and record.exc_info != (None, None, None):
            exc_text = "".join(traceback.format_exception(*record.exc_info)).rstrip("\n")
            redacted = redact(exc_text)
            if redacted != exc_text:
                # Formatters and rich render exc_text when exc_info is cleared.
                record.exc_info = None
                record.exc_text = redacted
        elif record.exc_text:
            record.exc_text = redact(record.exc_text)

        if record.stack_info:
            record.stack_info = redact(record.stack_info)
    except Exception:
        record.msg, record.args = _WITHHELD, None
        record.exc_info, record.exc_text, record.stack_info = None, None, None
    return record


class RedactingFilter(logging.Filter):
    """Logging filter that removes credentials from each record. It never drops a record."""

    def filter(self, record: logging.LogRecord) -> bool:
        redact_log_record(record)
        return True


_REDACTING_FACTORY_MARK = "_postgres_mcp_redacting"


def install_log_redaction() -> None:
    """Remove credentials from every log record and uncaught-exception report in the process.

    - The log record factory is wrapped, so each record is scrubbed when it is created, whichever
      logger creates it (``psycopg.pool``, ``uvicorn.error`` and other loggers that do not
      propagate to the root logger) and whichever handler emits it, including handlers installed
      later (by uvicorn for the sse and streamable-http transports, or by pytest).
    - A ``RedactingFilter`` is attached to the root logger's current handlers (FastMCP installs a
      rich handler on stderr when it is constructed) for records built without the factory.
    - ``sys.excepthook`` is wrapped, because Python prints uncaught exceptions without logging.

    Safe to call more than once.
    """
    current_factory = logging.getLogRecordFactory()
    if not getattr(current_factory, _REDACTING_FACTORY_MARK, False):

        def redacting_factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
            return redact_log_record(current_factory(*args, **kwargs))

        setattr(redacting_factory, _REDACTING_FACTORY_MARK, True)
        logging.setLogRecordFactory(redacting_factory)

    for handler in logging.getLogger().handlers:
        if not any(isinstance(f, RedactingFilter) for f in handler.filters):
            handler.addFilter(RedactingFilter())

    current_hook = sys.excepthook
    if not getattr(current_hook, _REDACTING_FACTORY_MARK, False):

        def redacting_excepthook(exc_type, exc_value, exc_tb) -> None:
            try:
                text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
                redacted = redact(text)
            except Exception:
                redacted = None
                text = ""
            if redacted is not None and redacted == text:
                current_hook(exc_type, exc_value, exc_tb)
            else:
                sys.stderr.write(redacted if redacted is not None else f"{exc_type.__name__}: {_WITHHELD}\n")

        setattr(redacting_excepthook, _REDACTING_FACTORY_MARK, True)
        sys.excepthook = redacting_excepthook
