"""Result completeness (TI-05).

Truncated intermediate data must never be reported as complete. The returned
row set, the agent-facing summary, the artifact store and the audit log all
have to state what was returned and what was withheld.
"""

import sqlite3

import pandas as pd

from core.metadata_store import SQLiteMetadataStore
from core.tools.artifact_store import ArtifactStore, describe_result_completeness
from core.tools.sql_tools import execute_duckdb_sql
from core.tools.stats_tools import calculate_distribution_stats
from core.tools.viz_tools import generate_plotly_chart


def test_large_result_reports_truncation(engine):
    engine.register_dataframe(pd.DataFrame({"x": range(5001)}), "large_fixture")
    result = engine.execute_sql_detailed("SELECT * FROM large_fixture")
    assert result.returned_rows == 5000
    assert result.truncated is True
    assert result.is_complete is False
    # The exact total stays unknown: it is never obtained by reading the whole
    # result, so a cut row set reports an honest unknown instead of a guess.
    assert result.total_rows is None
    assert result.total_known is False


def test_small_result_is_complete(engine):
    engine.register_dataframe(pd.DataFrame({"x": range(10)}), "small_fixture")
    result = engine.execute_sql_detailed("SELECT * FROM small_fixture")
    assert result.returned_rows == 10
    assert result.total_rows == 10
    assert result.truncated is False
    assert result.is_complete is True


def test_total_count_is_unknown_when_the_query_fails(engine):
    result = engine.execute_sql_detailed("SELECT * FROM table_that_does_not_exist")
    assert result.error is not None
    assert result.total_rows is None
    assert result.is_complete is False


def test_legacy_execute_sql_signature_is_unchanged(engine):
    engine.register_dataframe(pd.DataFrame({"x": range(3)}), "small_fixture")
    frame, error = engine.execute_sql("SELECT * FROM small_fixture")
    assert error is None
    assert len(frame) == 3


def test_sql_tool_message_states_the_incomplete_row_set(engine):
    engine.register_dataframe(pd.DataFrame({"x": range(5001)}), "large_fixture")
    message = execute_duckdb_sql("SELECT * FROM large_fixture")
    assert "more than 5,000 rows" in message
    assert "incomplete" in message.lower()
    assert "exact row count is unknown" in message


def test_sql_tool_message_states_a_complete_result(engine):
    engine.register_dataframe(pd.DataFrame({"x": range(10)}), "small_fixture")
    message = execute_duckdb_sql("SELECT * FROM small_fixture")
    assert "10 rows" in message
    assert "incomplete" not in message.lower()


def test_artifact_store_records_completeness_metadata(engine):
    engine.register_dataframe(pd.DataFrame({"x": range(5001)}), "large_fixture")
    execute_duckdb_sql("SELECT * FROM large_fixture")
    meta = ArtifactStore.get_instance().get_all()["last_result_meta"]
    assert meta["returned_rows"] == 5000
    assert meta["total_rows"] is None
    assert meta["truncated"] is True


def test_statistics_use_the_complete_column_not_the_truncated_preview(engine):
    values = list(range(5000)) + [100000] * 1000
    engine.register_dataframe(pd.DataFrame({"x": values}), "stats_fixture")
    message = calculate_distribution_stats("stats_fixture", "x")
    assert "| **Count** | 6,000 |" in message
    assert "| **Mean** | 18749.5833 |" in message


def test_audit_log_records_returned_and_total_rows(tmp_path):
    path = tmp_path / "audit.db"
    store = SQLiteMetadataStore(str(path))
    store.log_query_execution(
        "t_policies", "question", "SELECT 1", status="success",
        row_count=5001, returned_rows=5001, total_rows=5001, truncated=False)
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    row = connection.execute("SELECT * FROM query_history").fetchone()
    connection.close()
    assert row["returned_rows"] == 5001
    assert row["total_rows"] == 5001
    assert row["result_truncated"] == 0


def test_audit_log_records_an_unknown_total_as_null(tmp_path):
    """A cut result is audited with the total it does not have."""
    path = tmp_path / "audit.db"
    store = SQLiteMetadataStore(str(path))
    store.log_query_execution(
        "t_policies", "question", "SELECT 1", status="success",
        row_count=5000, returned_rows=5000, total_rows=None, truncated=True)
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    row = connection.execute("SELECT * FROM query_history").fetchone()
    connection.close()
    assert row["returned_rows"] == 5000
    assert row["total_rows"] is None
    assert row["result_truncated"] == 1


def test_audit_log_upgrades_an_existing_database(tmp_path):
    path = tmp_path / "legacy.db"
    connection = sqlite3.connect(str(path))
    connection.execute(
        "CREATE TABLE query_history (id INTEGER PRIMARY KEY AUTOINCREMENT, table_name TEXT,"
        " user_prompt TEXT NOT NULL, executed_sql TEXT, execution_status TEXT, row_count INTEGER,"
        " duration_ms REAL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
    connection.commit()
    connection.close()
    store = SQLiteMetadataStore(str(path))
    store.log_query_execution("t_policies", "question", "SELECT 1")
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    row = connection.execute("SELECT * FROM query_history").fetchone()
    connection.close()
    assert row["user_prompt"] == "question"
    assert row["total_rows"] is None


def test_statistics_do_not_mask_a_truncated_result(engine):
    """A statistics call after the SQL query must not hide the truncation."""
    engine.register_dataframe(pd.DataFrame({"x": range(5001)}), "large_fixture")
    execute_duckdb_sql("SELECT * FROM large_fixture")
    calculate_distribution_stats("large_fixture", "x")
    store = ArtifactStore.get_instance()
    assert store.get_all()["last_dataframe_meta"]["truncated"] is True
    assert store.displayed_result_meta()["truncated"] is True
    assert store.get_all()["last_result_meta"]["truncated"] is False


def test_chart_built_from_a_sample_reports_the_real_table_size(engine):
    """A chart that shows a sample must not claim to show the whole table."""
    engine.register_dataframe(pd.DataFrame({"x": range(5001), "y": range(5001)}), "large_fixture")
    message = generate_plotly_chart("line", "synthetic sample", "large_fixture", "x", "y")
    assert "INCOMPLETE" in message
    assert "5,001" in message


# --- the wording the user sees ------------------------------------------------

def test_a_complete_result_has_no_warning_text():
    assert describe_result_completeness({
        "returned_rows": 10, "total_rows": 10, "truncated": False, "row_limit": 5000,
    }) is None


def test_no_metadata_means_no_warning_text():
    assert describe_result_completeness(None) is None
    assert describe_result_completeness({}) is None


def test_the_warning_states_a_known_total():
    warning = describe_result_completeness({
        "returned_rows": 5000, "total_rows": 5001, "truncated": True, "row_limit": 5000,
    })
    assert "5,000 of 5,001 rows were returned" in warning
    assert "retrieval limit 5,000" in warning
    assert "incomplete" in warning.lower()


def test_the_warning_states_an_unknown_total_without_inventing_one():
    """The total can be unknown; the wording must survive that."""
    warning = describe_result_completeness({
        "returned_rows": 5000, "total_rows": None, "truncated": True, "row_limit": 5000,
    })
    assert "5,000 rows were returned" in warning
    assert "exact row count is unknown" in warning
    assert "of 5,001" not in warning
    assert "None" not in warning


def test_the_warning_omits_a_limit_that_is_not_known():
    warning = describe_result_completeness({
        "returned_rows": 10, "total_rows": None, "truncated": True, "row_limit": None,
    })
    assert "retrieval limit" not in warning
    assert "10 rows were returned" in warning

