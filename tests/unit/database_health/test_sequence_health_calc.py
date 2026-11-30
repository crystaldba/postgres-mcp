"""Unit tests for SequenceHealthCalc, specifically _parse_sequence_name parsing."""

import pglast
import pytest

from postgres_mcp.database_health.sequence_health_calc import SequenceHealthCalc


class TestParseSequenceName:
    """Tests for _parse_sequence_name method."""

    @pytest.fixture
    def calc(self):
        """Create a SequenceHealthCalc instance with a mock driver."""
        # We only need the instance for calling _parse_sequence_name
        # which doesn't use the sql_driver
        return SequenceHealthCalc(sql_driver=None)  # type: ignore[arg-type]

    def test_simple_sequence(self, calc):
        """Parse simple unquoted sequence name."""
        schema, name = calc._parse_sequence_name("nextval('my_seq'::regclass)")
        assert schema == "public"
        assert name == "my_seq"

    def test_sequence_with_schema(self, calc):
        """Parse sequence with explicit schema."""
        schema, name = calc._parse_sequence_name("nextval('myschema.my_seq'::regclass)")
        assert schema == "myschema"
        assert name == "my_seq"

    def test_uppercase_sequence(self, calc):
        """Parse uppercase sequence name (quoted in PostgreSQL)."""
        schema, name = calc._parse_sequence_name("nextval('\"UpperCaseSeq\"'::regclass)")
        assert schema == "public"
        assert name == "UpperCaseSeq"

    def test_uppercase_with_schema(self, calc):
        """Parse uppercase sequence with schema."""
        schema, name = calc._parse_sequence_name('nextval(\'"MySchema"."MySeq"\'::regclass)')
        assert schema == "MySchema"
        assert name == "MySeq"

    def test_text_cast_format(self, calc):
        """Parse sequence with text cast format."""
        schema, name = calc._parse_sequence_name("nextval(('my_seq'::text)::regclass)")
        assert schema == "public"
        assert name == "my_seq"

    def test_serial_sequence_naming(self, calc):
        """Parse auto-generated SERIAL sequence name."""
        schema, name = calc._parse_sequence_name("nextval('users_id_seq'::regclass)")
        assert schema == "public"
        assert name == "users_id_seq"

    def test_uppercase_table_serial(self, calc):
        """Parse sequence from uppercase table with SERIAL column."""
        # PostgreSQL generates: "TableName_column_seq"
        schema, name = calc._parse_sequence_name("nextval('\"UpperCaseOrders_id_seq\"'::regclass)")
        assert schema == "public"
        assert name == "UpperCaseOrders_id_seq"

    def test_sequence_name_with_dot(self, calc):
        """A dot inside a double-quoted name is part of the name: nextval('"my.seq"'::regclass)."""
        schema, name = calc._parse_sequence_name("nextval('\"my.seq\"'::regclass)")
        assert schema == "public"
        assert name == "my.seq"

    def test_sequence_name_with_quotes(self, calc):
        """Quote characters in a name are unescaped: '' inside the literal, "" inside the identifier."""
        schema, name = calc._parse_sequence_name('nextval(\'"S""x"."it\'\'s"\'::regclass)')
        assert schema == 'S"x'
        assert name == "it's"


@pytest.mark.asyncio
async def test_sequence_name_is_passed_to_has_sequence_privilege_as_a_literal():
    """The quoted sequence name goes into a string literal, so a quote in the name cannot end it."""
    sent: list[str] = []

    class Row:
        def __init__(self, cells):
            self.cells = cells

    class Driver:
        async def execute_query(self, query, params=None, force_readonly=False):
            sent.append(query)
            if "pg_attrdef" in query:
                return [
                    Row(
                        {
                            "schema": "public",
                            "table": "t",
                            "column": "id",
                            "column_type": "integer",
                            "default_value": "nextval('\"it''s_seq\"'::regclass)",
                        }
                    )
                ]
            return [Row({"readable": True, "last_value": 1})]

    calc = SequenceHealthCalc(sql_driver=Driver())  # type: ignore[arg-type]
    metrics = await calc._get_sequence_metrics()  # type: ignore
    assert len(metrics) == 1
    query = sent[-1]
    assert len(pglast.parse_sql(query)) == 1
    assert "has_sequence_privilege('\"public\".\"it''s_seq\"', 'SELECT')" in query
    assert 'FROM "public"."it\'s_seq"' in query
