"""Upload behaviour in the Streamlit layer (TI-05).

Driven through Streamlit's AppTest with synthetic files only. The checks
cover the user-visible failure modes: sanitized errors, no partially
registered dataset, content-identity replacement, and retry after a failure.

AppTest needs a local socket pair for its event loop, so the socket guard is
lifted for the duration of these tests. Every outbound HTTP call and every
AWS client construction is blocked while it is lifted, so no live service can
be reached from here.
"""

import boto3
import pytest
import pytest_socket
import requests
from streamlit.testing.v1 import AppTest

from pathlib import Path

APP_PATH = Path(__file__).resolve().parents[2] / "app.py"
VALID_CSV = b"policy_id,premium\nP001,10.25\nP002,20.50\n"
CHANGED_CSV = VALID_CSV + b"P003,30.00\n"
MALFORMED_CSV = b'policy_id,premium\nP001,"unterminated\n'


@pytest.fixture
def app(monkeypatch, tmp_path):
    """Builds an AppTest instance with isolated storage and no live calls."""
    import core.metadata_store as metadata_store
    import core.nomic_embeddings as nomic_embeddings
    from core.db_engine import DatabaseEngine
    from core.tools.artifact_store import ArtifactStore

    monkeypatch.setattr(metadata_store, "DATA_DIR", tmp_path)

    def forbidden(*args, **kwargs):
        raise RuntimeError("live service access is not allowed in the upload UI tests")

    def unavailable(self, *args, **kwargs):
        raise RuntimeError("synthetic embedding outage; no HTTP request")

    monkeypatch.setattr(nomic_embeddings.NomicEmbeddingsClient, "get_embeddings", unavailable)
    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    monkeypatch.setattr(boto3, "client", forbidden)
    monkeypatch.setattr(boto3.Session, "client", forbidden)

    pytest_socket.enable_socket()
    try:
        instance = AppTest.from_file(str(APP_PATH), default_timeout=120)
        instance.run()
        assert not instance.exception, instance.exception
        select_upload_option(instance)
        assert not instance.exception, instance.exception
        try:
            yield instance
        finally:
            instance.session_state["analysis_session"].close()
    finally:
        pytest_socket.disable_socket()


def select_sidebar_option(instance, label_fragment: str):
    """Switches the sidebar data source radio to the matching option."""
    radio = instance.sidebar.radio[0]
    target = next(option for option in radio.proto.options if label_fragment in option)
    radio.set_value(target).run()
    return instance


def select_upload_option(instance):
    """Switches the sidebar to the custom upload data source."""
    return select_sidebar_option(instance, "Upload Custom Data")


def upload(instance, filename: str, content: bytes):
    """Uploads a file through the sidebar uploader and re-runs the app."""
    instance.sidebar.file_uploader[0].set_value((filename, content, "text/csv")).run()
    return instance


def test_malformed_upload_shows_a_sanitized_error_and_keeps_the_active_dataset(app):
    upload(app, "policies.csv", MALFORMED_CSV)
    assert not app.exception, app.exception
    errors = [element.value for element in app.sidebar.error]
    assert errors, "the malformed upload was not reported to the user"
    assert "could not be parsed" in errors[0]
    assert "Traceback" not in errors[0]
    assert app.session_state["active_table"] == "retail_sales"


def test_valid_upload_replaces_the_active_dataset(app):
    upload(app, "policies.csv", VALID_CSV)
    assert not app.exception, app.exception
    assert app.session_state["active_table"] == "t_policies"
    metadata = app.session_state["table_metadata"]["t_policies"]
    assert metadata["row_count"] == 2


def test_unchanged_upload_is_not_reprocessed(app):
    upload(app, "policies.csv", VALID_CSV)
    upload(app, "policies.csv", VALID_CSV)
    assert not app.exception, app.exception
    messages = [element.value for element in app.sidebar.info]
    assert any("already loaded" in message for message in messages)


def test_changed_bytes_under_the_same_filename_replace_the_data(app):
    upload(app, "policies.csv", VALID_CSV)
    upload(app, "policies.csv", CHANGED_CSV)
    assert not app.exception, app.exception
    assert app.session_state["active_table"] == "t_policies"
    metadata = app.session_state["table_metadata"]["t_policies"]
    assert metadata["row_count"] == 3


def test_retry_after_a_failed_upload_succeeds(app):
    upload(app, "policies.csv", MALFORMED_CSV)
    upload(app, "policies.csv", VALID_CSV)
    assert not app.exception, app.exception
    assert app.session_state["active_table"] == "t_policies"
    metadata = app.session_state["table_metadata"]["t_policies"]
    assert metadata["row_count"] == 2


def test_empty_upload_is_reported_without_a_traceback(app):
    upload(app, "empty.csv", b"")
    assert not app.exception, app.exception
    errors = [element.value for element in app.sidebar.error]
    assert errors
    assert "empty" in errors[0].lower()
    assert "Traceback" not in errors[0]

def test_a_failed_registration_is_rolled_back_completely(app, monkeypatch):
    """A dataset that cannot be registered must leave nothing behind."""
    from core.semantic_index import SemanticValueIndex

    def explode(self, *args, **kwargs):
        raise RuntimeError("synthetic registration failure")

    monkeypatch.setattr(SemanticValueIndex, "build_index_from_dataframe", explode)
    upload(app, "policies.csv", VALID_CSV)
    assert not app.exception, app.exception

    errors = [element.value for element in app.sidebar.error]
    assert errors, "the failed registration was not reported to the user"
    assert "could not be registered" in errors[0]
    assert "Traceback" not in errors[0]
    assert "synthetic registration failure" not in errors[0]

    assert app.session_state["active_table"] == "retail_sales"
    assert "t_policies" not in app.session_state["db_engine"].get_all_tables()
    assert "t_policies" not in app.session_state["table_metadata"]


def test_the_upload_error_is_a_fixed_message_that_does_not_depend_on_the_name(app):
    """Whatever the file name is, the message is the same fixed message."""
    upload(app, "policy[1].csv", MALFORMED_CSV)
    assert not app.exception, app.exception
    errors = [element.value for element in app.sidebar.error]
    assert errors
    assert errors[0] == (
        "The uploaded CSV could not be parsed. "
        "Check that it has a header row and a consistent delimiter."
    )
    assert "[" not in errors[0]
    assert "Traceback" not in errors[0]


def test_the_app_warns_that_the_displayed_rows_are_incomplete(app, monkeypatch):
    """The interface states the incompleteness of the rows it shows."""
    import pandas as pd
    import streamlit as st

    from core.agents.supervisor import OrchestratorSupervisor
    from core.tools.artifact_store import ArtifactStore

    def fake_init(self, *args, **kwargs):
        return None

    def fake_analyze(self, prompt, table_name=None):
        store = ArtifactStore.get_instance()
        store.set_sql(
            "SELECT * FROM retail_sales",
            pd.DataFrame({"x": [1, 2, 3]}),
            result_meta={
                "returned_rows": 3,
                "total_rows": None,
                "truncated": True,
                "row_limit": 5000,
                "is_complete": False,
            },
        )
        return {
            "summary": "Three rows were returned.",
            "sql": "SELECT * FROM retail_sales",
            "dataframe": pd.DataFrame({"x": [1, 2, 3]}),
            "chart": None,
            "trace": [],
        }

    monkeypatch.setattr(OrchestratorSupervisor, "__init__", fake_init)
    monkeypatch.setattr(OrchestratorSupervisor, "analyze", fake_analyze)

    recorded = []
    original_warning = st.warning

    def recording_warning(message, *args, **kwargs):
        recorded.append(str(message))
        return original_warning(message, *args, **kwargs)

    monkeypatch.setattr(st, "warning", recording_warning)

    app.chat_input[0].set_value("show me the rows").run()
    assert not app.exception, app.exception

    assert recorded, "the interface did not warn about the incomplete row set"
    warning = recorded[0]
    assert "Partial result set" in warning
    assert "3 rows were returned" in warning
    assert "exact row count is unknown" in warning
    assert "None" not in warning


def test_upload_after_switching_back_to_the_benchmark_is_loaded_again(app):
    """An unchanged file must still load when it is not the active dataset."""
    upload(app, "policies.csv", VALID_CSV)
    assert app.session_state["active_table"] == "t_policies"
    select_sidebar_option(app, "Built-in Retail Benchmark")
    assert app.session_state["active_table"] == "retail_sales"

    select_sidebar_option(app, "Upload Custom Data")
    upload(app, "policies.csv", VALID_CSV)
    assert not app.exception, app.exception
    assert app.session_state["active_table"] == "t_policies"


# --- atomic publishing of a dataset ---------------------------------------


def staging_tables(app):
    """Returns the tables that a staged upload left behind."""
    return [
        name for name in app.session_state["db_engine"].get_all_tables()
        if "__staging_" in name
    ]


def test_a_failed_same_name_upload_keeps_the_previous_dataset(app, monkeypatch):
    """A failed replacement leaves the old rows of the same table intact."""
    from core.semantic_index import SemanticValueIndex
    upload(app, "policies.csv", VALID_CSV)
    assert not app.exception, app.exception
    assert app.session_state["active_table"] == "t_policies"
    fingerprint_before = app.session_state.get("dataset_fingerprint")
    index_before = app.session_state.get("semantic_index")

    def explode(self, *args, **kwargs):
        raise RuntimeError("synthetic index failure")

    monkeypatch.setattr(SemanticValueIndex, "build_index_from_dataframe", explode)
    upload(app, "policies.csv", CHANGED_CSV)
    assert not app.exception, app.exception

    errors = [element.value for element in app.sidebar.error]
    assert errors, "the failure was not reported"
    assert "could not be registered" in errors[0]

    engine = app.session_state["db_engine"]
    frame, error = engine.execute_sql("SELECT * FROM t_policies")
    assert error is None, f"the previous dataset is no longer queryable: {error}"
    assert len(frame) == 2, f"the old rows were destroyed ({len(frame)} rows left)"
    assert app.session_state["active_table"] == "t_policies"
    assert app.session_state.get("dataset_fingerprint") == fingerprint_before
    assert app.session_state.get("semantic_index") is index_before
    assert staging_tables(app) == []


def test_a_failed_upload_of_another_name_keeps_the_active_dataset(app, monkeypatch):
    """A failure while loading a second dataset leaves the first one active."""
    from core.semantic_index import SemanticValueIndex
    upload(app, "policies.csv", VALID_CSV)
    assert not app.exception, app.exception
    assert app.session_state["active_table"] == "t_policies"

    def explode(self, *args, **kwargs):
        raise RuntimeError("synthetic registration failure")

    monkeypatch.setattr(SemanticValueIndex, "build_index_from_dataframe", explode)
    upload(app, "other.csv", VALID_CSV)
    assert not app.exception, app.exception

    assert app.session_state["active_table"] == "t_policies"
    engine = app.session_state["db_engine"]
    frame, error = engine.execute_sql("SELECT * FROM t_policies")
    assert error is None
    assert len(frame) == 2
    assert staging_tables(app) == []


def test_a_failed_registration_keeps_the_previous_dataset(app, monkeypatch):
    """A failure while the table is registered changes nothing."""
    upload(app, "policies.csv", VALID_CSV)
    assert not app.exception, app.exception
    fingerprint_before = app.session_state.get("dataset_fingerprint")

    def explode(self, *args, **kwargs):
        raise RuntimeError("synthetic registration failure")

    monkeypatch.setattr(
        type(app.session_state["db_engine"]), "register_dataframe", explode)
    upload(app, "policies.csv", CHANGED_CSV)
    assert not app.exception, app.exception

    errors = [element.value for element in app.sidebar.error]
    assert errors
    engine = app.session_state["db_engine"]
    frame, error = engine.execute_sql("SELECT * FROM t_policies")
    assert error is None
    assert len(frame) == 2
    assert app.session_state.get("dataset_fingerprint") == fingerprint_before
    assert staging_tables(app) == []


def test_a_failed_metadata_write_keeps_the_previous_dataset(app, monkeypatch):
    """A metadata write that fails does not publish the new table."""
    from core.metadata_store import SQLiteMetadataStore
    upload(app, "policies.csv", VALID_CSV)
    assert not app.exception, app.exception
    fingerprint_before = app.session_state.get("dataset_fingerprint")

    def explode(self, *args, **kwargs):
        raise RuntimeError("synthetic metadata failure")

    monkeypatch.setattr(SQLiteMetadataStore, "save_dataset_metadata", explode)
    upload(app, "policies.csv", CHANGED_CSV)
    assert not app.exception, app.exception

    errors = [element.value for element in app.sidebar.error]
    assert errors
    engine = app.session_state["db_engine"]
    frame, error = engine.execute_sql("SELECT * FROM t_policies")
    assert error is None, f"the previous dataset is no longer queryable: {error}"
    assert len(frame) == 2, f"the old rows were destroyed ({len(frame)} rows left)"
    assert app.session_state.get("dataset_fingerprint") == fingerprint_before
    assert staging_tables(app) == []


def test_a_retry_after_a_failed_upload_succeeds(app, monkeypatch):
    """A failed upload does not block the next attempt."""
    from core.semantic_index import SemanticValueIndex
    def explode(self, *args, **kwargs):
        raise RuntimeError("synthetic index failure")

    monkeypatch.setattr(SemanticValueIndex, "build_index_from_dataframe", explode)
    upload(app, "policies.csv", VALID_CSV)
    assert not app.exception, app.exception
    assert [element.value for element in app.sidebar.error]

    monkeypatch.undo()
    upload(app, "policies.csv", CHANGED_CSV)
    assert not app.exception, app.exception
    assert app.session_state["active_table"] == "t_policies"
    metadata = app.session_state["table_metadata"]["t_policies"]
    assert metadata["row_count"] == 3
    assert staging_tables(app) == []


def test_a_successful_replacement_publishes_the_new_rows_and_the_fingerprint(app):
    """The published dataset is the new file, with its own fingerprint."""
    upload(app, "policies.csv", VALID_CSV)
    assert not app.exception, app.exception
    first_fingerprint = app.session_state.get("dataset_fingerprint")
    assert first_fingerprint

    upload(app, "policies.csv", CHANGED_CSV)
    assert not app.exception, app.exception
    assert app.session_state["active_table"] == "t_policies"
    metadata = app.session_state["table_metadata"]["t_policies"]
    assert metadata["row_count"] == 3
    assert app.session_state.get("dataset_fingerprint") != first_fingerprint
    engine = app.session_state["db_engine"]
    frame, error = engine.execute_sql("SELECT * FROM t_policies")
    assert error is None
    assert len(frame) == 3
    assert staging_tables(app) == []


def test_a_published_dataset_leaves_no_staging_table(app):
    """The staging table is renamed into place, not left behind."""
    upload(app, "policies.csv", VALID_CSV)
    assert not app.exception, app.exception
    tables = app.session_state["db_engine"].get_all_tables()
    assert "t_policies" in tables
    assert staging_tables(app) == []


def test_the_catalog_entry_follows_the_published_dataset(app):
    """The catalog describes the dataset that is actually published."""
    from core.metadata_store import SQLiteMetadataStore
    upload(app, "policies.csv", VALID_CSV)
    assert not app.exception, app.exception
    catalog = app.session_state["analysis_session"].catalog.list_datasets()
    published = [entry for entry in catalog if entry["table_name"] == "t_policies"]
    assert published, "the published dataset is not in the catalog"
    assert published[0]["row_count"] == 2
    assert not [
        entry for entry in catalog if "__staging_" in entry["table_name"]
    ], "a staged dataset was left in the catalog"


def test_the_uploaded_value_is_exact_in_the_interface(app):
    """The value the user sees after an upload is the value in the file.

    The file has a missing cell next to a large integer. The column has to
    stay an integer column all the way into the interface.
    """
    upload(app, "big.csv", b"policy_id,premium\nP001,9007199254740993\nP002,\n")
    assert not app.exception, app.exception
    assert app.session_state["active_table"] == "t_big"

    metadata = app.session_state["table_metadata"]["t_big"]
    premium = [column for column in metadata["schema"] if column["column_name"] == "premium"][0]
    assert premium["column_type"] == "BIGINT", premium
    assert metadata["row_count"] == 2

def test_end_data_session_clears_upload_and_catalog(app):
    upload(app, "policies.csv", VALID_CSV)
    old = app.session_state["analysis_session"]
    catalog = Path(old.catalog.db_path)
    assert catalog.exists()
    button = next(button for button in app.button if button.label == "End data session")
    button.click().run()

    assert not app.exception, app.exception
    assert old.closed and not catalog.exists()
    assert app.session_state["analysis_session"] is not old
    assert "t_policies" not in app.session_state["db_engine"].get_all_tables()
