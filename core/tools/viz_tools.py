from typing import Optional
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
from core.db_engine import DatabaseEngine
from core.sql_policy import identifier
from core.tools.artifact_store import ArtifactStore
from config import logger

try:
    from strands import tool
except ImportError:
    def tool(func):
        """Fallback decorator if strands is not imported."""
        return func

# Vibrant, professional 12-color sequence
COLOR_SEQUENCE = [
    "#0284C7", "#10B981", "#F59E0B", "#F43F5E", 
    "#8B5CF6", "#06B6D4", "#EC4899", "#14B8A6",
    "#3B82F6", "#F97316", "#6366F1", "#84CC16"
]

# The number of rows a chart samples from a table when no custom query is
# given. The sample size is part of the chart's provenance: a chart that plots
# a sample must state how many rows it sampled and how many the table holds.
CHART_SAMPLE_LIMIT = 2000

# Crisp, professional light-theme canvas
LAYOUT_THEME = {
    "template": "plotly_white",
    "paper_bgcolor": "#FFFFFF",
    "plot_bgcolor": "#FFFFFF",
    "font": {"family": "Plus Jakarta Sans, sans-serif", "color": "#0F172A", "size": 12},
    "margin": {"l": 60, "r": 30, "t": 60, "b": 50},
    "legend": {"orientation": "h", "yanchor": "bottom", "y": 1.02, "xanchor": "right", "x": 1}
}

@tool
def generate_plotly_chart(
    chart_type: str,
    title: str,
    table_name: str,
    x_col: str,
    y_col: Optional[str] = None,
    color_col: Optional[str] = None,
    sql_query: Optional[str] = None,
    orientation: str = "v",
    data_source: str = "auto"
) -> str:
    """
    Generates an accurate, high-contrast, light-themed Plotly chart and registers it with the live canvas.

    The rows a chart plots always come from the source that was asked for.
    A chart never falls back to the previous result set on its own: the
    previous rows are only used when ``data_source`` asks for them, and the
    message then says where those rows came from.

    Args:
        chart_type (str): Type of visualization: 'bar', 'line', 'scatter', 'histogram', 'box', 'pie', 'area'.
        title (str): Descriptive chart title displayed at the top.
        table_name (str): The DuckDB table name to source data from (if sql_query is omitted).
        x_col (str): Column name to use for the X-axis / category axis (or primary metric for histogram/box).
        y_col (Optional[str]): Column name for the Y-axis / numerical metric.
        color_col (Optional[str]): Optional categorical column name to group/color distinct series.
        sql_query (Optional[str]): Custom SQL query to derive the exact aggregated chart dataset.
        orientation (str): 'v' for vertical bars/boxes, 'h' for horizontal bars.
        data_source (str): 'auto' uses the query or the table. 'last_result' uses the
            previous query result of this session, and says so in the message.

    Returns:
        str: Summary confirmation of the generated chart rendered on the agent canvas.
    """
    engine = DatabaseEngine.get_instance()
    store = ArtifactStore.get_instance()
    store.add_trace("Visualization Agent", "Building Chart", f"{chart_type.upper()}: {title}")
    # The chart of this request replaces the chart of an earlier request.
    # A request that fails therefore leaves no chart on the canvas, instead
    # of the earlier one under a title that was never charted.
    store.clear_chart()
    
    # 1. Fetch data
    df = None
    result_meta = None
    # Why the total is unknown, when it is. The wording differs per path: a
    # failed count and a cut query result are different facts.
    unknown_total_note = "the exact number of rows the query produced is unknown"
    # Where the plotted rows came from. It is reported in the message, so a
    # chart can never be attributed to a source it did not come from.
    source_note = ""

    if data_source == "last_result":
        # An explicit request for the previous result set of this session.
        last_df = store.get_all().get("last_dataframe")
        if last_df is None or last_df.empty:
            return (
                "There is no previous query result in this session to chart. "
                "Run a query first, or ask for a table or a chart query."
            )
        df = last_df.copy()
        # The provenance of the chart is the provenance of the rows it plots.
        result_meta = store.get_all().get("last_dataframe_meta") or {}
        last_sql = store.get_all().get("last_sql")
        source_note = (
            "the previous query result of this session"
            + (f" (`{last_sql}`)" if last_sql else "")
        )
    elif data_source != "auto":
        return f"Unknown data_source '{data_source}'. Use 'auto' or 'last_result'."
    elif sql_query:
        chart_result = engine.execute_sql_detailed(sql_query)
        df, err = chart_result.frame, chart_result.error
        result_meta = chart_result.as_metadata()
        if err:
            return f"Error executing chart SQL query: {err}"
        if df is None or df.empty:
            return "The chart query returned no rows to plot."
        source_note = "the chart query"
    else:
        # Check if table exists in DuckDB
        schema = engine.get_table_schema(table_name)
        if not schema:
            return (
                f"Table '{table_name}' does not exist in this session. "
                "Ask for an existing table, or pass data_source='last_result' "
                "to chart the previous query result."
            )

        chart_result = engine.execute_sql_detailed(
            f"SELECT * FROM {identifier(table_name)} LIMIT {CHART_SAMPLE_LIMIT}")
        df, err = chart_result.frame, chart_result.error
        result_meta = chart_result.as_metadata()
        if err is None and df is not None and not df.empty:
            # The sample limit is a chart limit, not the query's own limit.
            # The real table size is measured so the chart never claims to
            # show a complete table when it shows a sample. When the
            # measurement fails the size stays unknown and the chart is
            # marked partial rather than complete.
            counted, count_error = engine.execute_aggregate(
                f"SELECT COUNT(*) AS row_total FROM {identifier(table_name)}")
            if count_error or counted is None or counted.empty:
                # The size could not be measured. The chart stays partial:
                # a size that was never measured is never claimed.
                unknown_total_note = "the size of the underlying table could not be measured"
                result_meta = {
                    "returned_rows": result_meta["returned_rows"],
                    "total_rows": None,
                    "truncated": True,
                    "row_limit": CHART_SAMPLE_LIMIT,
                    "is_complete": False,
                }
            else:
                table_rows = int(counted.iloc[0]["row_total"])
                result_meta = {
                    "returned_rows": result_meta["returned_rows"],
                    "total_rows": table_rows,
                    "truncated": table_rows > result_meta["returned_rows"],
                    "row_limit": CHART_SAMPLE_LIMIT,
                    "is_complete": table_rows <= result_meta["returned_rows"],
                }
        if err or df is None or df.empty:
            # The table exists, so the previous result set is not a
            # substitute for it. An empty table is reported as empty and
            # a failed read is reported as a failure.
            if not err:
                return f"Table '{table_name}' has no rows to chart."
            return f"Error fetching data from table '{table_name}': {err}"
        source_note = f"a {CHART_SAMPLE_LIMIT:,}-row sample of table '{table_name}'"

    # Verify column existence in df with smart case-insensitive fallback
    for c in [x_col, y_col, color_col]:
        if c and c not in df.columns:
            matching = [col for col in df.columns if col.lower() == c.lower()]
            if matching:
                if c == x_col: x_col = matching[0]
                elif c == y_col: y_col = matching[0]
                elif c == color_col: color_col = matching[0]

    # The rows a chart plots must contain the axes that were asked for. A
    # missing axis is an error, never a reason to plot other rows under the
    # requested title. A missing colour column only costs the colouring.
    if color_col and color_col not in df.columns:
        color_col = None
    missing = [name for name in (x_col, y_col) if name and name not in df.columns]
    if missing or not x_col:
        available = ", ".join(str(column) for column in df.columns) or "none"
        wanted = ", ".join(missing) if missing else "the X axis"
        return (
            f"Error: the chart source has no {wanted}. "
            f"Available columns: {available}. No chart was created."
        )

    fig = None
    c_type = chart_type.lower().strip()

    try:
        if c_type == "box":
            # Proper box plot construction
            if y_col and y_col in df.columns:
                # Grouped box plot by category (x_col = category, y_col = numeric)
                is_x_cat = pd.api.types.is_string_dtype(df[x_col]) or pd.api.types.is_object_dtype(df[x_col]) or df[x_col].nunique() < 15
                fig = px.box(
                    df, x=x_col, y=y_col,
                    color=x_col if is_x_cat and not color_col else color_col,
                    title=title, points="outliers",
                    color_discrete_sequence=COLOR_SEQUENCE
                )
            else:
                # Single numeric variable box plot
                fig = px.box(
                    df, y=x_col,
                    title=title, points="all",
                    color_discrete_sequence=[COLOR_SEQUENCE[0]]
                )
                fig.update_traces(marker_color=COLOR_SEQUENCE[0], fillcolor="rgba(2, 132, 199, 0.2)", line_color=COLOR_SEQUENCE[0])

        elif c_type == "histogram":
            # Proper histogram with automatic binning and optional marginal box
            nbins = min(25, max(5, int(len(df) / 2))) if len(df) <= 50 else 30
            fig = px.histogram(
                df, x=x_col, y=y_col,
                color=color_col if color_col and color_col != x_col else None,
                title=title, nbins=nbins,
                marginal="box",
                color_discrete_sequence=COLOR_SEQUENCE
            )
            fig.update_traces(marker_line_width=1, marker_line_color="#CBD5E1")

        elif c_type == "bar":
            is_x_cat = pd.api.types.is_string_dtype(df[x_col]) or pd.api.types.is_object_dtype(df[x_col]) or df[x_col].nunique() < 15
            bar_color = color_col if color_col else (x_col if is_x_cat else None)
            
            fig = px.bar(
                df, x=x_col, y=y_col, color=bar_color,
                title=title, orientation=orientation,
                color_discrete_sequence=COLOR_SEQUENCE,
                barmode="group"
            )
            fig.update_traces(marker_line_width=1, marker_line_color="#E2E8F0")

        elif c_type == "line":
            fig = px.line(
                df, x=x_col, y=y_col, color=color_col,
                title=title, markers=True,
                color_discrete_sequence=COLOR_SEQUENCE
            )
            fig.update_traces(line=dict(width=3), marker=dict(size=8))

        elif c_type == "scatter":
            fig = px.scatter(
                df, x=x_col, y=y_col or x_col, color=color_col,
                title=title,
                color_discrete_sequence=COLOR_SEQUENCE
            )
            fig.update_traces(marker=dict(size=9, opacity=0.85))

        elif c_type == "pie":
            fig = px.pie(
                df, names=x_col, values=y_col,
                title=title,
                color_discrete_sequence=COLOR_SEQUENCE,
                hole=0.4
            )
            fig.update_traces(textposition='inside', textinfo='percent+label')

        elif c_type == "area":
            fig = px.area(
                df, x=x_col, y=y_col, color=color_col,
                title=title,
                color_discrete_sequence=COLOR_SEQUENCE
            )

        else:
            fig = px.bar(
                df, x=x_col, y=y_col,
                title=title,
                color_discrete_sequence=COLOR_SEQUENCE
            )

        # Apply crisp light theme layout
        fig.update_layout(
            template=LAYOUT_THEME["template"],
            paper_bgcolor=LAYOUT_THEME["paper_bgcolor"],
            plot_bgcolor=LAYOUT_THEME["plot_bgcolor"],
            font=LAYOUT_THEME["font"],
            margin=LAYOUT_THEME["margin"],
            legend=LAYOUT_THEME["legend"],
            title=dict(
                text=f"<b>{title}</b>",
                font=dict(size=16, color="#0F172A", family="Plus Jakarta Sans, sans-serif")
            ),
            hoverlabel=dict(
                bgcolor="#0F172A",
                font_size=12,
                font_color="#FFFFFF",
                font_family="Plus Jakarta Sans, sans-serif"
            )
        )
        fig.update_xaxes(
            showgrid=True, gridwidth=1, gridcolor="rgba(226, 232, 240, 0.8)",
            linecolor="#CBD5E1", tickfont=dict(color="#334155")
        )
        fig.update_yaxes(
            showgrid=True, gridwidth=1, gridcolor="rgba(226, 232, 240, 0.8)",
            linecolor="#CBD5E1", tickfont=dict(color="#334155")
        )

        # Register chart with session store
        store.set_chart(fig, c_type, title)
        store.add_trace("Visualization Agent", "Chart Created", f"Successfully rendered {c_type} chart: '{title}'", status="complete")
        if result_meta is not None:
            store.set_result_meta(result_meta)
        
        message = f"✅ Generated high-contrast Plotly `{c_type}` visualization: **{title}** (X: `{x_col}`, Y: `{y_col}`). The chart is rendered in the live canvas."
        if source_note:
            message += f" The rows come from {source_note}."
        if result_meta and result_meta.get("truncated"):
            total_rows = result_meta.get("total_rows")
            if total_rows is None:
                message += (
                    f" ⚠️ INCOMPLETE: the chart was built from {result_meta.get('returned_rows', 0):,} rows;"
                    f" {unknown_total_note}."
                )
            else:
                row_limit = result_meta.get("row_limit")
                limit_note = f" (sample limit {row_limit:,})" if row_limit else ""
                message += (
                    f" ⚠️ INCOMPLETE: the chart was built from {result_meta.get('returned_rows', 0):,} of"
                    f" {total_rows:,} rows{limit_note}."
                )
        
        return message

    except Exception as e:
        err_msg = f"Failed to generate Plotly chart: {str(e)}"
        logger.error(err_msg)
        store.add_trace("Visualization Agent", "Chart Error", err_msg, status="error")
        return f"❌ Chart Generation Error: {str(e)}"
