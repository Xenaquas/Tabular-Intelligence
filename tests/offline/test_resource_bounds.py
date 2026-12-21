"""Resource bounds at the database boundary (TI-05).

The row limit has to be enforced before the result is materialized, an exact
total must never be obtained by fetching everything, and a statistic that
needs more rows than the budget allows must fail safely instead of silently
truncating.
"""

import pandas as pd
import pytest

from core.db_engine import ResourceBudgetExceeded
from core.tools.sql_tools import execute_duckdb_sql
from core.tools.stats_tools import calculate_distribution_stats


class RecordingConnection:
    """Wraps the DuckDB connection and records the requested read sizes."""

    def __init__(self, connection):
        self._connection = connection
        self.reader_sizes = []

    def execute(self, query, *args):
        return self._connection.execute(query, *args)

    def to_arrow_reader(self, size):
        self.reader_sizes.append(size)
        return self._connection.to_arrow_reader(size)

    def __getattr__(self, name):
        return getattr(self._connection, name)


def test_result_fetch_asks_for_one_row_more_than_the_limit(engine, monkeypatch):
    """The limit must be applied while reading, not after materializing."""
    engine.register_dataframe(pd.DataFrame({"x": range(5001)}), "large_fixture")
    recorder = RecordingConnection(engine._conn)
    monkeypatch.setattr(engine, "_conn", recorder)
    result = engine.execute_sql_detailed("SELECT * FROM large_fixture", max_rows=100)
    assert recorder.reader_sizes == [101]
    assert len(result.frame) == 100
    assert result.returned_rows == 100


def test_overflow_leaves_the_exact_total_unknown(engine):
    """A bounded read cannot know the total, and must not pretend to."""
    engine.register_dataframe(pd.DataFrame({"x": range(5001)}), "large_fixture")
    result = engine.execute_sql_detailed("SELECT * FROM large_fixture")
    assert result.returned_rows == 5000
    assert result.truncated is True
    assert result.total_rows is None
    assert result.is_complete is False


def test_result_within_the_limit_knows_its_total(engine):
    engine.register_dataframe(pd.DataFrame({"x": range(10)}), "small_fixture")
    result = engine.execute_sql_detailed("SELECT * FROM small_fixture")
    assert result.returned_rows == 10
    assert result.total_rows == 10
    assert result.truncated is False
    assert result.is_complete is True


def test_scalar_aggregate_is_exact_for_a_large_table(engine):
    """A pushed-down aggregate returns one row and the exact value."""
    engine.register_dataframe(pd.DataFrame({"x": range(200000)}), "large_fixture")
    frame, error = engine.execute_aggregate(
        "SELECT COUNT(*) AS row_total, SUM(x) AS value_total FROM large_fixture")
    assert error is None
    assert frame.loc[0, "row_total"] == 200000
    assert frame.loc[0, "value_total"] == sum(range(200000))


def test_sql_message_reports_an_unknown_total_honestly(engine):
    engine.register_dataframe(pd.DataFrame({"x": range(5001)}), "large_fixture")
    message = execute_duckdb_sql("SELECT * FROM large_fixture")
    assert "more than 5,000" in message
    assert "5,001" not in message
    assert "incomplete" in message.lower()


def test_an_aggregate_that_returns_more_than_one_row_is_refused(engine):
    """A multi-row result is not an aggregate and must not be used as one."""
    engine.register_dataframe(pd.DataFrame({"x": range(10)}), "small_fixture")
    frame, error = engine.execute_aggregate("SELECT x FROM small_fixture")
    assert frame is None
    assert error is not None
    assert "more than one row" in error


def test_complete_column_read_stops_at_the_row_budget(engine):
    """A complete-column read must fail loudly instead of growing without bound."""
    engine.register_dataframe(pd.DataFrame({"x": range(1000)}), "large_fixture")
    with pytest.raises(ResourceBudgetExceeded):
        list(engine.stream_rows("SELECT x FROM large_fixture", max_total_rows=100))


def test_complete_column_read_within_the_budget_succeeds(engine):
    engine.register_dataframe(pd.DataFrame({"x": range(1000)}), "large_fixture")
    frame = engine.read_complete_column("SELECT x FROM large_fixture", max_total_rows=1000)
    assert len(frame) == 1000


def test_statistics_are_exact_for_a_table_larger_than_the_row_limit(engine):
    """Statistics must not be computed from a truncated preview."""
    values = list(range(6000))
    engine.register_dataframe(pd.DataFrame({"x": values}), "stats_fixture")
    message = calculate_distribution_stats("stats_fixture", "x")
    assert "| **Count** | 6,000 |" in message
    assert "| **Mean** | 2999.5000 |" in message

