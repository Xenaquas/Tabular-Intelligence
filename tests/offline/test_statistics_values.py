"""Exact values from the SQL pushdown statistics (TI-05).

The statistics tools were rewritten to compute in the database instead of
reading a complete column into the process. These tests pin the numbers
against the reference implementations, so a wrong aggregate, a wrong tie
handling or a wrong denominator cannot pass unnoticed again.
"""

import re

import numpy as np
import pandas as pd
import pytest

from core.tools.stats_tools import (
    _p_value,
    calculate_correlation_matrix,
    calculate_distribution_stats,
)

scipy_stats = pytest.importorskip("scipy.stats")

METRIC_ROW = re.compile(r"\|\s*\*\*(?P<metric>[^*]+)\*\*\s*\|\s*(?P<value>[^|]+)\s*\|")


def parse_pairs(message):
    """Returns the correlation pairs and p-values from the tool output.

    The pair table has five columns; the matrix table has three, so a row of
    the matrix can never be read as a pair.
    """
    pairs = {}
    for line in message.splitlines():
        if not line.startswith("|") or "**" not in line:
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 5:
            continue
        coefficient = cells[2].replace("**", "").strip()
        if not coefficient or coefficient[0] not in "+-":
            continue
        token = cells[4]
        p_value = float(token) if token.replace(".", "", 1).isdigit() else None
        pairs[(cells[0].strip("`"), cells[1].strip("`"))] = (float(coefficient), p_value)
    return pairs


def parse_metrics(message):
    """Returns the distribution metrics from the tool output."""
    metrics = {}
    for match in METRIC_ROW.finditer(message):
        metrics[match.group("metric").strip()] = match.group("value").strip()
    return metrics


def statistic_of(result):
    """Returns the correlation coefficient of a scipy result, whatever it is called."""
    if hasattr(result, "statistic"):
        return float(result.statistic)
    return float(result.correlation)


@pytest.fixture
def correlated_table(engine):
    """A table with ties, missing values and two relations of different strength."""
    rng = np.random.default_rng(20261221)
    size = 6000
    x = rng.integers(0, 40, size=size).astype(float)
    y = 2.5 * x + rng.normal(0, 4, size=size)
    z = x ** 2 + rng.normal(0, 3, size=size)
    frame = pd.DataFrame({"x": x, "y": y, "z": z})
    frame.loc[frame.index[:50], "y"] = np.nan
    engine.register_dataframe(frame, "stats_fixture")
    return frame


def test_pearson_correlation_matches_pandas(correlated_table, engine):
    """The pushed-down Pearson coefficient is the pandas coefficient."""
    message = calculate_correlation_matrix("stats_fixture", method="pearson")
    pairs = parse_pairs(message)
    complete = correlated_table.dropna()
    expected = float(complete["x"].corr(complete["y"]))
    assert ("x", "y") in pairs
    assert pairs[("x", "y")][0] == pytest.approx(expected, abs=5e-4)


def test_spearman_correlation_matches_scipy(correlated_table, engine):
    """The pushed-down Spearman coefficient is the scipy coefficient, ties included."""
    message = calculate_correlation_matrix("stats_fixture", method="spearman")
    pairs = parse_pairs(message)
    complete = correlated_table.dropna()
    expected = statistic_of(scipy_stats.spearmanr(complete["x"], complete["y"]))
    assert ("x", "y") in pairs
    assert pairs[("x", "y")][0] == pytest.approx(expected, abs=5e-4)


def test_spearman_is_not_the_pearson_coefficient(correlated_table, engine):
    """A rank correlation must not collapse onto the linear one.

    The relation between x and z is monotone but not linear, so the two
    coefficients have to differ.
    """
    pearson = parse_pairs(calculate_correlation_matrix("stats_fixture", method="pearson"))
    spearman = parse_pairs(calculate_correlation_matrix("stats_fixture", method="spearman"))
    assert abs(pearson[("x", "z")][0] - spearman[("x", "z")][0]) > 0.01


def test_every_pair_is_reported_once(correlated_table, engine):
    """A pair is listed once, not once per direction."""
    message = calculate_correlation_matrix("stats_fixture", method="pearson")
    pairs = parse_pairs(message)
    assert len(pairs) == 3
    assert ("x", "y") in pairs
    assert ("y", "x") not in pairs


def test_the_reported_p_value_matches_scipy(engine):
    """A weak relation produces a p-value that is comparable with scipy."""
    rng = np.random.default_rng(11)
    frame = pd.DataFrame({"a": rng.normal(0, 1, 40), "b": rng.normal(0, 1, 40)})
    engine.register_dataframe(frame, "weak_fixture")
    message = calculate_correlation_matrix("weak_fixture", method="pearson")
    pairs = parse_pairs(message)
    expected = scipy_stats.pearsonr(frame["a"], frame["b"])
    reported_r, reported_p = pairs[("a", "b")]
    assert reported_r == pytest.approx(float(expected.statistic), abs=5e-4)
    assert reported_p is not None
    assert reported_p == pytest.approx(float(expected.pvalue), abs=5e-4)


def test_the_p_value_helper_matches_scipy():
    """The significance helper is the two-sided t-test of the coefficient."""
    x = np.arange(30, dtype=float)
    y = x + np.array([1.0, -1.0] * 15)
    expected = scipy_stats.pearsonr(x, y)
    assert _p_value(float(expected.statistic), len(x)) == pytest.approx(
        float(expected.pvalue), abs=1e-9)


def test_a_constant_column_reports_an_undefined_coefficient(engine):
    """A column without variance has no coefficient, and that is stated."""
    frame = pd.DataFrame({"a": np.arange(20, dtype=float), "b": np.ones(20)})
    engine.register_dataframe(frame, "const_fixture")
    message = calculate_correlation_matrix("const_fixture", method="pearson")
    assert "No correlation could be computed" in message
    assert "undefined" in message


def test_a_failed_pair_is_reported_instead_of_being_a_zero(engine):
    """A pair that cannot be computed is never shown as a correlation of zero."""
    frame = pd.DataFrame({"a": np.arange(20, dtype=float), "b": np.ones(20)})
    engine.register_dataframe(frame, "const_fixture")
    message = calculate_correlation_matrix("const_fixture", method="pearson")
    assert "0.000" not in message.replace("+0.000", "")


def test_distribution_statistics_match_pandas(engine):
    """The distribution profile matches the pandas reference."""
    rng = np.random.default_rng(5)
    values = rng.normal(0, 1, 6000)
    engine.register_dataframe(pd.DataFrame({"v": values}), "dist_fixture")
    message = calculate_distribution_stats("dist_fixture", "v")
    metrics = parse_metrics(message)
    series = pd.Series(values)
    assert metrics["Count"] == "6,000"
    assert float(metrics["Mean"]) == pytest.approx(float(series.mean()), abs=1e-3)
    assert float(metrics["Median (Q2)"]) == pytest.approx(float(series.median()), abs=1e-3)
    assert float(metrics["Std Deviation"]) == pytest.approx(float(series.std()), abs=1e-3)
    assert float(metrics["Skewness"]) == pytest.approx(float(series.skew()), abs=1e-3)
    assert float(metrics["Kurtosis"]) == pytest.approx(float(series.kurt()), abs=1e-3)


def test_distribution_statistics_are_exact_over_a_table_above_the_row_limit(engine):
    """A statistic over 6,000 rows describes all 6,000 rows, not a preview."""
    values = list(range(6000))
    engine.register_dataframe(pd.DataFrame({"v": values}), "dist_fixture")
    message = calculate_distribution_stats("dist_fixture", "v")
    metrics = parse_metrics(message)
    assert metrics["Count"] == "6,000"
    assert float(metrics["Mean"]) == pytest.approx(2999.5, abs=1e-3)
