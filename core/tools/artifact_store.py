import threading
import logging
import math
from decimal import Decimal
from typing import Dict, Any, List, Optional, Callable

import numpy as np
import pandas as pd

logger = logging.getLogger("TabularSwarm")


def _exact_text(value: Any) -> Any:
    """Returns the exact text of a value that a table renderer would round.

    An integer, a boolean and a decimal become their own text, so a value
    such as 9007199254740993 or 123456789012345678.99 is never shown in
    scientific notation with six significant digits. A float keeps its
    numeric form, because a float has no shorter exact form.
    """
    if value is None or value is pd.NA:
        return None
    if isinstance(value, float):
        return None if math.isnan(value) else value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (bool, np.bool_)):
        return str(bool(value))
    if isinstance(value, (int, np.integer)):
        return str(int(value))
    return value


def _exact_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Copies the frame and turns the exact types into their own text.

    Only the columns that hold an integer, a boolean or a decimal are
    rewritten. Every other column is left untouched.
    """
    out = df.copy()
    for position in range(out.shape[1]):
        values = out.iloc[:, position].tolist()
        holds_an_exact_type = any(
            isinstance(value, (bool, np.bool_))
            or isinstance(value, (int, np.integer))
            or isinstance(value, Decimal)
            for value in values
            if value is not None and value is not pd.NA
        )
        if not holds_an_exact_type:
            continue
        out.isetitem(position, pd.Series(
            [_exact_text(value) for value in values],
            index=out.index,
            dtype=object,
        ))
    return out


def safe_df_to_markdown(df: pd.DataFrame, index: bool = False) -> str:
    """
    Safely converts a DataFrame to Markdown table format without rounding.

    The values are rendered exactly: an integer, a boolean and a decimal keep
    their own digits, because a table renderer would otherwise round them to
    six significant digits. The manual table is the fallback when the
    renderer is missing or too old; it never rounds a value either.
    """
    if df is None or df.empty:
        return "*Empty DataFrame*"
    try:
        # disable_numparse keeps the renderer from reading the exact text
        # back as a number, which is what would round it again.
        return _exact_frame(df).to_markdown(index=index, disable_numparse=True)
    except Exception:
        logger.debug("Tabulate could not render the frame; using the exact table.")

    cols = list(df.columns)
    if index:
        cols = ["index"] + cols

    header = "| " + " | ".join(str(c) for c in cols) + " |"
    separator = "| " + " | ".join(["---"] * len(cols)) + " |"
    rows = []
    for idx, row in df.iterrows():
        vals = [str(idx)] if index else []
        for col in df.columns:
            val = row[col]
            vals.append(str(val) if pd.notna(val) else "")
        rows.append("| " + " | ".join(vals) + " |")
    return "\n".join([header, separator] + rows)

def describe_result_completeness(meta: Optional[Dict[str, Any]]) -> Optional[str]:
    """Returns the warning text for an incomplete result set.

    Returns ``None`` when the row set is complete, so the caller can use the
    result directly as the condition for showing a warning. An unknown total
    stays unknown: it is never rendered as a number, because the number was
    never obtained.
    """
    if not meta or not meta.get("truncated"):
        return None

    returned_rows = meta.get("returned_rows") or 0
    total_rows = meta.get("total_rows")
    row_limit = meta.get("row_limit")
    limit_note = f" (retrieval limit {row_limit:,})" if row_limit else ""

    if total_rows is None:
        scope = f"{returned_rows:,} rows were returned{limit_note}"
        unknown_note = (
            " The exact row count is unknown, because it was not obtained by"
            " reading the whole result."
        )
    else:
        scope = f"{returned_rows:,} of {total_rows:,} rows were returned{limit_note}"
        unknown_note = ""

    return (
        f"Partial result set: {scope}.{unknown_note}"
        " The values produced by the query were not altered, but the rows shown"
        " here are incomplete."
    )


class ArtifactStore:
    """
    Thread-safe execution registry and artifact storage for multi-agent runs.
    Tracks intermediate subagent thoughts, executed queries, result DataFrames,
    and Plotly charts to render seamlessly in Streamlit's Live Agent Canvas.
    """
    _instance = None
    _lock = threading.Lock()

    def __init__(self):
        self._data: Dict[str, Any] = {
            "last_sql": None,
            "last_dataframe": None,
            "last_chart_spec": None,
            "last_chart_type": None,
            "last_chart_title": None,
            "last_result_meta": None,
            "last_dataframe_meta": None,
            "agent_trace": [],
            "error": None
        }
        self._listeners: List[Callable[[Dict[str, Any]], None]] = []
        self._store_lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> "ArtifactStore":
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def add_listener(self, listener: Callable[[Dict[str, Any]], None]):
        """Registers a real-time listener for streaming agent trace updates."""
        with self._store_lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def remove_listener(self, listener: Callable[[Dict[str, Any]], None]):
        """Removes a registered listener."""
        with self._store_lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def clear_listeners(self):
        """Clears all registered listeners."""
        with self._store_lock:
            self._listeners.clear()

    def reset(self):
        """Resets the artifact store for a new conversational turn."""
        with self._store_lock:
            self._data = {
                "last_sql": None,
                "last_dataframe": None,
                "last_chart_spec": None,
                "last_chart_type": None,
                "last_chart_title": None,
                "last_result_meta": None,
                "last_dataframe_meta": None,
                "agent_trace": [],
                "error": None
            }

    def add_trace(self, agent_name: str, action: str, details: str, status: str = "complete"):
        """Appends an execution step to the live trace list and notifies listeners."""
        step_data = {
            "agent": agent_name,
            "action": action,
            "details": details,
            "status": status
        }
        
        # CLI logging
        logger.info(f"[{agent_name}] {action} -> {details[:120] if details else ''}")
        
        with self._store_lock:
            self._data["agent_trace"].append(step_data)
            listeners_copy = list(self._listeners)

        for listener in listeners_copy:
            try:
                listener(step_data)
            except Exception as e:
                logger.debug(f"Error in trace listener: {e}")

    def set_sql(self, sql_query: str, result_df: Optional[pd.DataFrame] = None, result_meta: Optional[Dict[str, Any]] = None):
        """Sets the last generated SQL and associated result dataframe."""
        with self._store_lock:
            self._data["last_sql"] = sql_query
            if result_df is not None:
                self._data["last_dataframe"] = result_df
            if result_meta is not None:
                self._data["last_result_meta"] = dict(result_meta)
                # The metadata belongs to the dataframe that is displayed.
                self._data["last_dataframe_meta"] = dict(result_meta)

    def set_result_meta(self, result_meta: Optional[Dict[str, Any]] = None):
        """Records how complete the most recent result set was.

        Kept separate from the dataframe so that statistics and chart tools can
        publish completeness without replacing the SQL agent's evidence rows.
        """
        with self._store_lock:
            self._data["last_result_meta"] = dict(result_meta) if result_meta is not None else None

    def displayed_result_meta(self) -> Optional[Dict[str, Any]]:
        """Returns the completeness metadata of the rows the user actually sees.

        The metadata of the displayed dataframe is preferred over the metadata
        of the most recent tool call: a statistics call that runs after the SQL
        query must not make a truncated row set look complete.
        """
        with self._store_lock:
            dataframe_meta = self._data.get("last_dataframe_meta")
            if dataframe_meta:
                return dict(dataframe_meta)
            result_meta = self._data.get("last_result_meta")
            return dict(result_meta) if result_meta else None

    def set_chart(self, chart_spec: Any, chart_type: str, title: str):
        """Stores the last generated Plotly chart figure or JSON spec."""
        with self._store_lock:
            self._data["last_chart_spec"] = chart_spec
            self._data["last_chart_type"] = chart_type
            self._data["last_chart_title"] = title

    def clear_chart(self):
        """Removes the registered chart.

        A chart request that fails must not leave the chart of an earlier
        request on the canvas: the answer would then show a chart that does
        not belong to it.
        """
        with self._store_lock:
            self._data["last_chart_spec"] = None
            self._data["last_chart_type"] = None
            self._data["last_chart_title"] = None

    def set_error(self, error_message: str):
        """Sets error details."""
        with self._store_lock:
            self._data["error"] = error_message

    def get_all(self) -> Dict[str, Any]:
        """Returns snapshot of current turn artifacts."""
        with self._store_lock:
            return dict(self._data)
