import re
from dataclasses import dataclass
from typing import Any

import pglast
from pglast.ast import IndexElem
from pglast.ast import IndexStmt
from pglast.stream import RawStream
from pglast.stream import maybe_double_quote_name

# Index access methods accepted for hypothetical and recommended indexes: the ones built into
# PostgreSQL plus the bloom contrib module.
INDEX_ACCESS_METHODS: tuple[str, ...] = ("btree", "hash", "gist", "spgist", "gin", "brin", "bloom")

# A name made only of these characters is taken as an exact column name.
_PLAIN_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")

# Characters replaced by "_" when a column or expression is turned into part of an index name.
_NAME_UNSAFE = re.compile(r"[^0-9A-Za-z_$]+")


def quote_identifier(name: str) -> str:
    """Quote an exact name as an SQL identifier, leaving it bare only when that is unambiguous.

    Follows the rules of PostgreSQL's quote_ident(): lower-case names that are not keywords stay
    bare; anything else is double-quoted with embedded double quotes doubled.
    """
    if not isinstance(name, str) or name == "":
        raise ValueError("An identifier must be a non-empty string")
    if "\x00" in name:
        raise ValueError("An identifier must not contain NUL characters")
    return maybe_double_quote_name(name)


def split_qualified_name(text: str) -> tuple[str | None, str]:
    """Split a possibly schema-qualified relation name into exact (schema, name) parts.

    Accepted forms: ``name``, ``schema.name``, and either part written as a double-quoted SQL
    identifier, e.g. ``public."My Table"``. Parts that are not double-quoted are taken exactly as
    written (they are names, not SQL, so they are not case-folded). Text that contains neither a
    dot nor a double quote is returned unchanged as the name.

    Raises:
        ValueError: if the text cannot be split into one or two parts.
    """
    if not isinstance(text, str) or text == "":
        raise ValueError("A table name must be a non-empty string")
    if "." not in text and '"' not in text:
        return None, text

    parts: list[str] = []
    i = 0
    n = len(text)
    while True:
        if i < n and text[i] == '"':
            j = i + 1
            buf = []
            while True:
                if j >= n:
                    raise ValueError(f"Unterminated double quote in table name {text!r}")
                if text[j] == '"':
                    if j + 1 < n and text[j + 1] == '"':
                        buf.append('"')
                        j += 2
                        continue
                    break
                buf.append(text[j])
                j += 1
            part = "".join(buf)
            i = j + 1
        else:
            j = text.find(".", i)
            j = n if j == -1 else j
            part = text[i:j]
            if '"' in part:
                raise ValueError(f"Unexpected double quote in table name {text!r}")
            i = j
        if part == "":
            raise ValueError(f"Empty name part in table name {text!r}")
        parts.append(part)
        if i >= n:
            break
        if text[i] != ".":
            raise ValueError(f"Unexpected text after a quoted name in table name {text!r}")
        i += 1
        if i >= n:
            raise ValueError(f"Table name {text!r} ends with a dot")

    if len(parts) == 1:
        return None, parts[0]
    if len(parts) == 2:
        return parts[0], parts[1]
    raise ValueError(f"Table name {text!r} has {len(parts)} parts; use 'table' or 'schema.table'")


def _parse_index_element(entry: str) -> tuple[str, str | None]:
    """Interpret one entry of a hypothetical index's column list.

    Returns ``(column, rendered)``: for a plain column, ``column`` is its exact name and ``rendered``
    is None; for an expression or a column with options such as DESC or an operator class,
    ``column`` is the entry as given and ``rendered`` is the element re-printed by pglast from its
    parse tree.

    Raises:
        ValueError: if the entry is not exactly one index element.
    """
    if not isinstance(entry, str) or entry.strip() == "":
        raise ValueError("Each entry in 'columns' must be a non-empty string")
    if _PLAIN_NAME.match(entry):
        return entry, None

    problem = (
        f"Column entry {entry!r} is not a column name or a single index expression. "
        'Write a name that contains spaces or other special characters in double quotes, e.g. "My Column".'
    )
    try:
        statements = pglast.parse_sql(f"CREATE INDEX ON x ({entry})")
    except pglast.parser.ParseError as e:
        raise ValueError(problem) from e
    if len(statements) != 1 or not isinstance(statements[0].stmt, IndexStmt):
        raise ValueError(problem)
    stmt = statements[0].stmt
    params = stmt.indexParams or ()
    if len(params) != 1 or not isinstance(params[0], IndexElem):
        raise ValueError(problem)
    element = params[0]
    rendered = RawStream()(element)
    # The entry must not have added anything to the statement beyond the one element (for
    # example a closing parenthesis followed by WHERE or INCLUDE).
    rebuilt = pglast.parse_sql(f"CREATE INDEX ON x ({rendered})")
    if RawStream()(rebuilt[0].stmt) != RawStream()(stmt):
        raise ValueError(problem)

    is_plain_column = (
        element.name is not None
        and element.expr is None
        and not element.opclass
        and not element.opclassopts
        and not element.collation
        and not element.ordering
        and not element.nulls_ordering
    )
    if is_plain_column:
        return str(element.name), None
    return entry, rendered


@dataclass(frozen=True)
class IndexDefinition:
    """Immutable index configuration for hashing.

    ``table``, ``schema`` and ``columns`` hold exact names (as stored in the catalog); they are
    quoted as identifiers when the CREATE INDEX text is generated. ``expressions``, when set, holds
    one already-rendered index element per column entry and is used instead of the quoted column
    names; it is only produced by ``from_spec`` from parsed input.
    """

    table: str
    columns: tuple[str, ...]
    using: str = "btree"
    schema: str | None = None
    expressions: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.table, str) or self.table == "":
            raise ValueError("An index needs a non-empty table name")
        if self.schema is not None and (not isinstance(self.schema, str) or self.schema == ""):
            raise ValueError("The schema name must be a non-empty string when given")
        if not self.columns:
            raise ValueError("An index needs at least one column")
        for column in self.columns:
            if not isinstance(column, str) or column == "":
                raise ValueError("Index column names must be non-empty strings")
        using = self.using.lower() if isinstance(self.using, str) else self.using
        if using not in INDEX_ACCESS_METHODS:
            raise ValueError(f"Unsupported index method {self.using!r}; use one of: {', '.join(INDEX_ACCESS_METHODS)}")
        object.__setattr__(self, "using", using)
        if self.expressions is not None and len(self.expressions) != len(self.columns):
            raise ValueError("expressions must have one entry per column")

    @classmethod
    def from_spec(
        cls,
        table: Any,
        columns: Any,
        using: Any = "btree",
        schema: Any = None,
    ) -> "IndexDefinition":
        """Build an index definition from caller-supplied values (e.g. explain_query's hypothetical_indexes).

        ``table`` is an exact table name, optionally ``schema.table`` when ``schema`` is not given
        (see split_qualified_name). Each entry of ``columns`` is an exact column name, a
        double-quoted name, or a single index element such as ``lower(email)`` or
        ``created_at DESC``.

        Raises:
            ValueError: with a message suitable for the caller.
        """
        if not isinstance(table, str) or table == "":
            raise ValueError("'table' must be a non-empty string")
        if schema is not None:
            if not isinstance(schema, str) or schema == "":
                raise ValueError("'schema' must be a non-empty string when given")
            schema_name, table_name = schema, table
        else:
            schema_name, table_name = split_qualified_name(table)
        if isinstance(columns, str) or not isinstance(columns, (list, tuple)) or len(columns) == 0:
            raise ValueError("'columns' must be a non-empty list of column names or index expressions")
        if not isinstance(using, str):
            raise ValueError("'using' must be a string")

        names: list[str] = []
        rendered: list[str | None] = []
        for entry in columns:
            name, element = _parse_index_element(entry)
            names.append(name)
            rendered.append(element)
        expressions = None
        if any(element is not None for element in rendered):
            expressions = tuple(element if element is not None else quote_identifier(name) for name, element in zip(names, rendered, strict=True))
        return cls(table=table_name, columns=tuple(names), using=using, schema=schema_name, expressions=expressions)

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "table": self.table,
            "columns": list(self.columns),
            "using": self.using,
            "definition": self.definition,
        }
        if self.schema is not None:
            result["schema"] = self.schema
        return result

    @property
    def qualified_table(self) -> str:
        """The table as quoted SQL, schema-qualified when a schema is set."""
        if self.schema is not None:
            return f"{quote_identifier(self.schema)}.{quote_identifier(self.table)}"
        return quote_identifier(self.table)

    @property
    def definition(self) -> str:
        elements = self.expressions if self.expressions is not None else tuple(quote_identifier(c) for c in self.columns)
        return f"CREATE INDEX {quote_identifier(self.name)} ON {self.qualified_table} USING {self.using} ({', '.join(elements)})"

    @property
    def name(self) -> str:
        # Turn each column or expression into a name part: characters other than letters, digits,
        # "_" and "$" become underscores, e.g. LOWER(column_name) -> LOWER_column_name.
        cleaned_columns = []
        for col in self.columns:
            cleaned_col = _NAME_UNSAFE.sub("_", col)
            while "__" in cleaned_col:
                cleaned_col = cleaned_col.replace("__", "_")
            cleaned_columns.append(cleaned_col.strip("_"))

        column_part = "_".join(cleaned_columns)
        suffix = "" if self.using == "btree" else f"_{self.using}"
        base = f"crystaldba_idx_{self.table}_{column_part}_{len(self.columns)}"
        return f"{base}{suffix}"

    def __str__(self) -> str:
        return self.definition

    def __repr__(self) -> str:
        schema = f"schema='{self.schema}', " if self.schema is not None else ""
        return f"IndexConfig({schema}table='{self.table}', columns={self.columns}, using='{self.using}')"
