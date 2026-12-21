from typing import List, Optional
import numpy as np
import pandas as pd
try:
    from scipy import stats
    SCIPY_AVAILABLE = True
except ImportError:
    SCIPY_AVAILABLE = False
from core.db_engine import DatabaseEngine
from core.sql_policy import identifier
from core.tools.artifact_store import ArtifactStore, safe_df_to_markdown

try:
    from strands import tool
except ImportError:
    def tool(func):
        """Fallback decorator if strands is not imported."""
        return func

NUMERIC_COLUMN_TYPES = {
    "TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "UTINYINT",
    "USMALLINT", "UINTEGER", "UBIGINT", "FLOAT", "DOUBLE", "DECIMAL",
}


def _numeric_columns(engine: DatabaseEngine, table_name: str) -> List[str]:
    """Returns the numeric columns of a table from the database schema."""
    columns = []
    for column in engine.get_table_schema(table_name):
        name = str(column.get("column_name", ""))
        column_type = str(column.get("column_type", "")).split("(")[0].upper()
        if column_type in NUMERIC_COLUMN_TYPES:
            columns.append(name)
    return columns


def _complete_case_filter(columns: List[str]) -> str:
    """Builds the filter that keeps only rows where every column is present."""
    if not columns:
        return "TRUE"
    return " AND ".join(f"{identifier(column)} IS NOT NULL" for column in columns)


def _completeness_note(row_count: int) -> str:
    """States that the statistic was computed over the complete column."""
    return f"\n\n*Computed over {row_count:,} rows by the database over the complete column.*"


def _p_value(correlation: float, observations: int) -> float:
    """Two-sided significance of a correlation, computed from r and n."""
    if observations < 3 or correlation is None or not np.isfinite(correlation):
        return 1.0
    if abs(correlation) >= 1.0:
        return 0.0
    degrees = observations - 2
    t_statistic = correlation * np.sqrt(degrees / (1.0 - correlation * correlation))
    if SCIPY_AVAILABLE:
        return float(2.0 * stats.t.sf(abs(t_statistic), degrees))
    # Without scipy the significance cannot be computed. The conservative
    # answer is 'no evidence', never 'highly significant'.
    return 1.0


def _pair_correlation(engine: DatabaseEngine, table_name: str, column_a: str,
                      column_b: str, method: str, where_clause: str):
    """Computes one correlation coefficient in the database.

    Returns the coefficient, the number of observations and an error message.
    A failure is never swallowed: a pair that could not be computed has to stay
    distinguishable from a pair that is genuinely uncorrelated.
    """
    if method.lower() == "spearman":
        # The average rank of a tied value is the lower rank plus the number of
        # rows up to and including its tie group, divided by two. Ranking a
        # second time in descending order would give every row the same rank,
        # and the coefficient would be undefined for every table.
        sql = f"""
            WITH ranked AS (
                SELECT
                    (rank() OVER (ORDER BY {identifier(column_a)}) + count(*) OVER (ORDER BY {identifier(column_a)})) / 2.0 AS rank_a,
                    (rank() OVER (ORDER BY {identifier(column_b)}) + count(*) OVER (ORDER BY {identifier(column_b)})) / 2.0 AS rank_b
                FROM {identifier(table_name)}
                WHERE {where_clause}
            )
            SELECT corr(rank_a, rank_b) AS correlation, count(*) AS observations FROM ranked
        """
    else:
        sql = f"""
            SELECT corr({identifier(column_a)}, {identifier(column_b)}) AS correlation, count(*) AS observations
            FROM {identifier(table_name)}
            WHERE {where_clause}
        """
    frame, error = engine.execute_aggregate(sql)
    if error:
        return None, 0, error
    row = frame.iloc[0]
    correlation = row["correlation"]
    observations = int(row["observations"])
    if correlation is None or not np.isfinite(float(correlation)):
        return None, observations, None
    return float(correlation), observations, None


@tool
def calculate_correlation_matrix(table_name: str, method: str = "pearson") -> str:
    """
    Calculates pairwise correlation coefficients and statistical significance for all numeric columns in a table.

    Args:
        table_name (str): The name of the table in DuckDB.
        method (str): Correlation method - 'pearson' (linear) or 'spearman' (rank-based monotonic).

    Returns:
        str: Markdown correlation matrix and top strongly correlated pairs.
    """
    engine = DatabaseEngine.get_instance()
    store = ArtifactStore.get_instance()
    store.add_trace("Stats Agent", "Correlation Analysis", f"Calculating {method} correlation on {table_name}")

    numeric_columns = _numeric_columns(engine, table_name)
    if len(numeric_columns) < 2:
        return f"Table `{table_name}` does not have at least 2 numeric columns for correlation analysis."

    where_clause = _complete_case_filter(numeric_columns)
    pairs = []
    failures = []
    # A pair that could not be computed stays empty; it is never shown as a
    # correlation of zero.
    matrix = pd.DataFrame(
        np.full((len(numeric_columns), len(numeric_columns)), np.nan),
        index=numeric_columns, columns=numeric_columns, dtype=float)
    np.fill_diagonal(matrix.values, 1.0)

    if len(numeric_columns) > 12:
        return "Correlation supports up to 12 numeric columns per request."

    for i, column_a in enumerate(numeric_columns):
        for j in range(i + 1, len(numeric_columns)):
            column_b = numeric_columns[j]
            correlation, observations, pair_error = _pair_correlation(
                engine, table_name, column_a, column_b, method, where_clause)
            if pair_error:
                failures.append(f"`{column_a}`/`{column_b}`: {pair_error}")
                continue
            if correlation is None:
                failures.append(
                    f"`{column_a}`/`{column_b}`: the coefficient is undefined over {observations} observations")
                continue
            matrix.loc[column_a, column_b] = correlation
            matrix.loc[column_b, column_a] = correlation
            pairs.append((column_a, column_b, correlation, _p_value(correlation, observations)))

    if not pairs:
        detail = "; ".join(failures) if failures else "no pair produced a coefficient"
        return f"No correlation could be computed for `{table_name}` ({detail})."

    pairs.sort(key=lambda entry: abs(entry[2]), reverse=True)

    lines = [f"### Pairwise {method.capitalize()} Correlation Analysis for `{table_name}`:"]
    lines.append("\n**Top Significant Correlations (|r| sorted):**")
    lines.append("| Variable 1 | Variable 2 | Correlation (r) | Strength / Direction | p-value |")
    lines.append("| :--- | :--- | :--- | :--- | :--- |")

    for column_a, column_b, r_val, p_val in pairs[:10]:
        if r_val >= 0.7:
            strength = "Strong Positive"
        elif r_val >= 0.3:
            strength = "Moderate Positive"
        elif r_val > -0.3:
            strength = "Weak/None"
        elif r_val > -0.7:
            strength = "Moderate Negative"
        else:
            strength = "Strong Negative"
        sig_str = "< 0.001" if p_val < 0.001 else f"{p_val:.4f}"
        lines.append(f"| `{column_a}` | `{column_b}` | **{r_val:+.3f} | {strength} | {sig_str} |")

    lines.append("\n**Full Correlation Matrix:**")
    lines.append(safe_df_to_markdown(matrix.round(3), index=True))
    if failures:
        lines.append("\n**Pairs that could not be computed:**")
        for failure in failures:
            lines.append(f"- {failure}")
    store.set_result_meta({
        "returned_rows": len(matrix),
        "total_rows": len(matrix),
        "truncated": False,
        "row_limit": None,
        "is_complete": True,
    })
    return "\n".join(lines)


@tool
def detect_outliers_iqr_zscore(table_name: str, column_name: str, method: str = "iqr", threshold: float = 1.5) -> str:
    """
    Performs outlier detection on a numeric column using either IQR (Interquartile Range) or Z-score method.

    Args:
        table_name (str): Table name.
        column_name (str): The numeric column to test for anomalies/outliers.
        method (str): 'iqr' (uses Q1 - k*IQR, Q3 + k*IQR) or 'zscore' (uses standard deviations from mean).
        threshold (float): Multiplier for detection (default 1.5 for IQR, 3.0 for Z-score).

    Returns:
        str: Outlier summary, statistical cutoff boundaries, outlier count, percentage, and extreme sample values.
    """
    engine = DatabaseEngine.get_instance()
    store = ArtifactStore.get_instance()
    store.add_trace("Stats Agent", "Outlier Detection", f"Testing column {column_name} using {method}")

    summary_sql = f"""
        SELECT count({identifier(column_name)}) AS observations,
               quantile_cont({identifier(column_name)}, 0.25) AS q1,
               quantile_cont({identifier(column_name)}, 0.75) AS q3,
               avg({identifier(column_name)}) AS mean_value,
               stddev_samp({identifier(column_name)}) AS std_value
        FROM {identifier(table_name)}
        WHERE {identifier(column_name)} IS NOT NULL
    """
    summary, error = engine.execute_aggregate(summary_sql)
    if error:
        return f"Error retrieving column data: {error}"
    row = summary.iloc[0]
    total_count = int(row["observations"])
    if total_count == 0:
        return f"Column `{column_name}` contains no non-null values."

    q1 = float(row["q1"])
    q3 = float(row["q3"])
    mean_val = float(row["mean_value"]) if row["mean_value"] is not None else 0.0
    std_val = float(row["std_value"]) if row["std_value"] is not None else 0.0

    if method.lower() == "zscore":
        if std_val == 0:
            return f"Standard deviation is 0; no outliers present in `{column_name}`."
        lower_bound = mean_val - (threshold * std_val)
        upper_bound = mean_val + (threshold * std_val)
        condition = f"abs({identifier(column_name)} - ?) / ? > ?"
        bounds = [mean_val, std_val, threshold]
        metric_desc = f"Z-score threshold = {threshold} (Mean: {mean_val:.2f}, Std: {std_val:.2f})"
    else:
        iqr = q3 - q1
        lower_bound = q1 - (threshold * iqr)
        upper_bound = q3 + (threshold * iqr)
        condition = f"({identifier(column_name)} < ? OR {identifier(column_name)} > ?)"
        bounds = [lower_bound, upper_bound]
        metric_desc = f"IQR threshold = {threshold}*IQR (Q1={q1:.2f}, Q3={q3:.2f}, IQR={iqr:.2f})"

    count_sql = f"""
        SELECT count(*) AS outliers FROM {identifier(table_name)}
        WHERE {identifier(column_name)} IS NOT NULL AND {condition}
    """
    counted, error = engine.execute_aggregate(count_sql, parameters=bounds)
    if error:
        return f"Error retrieving column data: {error}"
    outlier_count = int(counted.iloc[0]["outliers"])
    outlier_pct = (outlier_count / total_count) * 100.0

    low_result = engine.execute_sql_detailed(
        f"SELECT {identifier(column_name)} AS extreme FROM {identifier(table_name)} "
        f"WHERE {identifier(column_name)} IS NOT NULL AND {condition} AND {identifier(column_name)} < ? "
        f"ORDER BY {identifier(column_name)} ASC LIMIT 3", parameters=[*bounds, lower_bound])
    high_result = engine.execute_sql_detailed(
        f"SELECT {identifier(column_name)} AS extreme FROM {identifier(table_name)} "
        f"WHERE {identifier(column_name)} IS NOT NULL AND {condition} AND {identifier(column_name)} > ? "
        f"ORDER BY {identifier(column_name)} DESC LIMIT 3", parameters=[*bounds, upper_bound])
    # The extreme values keep their own type: a large integer would
    # lose its last digit when it is turned into a float.
    top_low = (low_result.frame["extreme"].tolist()
               if low_result.frame is not None else [])
    top_high = (high_result.frame["extreme"].tolist()
                if high_result.frame is not None else [])

    store.set_result_meta({
        "returned_rows": outlier_count,
        "total_rows": outlier_count,
        "truncated": False,
        "row_limit": None,
        "is_complete": True,
    })

    lines = [f"### Outlier Detection Report: `{column_name}` in `{table_name}`"]
    lines.append(f"- **Method:** {method.upper()} ({metric_desc})")
    lines.append(f"- **Valid Bounds:** [{lower_bound:.3f}, {upper_bound:.3f}]")
    lines.append(f"- **Detected Outliers:** **{outlier_count:,}** records (**{outlier_pct:.2f}%** of {total_count:,} non-null values)")

    if outlier_count > 0:
        if top_low:
            lines.append(f"- **Lowest Extreme Values:** {[str(value) for value in top_low]}")
        if top_high:
            lines.append(f"- **Highest Extreme Values:** {[str(value) for value in top_high]}")
    else:
        lines.append("- *No anomalous data points fell outside the computed cutoff boundaries.*")

    return "\n".join(lines)


@tool
def calculate_distribution_stats(table_name: str, column_name: str) -> str:
    """
    Computes comprehensive parametric and non-parametric distribution statistics for a numeric column:
    Mean, Median, Mode, Variance, Standard Deviation, Skewness, Kurtosis, and Percentiles.

    Args:
        table_name (str): Table name.
        column_name (str): Numeric column name.

    Returns:
        str: Formatted statistical distribution profile with skewness interpretation.
    """
    engine = DatabaseEngine.get_instance()
    stats_sql = f"""
        WITH base AS (
            SELECT {identifier(column_name)} AS value FROM {identifier(table_name)} WHERE {identifier(column_name)} IS NOT NULL
        ), moments AS (
            SELECT
                count(*) AS observations,
                avg(value) AS mean_value,
                median(value) AS median_value,
                var_samp(value) AS variance_value,
                stddev_samp(value) AS stddev_value,
                min(value) AS min_value,
                max(value) AS max_value,
                quantile_cont(value, 0.25) AS p25,
                quantile_cont(value, 0.75) AS p75,
                sum(pow(value - (SELECT avg(value) FROM base), 2)) AS s2,
                sum(pow(value - (SELECT avg(value) FROM base), 3)) AS s3,
                sum(pow(value - (SELECT avg(value) FROM base), 4)) AS s4
            FROM base
        )
        SELECT
            observations,
            mean_value,
            median_value,
            variance_value,
            stddev_value,
            min_value,
            max_value,
            p25,
            p75,
            CASE WHEN observations > 2 AND s2 > 0
                 THEN sqrt(observations * (observations - 1)) / (observations - 2)
                      * (s3 / observations) / pow(sqrt(s2 / observations), 3)
                 ELSE 0 END AS skew_value,
            CASE WHEN observations > 3 AND s2 > 0
                 THEN (observations * (observations + 1.0)
                       / ((observations - 1.0) * (observations - 2.0) * (observations - 3.0)))
                      * (s4 * pow(observations - 1.0, 2) / pow(s2, 2))
                      - (3.0 * pow(observations - 1.0, 2)
                         / ((observations - 2.0) * (observations - 3.0)))
                 ELSE 0 END AS kurtosis_value
        FROM moments
    """
    frame, error = engine.execute_aggregate(stats_sql)
    if error:
        return f"Error retrieving data: {error}"

    row = frame.iloc[0]
    observations = int(row["observations"])
    if observations == 0:
        return f"Column `{column_name}` contains no non-null values."

    mean_val = float(row["mean_value"])
    median_val = float(row["median_value"])
    variance_val = float(row["variance_value"]) if row["variance_value"] is not None else 0.0
    std_val = float(row["stddev_value"]) if row["stddev_value"] is not None else 0.0
    skew_val = float(row["skew_value"])
    kurt_val = float(row["kurtosis_value"])
    p25 = float(row["p25"])
    p75 = float(row["p75"])
    min_val = float(row["min_value"])
    max_val = float(row["max_value"])

    skew_desc = "Symmetric" if abs(skew_val) < 0.5 else "Positively Skewed (Right-tailed)" if skew_val > 0 else "Negatively Skewed (Left-tailed)"
    kurt_desc = "Mesokurtic (Normal-like)" if abs(kurt_val) < 0.5 else "Leptokurtic (Heavy-tailed / outlier-prone)" if kurt_val > 0 else "Platykurtic (Light-tailed / uniform-like)"

    ArtifactStore.get_instance().set_result_meta({
        "returned_rows": observations,
        "total_rows": observations,
        "truncated": False,
        "row_limit": None,
        "is_complete": True,
    })

    lines = [f"### Distribution Metrics for `{column_name}`:"]
    lines.append("| Metric | Value | Description / Interpretation |")
    lines.append("| :--- | :--- | :--- |")
    lines.append(f"| **Count** | {observations:,} | Total non-null observations |")
    lines.append(f"| **Mean** | {mean_val:.4f} | Arithmetic average |")
    lines.append(f"| **Median (Q2)** | {median_val:.4f} | 50th percentile (robust central tendency) |")
    lines.append(f"| **Std Deviation** | {std_val:.4f} | Dispersion measure |")
    lines.append(f"| **Variance** | {variance_val:.4f} | Squared dispersion |")
    lines.append(f"| **IQR (Q1-Q3)** | [{p25:.2f}, {p75:.2f}] | Middle 50% spread |")
    lines.append(f"| **Range (Min-Max)**| [{min_val:.2f}, {max_val:.2f}] | Overall domain span |")
    lines.append(f"| **Skewness** | {skew_val:+.3f} | {skew_desc} |")
    lines.append(f"| **Kurtosis** | {kurt_val:+.3f} | {kurt_desc} |")
    lines.append(_completeness_note(observations))

    return "\n".join(lines)


@tool
def calculate_growth_metrics(table_name: str, time_column: str, metric_column: str, group_by_column: Optional[str] = None) -> str:
    """
    Computes period-over-period growth rates and percentage changes over time for a designated metric.

    Args:
        table_name (str): Table name.
        time_column (str): Date, timestamp, or year/month column.
        metric_column (str): Numeric metric column to calculate growth for.
        group_by_column (Optional[str]): Optional category column to break down growth rates.

    Returns:
        str: Formatted Markdown growth table with period-over-period percentage delta.
    """
    engine = DatabaseEngine.get_instance()

    if group_by_column:
        query = f"""
        WITH aggregated AS (
            SELECT
                {identifier(group_by_column)},
                {identifier(time_column)},
                SUM({identifier(metric_column)}) AS total_metric
            FROM {identifier(table_name)}
            WHERE {identifier(time_column)} IS NOT NULL
            GROUP BY {identifier(group_by_column)}, {identifier(time_column)}
        )
        SELECT
            {identifier(group_by_column)},
            {identifier(time_column)},
            total_metric,
            LAG(total_metric) OVER (PARTITION BY {identifier(group_by_column)} ORDER BY {identifier(time_column)}) AS prev_metric,
            ROUND(
                (total_metric - LAG(total_metric) OVER (PARTITION BY {identifier(group_by_column)} ORDER BY {identifier(time_column)})) * 100.0 /
                NULLIF(LAG(total_metric) OVER (PARTITION BY {identifier(group_by_column)} ORDER BY {identifier(time_column)}), 0),
                2
            ) AS growth_pct
        FROM aggregated
        ORDER BY {identifier(group_by_column)}, {identifier(time_column)};
        """
    else:
        query = f"""
        WITH aggregated AS (
            SELECT
                {identifier(time_column)},
                SUM({identifier(metric_column)}) AS total_metric
            FROM {identifier(table_name)}
            WHERE {identifier(time_column)} IS NOT NULL
            GROUP BY {identifier(time_column)}
        )
        SELECT
            {identifier(time_column)},
            total_metric,
            LAG(total_metric) OVER (ORDER BY {identifier(time_column)}) AS prev_metric,
            ROUND(
                (total_metric - LAG(total_metric) OVER (ORDER BY {identifier(time_column)})) * 100.0 /
                NULLIF(LAG(total_metric) OVER (ORDER BY {identifier(time_column)}), 0),
                2
            ) AS growth_pct
        FROM aggregated
        ORDER BY {identifier(time_column)};
        """

    result = engine.execute_sql_detailed(query)
    ArtifactStore.get_instance().set_result_meta(result.as_metadata())
    if result.error or result.frame is None:
        return f"Error computing growth metrics: {result.error}"

    report = f"### Growth Metric Report for `{metric_column}` over `{time_column}`:\n\n" + safe_df_to_markdown(result.frame, index=False)
    if result.truncated:
        report += (
            f"\n\n*Showing the first {result.returned_rows:,} periods; the retrieval limit hid the rest.*")
    return report
