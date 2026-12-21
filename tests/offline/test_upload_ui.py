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
    monkeypatch.setattr(DatabaseEngine, "_instance", None)
    monkeypatch.setattr(ArtifactStore, "_instance", None)

    pytest_socket.enable_socket()
    try:
        instance = AppTest.from_file(str(APP_PATH), default_timeout=120)
        instance.run()
        assert not instance.exception, instance.exception
        select_upload_option(instance)
        assert not instance.exception, instance.exception
        yield instance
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
