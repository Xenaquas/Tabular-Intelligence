import duckdb
import threading
import pandas as pd
from dataclasses import dataclass
from typing import Dict, Any, List, Optional, Tuple
from config import logger


@dataclass(frozen=True)
class QueryResult:
    """A query outcome that states what was returned and what was withheld.

    ``total_rows`` is the exact number of rows the query produced and is only
    known when the fetch succeeded. ``truncated`` marks a row set that was cut
    down by the retrieval limit, so callers never present partial rows as a
    complete answer.
    """

    frame: Optional[pd.DataFrame]
    error: Optional[str]
    returned_rows: int = 0
    total_rows: Optional[int] = None
    truncated: bool = False
    row_limit: Optional[int] = None

    @property
    def is_complete(self) -> bool:
        return self.error is None and not self.truncated

    def as_metadata(self) -> Dict[str, Any]:
        return {
            "returned_rows": self.returned_rows,
            "total_rows": self.total_rows,
            "truncated": self.truncated,
            "row_limit": self.row_limit,
            "is_complete": self.is_complete,
        }

class DatabaseEngine:
    """
    Process-wide DuckDB engine with serialized queries and dataframe registration.
    SQL restrictions and per-user isolation are not implemented in this baseline.
    """
    _instance = None
    _lock = threading.Lock()

    def __init__(self, db_path: str = ":memory:"):
        self.db_path = db_path
        self._conn = duckdb.connect(database=db_path)
        self._query_lock = threading.Lock()
        self._table_metadata: Dict[str, Dict[str, Any]] = {}
        logger.info(f"Initialized DatabaseEngine with db_path='{db_path}'")

    @classmethod
    def get_instance(cls) -> "DatabaseEngine":
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def register_dataframe(self, df: pd.DataFrame, table_name: str) -> Dict[str, Any]:
        """
        Registers a Pandas DataFrame as a DuckDB table.
        Computes initial column-level metadata and memory footprint.
        """
        with self._query_lock:
            # Clean column names for SQL compatibility (strip whitespace, replace special chars)
            clean_df = df.copy()
            clean_df.columns = [
                str(c).strip().replace(" ", "_").replace("-", "_").replace(".", "_")
                for c in clean_df.columns
            ]
            
            # Derive revenue column if quantity & unit_price exist and revenue is not yet present
            if "quantity" in clean_df.columns and "unit_price" in clean_df.columns:
                if "revenue" not in clean_df.columns:
                    quantity = clean_df["quantity"].astype(float)
                    unit_price = clean_df["unit_price"].astype(float)
                    if "discount_pct" in clean_df.columns:
                        discount = clean_df["discount_pct"].astype(float)
                    else:
                        discount = 0.0
                    clean_df["revenue"] = (quantity * unit_price * (1.0 - discount)).round(2)

            
            # Register in DuckDB
            self._conn.register(f"{table_name}_df_view", clean_df)
            self._conn.execute(f"CREATE OR REPLACE TABLE {table_name} AS SELECT * FROM {table_name}_df_view")
            self._conn.unregister(f"{table_name}_df_view")

            
            row_count = len(clean_df)
            col_count = len(clean_df.columns)
            memory_bytes = int(clean_df.memory_usage(deep=True).sum())
            memory_mb = round(memory_bytes / (1024 * 1024), 2)
            
            # Collect column types
            schema_info = self._get_table_schema_internal(table_name)
            
            metadata = {
                "table_name": table_name,
                "row_count": row_count,
                "column_count": col_count,
                "columns": list(clean_df.columns),
                "memory_bytes": memory_bytes,
                "memory_mb": memory_mb,
                "schema": schema_info
            }
            self._table_metadata[table_name] = metadata
            
            # Persist metadata to SQLite
            try:
                from core.metadata_store import SQLiteMetadataStore
                SQLiteMetadataStore.get_instance().save_dataset_metadata(table_name, table_name, metadata)
            except Exception as e:
                logger.debug(f"SQLite metadata save notice: {e}")

            logger.info(f"Registered table '{table_name}' with {row_count} rows and {col_count} columns ({memory_mb} MB) [DuckDB + SQLite]")
            return metadata


    def execute_sql_detailed(self, query: str, max_rows: Optional[int] = 5000) -> QueryResult:
        """
        Executes a SQL query and reports whether the returned row set is complete.

        The row limit is a retrieval limit, not a correctness limit: aggregates
        are computed by DuckDB over the complete table while the returned rows
        may be cut down. Callers use the metadata to keep partial rows from
        being presented as a complete answer.
        """
        with self._query_lock:
            try:
                # Whitespace trimming only; this is not SQL validation.
                clean_query = query.strip().rstrip(";")
                logger.info(f"Executing DuckDB SQL: {clean_query}")

                result_df = self._conn.execute(clean_query).fetchdf()
                total_rows = len(result_df)
                truncated = False
                if max_rows and total_rows > max_rows:
                    logger.warning(f"Query returned {total_rows} rows; truncating to {max_rows} for performance.")
                    result_df = result_df.head(max_rows)
                    truncated = True

                return QueryResult(
                    frame=result_df,
                    error=None,
                    returned_rows=len(result_df),
                    total_rows=total_rows,
                    truncated=truncated,
                    row_limit=max_rows,
                )
            except duckdb.Error as e:
                err_msg = f"DuckDB Error: {type(e).__name__}: {str(e)}"
                logger.error(f"SQL Execution Failed: {err_msg}\nQuery was:\n{query}")
                return QueryResult(frame=None, error=err_msg, row_limit=max_rows)
            except Exception as e:
                err_msg = f"Execution Error: {type(e).__name__}: {str(e)}"
                logger.error(f"SQL Unexpected Error: {err_msg}\nQuery was:\n{query}")
                return QueryResult(frame=None, error=err_msg, row_limit=max_rows)

    def execute_sql(self, query: str, max_rows: Optional[int] = 5000) -> Tuple[Optional[pd.DataFrame], Optional[str]]:
        """
        Executes a SQL query against the in-memory DuckDB instance.
        Returns a tuple of (result_dataframe, error_message).
        On error, returns None and the detailed traceback string for agent self-healing.
        """
        result = self.execute_sql_detailed(query, max_rows=max_rows)
        return result.frame, result.error

    def _get_table_schema_internal(self, table_name: str) -> List[Dict[str, str]]:
        """Internal helper to query table schema directly from DuckDB."""
        try:
            desc_df = self._conn.execute(f"DESCRIBE {table_name}").fetchdf()
            schema_list = []
            for _, row in desc_df.iterrows():
                schema_list.append({
                    "column_name": str(row["column_name"]),
                    "column_type": str(row["column_type"]),
                    "null": str(row.get("null", "YES"))
                })
            return schema_list
        except Exception as e:
            logger.error(f"Failed to fetch schema for table {table_name}: {e}")
            return []

    def get_table_schema(self, table_name: str) -> List[Dict[str, str]]:
        """Public thread-safe method to get column name and type list."""
        with self._query_lock:
            return self._get_table_schema_internal(table_name)

    def get_table_schema_ddl(self, table_name: str) -> str:
        """
        Generates a clean DDL-like schema definition with sample values for LLM prompting.
        """
        with self._query_lock:
            cols = self._get_table_schema_internal(table_name)
            if not cols:
                return f"-- Table '{table_name}' does not exist or has no columns."
            
            sample_df = self._conn.execute(f"SELECT * FROM {table_name} LIMIT 3").fetchdf()
            
            lines = [f"CREATE TABLE {table_name} ("]
            col_defs = []
            for c in cols:
                cname = c["column_name"]
                ctype = c["column_type"]
                # Get sample values for this column
                samples = sample_df[cname].dropna().unique().tolist()[:2]
                sample_str = f" -- Samples: {samples}" if samples else ""
                col_defs.append(f"    {cname} {ctype}{sample_str}")
            
            lines.append(",\n".join(col_defs))
            lines.append(");")
            return "\n".join(lines)

    def get_sample_rows(self, table_name: str, limit: int = 3) -> pd.DataFrame:
        """Fetches first N sample rows from table."""
        with self._query_lock:
            try:
                return self._conn.execute(f"SELECT * FROM {table_name} LIMIT {limit}").fetchdf()
            except Exception as e:
                logger.error(f"Failed to get sample rows for {table_name}: {e}")
                return pd.DataFrame()

    def get_all_tables(self) -> List[str]:
        """Returns list of registered table names in DuckDB."""
        with self._query_lock:
            try:
                df = self._conn.execute("SHOW TABLES").fetchdf()
                if "name" in df.columns:
                    return df["name"].tolist()
                elif len(df.columns) > 0:
                    return df[df.columns[0]].tolist()
                return []
            except Exception as e:
                logger.error(f"Error fetching table list: {e}")
                return []

    def get_table_metadata(self, table_name: str) -> Optional[Dict[str, Any]]:
        """Returns cached or refreshed metadata dictionary for a table."""
        return self._table_metadata.get(table_name)
