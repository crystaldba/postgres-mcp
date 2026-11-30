"""Tests for identifier quoting in generated CREATE INDEX text."""

from typing import Any

import pglast
import pytest
from pglast.ast import IndexStmt

from postgres_mcp.sql.index import IndexDefinition
from postgres_mcp.sql.index import quote_identifier
from postgres_mcp.sql.index import split_qualified_name


def parse_index(definition: str) -> Any:
    statements = pglast.parse_sql(definition)
    assert len(statements) == 1
    stmt = statements[0].stmt
    assert isinstance(stmt, IndexStmt)
    return stmt


def test_lower_case_names_are_left_bare():
    idx = IndexDefinition("users", ("name", "email"))
    assert idx.definition == "CREATE INDEX crystaldba_idx_users_name_email_2 ON users USING btree (name, email)"


@pytest.mark.parametrize(
    "name,quoted",
    [
        ("users", "users"),
        ("MyTable", '"MyTable"'),
        ("order", '"order"'),
        ("user", '"user"'),
        ("with space", '"with space"'),
        ('has"quote', '"has""quote"'),
        ("semi;colon", '"semi;colon"'),
    ],
)
def test_quote_identifier(name, quoted):
    assert quote_identifier(name) == quoted


def test_quote_identifier_rejects_empty_and_nul():
    with pytest.raises(ValueError):
        quote_identifier("")
    with pytest.raises(ValueError):
        quote_identifier("a\x00b")


@pytest.mark.parametrize(
    "table,columns",
    [
        ("MyTable", ("MyColumn",)),
        ("order", ("select", "from")),
        ("weird \"name'); x", ("col'umn", 'co"l')),
        ("a.b", ("c.d",)),
    ],
)
def test_definition_keeps_exact_names(table, columns):
    idx = IndexDefinition(table, columns)
    stmt = parse_index(idx.definition)
    assert stmt.relation.relname == table
    assert stmt.relation.schemaname is None
    assert tuple(elem.name for elem in stmt.indexParams) == columns
    assert stmt.idxname == idx.name


def test_definition_is_schema_qualified_when_schema_is_set():
    idx = IndexDefinition("Orders", ("CustomerId",), schema="Sales")
    assert idx.definition.endswith(' ON "Sales"."Orders" USING btree ("CustomerId")')
    stmt = parse_index(idx.definition)
    assert stmt.relation.schemaname == "Sales"
    assert stmt.relation.relname == "Orders"


@pytest.mark.parametrize("using", ["btree", "hash", "gist", "spgist", "gin", "brin", "bloom", "HASH"])
def test_known_access_methods_are_accepted(using):
    idx = IndexDefinition("t", ("a",), using)
    assert idx.using == using.lower()
    assert parse_index(idx.definition).accessMethod == using.lower()


@pytest.mark.parametrize("using", ["", "btree (a); x", "unknown", "btree "])
def test_unknown_access_methods_are_rejected(using):
    with pytest.raises(ValueError, match="Unsupported index method"):
        IndexDefinition("t", ("a",), using)


def test_empty_table_or_columns_are_rejected():
    with pytest.raises(ValueError):
        IndexDefinition("", ("a",))
    with pytest.raises(ValueError):
        IndexDefinition("t", ())
    with pytest.raises(ValueError):
        IndexDefinition("t", ("",))


@pytest.mark.parametrize(
    "text,expected",
    [
        ("users", (None, "users")),
        ("MyTable", (None, "MyTable")),
        ("with space", (None, "with space")),
        ("public.users", ("public", "users")),
        ('public."My Table"', ("public", "My Table")),
        ('"My Schema"."My.Table"', ("My Schema", "My.Table")),
        ('"a""b"', (None, 'a"b')),
    ],
)
def test_split_qualified_name(text, expected):
    assert split_qualified_name(text) == expected


@pytest.mark.parametrize("text", ["", "a.b.c", "a.", ".a", '"unterminated', '"a"b', 'a"b.c', "a..b"])
def test_split_qualified_name_rejects_malformed_names(text):
    with pytest.raises(ValueError):
        split_qualified_name(text)


def test_from_spec_with_plain_names():
    idx = IndexDefinition.from_spec("users", ["email"])
    assert idx == IndexDefinition("users", ("email",))
    assert idx.definition == "CREATE INDEX crystaldba_idx_users_email_1 ON users USING btree (email)"


def test_from_spec_with_mixed_case_and_schema():
    idx = IndexDefinition.from_spec("sales.OrderItems", ["OrderId", '"Line No"'], using="btree")
    assert idx.schema == "sales"
    assert idx.table == "OrderItems"
    assert idx.columns == ("OrderId", "Line No")
    stmt = parse_index(idx.definition)
    assert (stmt.relation.schemaname, stmt.relation.relname) == ("sales", "OrderItems")
    assert [elem.name for elem in stmt.indexParams] == ["OrderId", "Line No"]


def test_from_spec_schema_key_takes_table_verbatim():
    idx = IndexDefinition.from_spec("odd.name", ["a"], schema="s")
    assert (idx.schema, idx.table) == ("s", "odd.name")


def test_from_spec_renders_expressions_from_their_parse_tree():
    idx = IndexDefinition.from_spec("t", ["LOWER(name)", "created_at DESC", "code text_pattern_ops", "Plain"])
    assert idx.definition.endswith('USING btree ((lower(name)), created_at DESC, code text_pattern_ops, "Plain")')
    stmt = parse_index(idx.definition)
    assert len(stmt.indexParams) == 4


@pytest.mark.parametrize(
    "entry",
    [
        "a) WHERE (true",
        "a) INCLUDE (b",
        "a, b",
        "a); SELECT 1; --",
        "a) WITH (fillfactor = 10",
        "",
        "   ",
    ],
)
def test_from_spec_rejects_column_entries_that_are_not_one_element(entry):
    with pytest.raises(ValueError):
        IndexDefinition.from_spec("t", [entry])


@pytest.mark.parametrize(
    "kwargs",
    [
        {"table": 5, "columns": ["a"]},
        {"table": "t", "columns": "a"},
        {"table": "t", "columns": []},
        {"table": "t", "columns": [1]},
        {"table": "t", "columns": ["a"], "using": 3},
        {"table": "t", "columns": ["a"], "schema": ""},
        {"table": "a.b.c", "columns": ["a"]},
    ],
)
def test_from_spec_rejects_bad_values(kwargs):
    with pytest.raises(ValueError):
        IndexDefinition.from_spec(**kwargs)
