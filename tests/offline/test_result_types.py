"""Exact values at the database boundary (TI-05).

A bounded read must keep the DuckDB types. A nullable BIGINT that does not
fit a float64 has to stay an integer, an unsigned value has to stay
unsigned, a decimal has to keep its digits and a timestamp has to keep its
resolution. The values that reach the interface and the audit log are the
values the database produced.
"""

import pandas as pd
import pytest

from core.metadata_store import SQLiteMetadataStore
from core.tools.artifact_store import ArtifactStore
from core.tools.sql_tools import execute_duckdb_sql

BIG = 9007199254740993
BIG_UNSIGNED = 18446744073709551615


def make_table(engine, statement):
    """Creates a table whose column types are set by DuckDB itself."""
    # Fixed test fixtures need native DuckDB types that Pandas cannot create.
    engine._conn.execute(statement)
    engine._approved_tables.add("types_fixture")


def test_a_nullable_bigint_keeps_the_exact_value(engine):
    """A BIGINT that does not fit a float64 stays exact."""
    make_table(engine,
               "CREATE TABLE types_fixture AS SELECT 9007199254740993::BIGINT AS big "
               "UNION ALL SELECT NULL::BIGINT")
    result = engine.execute_sql_detailed("SELECT big FROM types_fixture")
    value = result.frame["big"].iloc[0]
    assert int(value) == BIG, f"the value became {value!r}"
    assert result.frame["big"].dtype == "Int64"


def test_a_bigint_without_nulls_stays_a_plain_integer(engine):
    """A BIGINT without nulls keeps the plain integer dtype."""
    make_table(engine,
               "CREATE TABLE types_fixture AS SELECT 9007199254740993::BIGINT AS big")
    result = engine.execute_sql_detailed("SELECT big FROM types_fixture")
    assert int(result.frame["big"].iloc[0]) == BIG
    assert result.frame["big"].dtype == "int64"


def test_a_nullable_unsigned_bigint_keeps_the_exact_value(engine):
    """A UBIGINT above the signed range stays exact and unsigned."""
    make_table(engine,
               "CREATE TABLE types_fixture AS SELECT 18446744073709551615::UBIGINT AS u "
               "UNION ALL SELECT NULL::UBIGINT")
    result = engine.execute_sql_detailed("SELECT u FROM types_fixture")
    value = result.frame["u"].iloc[0]
    assert int(value) == BIG_UNSIGNED, f"the value became {value!r}"
    assert result.frame["u"].dtype == "UInt64"


def test_an_unsigned_bigint_without_nulls_stays_unsigned(engine):
    """A UBIGINT without nulls keeps the unsigned dtype."""
    make_table(engine,
               "CREATE TABLE types_fixture AS SELECT 18446744073709551615::UBIGINT AS u")
    result = engine.execute_sql_detailed("SELECT u FROM types_fixture")
    assert int(result.frame["u"].iloc[0]) == BIG_UNSIGNED
    assert result.frame["u"].dtype == "uint64"


def test_a_decimal_keeps_its_exact_value(engine):
    """A DECIMAL that does not fit a float keeps every digit."""
    make_table(engine,
               "CREATE TABLE types_fixture AS SELECT 123456789012345678.99::DECIMAL(38,2) AS d "
               "UNION ALL SELECT NULL::DECIMAL(38,2)")
    result = engine.execute_sql_detailed("SELECT d FROM types_fixture")
    value = result.frame["d"].iloc[0]
    assert str(value) == "123456789012345678.99", f"the value became {value!r}"


def test_a_timestamp_keeps_its_value_and_resolution(engine):
    """A TIMESTAMP keeps the microsecond resolution DuckDB used."""
    make_table(engine,
               "CREATE TABLE types_fixture AS SELECT "
               "'2026-12-21 10:11:12.123456'::TIMESTAMP AS ts")
    result = engine.execute_sql_detailed("SELECT ts FROM types_fixture")
    value = result.frame["ts"].iloc[0]
    assert str(value) == "2026-12-21 10:11:12.123456", f"the value became {value!r}"
    assert str(result.frame["ts"].dtype) == "datetime64[us]"


def test_a_nanosecond_timestamp_keeps_its_nanoseconds(engine):
    """A TIMESTAMP_NS keeps the nanoseconds that a datetime would drop."""
    make_table(engine,
               "CREATE TABLE types_fixture AS SELECT "
               "'2026-12-21 10:11:12.123456789'::TIMESTAMP_NS AS ts")
    result = engine.execute_sql_detailed("SELECT ts FROM types_fixture")
    value = result.frame["ts"].iloc[0]
    assert str(value) == "2026-12-21 10:11:12.123456789", f"the value became {value!r}"
    assert value.nanosecond == 789, f"the nanoseconds became {value!r}"
    assert str(result.frame["ts"].dtype) == "datetime64[ns]"


def test_a_float_column_stays_a_float(engine):
    """Negative control: a float column is not turned into an integer."""
    make_table(engine,
               "CREATE TABLE types_fixture AS SELECT 1.5::DOUBLE AS d UNION ALL SELECT NULL::DOUBLE")
    result = engine.execute_sql_detailed("SELECT d FROM types_fixture")
    assert result.frame["d"].dtype == "float64"
    assert result.frame["d"].iloc[0] == 1.5


def test_the_retrieval_limit_still_applies_to_the_typed_read(engine):
    """The typed read is still bounded: 5,001 rows become 5,000 rows."""
    make_table(engine,
               "CREATE TABLE types_fixture AS SELECT i::BIGINT AS big FROM range(0, 5001) t(i)")
    result = engine.execute_sql_detailed("SELECT big FROM types_fixture")
    assert result.returned_rows == 5000
    assert result.truncated is True
    assert result.total_rows is None
    assert result.frame["big"].dtype == "int64"


def test_the_interface_shows_the_exact_value(engine):
    """The value the user sees is the value the database produced."""
    make_table(engine,
               "CREATE TABLE types_fixture AS SELECT 9007199254740993::BIGINT AS big "
               "UNION ALL SELECT 5::BIGINT")
    message = execute_duckdb_sql("SELECT big FROM types_fixture")
    assert "9007199254740993" in message
    assert "9007199254740992" not in message
    frame = ArtifactStore.get_instance().get_all()["last_dataframe"]
    assert int(frame["big"].iloc[0]) == BIG


def test_the_audit_log_records_the_exact_counts(tmp_path):
    """The audit log keeps the exact row counts of the result."""
    path = tmp_path / "audit.db"
    store = SQLiteMetadataStore(str(path))
    store.log_query_execution(
        "t_types", "question", "SELECT big FROM types_fixture", status="success",
        row_count=2, returned_rows=2, total_rows=2, truncated=False)
    import sqlite3
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    row = connection.execute("SELECT * FROM query_history").fetchone()
    connection.close()
    assert row["returned_rows"] == 2
    assert row["total_rows"] == 2
    assert row["result_truncated"] == 0


def test_a_registered_dataframe_keeps_its_integer_values(engine):
    """A frame that goes into DuckDB and comes back keeps its integers."""
    frame = pd.DataFrame({"big": pd.Series([BIG, None], dtype="Int64")})
    engine.register_dataframe(frame, "types_fixture")
    result = engine.execute_sql_detailed("SELECT big FROM types_fixture")
    assert int(result.frame["big"].iloc[0]) == BIG
    assert result.frame["big"].dtype == "Int64"


def test_the_message_shows_the_exact_nullable_bigint(engine):
    """The message shows the exact value of a column that has a missing cell.

    The nullable case is the one the review named: the table renderer used
    to turn the column into a float and then into scientific notation.
    """
    make_table(engine,
               "CREATE TABLE types_fixture AS SELECT 9007199254740993::BIGINT AS big "
               "UNION ALL SELECT NULL::BIGINT")
    message = execute_duckdb_sql("SELECT big FROM types_fixture")
    assert "9007199254740993" in message, message
    assert "9.0072e+15" not in message, message
    assert "9007199254740992" not in message, message


def test_the_message_shows_the_exact_unsigned_value(engine):
    """An unsigned value is not shortened to a rounded float either."""
    make_table(engine,
               "CREATE TABLE types_fixture AS SELECT 18446744073709551615::UBIGINT AS u "
               "UNION ALL SELECT NULL::UBIGINT")
    message = execute_duckdb_sql("SELECT u FROM types_fixture")
    assert "18446744073709551615" in message, message
    assert "1.84467e+19" not in message, message


def test_the_message_shows_the_exact_decimal(engine):
    """A decimal keeps every digit in the message."""
    make_table(engine,
               "CREATE TABLE types_fixture AS SELECT 123456789012345678.99::DECIMAL(38,2) AS d "
               "UNION ALL SELECT NULL::DECIMAL(38,2)")
    message = execute_duckdb_sql("SELECT d FROM types_fixture")
    assert "123456789012345678.99" in message, message
    assert "1.23457e+17" not in message, message


def test_the_message_shows_a_missing_value_as_an_empty_cell(engine):
    """A missing value stays missing in the message."""
    make_table(engine,
               "CREATE TABLE types_fixture AS SELECT 9007199254740993::BIGINT AS big "
               "UNION ALL SELECT NULL::BIGINT")
    message = execute_duckdb_sql("SELECT big FROM types_fixture")
    assert "nan" not in message.lower(), message
    assert "<NA>" not in message, message


def test_the_message_shows_a_float_with_its_own_digits(engine):
    """A float is shown with the digits it has, not with six."""
    make_table(engine,
               "CREATE TABLE types_fixture AS SELECT 0.123456789012345::DOUBLE AS f")
    message = execute_duckdb_sql("SELECT f FROM types_fixture")
    assert "0.123456789012345" in message, message


def test_a_timestamp_with_a_zone_keeps_its_offset(engine):
    """A TIMESTAMPTZ keeps its time zone instead of becoming a naive value."""
    make_table(engine,
               "CREATE TABLE types_fixture AS SELECT "
               "TIMESTAMPTZ '2026-12-21 10:00:00+02:00' AS ts")
    result = engine.execute_sql_detailed("SELECT ts FROM types_fixture")
    value = result.frame["ts"].iloc[0]
    assert value.tzinfo is not None, f"the offset was dropped: {value!r}"
    # DuckDB stores the instant, so the value is the same moment in time.
    assert value == pd.Timestamp("2026-12-21 10:00:00+02:00")


def test_a_hugeint_keeps_every_digit(engine):
    """A HUGEINT keeps its value; DuckDB hands it over as a decimal."""
    make_table(engine,
               "CREATE TABLE types_fixture AS SELECT 9007199254740993::HUGEINT AS h "
               "UNION ALL SELECT NULL::HUGEINT")
    result = engine.execute_sql_detailed("SELECT h FROM types_fixture")
    value = result.frame["h"].iloc[0]
    assert int(value) == BIG, f"the value became {value!r}"
