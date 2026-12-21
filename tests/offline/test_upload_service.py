"""Upload validation, sanitized errors, and content-identity replacement (TI-05).

Synthetic fixtures only. Every rejection must be actionable and free of
tracebacks, file content, or environment values.
"""

from io import BytesIO
import os
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from core.upload_service import (
    MAX_UPLOAD_BYTES,
    SUPPORTED_EXTENSIONS,
    UploadRejected,
    content_fingerprint,
    decide_upload,
    extension_of,
    parse_upload,
    sanitize_display_name,
    table_name_for,
)


def csv_bytes(text: str, encoding: str = "utf-8") -> bytes:
    return text.encode(encoding)


def xlsx_bytes(frame: pd.DataFrame) -> bytes:
    buffer = BytesIO()
    frame.to_excel(buffer, index=False)
    return buffer.getvalue()


VALID_CSV = "policy_id,premium\nP001,10.25\nP002,20.50\n"


# --- accepted inputs ---------------------------------------------------------

def test_valid_csv_is_parsed():
    decision = decide_upload("policies.csv", csv_bytes(VALID_CSV), None)
    assert decision.action == "load"
    assert list(decision.frame.columns) == ["policy_id", "premium"]
    assert len(decision.frame) == 2


def test_csv_with_byte_order_mark_is_parsed():
    decision = decide_upload("policies.csv", csv_bytes("\ufeff" + VALID_CSV), None)
    assert decision.action == "load"
    assert list(decision.frame.columns) == ["policy_id", "premium"]


def test_xlsx_is_parsed():
    frame = pd.DataFrame({"policy_id": ["P001"], "premium": [10.25]})
    decision = decide_upload("policies.xlsx", xlsx_bytes(frame), None)
    assert decision.action == "load"
    assert decision.frame.loc[0, "premium"] == 10.25


def test_supported_extensions_are_declared():
    assert set(SUPPORTED_EXTENSIONS) == {".csv", ".xlsx", ".xls"}


# --- rejected inputs ---------------------------------------------------------

def test_unsupported_extension_is_rejected():
    with pytest.raises(UploadRejected) as error:
        decide_upload("notes.txt", b"plain text", None)
    assert error.value.code == "unsupported_type"
    assert ".csv" in error.value.message


def test_empty_file_is_rejected():
    with pytest.raises(UploadRejected) as error:
        decide_upload("empty.csv", b"", None)
    assert error.value.code == "empty_file"


def test_oversized_file_is_rejected_at_the_15mb_limit():
    payload = b"a" * (MAX_UPLOAD_BYTES + 1)
    with pytest.raises(UploadRejected) as error:
        decide_upload("big.csv", payload, None)
    assert error.value.code == "too_large"
    assert "15 MB" in error.value.message


def test_file_at_the_size_limit_is_accepted():
    payload = b"col\n" + b"x" * (MAX_UPLOAD_BYTES - 4)
    assert len(payload) == MAX_UPLOAD_BYTES
    decision = decide_upload("big.csv", payload, None)
    assert decision.action == "load"


def test_malformed_csv_is_rejected():
    with pytest.raises(UploadRejected) as error:
        decide_upload("broken.csv", csv_bytes('policy_id,premium\nP001,"unterminated\n'), None)
    assert error.value.code == "malformed_csv"


def test_non_utf8_csv_is_rejected():
    with pytest.raises(UploadRejected) as error:
        decide_upload("latin.csv", csv_bytes("policy_id;prénom\nP001;René\n", encoding="latin-1"), None)
    assert error.value.code == "invalid_encoding"


def test_header_only_csv_is_rejected():
    with pytest.raises(UploadRejected) as error:
        decide_upload("header.csv", csv_bytes("policy_id,premium\n"), None)
    assert error.value.code == "empty_table"


def test_missing_xls_dependency_is_reported_actionably(monkeypatch):
    def explode(*args, **kwargs):
        raise ImportError("Missing optional dependency 'xlrd'. Please use xlrd >= 2.0.1 for xls Excel files")

    monkeypatch.setattr(pd, "read_excel", explode)
    with pytest.raises(UploadRejected) as error:
        decide_upload("legacy.xls", b"not-a-real-workbook", None)
    assert error.value.code == "missing_xls_dependency"
    assert "xlrd" in error.value.message


def test_unreadable_workbook_is_rejected(monkeypatch):
    def explode(*args, **kwargs):
        raise ValueError("cannot read workbook: unexpected payload")

    monkeypatch.setattr(pd, "read_excel", explode)
    with pytest.raises(UploadRejected) as error:
        decide_upload("broken.xlsx", b"not-a-real-workbook", None)
    assert error.value.code == "malformed_excel"


def test_rejection_message_never_leaks_traceback_or_file_content():
    secret_marker = "CONFIDENTIAL-CUSTOMER-ROW"
    payload = csv_bytes('policy_id,premium\nP001,"' + secret_marker + '\n')
    with pytest.raises(UploadRejected) as error:
        decide_upload("leaky.csv", payload, None)
    message = error.value.message
    assert "Traceback" not in message
    assert secret_marker not in message
    assert 'File "' not in message


# --- content identity --------------------------------------------------------

def test_fingerprint_is_stable_for_identical_bytes():
    assert content_fingerprint(csv_bytes(VALID_CSV)) == content_fingerprint(csv_bytes(VALID_CSV))


def test_fingerprint_changes_when_bytes_change():
    assert content_fingerprint(csv_bytes(VALID_CSV)) != content_fingerprint(csv_bytes(VALID_CSV + "P003,1.0\n"))


def test_unchanged_content_is_not_reprocessed():
    payload = csv_bytes(VALID_CSV)
    fingerprint = content_fingerprint(payload)
    decision = decide_upload("policies.csv", payload, fingerprint)
    assert decision.action == "skip_unchanged"
    assert decision.frame is None


def test_changed_bytes_under_the_same_filename_are_reloaded():
    original = csv_bytes(VALID_CSV)
    changed = csv_bytes(VALID_CSV + "P003,30.00\n")
    decision = decide_upload("policies.csv", changed, content_fingerprint(original))
    assert decision.action == "load"
    assert decision.table_name == table_name_for("policies.csv")
    assert len(decision.frame) == 3


def test_retry_after_a_failed_upload_succeeds():
    broken = csv_bytes('policy_id,premium\nP001,"unterminated\n')
    with pytest.raises(UploadRejected):
        decide_upload("policies.csv", broken, None)
    decision = decide_upload("policies.csv", csv_bytes(VALID_CSV), None)
    assert decision.action == "load"
    assert len(decision.frame) == 2


def test_table_name_is_stable_and_filesystem_safe():
    assert table_name_for("Retail Sales Q1.csv") == table_name_for("retail sales q1.csv")
    name = table_name_for("Retail Sales Q1.csv")
    assert name.startswith("t_")
    assert all(character.isalnum() or character == "_" for character in name)


def test_extension_is_read_case_insensitively():
    assert extension_of("Policies.CSV") == ".csv"
    assert extension_of("archive.tar.gz") == ".gz"


# --- output safety -----------------------------------------------------------

def test_display_name_neutralizes_markup_and_scripts():
    name = sanitize_display_name("<script>alert('x')</script> **bold** `code`")
    assert "<script>" not in name
    assert "&lt;script&gt;" in name
    assert "**" not in name
    assert "`" not in name


def test_display_name_strips_control_characters_and_bounds_length():
    name = sanitize_display_name("data\x00\n\t" + "a" * 500)
    assert "\x00" not in name
    assert "\n" not in name
    assert len(name) <= 120

def test_upload_module_import_constructs_no_clients():
    """The upload module must not build service clients at import time."""
    root = Path(__file__).resolve().parents[2]
    code = """
import importlib
import boto3, requests, pytest_socket
pytest_socket.disable_socket()
def forbidden(*args, **kwargs):
    raise RuntimeError("IMPORT_GUARD_FORBIDDEN_CLIENT")
boto3.client = forbidden
boto3.Session.client = forbidden
requests.sessions.Session.request = forbidden
importlib.import_module("core.upload_service")
"""
    environment = os.environ.copy()
    environment.update(PYTHON_DOTENV_DISABLED="1", AWS_EC2_METADATA_DISABLED="true")
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=root, env=environment,
        capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr

def test_rejection_message_does_not_leak_markup_through_the_extension():
    """A crafted file name must not inject markup into the rejection message."""
    hostile = "report.png]\n\n# Injected heading\n[link](evil"
    with pytest.raises(UploadRejected) as error:
        decide_upload(hostile, b"payload", None)
    message = error.value.message
    assert "<" not in message
    assert "]" not in message
    assert "\n" not in message
    assert "#" not in message
    assert "[link]" not in message


def test_a_column_with_a_missing_cell_stays_an_integer_column():
    """A gapped integer column is parsed as an integer, not as a float.

    A float column would already have lost the last digit of 9007199254740993
    before the database ever saw the value.
    """
    frame = parse_upload(
        "policies.csv",
        b"policy_id,premium\nP001,9007199254740993\nP002,\n")
    assert frame["premium"].dtype == "Int64"
    assert int(frame["premium"].iloc[0]) == 9007199254740993


def test_an_uploaded_big_int_keeps_its_value_in_the_database(engine):
    """The uploaded value reaches the database unchanged."""
    from core.tools.sql_tools import execute_duckdb_sql

    frame = parse_upload(
        "policies.csv",
        b"policy_id,premium\nP001,9007199254740993\nP002,\n")
    engine.register_dataframe(frame, "uploaded_policies")

    schema = engine.get_table_schema("uploaded_policies")
    premium = [column for column in schema if column["column_name"] == "premium"][0]
    assert premium["column_type"] == "BIGINT", premium

    result = engine.execute_sql_detailed("SELECT premium FROM uploaded_policies")
    assert int(result.frame["premium"].iloc[0]) == 9007199254740993

    message = execute_duckdb_sql("SELECT premium FROM uploaded_policies")
    assert "9007199254740993" in message, message
