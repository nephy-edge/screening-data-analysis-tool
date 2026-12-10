"""FastAPI backend for the SC Analysis React web app: creates the app, its
sign-in middleware and the built React app, and plugs in the route modules
(web_api/routes/: auth, ingest, warehouse, lending, rental, revolving, ai,
profiles). Shared state and helpers live in web_api/core.py.

Run (from the repo root, using the project venv):

    .venv\\Scripts\\uvicorn.exe web_api.main:app --reload --port 8000

The React dev server (web/) proxies ``/api/**`` to this server (port 8000).
"""

from __future__ import annotations

import os
import time
import traceback

import cognito
import usage_log
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.sessions import SessionMiddleware

from web_api import core
from web_api.core import (
    _OAUTH_STATE_TTL_SECONDS,
    _REACT_SESSION_SECRET,
)
from web_api.routes import ai, auth, ingest, lending, profiles, rental, revolving
from web_api.routes import warehouse as warehouse_routes

app = FastAPI(
    title="SC Analysis Engine API",
    version="0.1.0",
    description="Lending + Rental & Subscription analysis engines for the React app.",
)


# Fail closed: a deployment that sets COGNITO_CLIENT_ID but forgets the rest
# must refuse to start, not serve with sign-in quietly broken.
if cognito.configuration_error():
    raise RuntimeError(f"Refusing to start: {cognito.configuration_error()}")


# Holds only Authlib's short-lived OAuth state/nonce between /api/auth/login
# and /oauth2callback - the identity lives in _REACT_SESSION_COOKIE. lax, not
# strict: the callback is a cross-site top-level redirect back from Cognito,
# and a strict cookie would not be sent on it.
app.add_middleware(
    SessionMiddleware,
    secret_key=_REACT_SESSION_SECRET,
    session_cookie="sc_oauth_state",
    max_age=_OAUTH_STATE_TTL_SECONDS,
    same_site="lax",
    https_only=True,
)


# Paths under /api that are reachable without a session, because requiring one
# would make signing in impossible (or, for a share link, defeat the point).
# Everything else under /api requires a valid signed cookie - see
# _require_session_middleware. This is an allow-list on purpose: a new route is
# protected by default, and only becomes public by being named here.
_PUBLIC_API_PREFIXES = (
    "/api/health",
    "/api/auth/",  # login, login-url, callback, dummy, me, logout, config
)


# /api/share/{token} is deliberately NOT public: each load registers an
# ingest, so anonymous loads could evict every signed-in user's working
# upload (the registry is capped). The React Shell only resumes a share after
# sign-in, and an anonymous viewer couldn't analyse it anyway.


@app.middleware("http")
async def _require_session_middleware(request: Request, call_next):
    """Reject unauthenticated calls to the data and AI routes.

    Guarding these in one place rather than per-route: the endpoints that
    ingest tapes, run the engine, export workbooks and call the LLM had no
    auth at all, so anyone who could reach the URL could upload data, run
    analyses and spend the AI budget. A middleware means a route added later
    is protected without anyone remembering to decorate it.

    Set SC_ALLOW_ANON_API=1 to disable this (local development against a
    dev server with no OAuth client configured). It must never be set on a
    deployed service, which is why the default is to require a session.
    """
    path = request.url.path
    if (
        path.startswith("/api/")
        and not path.startswith(_PUBLIC_API_PREFIXES)
        and os.environ.get("SC_ALLOW_ANON_API") != "1"
        and core._read_react_session(request) is None
    ):
        return JSONResponse({"detail": "Not signed in."}, status_code=401)
    started = time.monotonic()
    error = ""
    try:
        response = await call_next(request)
    except Exception as exc:
        # An unhandled crash used to skip the usage log entirely and reach the
        # user as a bare "failed (500)". Print the full trace for the server
        # log (CloudWatch), record a short summary in the tracker, and tell
        # the user what broke.
        traceback.print_exc()
        error = usage_log.summarise_error(exc)
        response = JSONResponse({"detail": usage_log.describe_error(exc)}, status_code=500)
    session = core._read_react_session(request)
    usage_log.log_call(
        path,
        request.method,
        session["email"] if session else None,
        response.status_code,
        time.monotonic() - started,
        error,
    )
    return response


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "engine": "template_analysis"}


app.include_router(auth.router)
app.include_router(ingest.router)
app.include_router(warehouse_routes.router)
app.include_router(lending.router)
app.include_router(rental.router)
app.include_router(revolving.router)
app.include_router(ai.router)
app.include_router(profiles.router)


# --- Production static serving of the React SPA ---------------------------
# In a real deploy the built frontend (web/dist, produced by `npm run build`)
# is served by this same FastAPI process, so the SPA and every /api route share
# one origin: the React app calls fetch("/api/...") with same-origin cookies,
# and Google's OAuth redirect returns to a browser route (/auth/google/callback)
# on the same host. Nothing is mounted when web/dist is absent, so local dev is
# unaffected - there the Vite dev server (web/, port 5173) serves the app and
# proxies /api here. This block is intentionally at the END of the file so the
# catch-all below is registered after every real /api route and never shadows it.
_WEB_DIST_DIR = os.environ.get(
    "SC_REACT_DIST_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web", "dist"),
)


if os.path.isdir(_WEB_DIST_DIR):
    from starlette.staticfiles import StaticFiles

    # Vite emits hashed assets under /assets (no html=True: a missing asset
    # should 404, not silently fall back to index.html).
    app.mount(
        "/assets",
        StaticFiles(
            directory=os.path.join(_WEB_DIST_DIR, "assets"),
            check_dir=os.path.isdir(os.path.join(_WEB_DIST_DIR, "assets")),
        ),
        name="assets",
    )

    @app.get("/{path:path}", include_in_schema=False)
    async def spa_fallback(path: str, request: Request) -> Response:
        # Serve the built index.html for any non-API GET - react-router deep
        # links and the Google OAuth callback browser route included.
        if path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not found.")
        index_path = os.path.join(_WEB_DIST_DIR, "index.html")
        if not os.path.isfile(index_path):
            raise HTTPException(status_code=404, detail="Not found.")
        # Bare static files copied from public/ (e.g. favicon.svg, manifest).
        # Resolve before checking: "\" is a separator on Windows, so a plain
        # "/" test let ..%5C escape dist and serve any file (e.g. .env).
        static_path = os.path.realpath(os.path.join(_WEB_DIST_DIR, path))
        if os.path.dirname(static_path) == os.path.realpath(_WEB_DIST_DIR) and os.path.isfile(
            static_path
        ):
            return Response(
                content=open(static_path, "rb").read(),
                media_type="image/svg+xml" if path.endswith(".svg") else "application/octet-stream",
            )
        return Response(content=open(index_path, "rb").read(), media_type="text/html")
