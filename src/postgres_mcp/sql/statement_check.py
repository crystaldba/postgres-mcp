"""Checks for SQL text that tools other than execute_sql receive from the caller.

Tools such as explain_query and analyze_query_indexes take SQL text from the calling agent (or
from pg_stat_statements) and embed it in statements built by the server, for example
``EXPLAIN (FORMAT JSON) <query>``. The text is parsed with pglast and must be exactly one
statement of an expected kind; the server then uses that statement's own text, sliced from the
input by the parser's location information, so that what runs is what was checked.

pglast lexes string literals with standard_conforming_strings = on. Pooled connections force that
setting on (see sql_driver.configure_pooled_connection), so the server tokenizes the text the same
way the parser here does.
"""

from __future__ import annotations

from dataclasses import dataclass

import pglast
from pglast.ast import DefElem
from pglast.ast import DeleteStmt
from pglast.ast import ExplainStmt
from pglast.ast import InsertStmt
from pglast.ast import MergeStmt
from pglast.ast import Node
from pglast.ast import RawStmt
from pglast.ast import SelectStmt
from pglast.ast import UpdateStmt

# Statements that EXPLAIN plans. Planning does not execute them; EXPLAIN ANALYZE does.
EXPLAINABLE_STATEMENT_TYPES: tuple[type[Node], ...] = (SelectStmt, InsertStmt, UpdateStmt, DeleteStmt, MergeStmt)

# Statements that index analysis accepts.
SELECT_STATEMENT_TYPES: tuple[type[Node], ...] = (SelectStmt,)

_KIND_NAMES: dict[type, str] = {
    SelectStmt: "SELECT",
    InsertStmt: "INSERT",
    UpdateStmt: "UPDATE",
    DeleteStmt: "DELETE",
    MergeStmt: "MERGE",
    ExplainStmt: "EXPLAIN",
}


class SqlInputError(ValueError):
    """Raised when SQL text supplied to a tool is not exactly one statement of an accepted kind."""


@dataclass(frozen=True)
class CheckedStatement:
    """A single statement that passed check_single_statement."""

    text: str
    """The statement's own text: the input without surrounding whitespace or a trailing semicolon."""

    node: Node
    """The parsed statement (the ``stmt`` of the RawStmt)."""


def statement_kind(node: object) -> str:
    """Return a short human-readable name for a statement node, e.g. 'SELECT' or 'CreateStmt'."""
    if isinstance(node, SelectStmt) and node.valuesLists:
        return "VALUES"
    return _KIND_NAMES.get(type(node), type(node).__name__)


def _describe_kinds(allowed: tuple[type[Node], ...]) -> str:
    names = [_KIND_NAMES.get(t, t.__name__) for t in allowed]
    if SelectStmt in allowed and len(names) > 1:
        names.insert(names.index("SELECT") + 1, "VALUES")
    if len(names) == 1:
        return f"a {names[0]} statement"
    return "one of " + ", ".join(names[:-1]) + " or " + names[-1]


def _parse(sql: str, what: str) -> list[RawStmt]:
    try:
        return list(pglast.parse_sql(sql))
    except pglast.parser.ParseError as e:
        raise SqlInputError(f"{what} could not be parsed: {e}. Pass exactly one SQL statement.") from e


def _statement_text(sql: str, raw_stmt: RawStmt) -> str:
    """Slice one statement's text out of the input using the parser's location information.

    pglast reports stmt_location and stmt_len as character offsets into the Python string. A
    stmt_len of 0 means the statement runs to the end of the input.
    """
    start = raw_stmt.stmt_location or 0
    length = raw_stmt.stmt_len or 0
    end = start + length if length else len(sql)
    return sql[start:end].strip()


def check_single_statement(sql: str, allowed: tuple[type[Node], ...], what: str) -> CheckedStatement:
    """Require ``sql`` to be exactly one statement whose type is one of ``allowed``.

    ``what`` names the input in error messages, e.g. "The query to explain".

    SELECT ... INTO (which creates a table) is rejected even when SELECT is allowed.

    Raises:
        SqlInputError: with a message that tells the caller what to change.
    """
    if not isinstance(sql, str) or not sql.strip():
        raise SqlInputError(f"{what} is empty. Pass exactly one SQL statement.")

    statements = _parse(sql, what)
    if len(statements) == 0:
        raise SqlInputError(f"{what} contains no SQL statement. Pass exactly one SQL statement.")
    if len(statements) > 1:
        raise SqlInputError(
            f"{what} contains {len(statements)} statements; pass exactly one statement, with nothing after it but an optional semicolon."
        )

    raw_stmt = statements[0]
    node = raw_stmt.stmt
    if not isinstance(node, allowed):
        raise SqlInputError(f"{what} must be {_describe_kinds(allowed)}; got {statement_kind(node)}.")
    if isinstance(node, SelectStmt) and node.intoClause is not None:
        raise SqlInputError(f"{what} must not use SELECT ... INTO, which creates a table.")

    return CheckedStatement(text=_statement_text(sql, raw_stmt), node=node)


def explain_has_analyze(node: ExplainStmt) -> bool:
    """Return True if an EXPLAIN statement has the ANALYZE option set (to anything other than false)."""
    for option in node.options or ():
        if isinstance(option, DefElem) and option.defname == "analyze":
            arg = option.arg
            value = getattr(arg, "boolval", None)
            if value is None:
                value = getattr(arg, "sval", None)
            if value is None or str(value).lower() not in ("false", "off", "0"):
                return True
    return False


def check_explain_batch(sql: str, prefix_statements: int, allowed: tuple[type[Node], ...], analyze: bool) -> Node:
    """Check SQL text composed by the server just before it is sent.

    The text must consist of ``prefix_statements`` SELECT statements (e.g. HypoPG calls built by the
    server) followed by exactly one EXPLAIN whose inner statement is one of ``allowed`` and whose
    ANALYZE option matches ``analyze``. Returns the inner statement node.

    This guards against the composition itself changing how the text splits into statements.

    Raises:
        SqlInputError: if the text does not have that shape.
    """
    statements = _parse(sql, "The generated EXPLAIN statement")
    if len(statements) != prefix_statements + 1:
        raise SqlInputError(f"The generated EXPLAIN text contains {len(statements)} statements; expected {prefix_statements + 1}.")
    for raw_stmt in statements[:prefix_statements]:
        if not isinstance(raw_stmt.stmt, SelectStmt):
            raise SqlInputError(f"The generated EXPLAIN text contains an unexpected {statement_kind(raw_stmt.stmt)} statement.")
    explain = statements[-1].stmt
    if not isinstance(explain, ExplainStmt):
        raise SqlInputError(f"The generated EXPLAIN text ends with {statement_kind(explain)}, not EXPLAIN.")
    if explain_has_analyze(explain) != analyze:
        raise SqlInputError("The generated EXPLAIN text has an unexpected ANALYZE setting.")
    inner = explain.query
    if not isinstance(inner, allowed):
        raise SqlInputError(f"The statement to explain must be {_describe_kinds(allowed)}; got {statement_kind(inner)}.")
    if isinstance(inner, SelectStmt) and inner.intoClause is not None:
        raise SqlInputError("The statement to explain must not use SELECT ... INTO, which creates a table.")
    return inner
