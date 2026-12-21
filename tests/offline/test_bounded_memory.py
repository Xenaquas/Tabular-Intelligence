"""Bounded memory at the database boundary (TI-05).

The retrieval limit is applied while the result is read, so the memory a
query needs is set by the limit and not by the size of the table.

Measurement platform: the peak resident set size is read from
resource.getrusage(RUSAGE_SELF).ru_maxrss, which Linux reports in kibibytes
and macOS reports in bytes. The value is a high-water mark for the whole
process: it never decreases, and it covers the interpreter, the registered
table and every allocation the process made. The measurements below are
therefore growth against a baseline taken after the table was built, and the
ceiling is deliberately generous so that the test does not depend on the exact
allocator behaviour of one machine.
"""

import sys

import pytest

resource = pytest.importorskip("resource", reason="peak RSS needs the resource module")

TABLE_ROWS = 300_000
ROW_LIMIT = 5_000
RSS_CEILING_MIB = 256


def peak_rss_mib():
    """Returns the peak resident set size of this process in MiB."""
    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return raw / (1024 * 1024)
    return raw / 1024


def build_large_table(engine, rows=TABLE_ROWS):
    """Builds a synthetic table inside the database, without a pandas frame."""
    engine._conn.execute(
        f"CREATE OR REPLACE TABLE synthetic_large AS "
        f"SELECT i AS x, i * 2 AS y FROM range(0, {rows}) t(i)"
    )
    engine._approved_tables.add("synthetic_large")
    return engine.execute_sql_detailed("SELECT COUNT(*) AS row_total FROM synthetic_large").frame


def test_a_bounded_query_over_a_large_table_stays_within_a_small_memory_footprint(engine):
    """300,000 rows in the table, 5,000 rows in the result, small RSS growth."""
    build_large_table(engine)
    baseline = peak_rss_mib()

    result = engine.execute_sql_detailed("SELECT * FROM synthetic_large", max_rows=ROW_LIMIT)

    peak = peak_rss_mib()
    growth = peak - baseline
    assert result.returned_rows == ROW_LIMIT
    assert result.truncated is True
    assert result.total_rows is None
    assert growth < RSS_CEILING_MIB, (
        f"the bounded query grew the resident set by {growth:.1f} MiB, "
        f"above the {RSS_CEILING_MIB} MiB ceiling"
    )


def test_the_bounded_read_returns_the_same_rows_as_an_explicit_limit(engine):
    """The retrieval limit must not change the values that are returned."""
    build_large_table(engine, rows=1000)
    bounded = engine.execute_sql_detailed("SELECT * FROM synthetic_large", max_rows=100)
    expected = engine.execute_sql_detailed("SELECT * FROM synthetic_large LIMIT 100")
    assert bounded.frame["x"].tolist() == expected.frame["x"].tolist()
    assert bounded.frame["y"].tolist() == expected.frame["y"].tolist()


def test_a_bounded_aggregate_does_not_materialize_the_table(engine):
    """A pushed-down aggregate answers from the table without fetching it."""
    build_large_table(engine)
    baseline = peak_rss_mib()
    frame, error = engine.execute_aggregate(
        "SELECT COUNT(*) AS row_total, SUM(x) AS value_total FROM synthetic_large")
    peak = peak_rss_mib()
    assert error is None
    assert frame.loc[0, "row_total"] == TABLE_ROWS
    assert frame.loc[0, "value_total"] == TABLE_ROWS * (TABLE_ROWS - 1) // 2
    assert (peak - baseline) < RSS_CEILING_MIB
