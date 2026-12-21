"""Upload validation, sanitized rejection reasons, and content identity (TI-05).

The Streamlit layer delegates every decision here so that upload behaviour is
testable offline. Nothing in this module imports Streamlit, reads credentials,
or touches the network.
"""

import hashlib
import html
import io
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import pandas as pd

SUPPORTED_EXTENSIONS = (".csv", ".xlsx", ".xls")
MAX_UPLOAD_BYTES = 15 * 1024 * 1024
MAX_DISPLAY_NAME_LENGTH = 120

_MARKDOWN_UNSAFE = re.compile(r"[*_`~\[\]()#>|]")


class UploadRejected(Exception):
    """A sanitized, user-facing rejection reason.

    The message never contains a traceback, file content, environment values,
    or an absolute path. The code is stable and safe to branch on.
    """

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class UploadDecision:
    """Outcome of inspecting an uploaded file."""

    action: str
    fingerprint: str
    table_name: str
    display_name: str
    frame: Optional[pd.DataFrame] = None


def extension_of(filename: str) -> str:
    """Returns the lower-cased extension of a filename, including the dot."""
    return Path(str(filename or "")).suffix.lower()


def content_fingerprint(data: bytes) -> str:
    """Returns a stable content identity for the uploaded bytes."""
    return hashlib.sha256(data).hexdigest()


def sanitize_display_name(filename: str, limit: int = MAX_DISPLAY_NAME_LENGTH) -> str:
    """Makes an uploaded filename safe to render in Markdown or HTML surfaces."""
    text = "".join(character for character in str(filename or "") if character.isprintable())
    text = html.escape(text, quote=True)
    text = _MARKDOWN_UNSAFE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def table_name_for(filename: str) -> str:
    """Returns the DuckDB table name used for an uploaded file.

    The naming convention is unchanged from the original application: a "t_"
    prefix plus a sanitized slug of the file stem.
    """
    stem = str(filename or "upload").lower().split(".")[0]
    slug = re.sub(r"[^a-z0-9]", "_", stem)[:25]
    return f"t_{slug}"


def _safe_extension(extension: str) -> str:
    """Reduces a file extension to characters that cannot alter a message.

    The extension comes from a user supplied file name, so it is never
    interpolated into a message without this filter.
    """
    cleaned = "".join(character for character in extension if character.isalnum() or character in "._-")
    return cleaned[:16] or "unknown"


def validate_upload(filename: str, data: bytes) -> None:
    """Rejects unsupported, empty, or oversized uploads before any parsing."""
    extension = extension_of(filename)
    if extension not in SUPPORTED_EXTENSIONS:
        supported = ", ".join(SUPPORTED_EXTENSIONS)
        raise UploadRejected(
            "unsupported_type",
            f"Unsupported file type '{_safe_extension(extension)}'. Upload a {supported} file.",
        )
    if not data:
        raise UploadRejected(
            "empty_file",
            "The uploaded file is empty. Choose a file with a header row and at least one data row.",
        )
    if len(data) > MAX_UPLOAD_BYTES:
        size_mb = len(data) / (1024 * 1024)
        raise UploadRejected(
            "too_large",
            f"The uploaded file is {size_mb:.1f} MB. The limit is 15 MB.",
        )


def parse_upload(filename: str, data: bytes) -> pd.DataFrame:
    """Parses an uploaded file into a DataFrame or raises a sanitized rejection."""
    extension = extension_of(filename)
    if extension == ".csv":
        return _parse_csv(data)
    return _parse_workbook(data, extension)


def _parse_csv(data: bytes) -> pd.DataFrame:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise UploadRejected(
            "invalid_encoding",
            "The uploaded CSV is not valid UTF-8 text. Re-save it as UTF-8 and upload it again.",
        ) from None
    try:
        # The nullable backend keeps a column with a missing cell an integer
        # column. The default backend would make it a float column, and the
        # value 9007199254740993 would already be wrong before the database
        # ever saw it.
        frame = pd.read_csv(io.StringIO(text), dtype_backend="numpy_nullable")
    except pd.errors.EmptyDataError:
        raise UploadRejected(
            "empty_table",
            "The uploaded CSV has no readable content. Check that it contains a header row.",
        ) from None
    except Exception:
        raise UploadRejected(
            "malformed_csv",
            "The uploaded CSV could not be parsed. Check that it has a header row and a consistent delimiter.",
        ) from None
    return _validate_frame(frame)


def _parse_workbook(data: bytes, extension: str) -> pd.DataFrame:
    try:
        # The nullable backend keeps a column with a missing cell an integer
        # column, for the same reason the CSV reader uses it.
        frame = pd.read_excel(io.BytesIO(data), dtype_backend="numpy_nullable")
    except ImportError as error:
        if "xlrd" in str(error).lower():
            raise UploadRejected(
                "missing_xls_dependency",
                "Reading .xls workbooks requires the 'xlrd' package. Install xlrd or upload a .csv or .xlsx file.",
            ) from None
        raise UploadRejected(
            "malformed_excel",
            f"The uploaded {extension} workbook could not be read. Confirm it is a valid Excel file.",
        ) from None
    except Exception:
        raise UploadRejected(
            "malformed_excel",
            f"The uploaded {extension} workbook could not be read. Confirm it is a valid Excel file.",
        ) from None
    return _validate_frame(frame)


def _validate_frame(frame: Optional[pd.DataFrame]) -> pd.DataFrame:
    if frame is None or len(frame.columns) == 0:
        raise UploadRejected(
            "empty_table",
            "The uploaded file has no readable columns. Check that the header row is present.",
        )
    if frame.empty:
        raise UploadRejected(
            "empty_table",
            "The uploaded file has a header row but no data rows.",
        )
    return frame


def decide_upload(filename: str, data: bytes, current_fingerprint: Optional[str] = None) -> UploadDecision:
    """Decides what to do with an uploaded file.

    Re-uploads are compared by content identity: identical bytes are not
    reprocessed, while changed bytes under an identical filename are reloaded.
    """
    validate_upload(filename, data)
    fingerprint = content_fingerprint(data)
    table_name = table_name_for(filename)
    display_name = sanitize_display_name(filename)
    if current_fingerprint and current_fingerprint == fingerprint:
        return UploadDecision(
            action="skip_unchanged",
            fingerprint=fingerprint,
            table_name=table_name,
            display_name=display_name,
            frame=None,
        )
    frame = parse_upload(filename, data)
    return UploadDecision(
        action="load",
        fingerprint=fingerprint,
        table_name=table_name,
        display_name=display_name,
        frame=frame,
    )
