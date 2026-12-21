"""Upload review: replacement, rollback, and sanitized output (TI-05).

The checks here cover the four situations the upload path has to survive:
the same file name with different content, a format that cannot be used, a
parse that fails halfway through, and a file name that tries to smuggle
markup into a message.
"""

import pandas as pd
import pytest

from core.upload_service import (
    UploadRejected,
    content_fingerprint,
    decide_upload,
    sanitize_display_name,
)

VALID_CSV = b"policy_id,premium\nP001,10.25\nP002,20.50\n"
REPLACED_CSV = VALID_CSV + b"P003,30.00\n"
MALFORMED_CSV = b'policy_id,premium\nP001,"unterminated\n'


def test_the_same_name_with_new_content_replaces_the_rows_under_one_table(engine):
    """A second upload under the same name replaces the first one."""
    first = decide_upload("policies.csv", VALID_CSV, None)
    engine.register_dataframe(first.frame, first.table_name)

    second = decide_upload("policies.csv", REPLACED_CSV, None)
    engine.register_dataframe(second.frame, second.table_name)

    assert engine.get_all_tables() == [first.table_name]
    frame, error = engine.execute_sql(f"SELECT * FROM {first.table_name}")
    assert error is None
    assert len(frame) == 3


def test_the_same_name_with_the_same_content_is_not_reprocessed(engine):
    """Identical bytes are skipped instead of being loaded a second time."""
    fingerprint = content_fingerprint(VALID_CSV)
    decision = decide_upload("policies.csv", VALID_CSV, fingerprint)
    assert decision.action == "skip_unchanged"
    assert decision.frame is None
    assert engine.get_all_tables() == []


def test_an_unsupported_format_creates_no_table(engine):
    """A rejected format never reaches the database."""
    with pytest.raises(UploadRejected) as error:
        decide_upload("notes.txt", b"policy_id,premium\nP001,10.25\n", None)
    assert error.value.code == "unsupported_type"
    assert engine.get_all_tables() == []


def test_a_failed_parse_rolls_back_and_leaves_the_previous_dataset_intact(engine):
    """A rejected file must not disturb the dataset that is already loaded."""
    decision = decide_upload("policies.csv", VALID_CSV, None)
    engine.register_dataframe(decision.frame, decision.table_name)

    with pytest.raises(UploadRejected):
        decide_upload("policies.csv", MALFORMED_CSV, None)

    frame, error = engine.execute_sql(f"SELECT * FROM {decision.table_name}")
    assert error is None
    assert len(frame) == 2
    assert frame["premium"].tolist() == [10.25, 20.50]


def test_a_rejected_file_does_not_register_a_table(engine):
    """The table name of a rejected upload is never created."""
    with pytest.raises(UploadRejected):
        decide_upload("policies.csv", MALFORMED_CSV, None)
    assert "t_policies" not in engine.get_all_tables()


def test_a_hostile_file_name_cannot_smuggle_markup_into_a_rejection(engine):
    """The rejection message carries no markup and no newline."""
    hostile = "report.png]\n\n# Injected heading\n[link](evil"
    with pytest.raises(UploadRejected) as error:
        decide_upload(hostile, b"payload", None)
    message = error.value.message
    assert "#" not in message
    assert "[" not in message
    assert "]" not in message
    assert "\n" not in message
    assert "Traceback" not in message


def test_the_display_name_of_a_hostile_file_name_is_inert():
    """The stored display name cannot carry markup into the user interface."""
    name = sanitize_display_name("<img src=x onerror=alert(1)>.csv")
    assert "<" not in name
    assert ">" not in name
    assert "&lt;" in name


def test_the_rejected_content_never_reaches_a_message(engine):
    """A row value from the rejected file is not echoed back to the user."""
    secret = "CONFIDENTIAL-CUSTOMER-ROW"
    with pytest.raises(UploadRejected) as error:
        decide_upload("leaky.csv", b'policy_id,premium\nP001,"' + secret.encode() + b"\n", None)
    assert secret not in error.value.message


def test_an_empty_upload_is_rejected_before_any_work_happens(engine):
    """An empty file is rejected without touching the database."""
    with pytest.raises(UploadRejected) as error:
        decide_upload("empty.csv", b"", None)
    assert error.value.code == "empty_file"
    assert engine.get_all_tables() == []


def test_an_uploaded_frame_keeps_its_columns_and_rows(engine):
    """The loaded dataset is the file that was uploaded."""
    decision = decide_upload("policies.csv", VALID_CSV, None)
    assert decision.action == "load"
    assert list(decision.frame.columns) == ["policy_id", "premium"]
    assert len(decision.frame) == 2
    engine.register_dataframe(decision.frame, decision.table_name)
    frame, error = engine.execute_sql(f"SELECT * FROM {decision.table_name}")
    assert error is None
    assert isinstance(frame, pd.DataFrame)
    assert list(frame.columns) == ["policy_id", "premium"]
