"""Ingestion correctness for registered datasets (TI-05).

These are real regressions rather than known limitations: a dataset without a
discount column must still yield a derived revenue column.
"""

import pandas as pd


def test_revenue_without_discount_column(engine):
    """Revenue must be derived even when the source has no discount column."""
    engine.register_dataframe(pd.DataFrame({"quantity": [2], "unit_price": [10.]}), "no_discount")
    result, error = engine.execute_sql("SELECT revenue FROM no_discount")
    assert error is None
    assert result.loc[0, "revenue"] == 20.0


def test_revenue_with_discount_column_is_unchanged(engine):
    """The existing discount behaviour must keep working."""
    engine.register_dataframe(
        pd.DataFrame({"quantity": [2], "unit_price": [10.], "discount_pct": [0.1]}),
        "with_discount",
    )
    result, error = engine.execute_sql("SELECT revenue FROM with_discount")
    assert error is None
    assert result.loc[0, "revenue"] == 18.0

