"""Explicit ownership of prototype analytical and tool state."""

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

_active = ContextVar("tabular_session", default=None)


def current_session():
    session = _active.get()
    if session is None or session.closed:
        raise RuntimeError("An active analytical session is required.")
    return session


class AnalysisSession:
    def __init__(self, *, catalog=None):
        from core.db_engine import DatabaseEngine
        from core.metadata_store import SQLiteMetadataStore
        from core.tools.artifact_store import ArtifactStore

        self._directory = TemporaryDirectory(prefix="tabular-session-") if catalog is None else None
        self.catalog = catalog if catalog is not None else SQLiteMetadataStore(
            str(Path(self._directory.name) / "metadata.db"))
        self.engine = DatabaseEngine(catalog=self.catalog)
        self.artifacts = ArtifactStore()
        self.semantic_index = None
        self.closed = False
        self._request_lock = Lock()

    @contextmanager
    def activate(self):
        if self.closed:
            raise RuntimeError("The analytical session is closed.")
        token = _active.set(self)
        try:
            yield self
        finally:
            _active.reset(token)

    @contextmanager
    def request(self):
        if current_session() is not self:
            raise RuntimeError("The analysis request belongs to a different session.")
        if not self._request_lock.acquire(blocking=False):
            raise RuntimeError("An analysis is already running in this session.")
        try:
            yield
        finally:
            self._request_lock.release()

    def cancel(self):
        self.engine.cancel()

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.engine.close()
        self.artifacts.reset()
        self.semantic_index = None
        if self._directory is not None:
            self._directory.cleanup()

    def __enter__(self):
        self._activation = self.activate()
        return self._activation.__enter__()

    def __exit__(self, *exc):
        try:
            self._activation.__exit__(*exc)
        finally:
            self.close()
