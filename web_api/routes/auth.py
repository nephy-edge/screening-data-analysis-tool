"""Sign-in (Cognito, Google, dev dummy) and Google Drive routes."""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
import uuid
from typing import Any

import cognito
import requests
from ca_bundle import _ca_bundle_path
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from google_oauth import (
    _delegated_drive_token,
    _exchange_google_code,
    _fetch_google_userinfo,
    _get_google_client_id,
    _get_google_client_secret,
    _google_auth_url,
    _refresh_google_token,
    _service_account_info,
)
from pydantic import BaseModel, Field

from web_api import core
from web_api.core import (
    _OAUTH_STATE_TTL_SECONDS,
    _REACT_SESSION_COOKIE,
    _REACT_SESSION_MAX_AGE_SECONDS,
    _json_safe,
    _react_session_serializer,
    _register_ingest,
)

router = APIRouter()


# Drive + Sheets import scope - the same scopes app.py's GOOGLE_LOGIN_SCOPE
# requests: read access for browsing the user's Drive (drive.readonly) plus
# write access scoped to files this app itself creates (drive.file, NOT full
# drive access) for Drive-backed save/share. Identity scopes come first so
# the consent screen reads like a normal Google sign-in.
GOOGLE_REACT_APP_SCOPE = (
    "openid email profile "
    "https://www.googleapis.com/auth/drive.readonly "
    "https://www.googleapis.com/auth/drive.file"
)


GOOGLE_REACT_APP_REDIRECT_URI = os.environ.get(
    "GOOGLE_REACT_REDIRECT_URI", "http://localhost:5173/auth/google/callback"
)


# state -> issue time. login-url is public, so entries expire and the dict is
# capped (insertion-ordered: the oldest go first) instead of growing forever.
_PENDING_GOOGLE_OAUTH_STATES: dict[str, float] = {}


_OAUTH_STATE_MAX = 1000


_OAUTH_STATE_LOCK = threading.Lock()


# Server-side Google OAuth token store, keyed by the session id inside the
# signed cookie, so a refresh (or a server restart) auto-restores the Drive
# connection without re-consent. Persisted to a gitignored, owner-only local
# file - a browser only ever reads back the token for its OWN sid (the sid is
# inside an HMAC-signed cookie it cannot forge), so unlike the on-disk cache
# app.py removed (a single shared file that leaked whoever logged in last to
# the next visitor, see .gitignore) there is no cross-user leak. The file is
# never exposed to the browser; the refresh token never leaves the server.
_GOOGLE_TOKENS_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "data", ".google_session_tokens.json"
)


_GOOGLE_TOKENS_MAX = 512


def _load_google_tokens() -> dict[str, dict]:
    try:
        with open(_GOOGLE_TOKENS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return {k: v for k, v in data.items() if isinstance(v, dict)}
    except Exception:
        return {}


def _save_google_tokens() -> None:
    """Best-effort, atomic persist of the token store. Never raises - the
    in-memory store keeps working if the disk write fails. Tokens are
    long-lived refresh credentials, so restrict the file to the owner."""
    try:
        os.makedirs(os.path.dirname(_GOOGLE_TOKENS_PATH), exist_ok=True)
        tmp = _GOOGLE_TOKENS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_GOOGLE_TOKENS, f)
        os.replace(tmp, _GOOGLE_TOKENS_PATH)
        try:
            os.chmod(_GOOGLE_TOKENS_PATH, 0o600)
        except Exception:
            pass
    except Exception:
        pass


def _store_google_token(sid: str, token: dict) -> None:
    _GOOGLE_TOKENS[sid] = token
    while len(_GOOGLE_TOKENS) > _GOOGLE_TOKENS_MAX:
        _GOOGLE_TOKENS.pop(next(iter(_GOOGLE_TOKENS)))
    _save_google_tokens()


_GOOGLE_TOKENS: dict[str, dict] = _load_google_tokens()


# The service account's own Drive token. In memory only: a 1-hour access
# token re-mintable from the key at any time, so nothing worth persisting.
_SA_TOKEN: dict[str, dict] = {}


def _set_react_session_cookie(response: Response, email: str, name: str) -> str:
    """Issue the signed remember-me cookie on a successful sign-in; returns
    the fresh per-session id so the caller can key a Google token to it."""
    sid = uuid.uuid4().hex
    response.set_cookie(
        _REACT_SESSION_COOKIE,
        _react_session_serializer.dumps({"sid": sid, "email": email, "name": name}),
        max_age=_REACT_SESSION_MAX_AGE_SECONDS,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )
    return sid


# Google Drive / Sheets import - mirrors app.py's Drive helpers
# (_list_drive_files, _download_drive_file, _download_google_sheet) so the
# React app's "From Google Drive" and "Google Sheets / Drive link" data
# sources behave exactly like the Streamlit app's.
GOOGLE_DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"


_DRIVE_FILE_QUERY = (
    "(mimeType='application/vnd.google-apps.spreadsheet' or "
    "mimeType='text/csv' or "
    "mimeType='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' or "
    "mimeType='application/vnd.ms-excel') and trashed=false"
)


def _service_account_access_token() -> str:
    token = _SA_TOKEN.get("token")
    if token is None or time.time() >= token["expires_at"] - 60:
        try:
            token = _delegated_drive_token(None)
        except requests.RequestException as exc:
            raise HTTPException(
                status_code=502, detail=f"Google Drive service account sign-in failed: {exc}"
            ) from exc
        _SA_TOKEN["token"] = token
    return token["access_token"]


def _gdrive_access_token(session: dict[str, str]) -> str:
    """Return a fresh-enough Drive access token for this session.

    With a service account configured (GOOGLE_SERVICE_ACCOUNT_JSON/_FILE),
    every signed-in user shares the service account's own token - it sees
    the Shared Drives and files shared with it, not anyone's personal Drive,
    and needs no per-user OAuth consent. Otherwise falls back to the per-sid
    OAuth token, refreshing it when within 60s of expiry - same refresh
    logic as google_oauth._gdrive_access_token, minus the Streamlit
    session_state write."""
    if _service_account_info():
        return _service_account_access_token()
    sid = session["sid"]
    token = _GOOGLE_TOKENS.get(sid)
    if token is None:
        raise HTTPException(
            status_code=403,
            detail=(
                "Google Drive isn't connected for this session - sign out and back in with Google."
            ),
        )
    if time.time() >= token.get("expires_at", 0) - 60 and token.get("refresh_token"):
        refreshed = _refresh_google_token(token["refresh_token"])
        refreshed["refresh_token"] = token["refresh_token"]
        _store_google_token(sid, refreshed)
        return refreshed["access_token"]
    return token["access_token"]


def _require_gdrive_session(request: Request) -> dict[str, str]:
    session = core._read_react_session(request)
    if session is None:
        raise HTTPException(status_code=401, detail="Not signed in.")
    return session


def _extract_google_id(url: str) -> str:
    """Pull the document ID out of a Google Sheets or Google Drive share link
    (mirror of app.py's _extract_google_id)."""
    for pattern in (
        r"/spreadsheets/d/([a-zA-Z0-9-_]+)",
        r"drive\.google\.com/file/d/([a-zA-Z0-9-_]+)",
    ):
        m = re.search(pattern, url)
        if m:
            return m.group(1)
    raise HTTPException(
        status_code=422,
        detail=(
            "That link doesn't look like a Google Sheets or Google Drive document - paste the "
            "full share link (https://docs.google.com/spreadsheets/d/...)."
        ),
    )


def _download_google_sheet(url: str) -> tuple[bytes, str]:
    """Download a Google Sheets / Google Drive document over HTTPS, returning
    (bytes, suggested filename). Mirror of app.py's _download_google_sheet:
    the document must be shared with 'Anyone with the link can view' - no
    Google API key or token is needed for public documents. A Sheets link is
    exported as a full Excel workbook (every tab, not just whichever was open
    in the URL) so the sheet picker can offer all of them, same as a local
    upload; a generic Drive file link is fetched as-is and sniffed for CSV vs
    Excel."""
    url = url.strip()
    doc_id = _extract_google_id(url)
    if "spreadsheets" in url:
        export = f"https://docs.google.com/spreadsheets/d/{doc_id}/export?format=xlsx"
        resp = requests.get(export, timeout=30, verify=_ca_bundle_path())
        if resp.status_code != 200:
            raise HTTPException(
                status_code=502,
                detail=(
                    f"Google returned HTTP {resp.status_code} - the sheet must be shared with "
                    "'Anyone with the link can view' (File > Share > General access)."
                ),
            )
        return resp.content, "google_sheet.xlsx"
    resp = requests.get(
        f"https://drive.google.com/uc?export=download&id={doc_id}",
        timeout=30,
        verify=_ca_bundle_path(),
    )
    if resp.status_code != 200:
        raise HTTPException(
            status_code=502,
            detail=(
                f"Google Drive returned HTTP {resp.status_code} - the file must be shared with "
                "'Anyone with the link can view'."
            ),
        )
    data = resp.content
    name = "google_file.xlsx" if data[:4] == b"PK\x03\x04" else "google_file.csv"
    return data, name


def _list_drive_files(access_token: str) -> list[dict[str, Any]]:
    """List the user's spreadsheets/CSV/Excel files from Drive, newest first."""
    resp = requests.get(
        GOOGLE_DRIVE_FILES_URL,
        params={
            "q": _DRIVE_FILE_QUERY,
            "pageSize": 200,
            "fields": "files(id,name,mimeType,modifiedTime)",
            "orderBy": "modifiedTime desc",
            # Include Shared Drives, not just My Drive.
            "corpora": "allDrives",
            "includeItemsFromAllDrives": "true",
            "supportsAllDrives": "true",
        },
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=30,
        verify=_ca_bundle_path(),
    )
    if resp.status_code == 401:
        raise HTTPException(
            status_code=401,
            detail="Google Drive access expired - sign out and back in to reconnect.",
        )
    resp.raise_for_status()
    return resp.json().get("files", [])


def _gdrive_file_meta(access_token: str, file_id: str) -> dict[str, Any]:
    resp = requests.get(
        f"{GOOGLE_DRIVE_FILES_URL}/{file_id}",
        params={"fields": "id,name,mimeType", "supportsAllDrives": "true"},
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=30,
        verify=_ca_bundle_path(),
    )
    if resp.status_code == 401:
        raise HTTPException(
            status_code=401,
            detail="Google Drive access expired - sign out and back in to reconnect.",
        )
    resp.raise_for_status()
    return resp.json()


def _download_drive_file(access_token: str, drive_file: dict[str, Any]) -> tuple[bytes, str]:
    """Download a Drive file (or export a Google Sheet as a full Excel
    workbook - every tab, not just its first - so the sheet picker can offer
    all of them), returning (bytes, suggested filename)."""
    mid = drive_file["mimeType"]
    name = drive_file["name"]
    if mid == "application/vnd.google-apps.spreadsheet":
        url = (
            f"{GOOGLE_DRIVE_FILES_URL}/{drive_file['id']}/export"
            "?mimeType=application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        if not name.lower().endswith(".xlsx"):
            name += ".xlsx"
    else:
        url = f"{GOOGLE_DRIVE_FILES_URL}/{drive_file['id']}?alt=media&supportsAllDrives=true"
    resp = requests.get(
        url,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=60,
        verify=_ca_bundle_path(),
    )
    if resp.status_code == 401:
        raise HTTPException(
            status_code=401,
            detail="Google Drive access expired - sign out and back in to reconnect.",
        )
    resp.raise_for_status()
    data = resp.content
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    return data, name


@router.get("/api/auth/config")
def auth_config() -> dict[str, bool]:
    """Tells the frontend whether real Google sign-in is available, so
    LoginScreen can show the "Sign in with Google" button only when a
    client id/secret are actually configured - otherwise it falls back to
    the self-declared identity box (same fallback logic as
    scripts/login_gates.py's _render_login_gate).

    cognitoEnabled switches LoginScreen to the single Cognito sign-in button;
    googleEnabled then only means "Connect Google Drive" is available."""
    return {
        "cognitoEnabled": cognito.is_configured(),
        "googleEnabled": bool(_get_google_client_id() and _get_google_client_secret()),
    }


@router.get("/api/auth/login", include_in_schema=False)
async def cognito_login(request: Request, next: str = "/") -> Response:
    """Start the Cognito authorization-code flow. `next` (a same-origin path,
    e.g. "/?share=<token>") is where the callback lands, so a share link
    survives the sign-in round trip."""
    if not cognito.is_configured():
        raise HTTPException(status_code=404, detail="Cognito sign-in is not configured.")
    request.session["next"] = cognito.safe_next(next)
    return await cognito.client().authorize_redirect(request, cognito.redirect_uri())


@router.get(cognito.CALLBACK_PATH, include_in_schema=False)
async def cognito_callback(request: Request) -> Response:
    """Exchange the code, verify the ID token (Authlib checks its signature
    against the pool's JWKS plus iss/aud/exp/nonce), then issue the same
    signed session cookie every other route already trusts. Registered here,
    before the SPA catch-all at the end of the file, which would otherwise
    answer this path with index.html."""
    if not cognito.is_configured():
        raise HTTPException(status_code=404, detail="Not found.")
    try:
        token = await cognito.client().authorize_access_token(request)
    except Exception as exc:  # noqa: BLE001 - any failure here means "not signed in"
        # The provider's message stays in the logs, not the response.
        raise HTTPException(status_code=401, detail="Sign-in failed. Please try again.") from exc
    claims = token.get("userinfo") or {}
    email = (claims.get("email") or "").strip().lower()
    if not email:
        raise HTTPException(
            status_code=403, detail="Your account has no email address, which this app requires."
        )
    target = cognito.safe_next(request.session.pop("next", "/"))
    response = RedirectResponse(url=target, status_code=303)
    _set_react_session_cookie(response, email, claims.get("name") or email)
    return response


@router.get("/api/auth/me")
def auth_me(request: Request) -> dict[str, Any]:
    """Restore a remembered sign-in: returns the identity stored in the
    signed session cookie (issued on a successful sign-in) so the frontend
    can skip the login screen on load/refresh, plus whether this session has
    a live Google Drive connection (the frontend gates the "From Google
    Drive" import on it). 401 when there's no valid cookie - the caller
    falls back to the normal login screen."""
    session = core._read_react_session(request)
    if session is None:
        raise HTTPException(status_code=401, detail="Not signed in.")
    return {
        "email": session["email"],
        "name": session["name"],
        "gdrive": bool(_service_account_info()) or session["sid"] in _GOOGLE_TOKENS,
    }


@router.post("/api/auth/logout")
def auth_logout(response: Response) -> dict[str, Any]:
    """Clear the signed session cookie (mirrors app.py's "Log out" button in
    its non-Cognito branches, which clears its own session cookie the same
    way - see _clear_session_cookie_and_reload). The Google token cached
    server-side under this session's sid is left in place: it's keyed by an
    unguessable sid the browser can no longer present, and dropping it here
    would just force a fresh OAuth consent on the next sign-in for no
    benefit.

    Under Cognito it also returns Cognito's hosted logout URL for the browser
    to follow - clearing only this cookie would leave the Cognito session live,
    so "Sign in" would silently sign the same person straight back in."""
    response.delete_cookie(_REACT_SESSION_COOKIE, path="/")
    if cognito.is_configured():
        return {"ok": True, "logoutUrl": cognito.logout_url()}
    return {"ok": True}


class DummySignInBody(BaseModel):
    email: str


@router.post("/api/auth/dummy")
def dummy_sign_in(body: DummySignInBody, response: Response) -> dict[str, Any]:
    """Set the remember-me cookie for the self-declared "temporary sign-in"
    fallback (shown when Google isn't configured - see LoginScreen.tsx).
    Identity here is unverified by design, so the cookie just remembers
    whatever email the user typed - no worse than the existing client-only
    behaviour, but it survives a refresh.

    Refused outright under Cognito: it mints a session for any email the
    caller types, so leaving it reachable would bypass the login gate."""
    if cognito.is_configured():
        raise HTTPException(status_code=404, detail="Not found.")
    email = (body.email or "").strip().lower()
    if not email:
        raise HTTPException(status_code=400, detail="Email is required.")
    _set_react_session_cookie(response, email, email)
    # Same Drive flag as /api/auth/me: the service account gives Drive access
    # without a Google sign-in.
    return {"email": email, "name": email, "gdrive": bool(_service_account_info())}


@router.get("/api/auth/google/login-url")
def google_login_url(request: Request) -> dict[str, str]:
    # Under Cognito, Google is "Connect Google Drive" for an already signed-in
    # user, never a way in - so it needs the session first.
    if cognito.is_configured() and core._read_react_session(request) is None:
        raise HTTPException(status_code=401, detail="Not signed in.")
    if not (_get_google_client_id() and _get_google_client_secret()):
        raise HTTPException(status_code=503, detail="Google sign-in is not configured.")
    state = secrets.token_urlsafe(16)
    now = time.time()
    pending = _PENDING_GOOGLE_OAUTH_STATES
    with _OAUTH_STATE_LOCK:
        while pending and (
            len(pending) >= _OAUTH_STATE_MAX
            or now - next(iter(pending.values())) > _OAUTH_STATE_TTL_SECONDS
        ):
            pending.pop(next(iter(pending)))
        pending[state] = now
    url = _google_auth_url(
        state, scope=GOOGLE_REACT_APP_SCOPE, redirect_uri=GOOGLE_REACT_APP_REDIRECT_URI
    )
    return {"url": url}


class GoogleCallbackBody(BaseModel):
    code: str
    state: str


@router.post("/api/auth/google/callback")
def google_callback(
    body: GoogleCallbackBody, request: Request, response: Response
) -> dict[str, Any]:
    """Exchange the authorization code Google's redirect handed back to the
    React app's /auth/google/callback route for a real identity - the
    server-side half of the flow, so the client secret never reaches the
    browser. The OAuth token (Drive-scoped, since GOOGLE_REACT_APP_SCOPE
    includes drive.readonly/drive.file) is kept server-side keyed by the
    session id, so the React app's "From Google Drive" import can list and
    download the user's files without the token ever touching the browser.
    Also issues the signed remember-me cookie, so later loads skip the
    login screen.

    Under Cognito this only CONNECTS Drive: the Google account must be the
    signed-in Cognito user's own (same verified email), its token is stored
    under the existing session, and no new identity cookie is issued."""
    session = core._read_react_session(request) if cognito.is_configured() else None
    if cognito.is_configured() and session is None:
        raise HTTPException(status_code=401, detail="Not signed in.")
    with _OAUTH_STATE_LOCK:
        issued = _PENDING_GOOGLE_OAUTH_STATES.pop(body.state, None)
    if issued is None or time.time() - issued > _OAUTH_STATE_TTL_SECONDS:
        raise HTTPException(
            status_code=400, detail="Invalid or expired sign-in attempt - please try again."
        )
    try:
        token = _exchange_google_code(body.code, redirect_uri=GOOGLE_REACT_APP_REDIRECT_URI)
        userinfo = _fetch_google_userinfo(token["access_token"])
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"Google sign-in failed: {exc}") from exc
    email = (userinfo.get("email") or "").strip().lower()
    if not email:
        raise HTTPException(status_code=502, detail="Google did not return an email address.")
    if session is not None:
        if email != session["email"]:
            raise HTTPException(
                status_code=403,
                detail=(
                    f"Connect the Google account for {session['email']} - "
                    f"{email} is a different account."
                ),
            )
        _store_google_token(session["sid"], token)
        return {"email": session["email"], "name": session["name"], "gdrive": True}
    name = userinfo.get("name") or email
    sid = _set_react_session_cookie(response, email, name)
    _store_google_token(sid, token)
    return {"email": email, "name": name, "gdrive": True}


@router.get("/api/auth/gdrive/files")
def gdrive_files_list(request: Request) -> list[dict[str, Any]]:
    """List the signed-in user's Drive files that can be analysed
    (spreadsheets, CSV, Excel), newest first - backs the React app's
    "From Google Drive" picker (app.py's _list_drive_files)."""
    session = _require_gdrive_session(request)
    return _list_drive_files(_gdrive_access_token(session))


_DRIVE_FOLDER_MIME = "application/vnd.google-apps.folder"


def _drive_get(access_token: str, path: str, params: dict[str, Any]) -> dict[str, Any]:
    resp = requests.get(
        f"https://www.googleapis.com/drive/v3/{path}",
        params=params,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=30,
        verify=_ca_bundle_path(),
    )
    if resp.status_code == 401:
        raise HTTPException(
            status_code=401,
            detail="Google Drive access expired - sign out and back in to reconnect.",
        )
    resp.raise_for_status()
    return resp.json()


@router.get("/api/auth/gdrive/browse")
def gdrive_browse(request: Request, folder: str = "", q: str = "") -> list[dict[str, Any]]:
    """One level of the Drive folder browser. No folder/q: the top level -
    every Shared Drive visible, plus "Shared with me" (and "My Drive" for a
    per-user OAuth token; the service account's own My Drive is empty).
    folder=<id> (or "shared"): its subfolders + importable files, folders
    first. q: name search across everything visible (files only)."""
    session = _require_gdrive_session(request)
    token = _gdrive_access_token(session)
    if not folder and not q:
        drives = _drive_get(token, "drives", {"pageSize": 100, "fields": "drives(id,name)"})
        top = [] if _service_account_info() else [{"id": "root", "name": "My Drive"}]
        top += [{"id": d["id"], "name": d["name"]} for d in drives.get("drives", [])]
        top.append({"id": "shared", "name": "Shared with me"})
        return [{**t, "mimeType": _DRIVE_FOLDER_MIME, "modifiedTime": ""} for t in top]
    browse_types = _DRIVE_FILE_QUERY.replace(
        "(mimeType=", f"(mimeType='{_DRIVE_FOLDER_MIME}' or mimeType=", 1
    )
    if q:
        name = q.replace("\\", "\\\\").replace("'", "\\'")
        query = f"name contains '{name}' and {_DRIVE_FILE_QUERY}"
    elif folder == "shared":
        query = f"sharedWithMe and {browse_types}"
    else:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", folder):
            raise HTTPException(status_code=422, detail="Invalid folder id.")
        query = f"'{folder}' in parents and {browse_types}"
    params = {
        "q": query,
        "pageSize": 100 if q else 1000,
        "fields": "files(id,name,mimeType,modifiedTime)",
        "orderBy": "folder,modifiedTime desc",
        "supportsAllDrives": "true",
        "includeItemsFromAllDrives": "true",
    }
    if folder != "shared":
        params["corpora"] = "allDrives"
    return _drive_get(token, "files", params).get("files", [])


class GDriveImportBody(BaseModel):
    fileId: str = Field(..., description="Drive file id from /api/auth/gdrive/files.")


@router.post("/api/auth/gdrive/import")
def gdrive_import(body: GDriveImportBody, request: Request) -> dict[str, Any]:
    """Download a chosen Drive file (exporting a Google Sheet as a full
    workbook) and register it as a normal ingest, returning the same
    ingest payload as a local upload - app.py's "My Google Drive" source."""
    session = _require_gdrive_session(request)
    token = _gdrive_access_token(session)
    meta = _gdrive_file_meta(token, body.fileId)
    data, name = _download_drive_file(token, meta)
    return _json_safe(_register_ingest(data, name))


class GDriveLinkImportBody(BaseModel):
    url: str = Field(..., description="Google Sheets or Drive share link.")


@router.post("/api/gdrive-link/import")
def gdrive_link_import(body: GDriveLinkImportBody) -> dict[str, Any]:
    """Import a public Google Sheets / Google Drive share link (must be
    shared with 'Anyone with the link can view' - no token needed) and
    register it as a normal ingest - app.py's "Google Sheets / Drive link"
    source. With a service account configured, links shared with it (or in
    a Shared Drive it belongs to) import too, not just public ones."""
    if _service_account_info():
        token = _service_account_access_token()
        meta = _gdrive_file_meta(token, _extract_google_id(body.url.strip()))
        data, name = _download_drive_file(token, meta)
        return _json_safe(_register_ingest(data, name))
    data, name = _download_google_sheet(body.url)
    return _json_safe(_register_ingest(data, name))
