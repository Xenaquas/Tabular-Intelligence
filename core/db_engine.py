import time
from contextlib import contextmanager
from uuid import uuid4

import duckdb
import pyarrow as pa
import threading
import pandas as pd
from dataclasses import dataclass
from typing import Dict, Any, Iterator, List, Optional, Tuple
from config import logger
from core.sql_policy import SQLPolicyError, identifier, validate_sql

# Resource budgets. The retrieval limit bounds the rows that are materialized in
# the process; the complete-column budget bounds the reads that a statistic
# needs in order to describe a whole column.
DEFAULT_QUERY_TIMEOUT_S = 30.0
DEFAULT_ROW_LIMIT = 5000
COMPLETE_COLUMN_ROW_BUDGET = 250_000
COMPLETE_COLUMN_CHUNK_ROWS = 50_000
_ANALYTICS_SLOTS = threading.BoundedSemaphore(2)
_ENGINE_CONFIG = {
    "enable_external_access": "false",
    "autoload_known_extensions": "false",
    "autoinstall_known_extensions": "false",
    "allow_unsigned_extensions": "false",
    "python_enable_replacements": "false",
    "lock_configuration": "true",
    "threads": "2",
    "memory_limit": "256MB",
    "max_temp_directory_size": "0B",
}


def _series_from_arrow(array, arrow_type):
    '''Converts one Arrow column into a pandas Series that keeps its values.

    A nullable integer becomes a nullable integer dtype instead of a float,
    so a value that does not fit a float64 stays exact. A decimal keeps its
    exact value, and a timestamp keeps the resolution DuckDB used.
    '''
    if pa.types.is_integer(arrow_type) or pa.types.is_unsigned_integer(arrow_type):
        values = array.fill_null(0).to_numpy(zero_copy_only=False)
        if values.dtype == object:
            # A 128 bit integer has no numpy counterpart; it stays exact as
            # Python integers. DuckDB itself maps a HUGEINT to a 128 bit
            # decimal, so it arrives through the decimal branch below.
            return pd.Series(values, dtype=object)
        if array.null_count:
            nullable = 'UInt64' if pa.types.is_unsigned_integer(arrow_type) else 'Int64'
            series = pd.Series(pd.array(values, dtype=nullable))
            series[array.is_null().to_numpy(zero_copy_only=False)] = pd.NA
            return series
        return pd.Series(values)
    if pa.types.is_decimal(arrow_type):
        return pd.Series(array.to_pylist(), dtype=object)
    if pa.types.is_timestamp(arrow_type):
        unit = arrow_type.unit
        if getattr(arrow_type, "tz", None) is not None:
            # A timestamp with a time zone keeps its offset, so the wall
            # clock the database stored is the wall clock that is shown.
            return pd.Series(array.to_pandas())
        return pd.Series(array.to_numpy(zero_copy_only=False), dtype=f'datetime64[{unit}]')
    if pa.types.is_boolean(arrow_type):
        if array.null_count:
            return pd.Series(pd.array(array.to_pylist(), dtype='boolean'))
        return pd.Series(array.to_numpy(zero_copy_only=False), dtype='bool')
    if pa.types.is_floating(arrow_type):
        return pd.Series(array.to_numpy(zero_copy_only=False), dtype='float64')
    return pd.Series(array.to_pylist(), dtype=object)


class StagedPublishError(RuntimeError):
    """Raised when a staged dataset could not be published safely.

    The message is safe to show to a user: it states what happened and it
    never contains a file path, a file content or a traceback.
    """


class ResourceBudgetExceeded(Exception):
    '''Raised when a read would exceed its row or time budget.

    The message is safe to show to a user: it states the limit that was hit and
    never contains file content or a traceback.
    '''

    def __init__(self, message: str, limit: Optional[int] = None):
        super().__init__(message)
        self.message = message
        self.limit = limit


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

    @property
    def total_known(self) -> bool:
        return self.total_rows is not None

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
    Session-owned DuckDB engine with guarded analytical execution.
    """

    def __init__(self, db_path: str = ":memory:", *, catalog=None):
        self._catalog = catalog
        self.db_path = db_path
        if db_path != ":memory:":
            raise ValueError("Analytical catalogs must be in memory.")
        self._conn = duckdb.connect(database=db_path, config=_ENGINE_CONFIG)
        self._approved_tables = set()
        self._staged_tables = set()
        self._closed = False
        self._query_lock = threading.Lock()
        self._table_metadata: Dict[str, Dict[str, Any]] = {}
        # A publish that could not be rolled back leaves the engine in an
        # unknown state. The engine refuses further publishes from then on,
        # instead of writing a second dataset on top of it.
        self._publish_poisoned = False
        logger.info(f"Initialized DatabaseEngine with db_path='{db_path}'")

    @classmethod
    def get_instance(cls) -> "DatabaseEngine":
        from core.session import current_session

        return current_session().engine

    def register_dataframe(self, df: pd.DataFrame, table_name: str,
                           persist_metadata: bool = True) -> Dict[str, Any]:
        """
        Registers a Pandas DataFrame as a DuckDB table.
        Computes initial column-level metadata and memory footprint.

        ``persist_metadata`` is False while a dataset is staged: the catalog
        entry belongs to the published table, not to the staged one.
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
            table = identifier(table_name)
            if not persist_metadata and any(
                table_name.casefold() == name.casefold() for name in self._approved_tables
            ):
                raise StagedPublishError("Staging must use a separate table name.")
            view = f"ingest_{uuid4().hex}"
            self._conn.register(view, clean_df)
            try:
                self._conn.execute(f"CREATE OR REPLACE TABLE {table} AS SELECT * FROM {identifier(view)}")
            finally:
                self._conn.unregister(view)

            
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
            if persist_metadata:
                self._approved_tables.add(table_name)
                try:
                    if self._catalog is not None:
                        self._catalog.save_dataset_metadata(table_name, table_name, metadata)
                except Exception as e:
                    logger.debug(f"SQLite metadata save notice: {e}")

            else:
                self._staged_tables.add(table_name)

            logger.info(f"Registered table '{table_name}' with {row_count} rows and {col_count} columns ({memory_mb} MB) [DuckDB + SQLite]")
            return metadata


    def execute_sql_detailed(self, query: str, max_rows: Optional[int] = DEFAULT_ROW_LIMIT,
                             timeout_s: Optional[float] = DEFAULT_QUERY_TIMEOUT_S,
                             *, parameters=None) -> QueryResult:
        '''
        Executes a SQL query and reports whether the returned row set is complete.

        The row limit is applied while the result is read, so a query over a
        large table never materializes more than the limit in the process. When
        the limit hides rows the exact total is unknown and is reported as
        unknown: the count is never obtained by fetching everything.
        '''
        limit = DEFAULT_ROW_LIMIT if max_rows is None else max_rows
        try:
            if type(limit) is not int or not 1 <= limit <= DEFAULT_ROW_LIMIT:
                raise SQLPolicyError("Invalid retrieval limit.")
            with self._analytical_read(query, timeout_s):
                if parameters is None:
                    frame, overflowed = self._read_bounded(query, limit)
                else:
                    frame, overflowed = self._read_bounded(query, limit, parameters)

                if overflowed:
                    logger.warning(
                        f'Query returned more than {limit} rows; the result was cut at the retrieval limit.')
                    return QueryResult(
                        frame=frame,
                        error=None,
                        returned_rows=len(frame),
                        total_rows=None,
                        truncated=True,
                        row_limit=limit,
                    )

                return QueryResult(
                    frame=frame,
                    error=None,
                    returned_rows=len(frame),
                    total_rows=len(frame),
                    truncated=False,
                    row_limit=limit,
                )
        except (SQLPolicyError, ResourceBudgetExceeded) as error:
            return QueryResult(frame=None, error=str(error), row_limit=limit)
        except Exception as error:
            logger.warning("Analytical query failed (%s)", type(error).__name__)
            return QueryResult(frame=None, error="Analytical query failed.", row_limit=limit)

    @contextmanager
    def _analytical_read(self, query, timeout_s):
        timeout = DEFAULT_QUERY_TIMEOUT_S if timeout_s is None else timeout_s
        if not isinstance(timeout, (int, float)) or not 0 < timeout <= DEFAULT_QUERY_TIMEOUT_S:
            raise SQLPolicyError("Invalid query deadline.")
        if not self._query_lock.acquire(blocking=False):
            raise ResourceBudgetExceeded("An operation is already running in this session.")
        try:
            if self._closed or self._publish_poisoned:
                raise SQLPolicyError("This analytical catalog is unavailable.")
            if not _ANALYTICS_SLOTS.acquire(blocking=False):
                raise ResourceBudgetExceeded("Analytical capacity is in use. Retry shortly.")
            expired = threading.Event()

            def interrupt():
                expired.set()
                self._conn.interrupt()

            timer = threading.Timer(timeout, interrupt)
            begun = False
            try:
                self._conn.execute("BEGIN TRANSACTION READ ONLY")
                begun = True
                timer.start()
                try:
                    validate_sql(self._conn, query, self._approved_tables)
                    if expired.is_set():
                        raise ResourceBudgetExceeded("The analytical query exceeded its deadline.")
                    yield
                except Exception:
                    if not expired.is_set():
                        raise
                if expired.is_set():
                    raise ResourceBudgetExceeded("The analytical query exceeded its deadline.")
            finally:
                try:
                    timer.cancel()
                    if timer.ident is not None:
                        timer.join()
                    if begun:
                        self._conn.execute("ROLLBACK")
                except duckdb.Error:
                    self._publish_poisoned = True
                    raise
                finally:
                    _ANALYTICS_SLOTS.release()
        finally:
            self._query_lock.release()

    def cancel(self):
        if not self._closed:
            self._conn.interrupt()

    def close(self):
        self.cancel()
        with self._query_lock:
            if not self._closed:
                self._closed = True
                self._conn.close()
                self._approved_tables.clear()
                self._staged_tables.clear()
                self._table_metadata.clear()

    def publish_staged_table(self, staging_name: str, final_name: str,
                              display_name: Optional[str] = None,
                              metadata: Optional[Dict[str, Any]] = None) -> None:
        """Publishes a staged table under its final name, atomically.

        The live table is replaced and the metadata is written inside one
        transaction. If any step fails, the transaction is rolled back and the
        catalog entry is put back the way it was: the previous table keeps its
        name and its rows, the previous metadata describes the previous
        dataset again, and the staged table stays staged.

        The catalog is a separate store, so it cannot take part in the
        database transaction. Its previous state is therefore captured before
        the write and restored when the publish fails.
        """
        with self._query_lock:
            if staging_name not in self._staged_tables or final_name in self._staged_tables:
                raise StagedPublishError("The requested table is not eligible for publishing.")
            if self._publish_poisoned:
                raise StagedPublishError(
                    "This session cannot publish another dataset: an earlier "
                    "publish could not be undone. Restart the session to load "
                    "a new dataset."
                )
            previous_catalog = None
            catalog_written = False
            self._conn.execute("BEGIN TRANSACTION")
            try:
                self._conn.execute(f"DROP TABLE IF EXISTS {identifier(final_name)}")
                self._conn.execute(f"ALTER TABLE {identifier(staging_name)} RENAME TO {identifier(final_name)}")
                if metadata is not None and self._catalog is not None:
                    catalog = self._catalog
                    previous_catalog = catalog.get_dataset_metadata_row(final_name)
                    catalog.save_dataset_metadata(
                        final_name, display_name or final_name, metadata, strict=True)
                    catalog_written = True
                self._conn.execute("COMMIT")
            except Exception as publish_error:
                rollback_error = self._rollback_publish()
                if catalog_written:
                    self._restore_catalog(final_name, previous_catalog)
                if rollback_error is not None:
                    self._publish_poisoned = True
                    raise StagedPublishError(
                        "The dataset could not be published and the change could "
                        "not be undone, so this session cannot load another "
                        "dataset. Restart the session to continue."
                    ) from publish_error
                raise
            self._staged_tables.discard(staging_name)
            self._approved_tables.add(final_name)
            staged_metadata = self._table_metadata.pop(staging_name, None)
            if staged_metadata is not None:
                staged_metadata["table_name"] = final_name
                self._table_metadata[final_name] = staged_metadata

    def _rollback_publish(self) -> Optional[Exception]:
        """Rolls the publish transaction back.

        Returns the error when the rollback failed. A failed rollback leaves
        the transaction aborted, so it is attempted a second time before the
        engine gives up.
        """
        error: Optional[Exception] = None
        for attempt in range(2):
            try:
                self._conn.execute("ROLLBACK")
                return None
            except Exception as rollback_error:
                error = rollback_error
                logger.error(
                    f"Rollback of the staged publish failed (attempt {attempt + 1}): "
                    f"{rollback_error}")
        return error

    def _restore_catalog(self, table_name: str,
                         previous_row: Optional[Dict[str, Any]]) -> None:
        """Puts the catalog entry back the way it was before the publish."""
        try:
            self._catalog.restore_dataset_metadata_row(
                table_name, previous_row)
        except Exception as restore_error:
            logger.error(
                f"Restoring the catalog entry for '{table_name}' failed: {restore_error}")

    def discard_staged_table(self, staging_name: str) -> None:
        """Removes a staged table and its catalog entry.

        Only the artifacts of the staged upload are removed. The live table,
        its rows and its metadata are not touched.
        """
        with self._query_lock:
            if staging_name not in self._staged_tables:
                return
            try:
                # A publish that failed to roll back leaves the transaction
                # aborted. Clearing it first keeps the cleanup from failing
                # with "current transaction is aborted".
                self._conn.execute("ROLLBACK")
            except Exception:
                pass
            try:
                self._conn.execute(f"DROP TABLE IF EXISTS {identifier(staging_name)}")
            except Exception as cleanup_error:
                logger.warning(f"Cleanup of the staged table '{staging_name}' failed: {cleanup_error}")
            self._staged_tables.discard(staging_name)
            self._table_metadata.pop(staging_name, None)
            try:
                if self._catalog is not None:
                    self._catalog.delete_dataset_metadata(staging_name)
            except Exception as cleanup_error:
                logger.debug(f"Staged metadata cleanup notice: {cleanup_error}")

    def execute_aggregate(self, aggregate_sql: str,
                           timeout_s: Optional[float] = DEFAULT_QUERY_TIMEOUT_S, *, parameters=None) -> Tuple[Optional[pd.DataFrame], Optional[str]]:
        '''Executes an aggregate query that has to collapse to a single row.

        The aggregate is computed by DuckDB over the complete table, so the
        value is exact while the result stays bounded to one row.
        '''
        result = self.execute_sql_detailed(aggregate_sql, max_rows=1, timeout_s=timeout_s, parameters=parameters)
        if result.error:
            return None, result.error
        if result.frame is None:
            return None, 'The aggregate query returned no result.'
        if result.truncated:
            # The query did not collapse to a single row. Its first rows are
            # not an aggregate, so the result is refused instead of used.
            return None, ('The aggregate query returned more than one row, so its result was not used.')
        return result.frame, None

    def stream_rows(self, query: str, max_total_rows: int = COMPLETE_COLUMN_ROW_BUDGET,
                    timeout_s: Optional[float] = DEFAULT_QUERY_TIMEOUT_S,
                    chunk_size: int = COMPLETE_COLUMN_CHUNK_ROWS) -> Iterator[pd.DataFrame]:
        '''Streams a result in bounded chunks.

        Raises ResourceBudgetExceeded when the row budget or the time budget
        would be exceeded, so a caller that needs a complete column fails safely
        instead of growing without bound.
        '''
        if not 1 <= max_total_rows <= COMPLETE_COLUMN_ROW_BUDGET or not 1 <= chunk_size <= COMPLETE_COLUMN_CHUNK_ROWS:
            raise SQLPolicyError("Invalid complete result budget.")
        with self._analytical_read(query, timeout_s):
            yield from self._read_stream(query, max_total_rows, timeout_s, chunk_size)

    def read_complete_column(self, query: str,
                             max_total_rows: int = COMPLETE_COLUMN_ROW_BUDGET,
                             timeout_s: Optional[float] = DEFAULT_QUERY_TIMEOUT_S) -> pd.DataFrame:
        '''Reads a complete result within the row and time budgets.

        Raises ResourceBudgetExceeded when the budget is exceeded.
        '''
        chunks = list(self.stream_rows(query, max_total_rows, timeout_s))
        if not chunks:
            return pd.DataFrame()
        return pd.concat(chunks, ignore_index=True)

    def _read_stream(self, query: str, max_total_rows: int, timeout_s: Optional[float],
                    chunk_size: int) -> Iterator[pd.DataFrame]:
        '''Reads the result cursor in bounded chunks.

        The caller holds the query lock for the whole read, so a budgeted read
        cannot run concurrently with another query on this engine.
        '''
        started = time.monotonic()
        self._conn.execute(query)
        reader = self._conn.to_arrow_reader(chunk_size)
        schema = reader.schema
        chunks = iter(reader)
        total = 0
        while True:
            if timeout_s is not None and (time.monotonic() - started) > timeout_s:
                raise ResourceBudgetExceeded(
                    f'The read exceeded the {timeout_s:g}s time budget after {total:,} rows.',
                    limit=max_total_rows,
                )
            batch = next(chunks, None)
            if batch is None:
                break
            total += batch.num_rows
            if total > max_total_rows:
                raise ResourceBudgetExceeded(
                    f'This analysis needs more than {max_total_rows:,} rows, which is above the budget.',
                    limit=max_total_rows,
                )
            yield self._frame_from_arrow_columns(
                pa.Table.from_batches([batch], schema=schema))

    def _read_bounded(self, query: str, limit: int, parameters=None) -> Tuple[pd.DataFrame, bool]:
        '''Reads at most limit rows and reports whether more existed.

        The read asks the cursor for one batch of limit + 1 rows, so an
        overflow is detected without materializing the rest of the result.
        The DuckDB types are preserved in the returned frame: a nullable
        BIGINT does not become a float, and a DECIMAL does not lose its
        trailing digits.
        '''
        if parameters is None:
            self._conn.execute(query)
        else:
            self._conn.execute(query, parameters)
        reader = self._conn.to_arrow_reader(limit + 1)
        schema = reader.schema
        batch = next(iter(reader), None)
        rows_read = 0 if batch is None else batch.num_rows
        overflowed = rows_read > limit
        if batch is None:
            frame = self._frame_from_arrow_columns(pa.Table.from_batches([], schema=schema))
        else:
            frame = self._frame_from_arrow_columns(
                pa.Table.from_batches([batch], schema=schema))
        if overflowed:
            frame = frame.iloc[:limit]
        return frame, overflowed

    @staticmethod
    def _frame_from_arrow_columns(table) -> pd.DataFrame:
        '''Builds a DataFrame from Arrow columns, keeping the DuckDB types.'''
        series = []
        names = []
        for index, field in enumerate(table.schema):
            series.append(_series_from_arrow(table.column(index), field.type))
            names.append(field.name)
        if not series:
            return pd.DataFrame()
        frame = pd.concat(series, axis=1)
        frame.columns = names
        return frame

    def _fetch_frame(self, query: str, limit: int) -> pd.DataFrame:
        '''Reads a bounded result and keeps the DuckDB types.

        Used for the small reads the interface shows: the sample rows and
        the schema samples. Those values are shown to the user, so they have
        to be exact as well.
        '''
        self._conn.execute(query)
        reader = self._conn.to_arrow_reader(limit + 1)
        schema = reader.schema
        batch = next(iter(reader), None)
        if batch is None:
            return self._frame_from_arrow_columns(pa.Table.from_batches([], schema=schema))
        frame = self._frame_from_arrow_columns(pa.Table.from_batches([batch], schema=schema))
        return frame.iloc[:limit]

    def execute_sql(self, query: str, max_rows: Optional[int] = DEFAULT_ROW_LIMIT) -> Tuple[Optional[pd.DataFrame], Optional[str]]:
        """
        Executes a SQL query against the in-memory DuckDB instance.
        Returns a tuple of (result_dataframe, error_message).
        On error, returns None and an explanation suitable for display.
        """
        result = self.execute_sql_detailed(query, max_rows=max_rows)
        return result.frame, result.error

    def _get_table_schema_internal(self, table_name: str) -> List[Dict[str, str]]:
        """Internal helper to query table schema directly from DuckDB."""
        try:
            desc_df = self._conn.execute(f"DESCRIBE {identifier(table_name)}").fetchdf()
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
            return self._get_table_schema_internal(table_name) if table_name in self._approved_tables else []

    def get_table_schema_ddl(self, table_name: str) -> str:
        """
        Generates a clean DDL-like schema definition with sample values for LLM prompting.
        """
        with self._query_lock:
            cols = self._get_table_schema_internal(table_name) if table_name in self._approved_tables else []
            if not cols:
                return f"-- Table '{table_name}' does not exist or has no columns."
            
            sample_df = self._fetch_frame(f"SELECT * FROM {identifier(table_name)} LIMIT 3", 3)
            
            lines = [f"CREATE TABLE {identifier(table_name)} ("]
            col_defs = []
            for c in cols:
                cname = c["column_name"]
                ctype = c["column_type"]
                # Get sample values for this column
                samples = sample_df[cname].dropna().unique().tolist()[:2]
                sample_str = f" -- Samples: {samples}" if samples else ""
                col_defs.append(f"    {identifier(cname)} {ctype}{sample_str}")
            
            lines.append(",\n".join(col_defs))
            lines.append(");")
            return "\n".join(lines)

    def get_sample_rows(self, table_name: str, limit: int = 3) -> pd.DataFrame:
        """Fetches first N sample rows from table."""
        with self._query_lock:
            try:
                if table_name not in self._approved_tables or type(limit) is not int or not 1 <= limit <= DEFAULT_ROW_LIMIT:
                    return pd.DataFrame()
                return self._fetch_frame(f"SELECT * FROM {identifier(table_name)} LIMIT {limit}", limit)
            except Exception as e:
                logger.error(f"Failed to get sample rows for {table_name}: {e}")
                return pd.DataFrame()

    def get_all_tables(self) -> List[str]:
        """Returns list of registered table names in DuckDB."""
        with self._query_lock:
            return sorted(self._approved_tables)

    def get_table_metadata(self, table_name: str) -> Optional[Dict[str, Any]]:
        """Returns cached or refreshed metadata dictionary for a table."""
        with self._query_lock:
            return self._table_metadata.get(table_name) if table_name in self._approved_tables else None
