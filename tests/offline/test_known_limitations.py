"""Strict expected failures document defects; they do not certify safety."""

import pandas as pd
import pytest


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="P1: analytical truncation deferred to Phase 0C")
def test_5001_rows_are_complete(engine):
    engine.register_dataframe(pd.DataFrame({"x": range(5001)}), "large_fixture")
    result, error = engine.execute_sql("SELECT * FROM large_fixture")
    assert error is None
    assert len(result) == 5001


# The missing-discount ingestion defect was repaired in TI-05; its regression
# test now lives in tests/offline/test_ingestion.py.

# SQL policy and session ownership now have passing coverage in test_security_boundary.py.
