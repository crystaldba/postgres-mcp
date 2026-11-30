"""Tests for the single-statement checks applied to SQL text passed to the analysis tools."""

import pytest

from postgres_mcp.sql.statement_check import EXPLAINABLE_STATEMENT_TYPES
from postgres_mcp.sql.statement_check import SELECT_STATEMENT_TYPES
from postgres_mcp.sql.statement_check import SqlInputError
from postgres_mcp.sql.statement_check import check_explain_batch
from postgres_mcp.sql.statement_check import check_single_statement


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "select * from users where id = $1",
        "VALUES (1), (2)",
        "WITH t AS (SELECT 1 AS x) SELECT x FROM t",
        "INSERT INTO users (id) VALUES (1)",
        "UPDATE users SET name = 'a' WHERE id = 1",
        "DELETE FROM users WHERE id = 1",
        "MERGE INTO users u USING src s ON u.id = s.id WHEN MATCHED THEN DELETE",
    ],
)
def test_explainable_statements_are_accepted(sql):
    checked = check_single_statement(sql, EXPLAINABLE_STATEMENT_TYPES, "The query")
    assert checked.text == sql


@pytest.mark.parametrize(
    "sql,expected",
    [
        ("SELECT 1;", "SELECT 1"),
        ("  SELECT 1 ;  \n", "SELECT 1"),
        ("SELECT 1; -- trailing comment", "SELECT 1"),
        ("/* leading */ SELECT 'é' AS e;", "/* leading */ SELECT 'é' AS e"),
        ("SELECT 'a;b' AS s", "SELECT 'a;b' AS s"),
    ],
)
def test_statement_text_is_sliced_from_input(sql, expected):
    assert check_single_statement(sql, SELECT_STATEMENT_TYPES, "The query").text == expected


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1; SELECT 2",
        "SELECT 1; DELETE FROM users",
        "SELECT 'é'; UPDATE users SET name = 'x'",
        "SELECT 1;;SELECT 2",
    ],
)
def test_more_than_one_statement_is_rejected(sql):
    with pytest.raises(SqlInputError, match="statements; pass exactly one statement"):
        check_single_statement(sql, EXPLAINABLE_STATEMENT_TYPES, "The query")


@pytest.mark.parametrize("sql", ["", "   ", ";", "-- only a comment"])
def test_empty_input_is_rejected(sql):
    with pytest.raises(SqlInputError):
        check_single_statement(sql, EXPLAINABLE_STATEMENT_TYPES, "The query")


def test_unparseable_input_is_rejected():
    with pytest.raises(SqlInputError, match="could not be parsed"):
        check_single_statement("SELEC 1", EXPLAINABLE_STATEMENT_TYPES, "The query")


@pytest.mark.parametrize(
    "sql,kind",
    [
        ("CREATE TABLE t (id int)", "CreateStmt"),
        ("DROP TABLE users", "DropStmt"),
        ("EXPLAIN ANALYZE DELETE FROM users", "EXPLAIN"),
        ("CREATE TABLE t AS SELECT 1", "CreateTableAsStmt"),
        ("COMMIT", "TransactionStmt"),
    ],
)
def test_statements_that_cannot_be_explained_are_rejected(sql, kind):
    with pytest.raises(SqlInputError, match=f"got {kind}"):
        check_single_statement(sql, EXPLAINABLE_STATEMENT_TYPES, "The query")


@pytest.mark.parametrize("sql", ["INSERT INTO users (id) VALUES (1)", "UPDATE users SET id = 1", "DELETE FROM users"])
def test_index_analysis_accepts_only_select(sql):
    with pytest.raises(SqlInputError, match="must be a SELECT statement"):
        check_single_statement(sql, SELECT_STATEMENT_TYPES, "Query #1")


def test_select_into_is_rejected():
    with pytest.raises(SqlInputError, match=r"SELECT \.\.\. INTO"):
        check_single_statement("SELECT * INTO new_table FROM users", EXPLAINABLE_STATEMENT_TYPES, "The query")


def test_error_message_names_the_input():
    with pytest.raises(SqlInputError, match=r"^Query #3 contains 2 statements"):
        check_single_statement("SELECT 1; SELECT 2", SELECT_STATEMENT_TYPES, "Query #3")


def test_explain_batch_accepts_expected_shape():
    inner = check_explain_batch(
        "SELECT hypopg_reset();SELECT hypopg_create_index('CREATE INDEX ON t (a)');EXPLAIN (FORMAT JSON) SELECT * FROM t",
        prefix_statements=2,
        allowed=SELECT_STATEMENT_TYPES,
        analyze=False,
    )
    assert type(inner).__name__ == "SelectStmt"


def test_explain_batch_rejects_extra_statement():
    with pytest.raises(SqlInputError, match="contains 3 statements; expected 2"):
        check_explain_batch(
            "SELECT hypopg_reset();EXPLAIN (FORMAT JSON) SELECT 1; SELECT 2",
            prefix_statements=1,
            allowed=SELECT_STATEMENT_TYPES,
            analyze=False,
        )


def test_explain_batch_rejects_unexpected_analyze():
    with pytest.raises(SqlInputError, match="ANALYZE"):
        check_explain_batch("EXPLAIN (FORMAT JSON, ANALYZE) SELECT 1", prefix_statements=0, allowed=SELECT_STATEMENT_TYPES, analyze=False)
    with pytest.raises(SqlInputError, match="ANALYZE"):
        check_explain_batch("EXPLAIN (FORMAT JSON) SELECT 1", prefix_statements=0, allowed=SELECT_STATEMENT_TYPES, analyze=True)


def test_explain_batch_rejects_disallowed_inner_statement():
    with pytest.raises(SqlInputError, match="must be a SELECT statement; got DELETE"):
        check_explain_batch("EXPLAIN (FORMAT JSON) DELETE FROM t", prefix_statements=0, allowed=SELECT_STATEMENT_TYPES, analyze=False)
