import sqlite3
import json
from contextlib import closing
from pathlib import Path
from typing import Dict, Any, List, Optional
from config import DATA_DIR, logger

class SQLiteMetadataStore:
    """
    Dedicated SQLite storage engine for persisting table metadata, dataset catalogs,
    and query execution history. DuckDB remains the primary in-memory analytical engine.
    """

    def __init__(self, db_path: Optional[str] = None):
        if db_path is None:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            self.db_path = str(DATA_DIR / "metadata.db")
        else:
            self.db_path = db_path
            
        self._init_db()
        logger.info(f"Initialized SQLiteMetadataStore at '{self.db_path}'")

    @classmethod
    def get_instance(cls) -> "SQLiteMetadataStore":
        from core.session import current_session

        return current_session().catalog

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        """Creates the metadata catalog tables if they do not exist."""
        with closing(self._get_connection()) as conn, conn:
            cursor = conn.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS dataset_catalog (
                    table_name TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    row_count INTEGER,
                    column_count INTEGER,
                    memory_mb REAL,
                    columns_json TEXT,
                    schema_json TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS query_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    table_name TEXT,
                    user_prompt TEXT NOT NULL,
                    executed_sql TEXT,
                    execution_status TEXT,
                    row_count INTEGER,
                    duration_ms REAL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            self._ensure_query_history_columns(cursor)
            conn.commit()

    def _ensure_query_history_columns(self, cursor) -> None:
        """Adds the result-completeness columns to an existing query history table.

        The migration is additive only: existing databases keep their rows and
        their original columns.
        """
        existing = {row[1] for row in cursor.execute("PRAGMA table_info(query_history)").fetchall()}
        for column, definition in (
            ("returned_rows", "returned_rows INTEGER"),
            ("total_rows", "total_rows INTEGER"),
            ("result_truncated", "result_truncated INTEGER"),
        ):
            if column not in existing:
                cursor.execute(f"ALTER TABLE query_history ADD COLUMN {definition}")

    def save_dataset_metadata(self, table_name: str, display_name: str, meta: Dict[str, Any],
                               strict: bool = False):
        """Persists or updates dataset metadata in SQLite.

        ``strict`` re-raises a failed write instead of logging it. The
        publish of a dataset needs that: a metadata write that did not happen
        must not be reported as a success.
        """
        try:
            with closing(self._get_connection()) as conn, conn:
                cursor = conn.cursor()
                cursor.execute("""
                    INSERT OR REPLACE INTO dataset_catalog 
                    (table_name, display_name, row_count, column_count, memory_mb, columns_json, schema_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """, (
                    table_name,
                    display_name,
                    meta.get("row_count", 0),
                    meta.get("column_count", 0),
                    meta.get("memory_mb", 0.0),
                    json.dumps(meta.get("columns", [])),
                    json.dumps(meta.get("schema", {}))
                ))
                conn.commit()
        except Exception as e:
            logger.error(f"Failed to save metadata in SQLite for table '{table_name}': {e}")
            if strict:
                raise

    def delete_dataset_metadata(self, table_name: str):
        """Removes the catalog entry of a table that is not published."""
        try:
            with closing(self._get_connection()) as conn, conn:
                cursor = conn.cursor()
                cursor.execute("DELETE FROM dataset_catalog WHERE table_name = ?", (table_name,))
                conn.commit()
        except Exception as e:
            logger.error(f"Failed to delete metadata in SQLite for table '{table_name}': {e}")

    def get_dataset_metadata_row(self, table_name: str) -> Optional[Dict[str, Any]]:
        """Returns the raw catalog row of a table.

        The row is captured before a publish writes it, so a failed publish
        can put the previous entry back exactly as it was.
        """
        try:
            with closing(self._get_connection()) as conn, conn:
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM dataset_catalog WHERE table_name = ?", (table_name,))
                row = cursor.fetchone()
                return dict(row) if row else None
        except Exception as e:
            logger.error(f"Failed to read the catalog row for '{table_name}': {e}")
            return None

    def restore_dataset_metadata_row(self, table_name: str,
                                     row: Optional[Dict[str, Any]]) -> None:
        """Restores a catalog entry after a failed publish.

        A row restores the previous entry exactly. Without a row the entry is
        removed, because there was no published dataset under that name
        before the failed publish.
        """
        try:
            with closing(self._get_connection()) as conn, conn:
                cursor = conn.cursor()
                if row is None:
                    cursor.execute(
                        "DELETE FROM dataset_catalog WHERE table_name = ?", (table_name,))
                else:
                    cursor.execute("""
                        INSERT OR REPLACE INTO dataset_catalog
                        (table_name, display_name, row_count, column_count, memory_mb,
                         columns_json, schema_json, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    """, (
                        row.get("table_name", table_name),
                        row.get("display_name"),
                        row.get("row_count"),
                        row.get("column_count"),
                        row.get("memory_mb"),
                        row.get("columns_json"),
                        row.get("schema_json"),
                        row.get("created_at"),
                    ))
                conn.commit()
        except Exception as e:
            logger.error(f"Failed to restore the catalog row for '{table_name}': {e}")

    def log_query_execution(
        self,
        table_name: str,
        user_prompt: str,
        executed_sql: Optional[str] = None,
        status: str = "success",
        row_count: int = 0,
        duration_ms: float = 0.0,
        returned_rows: Optional[int] = None,
        total_rows: Optional[int] = None,
        truncated: bool = False
    ):
        """Logs a query execution record into SQLite query history.

        ``returned_rows`` is the number of rows the caller actually received,
        ``total_rows`` the exact number the query produced when that is known,
        and ``truncated`` marks a partially returned result set.
        """
        try:
            with closing(self._get_connection()) as conn, conn:
                cursor = conn.cursor()
                cursor.execute("""
                    INSERT INTO query_history (table_name, user_prompt, executed_sql, execution_status, row_count, duration_ms, returned_rows, total_rows, result_truncated)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    table_name,
                    user_prompt,
                    executed_sql,
                    status,
                    row_count,
                    duration_ms,
                    returned_rows if returned_rows is not None else row_count,
                    total_rows,
                    1 if truncated else 0,
                ))
                conn.commit()
        except Exception as e:
            logger.error(f"Failed to log query history in SQLite: {e}")

    def get_dataset_metadata(self, table_name: str) -> Optional[Dict[str, Any]]:
        """Retrieves stored dataset metadata from SQLite."""
        try:
            with closing(self._get_connection()) as conn, conn:
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM dataset_catalog WHERE table_name = ?", (table_name,))
                row = cursor.fetchone()
                if row:
                    return {
                        "table_name": row["table_name"],
                        "display_name": row["display_name"],
                        "row_count": row["row_count"],
                        "column_count": row["column_count"],
                        "memory_mb": row["memory_mb"],
                        "columns": json.loads(row["columns_json"]) if row["columns_json"] else [],
                        "schema": json.loads(row["schema_json"]) if row["schema_json"] else {},
                        "created_at": row["created_at"]
                    }
        except Exception as e:
            logger.error(f"Failed to retrieve metadata from SQLite: {e}")
        return None

    def list_datasets(self) -> List[Dict[str, Any]]:
        """Returns all registered datasets in SQLite catalog."""
        try:
            with closing(self._get_connection()) as conn, conn:
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM dataset_catalog ORDER BY created_at DESC")
                return [dict(row) for row in cursor.fetchall()]
        except Exception as e:
            logger.error(f"Failed to list datasets from SQLite: {e}")
            return []
