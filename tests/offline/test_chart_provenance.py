"""Chart provenance and honesty about sampled data (TI-05).

A chart that plots a sample must never claim to show the whole table, and a
size that could not be measured must stay unknown instead of being guessed.
Every check below asserts a negative case as well: a chart over a table that
fits inside the sample must stay free of any incompleteness wording.
"""

import pandas as pd

from core.tools.artifact_store import ArtifactStore
from core.tools.sql_tools import execute_duckdb_sql
from core.tools.viz_tools import CHART_SAMPLE_LIMIT, generate_plotly_chart


def register_table(engine, name, rows):
    """Registers a synthetic table with two numeric columns."""
    frame = pd.DataFrame({"x": range(rows), "y": range(rows)})
    engine.register_dataframe(frame, name)
    return frame


def store_meta(store):
    """Returns the completeness metadata published by the last chart."""
    return store.get_all()["last_result_meta"]


def test_chart_over_a_table_larger_than_the_sample_limit_is_marked_incomplete(engine):
    """2001 rows do not fit in the 2000 row sample, so the chart says so."""
    register_table(engine, "large_fixture", 2001)
    message = generate_plotly_chart("line", "synthetic sample", "large_fixture", "x", "y")
    assert "INCOMPLETE" in message
    assert "2,000 of 2,001 rows" in message
    assert f"sample limit {CHART_SAMPLE_LIMIT:,}" in message


def test_chart_provenance_records_the_sampled_rows_and_the_real_total(engine):
    """The chart states the sample it plotted and the size of the table."""
    register_table(engine, "large_fixture", 2001)
    generate_plotly_chart("line", "synthetic sample", "large_fixture", "x", "y")
    meta = store_meta(ArtifactStore.get_instance())
    assert meta["returned_rows"] == CHART_SAMPLE_LIMIT
    assert meta["total_rows"] == 2001
    assert meta["truncated"] is True
    assert meta["is_complete"] is False
    assert meta["row_limit"] == CHART_SAMPLE_LIMIT


def test_chart_over_a_table_that_fits_is_complete(engine):
    """Negative control: a table inside the sample is not marked partial."""
    register_table(engine, "small_fixture", 10)
    message = generate_plotly_chart("line", "synthetic sample", "small_fixture", "x", "y")
    assert "INCOMPLETE" not in message
    meta = store_meta(ArtifactStore.get_instance())
    assert meta["returned_rows"] == 10
    assert meta["total_rows"] == 10
    assert meta["truncated"] is False
    assert meta["is_complete"] is True


def test_a_failed_count_never_implies_completeness(engine, monkeypatch):
    """A size that could not be measured stays unknown and the chart stays partial."""
    register_table(engine, "large_fixture", 2001)

    def failing_aggregate(sql, timeout_s=None):
        return None, "synthetic count failure"

    monkeypatch.setattr(engine, "execute_aggregate", failing_aggregate)
    message = generate_plotly_chart("line", "synthetic sample", "large_fixture", "x", "y")

    assert "INCOMPLETE" in message
    assert "could not be measured" in message
    meta = store_meta(ArtifactStore.get_instance())
    assert meta["total_rows"] is None
    assert meta["truncated"] is True
    assert meta["is_complete"] is False


def test_a_chart_over_an_empty_table_reports_that_there_is_nothing_to_plot(engine):
    """An empty table produces a clear message and no chart."""
    engine.register_dataframe(pd.DataFrame({"x": [], "y": []}), "empty_fixture")
    message = generate_plotly_chart("line", "synthetic sample", "empty_fixture", "x", "y")
    assert "no rows to chart" in message
    assert ArtifactStore.get_instance().get_all()["last_chart_spec"] is None


def test_a_chart_from_a_filtered_query_uses_the_query_provenance(engine):
    """A filter that fits inside the retrieval limit is a complete chart."""
    register_table(engine, "large_fixture", 2001)
    message = generate_plotly_chart(
        "line",
        "filtered sample",
        "large_fixture",
        "x",
        "y",
        sql_query="SELECT x, y FROM large_fixture WHERE x < 100",
    )
    assert "INCOMPLETE" not in message
    meta = store_meta(ArtifactStore.get_instance())
    assert meta["returned_rows"] == 100
    assert meta["total_rows"] == 100
    assert meta["truncated"] is False


def test_a_chart_query_that_overflows_is_marked_incomplete(engine):
    """A query that returns more rows than the retrieval limit is partial."""
    register_table(engine, "large_fixture", 6000)
    message = generate_plotly_chart(
        "line",
        "filtered sample",
        "large_fixture",
        "x",
        "y",
        sql_query="SELECT x, y FROM large_fixture",
    )
    assert "INCOMPLETE" in message
    assert "5,000 rows" in message
    meta = store_meta(ArtifactStore.get_instance())
    assert meta["returned_rows"] == 5000
    assert meta["total_rows"] is None
    assert meta["truncated"] is True


def test_an_empty_chart_query_is_reported_without_an_error(engine):
    """A query without rows is not an execution failure."""
    register_table(engine, "large_fixture", 10)
    message = generate_plotly_chart(
        "line",
        "filtered sample",
        "large_fixture",
        "x",
        "y",
        sql_query="SELECT x, y FROM large_fixture WHERE x < 0",
    )
    assert "no rows to plot" in message
    assert "Error" not in message


def test_an_empty_table_is_not_filled_with_the_previous_result(engine):
    """A table that exists but is empty must not plot the previous result set."""
    register_table(engine, "small_fixture", 10)
    execute_duckdb_sql("SELECT * FROM small_fixture")
    engine.register_dataframe(pd.DataFrame({"x": [], "y": []}), "empty_fixture")

    message = generate_plotly_chart("line", "empty sample", "empty_fixture", "x", "y")

    assert "no rows to chart" in message
    assert ArtifactStore.get_instance().get_all()["last_chart_spec"] is None


def test_the_last_result_fallback_keeps_the_provenance_of_the_displayed_rows(engine):
    """A chart that falls back to the last result carries its completeness."""
    store = ArtifactStore.get_instance()
    store.set_sql(
        "SELECT x, y FROM some_table",
        pd.DataFrame({"x": range(10), "y": range(10)}),
        result_meta={
            "returned_rows": 10,
            "total_rows": None,
            "truncated": True,
            "row_limit": 5000,
            "is_complete": False,
        },
    )
    message = generate_plotly_chart("line", "fallback", "table_that_does_not_exist", "x", "y")
    assert "INCOMPLETE" in message
    meta = store_meta(store)
    assert meta["truncated"] is True
    assert meta["total_rows"] is None


def test_a_chart_does_not_replace_the_provenance_of_the_displayed_rows(engine):
    """A later chart must not make a truncated row set look complete."""
    register_table(engine, "large_fixture", 5001)
    execute_duckdb_sql("SELECT * FROM large_fixture")
    register_table(engine, "small_fixture", 10)
    generate_plotly_chart("line", "small sample", "small_fixture", "x", "y")

    store = ArtifactStore.get_instance()
    assert store.displayed_result_meta()["truncated"] is True
    assert store.get_all()["last_result_meta"]["truncated"] is False
