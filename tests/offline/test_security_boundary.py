"""Synthetic acceptance tests for analytical execution and scope ownership."""

from contextvars import copy_context
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event

import duckdb
import pandas as pd
import pytest

from core.agents.semantic_agent import get_semantic_index
from core.agents.supervisor import OrchestratorSupervisor, model_context
from core.db_engine import DatabaseEngine
from core.metadata_store import SQLiteMetadataStore
from core.session import AnalysisSession, current_session
from core.tools.artifact_store import ArtifactStore
from core.tools.profiling_tools import get_column_cardinality_and_stats, get_missing_values_report
from core.tools.sql_tools import execute_duckdb_sql, inspect_table_schema, preview_table_data
from core.tools.stats_tools import calculate_distribution_stats, calculate_growth_metrics
from core.tools.viz_tools import generate_plotly_chart


def test_positive_routes_use_approved_catalog(engine):
    engine.register_dataframe(pd.DataFrame({"value": [3, 7], "period": [1, 2]}), "sample")
    result = engine.execute_sql_detailed(
        "WITH picked AS (SELECT value FROM sample WHERE value >= ?) SELECT sum(value) AS total FROM picked",
        parameters=[4],
    )
    assert result.error is None
    assert result.frame.loc[0, "total"] == 7
    assert "Successfully" in execute_duckdb_sql("SELECT sum(value) FROM sample")
    assert "period" in inspect_table_schema("sample")
    assert "7" in preview_table_data("sample")
    assert "Total Rows: 2" in get_missing_values_report("sample")
    assert "Distinct Count:" in get_column_cardinality_and_stats("sample", "value")
    assert "| **Count** | 2 |" in calculate_distribution_stats("sample", "value")
    assert "growth_pct" in calculate_growth_metrics("sample", "period", "value")
    assert "Generated" in generate_plotly_chart("line", "test", "sample", "period", "value")


@pytest.mark.parametrize("query", [
    "CREATE TABLE forbidden_fixture (x INT)",
    "DELETE FROM sample",
    "SELECT 1; SELECT 2",
    "PRAGMA version",
    "SELECT * FROM unapproved_fixture",
    "SELECT sum(value) FROM sample WHERE value IN (SELECT value FROM unapproved_fixture)",
    "SELECT current_schema()",
    "SELECT FROM",
])
def test_refuses_out_of_policy_queries_without_database_changes(engine, query):
    engine.register_dataframe(pd.DataFrame({"value": [1, 2]}), "sample")
    result = engine.execute_sql_detailed(query)
    assert result.frame is None and result.error
    assert engine.get_all_tables() == ["sample"]
    assert engine._conn.execute("SHOW TABLES").fetchall() == [("sample",)]
    assert engine.execute_sql("SELECT value FROM sample ORDER BY value")[0]["value"].tolist() == [1, 2]


def test_connection_restricts_external_access_and_read_transaction_is_independent(engine):
    settings = engine._conn.execute(
        "SELECT current_setting('enable_external_access'), current_setting('autoload_known_extensions'), "
        "current_setting('autoinstall_known_extensions'), current_setting('lock_configuration'), "
        "current_setting('python_enable_replacements')").fetchone()
    assert settings == (False, False, False, True, False)
    with engine._analytical_read("SELECT 1", 5):
        with pytest.raises(duckdb.Error):
            engine._conn.execute("CREATE TABLE read_only_fixture (x INT)")
    assert engine._conn.execute("SHOW TABLES").fetchall() == []


def test_quoted_identifiers_remain_single_identifiers(engine):
    table, column = 'Quarter "one"', 'Value "gross"'
    engine.register_dataframe(pd.DataFrame({column: [7]}), table)
    actual_column = engine.get_table_schema(table)[0]["column_name"]
    assert engine.get_sample_rows(table).iloc[0, 0] == 7
    assert "Total Rows: 1" in get_missing_values_report(table)
    assert "Distinct Count:" in get_column_cardinality_and_stats(table, actual_column)
    assert "| **Count** | 1 |" in calculate_distribution_stats(table, actual_column)
    assert engine.get_sample_rows('Quarter "one".extra').empty


def test_staged_catalog_is_hidden_from_tool_routes(engine):
    engine.register_dataframe(pd.DataFrame({"value": [8]}), "hidden_stage", persist_metadata=False)
    assert engine.get_table_schema("hidden_stage") == []
    assert engine.get_sample_rows("hidden_stage").empty
    assert engine.execute_sql("SELECT * FROM hidden_stage")[1]
    engine.discard_staged_table("hidden_stage")
    assert engine._conn.execute("SHOW TABLES").fetchall() == []


def test_session_scope_fails_closed():
    for getter in (DatabaseEngine.get_instance, ArtifactStore.get_instance,
                   SQLiteMetadataStore.get_instance, get_semantic_index, model_context):
        with pytest.raises(RuntimeError, match="active"):
            getter()


def test_two_sessions_scope_every_store_and_propagate_to_worker_threads(monkeypatch):
    barrier = Barrier(2)
    monkeypatch.setattr(OrchestratorSupervisor, "_build_agent", lambda self, model: None)

    def run(session, value):
        with session.activate():
            DatabaseEngine.get_instance().register_dataframe(
                pd.DataFrame({"value": [value]}), "shared_name")
            SQLiteMetadataStore.get_instance().log_query_execution(
                "shared_name", str(value), None, "success", 1, 0)
            session.semantic_index = object()
            barrier.wait(timeout=10)
            supervisor = OrchestratorSupervisor(model_config={"sql": str(value)})

            def fake_model(_):
                assert model_context()[1]["sql"] == str(value)
                assert get_semantic_index() is session.semantic_index

                with ThreadPoolExecutor(max_workers=1) as tool_workers:
                    return tool_workers.submit(
                        copy_context().run, execute_duckdb_sql, "SELECT value FROM shared_name"
                    ).result(timeout=5)

            supervisor.agent = fake_model
            result = supervisor.analyze("synthetic question", "shared_name")
            assert result["dataframe"].iloc[0, 0] == value
            assert ArtifactStore.get_instance() is session.artifacts
            assert current_session() is session
            assert SQLiteMetadataStore.get_instance().get_dataset_metadata_row("shared_name")
            with pytest.raises(RuntimeError, match="model context"):
                model_context()
            return Path(session.catalog.db_path)

    first, second = AnalysisSession(), AnalysisSession()
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            left = workers.submit(run, first, 11)
            right = workers.submit(run, second, 22)
            left_path, right_path = left.result(timeout=15), right.result(timeout=15)
        assert left_path != right_path
        with first.activate():
            assert DatabaseEngine.get_instance().get_sample_rows("shared_name").iloc[0, 0] == 11
        with second.activate():
            assert DatabaseEngine.get_instance().get_sample_rows("shared_name").iloc[0, 0] == 22
    finally:
        first.close()
        second.close()
    assert not left_path.exists() and not right_path.exists()
    assert first.artifacts.get_all()["last_dataframe"] is None
    with pytest.raises(RuntimeError, match="closed"):
        with first.activate():
            pytest.fail("A closed session was activated.")


def test_deadline_interrupts_current_operation_and_releases_slot(engine, monkeypatch):
    interrupted = Event()
    entered_fetch = Event()
    native = engine._conn
    original = engine._read_bounded

    class ObservedConnection:
        def interrupt(self):
            native.interrupt()
            interrupted.set()

        def __getattr__(self, name):
            return getattr(native, name)

    def wait_for_cancellation(query, limit):
        entered_fetch.set()
        assert interrupted.wait(2), "the deadline failed to interrupt the connection"
        return original(query, limit)

    with monkeypatch.context() as changes:
        changes.setattr(engine, "_conn", ObservedConnection())
        changes.setattr(engine, "_read_bounded", wait_for_cancellation)
        result = engine.execute_sql_detailed("SELECT 1", timeout_s=0.2)

    assert entered_fetch.is_set() and interrupted.is_set()
    assert "deadline" in result.error
    assert engine.execute_sql_detailed("SELECT 1").error is None


def test_file_operations_are_refused_before_contacting_the_filesystem(engine, tmp_path):
    engine.register_dataframe(pd.DataFrame({"value": [1]}), "sample")
    source = tmp_path / "synthetic.csv"
    source.write_text("value\n9\n", encoding="utf-8")
    destination = tmp_path / "output.csv"
    source_sql = source.as_posix().replace("'", "''")
    destination_sql = destination.as_posix().replace("'", "''")
    assert engine.execute_sql(f"SELECT * FROM read_csv_auto('{source_sql}')")[1]
    assert engine.execute_sql(f"COPY sample TO '{destination_sql}'")[1]
    with pytest.raises(duckdb.Error, match="disabled"):
        engine._conn.execute("SELECT * FROM read_csv_auto(?)", [str(source)])
    assert source.read_text(encoding="utf-8") == "value\n9\n"
    assert not destination.exists()


def test_staged_cleanup_cannot_remove_a_published_dataset(engine):
    engine.register_dataframe(pd.DataFrame({"value": [1]}), "live")
    engine.discard_staged_table("live")
    assert engine.get_sample_rows("live").iloc[0, 0] == 1


def test_model_scope_is_tied_to_request_owner(monkeypatch):
    monkeypatch.setattr(OrchestratorSupervisor, "_build_agent", lambda self, model: None)
    other = AnalysisSession()
    try:
        with AnalysisSession() as owner:
            supervisor = OrchestratorSupervisor(model_config={"sql": "synthetic"})

            def fake_model(_):
                with pytest.raises(RuntimeError, match="already running"):
                    supervisor.analyze("overlapping request", "fixture")
                with other.activate(), pytest.raises(RuntimeError, match="model context"):
                    model_context()
                assert model_context()[1]["sql"] == "synthetic"
                return "synthetic"

            supervisor.agent = fake_model
            assert supervisor.analyze("one request", "fixture")["summary"] == "synthetic"
    finally:
        other.close()
