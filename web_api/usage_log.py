"""Append one row per tracked API call to the usage-tracker Google Sheet.

Metadata only (who, what, status, how long) - never tape contents. A failed
call (5xx) also gets a one-line error summary in column H (exception type,
where it was raised, and the message, cut to 300 characters - a message can
quote a cell value, which is why it is kept short). Writes go
through the existing service account (the sheet must be shared with its
client_email as Editor) on a daemon thread, and every failure is swallowed:
logging must never slow down or break a user's run. Only the deployed app
(Cognito configured) logs, so local/dev runs never reach the tracker.
"""

import os
import re
import threading
import time
import traceback
from datetime import UTC, datetime

import cognito
import requests
from ca_bundle import _ca_bundle_path
from google_oauth import _delegated_drive_token, _service_account_info

from config import USAGE_LOG

SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
TRACKED_PREFIXES = (
    "/api/ingest",
    "/api/analyse/",
    "/api/export/",
    "/api/ai/",
    "/api/profiles/save",
)

_token: dict | None = None
_lock = threading.Lock()


def _access_token() -> str:
    global _token
    with _lock:
        if not _token or _token["expires_at"] - time.time() < 60:
            _token = _delegated_drive_token(None, scope=SHEETS_SCOPE)
        return _token["access_token"]


ERROR_MAX_CHARS = 300


def summarise_error(exc: BaseException) -> str:
    """'ValueError at export_workbook.py:1234 (_write_x): message' - enough to
    find the bug from the tracker without the full traceback."""
    frames = traceback.extract_tb(exc.__traceback__)
    # Prefer the deepest frame in this app's code over pandas/library internals.
    ours = [f for f in frames if f.filename.endswith(".py") and "site-packages" not in f.filename]
    frames = ours or frames
    where = ""
    if frames:
        f = frames[-1]
        where = f" at {os.path.basename(f.filename)}:{f.lineno} ({f.name})"
    text = f"{type(exc).__name__}{where}: {exc}"
    return text if len(text) <= ERROR_MAX_CHARS else text[: ERROR_MAX_CHARS - 3] + "..."


def error_category(exc: BaseException) -> str:
    """Plain-English kind of failure for the user's error banner."""
    msg = str(exc).lower()
    if "nattype" in msg or "nat" == msg or "timezone" in msg or "date" in msg:
        return "A date in the data could not be handled (for example a blank or unusual date)"
    if isinstance(exc, MemoryError):
        return "The file is too large for the server to process"
    if isinstance(exc, KeyError):
        return "A column the calculation needs is missing"
    if isinstance(exc, ZeroDivisionError):
        return "A calculation divided by zero (for example a cohort with no principal)"
    if isinstance(exc, TypeError) or "could not convert" in msg or "illegal" in msg:
        return "A column has the wrong type of data (for example text where a number is expected)"
    if isinstance(exc, ValueError):
        return "A value in the data could not be processed"
    return "An unexpected error in the app"


def describe_error(exc: BaseException) -> str:
    """User-facing message: the kind of problem, then the technical summary."""
    return f"{error_category(exc)}. Technical details: {summarise_error(exc)}"


def _row(path: str, user: str | None, status: int, seconds: float, error: str = "") -> list:
    parts = path.removeprefix("/api/").split("/")
    action = parts[0]
    model = next((p for p in parts[1:] if p in ("lending", "rental", "revolving")), "")
    return [
        datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S"),
        user or "",
        action,
        model,
        path,
        status,
        round(seconds, 2),
        error,
    ]


def append_row(row: list, tab: str | None = None, value_input: str = "RAW") -> dict:
    sheet_id, tab = USAGE_LOG["sheet_id"], tab or USAGE_LOG["tab"]
    resp = requests.post(
        f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values/'{tab}'!A1:append",
        params={"valueInputOption": value_input, "insertDataOption": "INSERT_ROWS"},
        headers={"Authorization": f"Bearer {_access_token()}"},
        json={"values": [row]},
        timeout=15,
        verify=_ca_bundle_path(),
    )
    resp.raise_for_status()
    return resp.json()


FEEDBACK_STATUSES = ["Open", "In progress", "Done"]


def feedback_enabled() -> bool:
    return bool(USAGE_LOG["sheet_id"] and _service_account_info() and cognito.is_configured())


def append_feedback(message: str, model: str, severity: str, user: str, deal: str = "") -> None:
    """Add one in-app feedback row to the Feedback tab, in the same column
    order as the Google Form's (Timestamp, message, Model, Severity, Email,
    Status, then Deal in G - the form leaves it blank), and give its Status
    cell the Open/In progress/Done dropdown.
    Raises on failure so the user is told their feedback wasn't saved."""
    sheet_id, tab = USAGE_LOG["sheet_id"], USAGE_LOG["feedback_tab"]
    # The form writes sheet-local time; USER_ENTERED makes this a real date too.
    stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    result = append_row([stamp, message, model, severity, user, "Open", deal], tab, "USER_ENTERED")
    row = int(re.search(r"!A(\d+)", result["updates"]["updatedRange"]).group(1))
    base = f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}"
    headers = {"Authorization": f"Bearer {_access_token()}"}
    meta = requests.get(
        base,
        params={"fields": "sheets.properties"},
        headers=headers,
        timeout=15,
        verify=_ca_bundle_path(),
    )
    meta.raise_for_status()
    gid = next(
        s["properties"]["sheetId"] for s in meta.json()["sheets"] if s["properties"]["title"] == tab
    )
    rule = {
        "condition": {
            "type": "ONE_OF_LIST",
            "values": [{"userEnteredValue": v} for v in FEEDBACK_STATUSES],
        },
        "showCustomUi": True,
        "strict": True,
    }
    status_cell = {
        "sheetId": gid,
        "startRowIndex": row - 1,
        "endRowIndex": row,
        "startColumnIndex": 5,
        "endColumnIndex": 6,
    }
    requests.post(
        f"{base}:batchUpdate",
        headers=headers,
        json={"requests": [{"setDataValidation": {"range": status_cell, "rule": rule}}]},
        timeout=15,
        verify=_ca_bundle_path(),
    ).raise_for_status()


def _safe_append(row: list) -> None:
    try:
        append_row(row)
    except Exception:
        pass


def log_call(
    path: str, method: str, user: str | None, status: int, seconds: float, error: str = ""
) -> None:
    if (
        method != "POST"
        or not path.startswith(TRACKED_PREFIXES)
        or not USAGE_LOG["sheet_id"]
        or not _service_account_info()
        or not cognito.is_configured()
    ):
        return
    threading.Thread(
        target=_safe_append, args=(_row(path, user, status, seconds, error),), daemon=True
    ).start()
