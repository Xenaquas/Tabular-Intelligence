"""Isolated analytical resources for offline tests."""

from pathlib import Path

import pandas as pd
import pytest

from core.session import AnalysisSession


@pytest.fixture
def engine():
    with AnalysisSession() as session:
        yield session.engine


@pytest.fixture
def dataset(engine):
    from core.tools.artifact_store import ArtifactStore

    path = Path(__file__).resolve().parents[2] / "data" / "retail_sales_sample.csv"
    frame = pd.read_csv(path)
    engine.register_dataframe(frame, "retail_sales")
    return frame, engine, ArtifactStore.get_instance()
