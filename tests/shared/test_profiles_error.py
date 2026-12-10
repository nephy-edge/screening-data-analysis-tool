"""A saved-runs list that cannot be read from storage must say so, not show 'no saved runs'."""

import sys

from fastapi.testclient import TestClient

sys.path.insert(0, "shared")
import s3_store  # noqa: E402

import web_api.main as m  # noqa: E402
from web_api.routes import profiles as api_profiles  # noqa: E402


def _client():
    c = TestClient(m.app, base_url="https://testserver")
    c.post("/api/auth/dummy", json={"email": "claire@lendable.io"})
    api_profiles._PROFILES_CACHE.clear()
    return c


def test_unreadable_storage_is_an_error_not_an_empty_list(monkeypatch):
    class Broken:
        def list_objects_v2(self, **_):
            raise PermissionError("AccessDenied")

    monkeypatch.setattr(s3_store, "_client", lambda: Broken())
    res = _client().get("/api/profiles")
    assert res.status_code == 502
    assert "Could not read saved runs from storage (PermissionError)" in res.json()["detail"]


def test_a_genuinely_empty_folder_is_still_an_empty_list(monkeypatch):
    class Empty:
        def list_objects_v2(self, **_):
            return {}

    monkeypatch.setattr(s3_store, "_client", lambda: Empty())
    res = _client().get("/api/profiles")
    assert res.status_code == 200 and res.json() == []


def _saved_body(client):
    ingest_id = client.post(
        "/api/ingest", files={"file": ("t.csv", b"a,b\n1,2\n", "text/csv")}
    ).json()["ingestId"]
    return {
        "sessionId": "abc123",
        "label": "t",
        "ingestId": ingest_id,
        "mapping": {"Loan ID": "a"},
        "generalInputs": {},
        "chatHistory": [],
    }


def test_a_failed_save_says_why_instead_of_a_bare_500(monkeypatch):
    def boom(*_a, **_k):
        raise PermissionError("AccessDenied: s3:PutObject")

    monkeypatch.setattr(s3_store, "save_profile", boom)
    c = _client()
    res = c.post("/api/profiles/save", json=_saved_body(c))
    assert res.status_code == 502
    assert "Could not save this run (PermissionError: AccessDenied" in res.json()["detail"]


def test_a_failed_share_says_why_too(monkeypatch):
    def boom(*_a, **_k):
        raise PermissionError("AccessDenied")

    monkeypatch.setattr(s3_store, "create_share", boom)
    c = _client()
    body = _saved_body(c)
    res = c.post(
        "/api/share", json={k: v for k, v in body.items() if k not in ("sessionId", "label")}
    )
    assert res.status_code == 502
    assert "Could not create the share link (PermissionError" in res.json()["detail"]
