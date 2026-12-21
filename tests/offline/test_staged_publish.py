"""The staged publish is atomic (TI-05).

The catalog is a separate store, so it cannot take part in the database
transaction. A publish that fails therefore has to put the catalog back the
way it was, and a publish that could not be undone has to stop the session
instead of writing a second dataset on top of an unknown state.
"""

import pandas as pd
import pytest

from core.db_engine import StagedPublishError
from core.metadata_store import SQLiteMetadataStore


class FailingCommit:
    """A connection whose COMMIT fails, to exercise the failure path."""

    def __init__(self, connection):
        self._connection = connection

    def __getattr__(self, name):
        return getattr(self._connection, name)

    def execute(self, query, *args, **kwargs):
        if str(query).strip().upper().startswith("COMMIT"):
            raise RuntimeError("synthetic commit failure")
        return self._connection.execute(query, *args, **kwargs)


class FailingCommitAndRollback:
    """A connection whose COMMIT and ROLLBACK both fail.

    The rollback failure is the dangerous one: the change cannot be undone,
    so the engine has to stop instead of publishing a second dataset.
    """

    def __init__(self, connection):
        self._connection = connection

    def __getattr__(self, name):
        return getattr(self._connection, name)

    def execute(self, query, *args, **kwargs):
        statement = str(query).strip().upper()
        if statement.startswith("COMMIT"):
            raise RuntimeError("synthetic commit failure")
        if statement.startswith("ROLLBACK"):
            raise RuntimeError("synthetic rollback failure")
        return self._connection.execute(query, *args, **kwargs)


def stage(engine, table_name, rows):
    """Registers a staged table the way the upload path does."""
    frame = pd.DataFrame({"x": rows})
    staging_name = f"{table_name}__staging_fixture"
    engine.register_dataframe(frame, staging_name, persist_metadata=False)
    return staging_name


def publish_live_dataset(engine, table_name, rows):
    """Publishes a dataset the way the upload path does."""
    staging_name = stage(engine, table_name, rows)
    catalog = SQLiteMetadataStore.get_instance()
    metadata = {
        "row_count": len(rows),
        "column_count": 1,
        "memory_mb": 0.0,
        "columns": ["x"],
        "schema": [],
    }
    catalog.save_dataset_metadata(table_name, f"{table_name}.csv", metadata)
    engine.publish_staged_table(staging_name, table_name, f"{table_name}.csv", metadata)
    return metadata


def test_a_publish_that_cannot_commit_puts_the_catalog_back(engine, monkeypatch):
    """A failed commit leaves the catalog on the dataset that is live."""
    publish_live_dataset(engine, "t_live", [1, 2, 3])
    catalog = SQLiteMetadataStore.get_instance()
    staging_name = stage(engine, "t_live", [9, 9, 9, 9])

    monkeypatch.setattr(engine, "_conn", FailingCommit(engine._conn))

    with pytest.raises(RuntimeError):
        engine.publish_staged_table(
            staging_name, "t_live", "t_live.csv", {"row_count": 4, "column_count": 1})

    row = catalog.get_dataset_metadata_row("t_live")
    assert row is not None, "the catalog entry of the live dataset was lost"
    assert row["row_count"] == 3, f"the catalog describes the failed upload: {row}"

    result = engine.execute_sql_detailed("SELECT x FROM t_live")
    assert result.frame["x"].tolist() == [1, 2, 3], "the live table changed"


def test_a_publish_that_cannot_be_undone_stops_the_session(engine, monkeypatch):
    """A rollback that fails is reported, and no second dataset is published."""
    publish_live_dataset(engine, "t_live", [1, 2, 3])
    staging_name = stage(engine, "t_live", [9, 9])
    second_staging = stage(engine, "t_other", [1])

    monkeypatch.setattr(engine, "_conn", FailingCommitAndRollback(engine._conn))

    with pytest.raises(StagedPublishError) as failure:
        engine.publish_staged_table(
            staging_name, "t_live", "t_live.csv", {"row_count": 2, "column_count": 1})
    assert "could not be undone" in str(failure.value)

    # The engine refuses a second publish instead of writing a dataset on top
    # of a state it does not know.
    with pytest.raises(StagedPublishError) as refusal:
        engine.publish_staged_table(
            second_staging, "t_other", "t_other.csv", {"row_count": 1, "column_count": 1})
    assert "cannot publish another dataset" in str(refusal.value)


def test_a_publish_that_cannot_commit_can_be_retried(engine, monkeypatch):
    """After a failed publish the engine still publishes a dataset."""
    publish_live_dataset(engine, "t_live", [1, 2, 3])
    staging_name = stage(engine, "t_live", [9, 9, 9, 9])

    monkeypatch.setattr(engine, "_conn", FailingCommit(engine._conn))
    with pytest.raises(RuntimeError):
        engine.publish_staged_table(
            staging_name, "t_live", "t_live.csv", {"row_count": 4, "column_count": 1})

    monkeypatch.undo()
    engine.discard_staged_table(staging_name)

    retry_staging = stage(engine, "t_live", [7, 7, 7, 7])
    engine.publish_staged_table(
        retry_staging, "t_live", "t_live.csv", {"row_count": 4, "column_count": 1})

    result = engine.execute_sql_detailed("SELECT x FROM t_live")
    assert result.frame["x"].tolist() == [7, 7, 7, 7]
    row = SQLiteMetadataStore.get_instance().get_dataset_metadata_row("t_live")
    assert row["row_count"] == 4, row
