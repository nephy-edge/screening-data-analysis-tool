"""Usage tracker: tracked POSTs reach the sheet writer with the signed-in
user; untracked calls and a disabled config don't."""

import sys

from fastapi.testclient import TestClient

sys.path.insert(0, "scripts")
import web_api.main as m  # noqa: E402

usage_log = m.usage_log


def test_row_shape():
    row = usage_log._row("/api/analyse/rental", "a@lendable.io", 200, 1.234)
    assert row[1:] == ["a@lendable.io", "analyse", "rental", "/api/analyse/rental", 200, 1.23, ""]


def test_crash_is_logged_with_error_and_shown_to_user(monkeypatch):
    """An unhandled exception: tracker row has status 500 and a short error
    summary, and the user gets that summary instead of a bare 500."""
    rows = []
    monkeypatch.setitem(usage_log.USAGE_LOG, "sheet_id", "sheet123")
    monkeypatch.setattr(usage_log, "_service_account_info", lambda: {"client_email": "x"})
    monkeypatch.setattr(usage_log, "_safe_append", rows.append)
    monkeypatch.setattr(usage_log, "log_call", _inline(usage_log.log_call, monkeypatch))

    def boom(*a, **k):
        raise ValueError("Excel does not support timezones")

    monkeypatch.setattr(m, "_lending_pipeline", boom)
    # Signed in without the dummy route (it is off when Cognito is configured).
    monkeypatch.setattr(m, "_read_react_session", lambda request: {"email": "a@lendable.io"})
    monkeypatch.setattr(usage_log.cognito, "is_configured", lambda: True)
    client = TestClient(m.app, base_url="https://testserver", raise_server_exceptions=False)
    r = client.post("/api/export/lending", json={"rows": [], "generalInputs": {}})

    assert r.status_code == 500
    detail = r.json()["detail"]
    assert detail.startswith("A date in the data could not be handled")
    assert "Technical details: ValueError" in detail and "timezones" in detail
    assert rows[-1][5] == 500
    assert rows[-1][7].startswith("ValueError at ") and "timezones" in rows[-1][7]


def test_error_summary_is_capped():
    try:
        raise RuntimeError("x" * 1000)
    except RuntimeError as exc:
        s = usage_log.summarise_error(exc)
    assert len(s) == usage_log.ERROR_MAX_CHARS and s.endswith("...")


def test_middleware_logs_tracked_calls_only(monkeypatch):
    rows = []
    monkeypatch.setitem(usage_log.USAGE_LOG, "sheet_id", "sheet123")
    monkeypatch.setattr(usage_log, "_service_account_info", lambda: {"client_email": "x"})
    monkeypatch.setattr(usage_log, "_safe_append", rows.append)
    monkeypatch.setattr(usage_log.threading, "Thread", _InlineThread)

    client = TestClient(m.app, base_url="https://testserver")
    client.post("/api/auth/dummy", json={"email": "a@lendable.io"})
    # Turn "deployed" on only after signing in: under Cognito the dummy sign-in is refused.
    monkeypatch.setattr(usage_log.cognito, "is_configured", lambda: True)
    client.post("/api/analyse/revolving", json={})
    client.get("/api/auth/me")

    assert [(r[1], r[2], r[3]) for r in rows] == [("a@lendable.io", "analyse", "revolving")]


def test_disabled_without_sheet_id(monkeypatch):
    rows = []
    monkeypatch.setitem(usage_log.USAGE_LOG, "sheet_id", "")
    monkeypatch.setattr(usage_log, "_safe_append", rows.append)
    usage_log.log_call("/api/analyse/lending", "POST", "a@lendable.io", 200, 1.0)
    assert rows == []


class _InlineThread:
    def __init__(self, target, args, daemon):
        self._run = lambda: target(*args)

    def start(self):
        self._run()


def test_local_runs_not_logged(monkeypatch):
    rows = []
    monkeypatch.setitem(usage_log.USAGE_LOG, "sheet_id", "sheet123")
    monkeypatch.setattr(usage_log, "_service_account_info", lambda: {"client_email": "x"})
    monkeypatch.setattr(usage_log.cognito, "is_configured", lambda: False)
    monkeypatch.setattr(usage_log, "_safe_append", rows.append)
    usage_log.log_call("/api/analyse/lending", "POST", "a@lendable.io", 200, 1.0)
    assert rows == []


def _signed_in():
    client = TestClient(m.app, base_url="https://testserver")
    client.post("/api/auth/dummy", json={"email": "a@lendable.io"})
    return client


def test_feedback_saved_with_signed_in_email(monkeypatch):
    calls = []
    client = _signed_in()
    monkeypatch.setattr(usage_log, "feedback_enabled", lambda: True)
    monkeypatch.setattr(usage_log, "append_feedback", lambda *a: calls.append(a))
    resp = client.post(
        "/api/feedback",
        json={
            "message": " Chart broke ",
            "model": "Rental",
            "severity": "High",
            "deal": " Salmon ",
        },
    )
    assert resp.status_code == 200
    assert calls == [("Chart broke", "Rental", "High", "a@lendable.io", "Salmon")]


def test_feedback_off_locally_and_validated(monkeypatch):
    client = _signed_in()
    monkeypatch.setattr(usage_log, "feedback_enabled", lambda: False)
    body = {"message": "x", "model": "Lending", "severity": "Low"}
    assert client.post("/api/feedback", json=body).status_code == 503
    bad = {**body, "severity": "Urgent"}
    assert client.post("/api/feedback", json=bad).status_code == 422


def test_error_categories_are_plain_english():
    cat = usage_log.error_category
    assert cat(ValueError("NaTType does not support strftime")).startswith("A date")
    assert cat(KeyError("Total Paid")).startswith("A column the calculation needs")
    assert cat(MemoryError()).startswith("The file is too large")
    assert cat(ZeroDivisionError()).startswith("A calculation divided by zero")
    assert cat(RuntimeError("?")) == "An unexpected error in the app"


def _inline(log_call, monkeypatch):
    """Run log_call with its writer thread executed inline (patching
    threading.Thread globally also hits unrelated threads)."""

    def run(*a, **k):
        with monkeypatch.context() as mp:
            mp.setattr(
                usage_log.threading,
                "Thread",
                lambda target, args, daemon: _InlineThread(target, args, daemon),
            )
            log_call(*a, **k)

    return run
