"""Saved runs, share links and feedback routes."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import Any, Literal

import s3_store
import usage_log
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from web_api.core import (
    _INGEST_LOCK,
    _PENDING_INGESTS,
    INGEST_INFO,
    RENTAL_REQUIRED_COLUMNS,
    ChatMessage,
    DerivedColumn,
    _derived_dicts,
    _evict_ingests,
    _ingest_raw_bytes,
    _json_safe,
    _register_ingest,
    _require_identity,
    _touch_ingest,
)

router = APIRouter()


def _register_pending_ingest(info: dict[str, Any], load_bytes: Any) -> dict[str, Any]:
    """Register a saved run's ingest without its data: `info` (saved at save
    time) is enough to show the mapping/analysis screens, and `load_bytes`
    is only called by _get_ingest the first time something reads the data."""
    ingest_id = uuid.uuid4().hex[:12]
    info = {**info, "ingestId": ingest_id}
    with _INGEST_LOCK:
        _PENDING_INGESTS[ingest_id] = (load_bytes, info, threading.Lock())
        INGEST_INFO[ingest_id] = info
        _touch_ingest(ingest_id)
        _evict_ingests()
    return info


def _infer_model_key(mapping: dict[str, Any]) -> str:
    """A saved profile/share doesn't record which model it was mapped for -
    infer it from which template fields the mapping uses (Rental fields are
    a disjoint set from Lending's, see RENTAL_REQUIRED_COLUMNS/REQUIRED_FIELDS)
    rather than adding a new field to s3_store.py's shared schema."""
    if any(f in mapping for f in RENTAL_REQUIRED_COLUMNS):
        return "rental"
    if "principal_outstanding-active" in mapping:  # revolving fields are disjoint too
        return "revolving"
    return "lending"


def _restore_payload(profile: dict[str, Any]) -> dict[str, Any]:
    """Re-ingest a saved/shared upload and build the payload the frontend
    needs to jump straight back into the mapping/analysis screens with the
    same file, mapping, general inputs and chat history."""
    info = profile.get("ingest_info")
    if info and "load_upload_bytes" in profile:
        # Saved with its ingest info: skip the data until something reads it.
        ingest = _register_pending_ingest(info, profile["load_upload_bytes"])
    else:
        # Older saves have no ingest info, so the data is loaded up front.
        upload_bytes = profile.get("upload_bytes")
        if upload_bytes is None:
            try:
                upload_bytes = profile["load_upload_bytes"]()
            except Exception as exc:
                raise HTTPException(
                    status_code=404, detail="This saved run's data could not be found."
                ) from exc
        ingest = _register_ingest(
            upload_bytes, profile.get("upload_name") or "upload", enforce_size_cap=False
        )
    mapping = profile.get("mapping") or {}
    return _json_safe(
        {
            **ingest,
            "modelKey": _infer_model_key(mapping),
            "mapping": mapping,
            "generalInputs": profile.get("gi_overrides") or {},
            "chatHistory": profile.get("chat_history") or [],
            "label": profile.get("label"),
            "analysisContext": profile.get("analysis_context") or "",
            # When present, the frontend renders this straight away instead of
            # re-running the engine - see save_profile's analysisResult.
            "analysisResult": profile.get("analysis_result"),
            "viewState": profile.get("view_state") or {},
            "derivedColumns": profile.get("derived_columns") or [],
        }
    )


class FeedbackBody(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000)
    model: Literal["Lending", "Rental", "Revolving", "General"]
    severity: Literal["Low", "Medium", "High"]
    deal: str = Field("", max_length=200)


@router.post("/api/feedback")
def submit_feedback(
    body: FeedbackBody, identity: str = Depends(_require_identity)
) -> dict[str, Any]:
    """In-app feedback, appended to the tracker sheet's Feedback tab alongside
    the Google Form's responses. Deployed app only, like the usage log."""
    if not usage_log.feedback_enabled():
        raise HTTPException(
            status_code=503, detail="Feedback is only recorded on the deployed app."
        )
    try:
        usage_log.append_feedback(
            body.message.strip(), body.model, body.severity, identity, body.deal.strip()
        )
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail="Couldn't save your feedback - please try again."
        ) from exc
    return {"ok": True}


class SaveProfileBody(BaseModel):
    sessionId: str = Field(
        ..., description="Client-generated id identifying this deal across saves."
    )
    label: str
    ingestId: str
    mapping: dict[str, str] = Field(default_factory=dict)
    generalInputs: dict[str, Any] = Field(default_factory=dict)
    chatHistory: list[ChatMessage] = Field(default_factory=list)
    analysisContext: str = ""
    analysisResult: dict[str, Any] | None = None
    derivedColumns: list[DerivedColumn] = Field(default_factory=list)
    viewState: dict[str, Any] = Field(default_factory=dict)


def _storage_failure(action: str, identity: str, exc: Exception) -> HTTPException:
    """A storage (S3) failure as a readable 502 plus a log line with the full
    traceback, instead of a bare 500 the app can only show as "Engine request
    failed (500)"."""
    logging.getLogger("uvicorn.error").exception(
        "Could not %s for %r (bucket %r): %s", action, identity, s3_store._bucket(), exc
    )
    return HTTPException(
        status_code=502,
        detail=f"Could not {action} ({type(exc).__name__}: {str(exc)[:200]}).",
    )


@router.post("/api/profiles/save")
def save_profile(
    body: SaveProfileBody, identity: str = Depends(_require_identity)
) -> dict[str, bool]:
    """Save this deal's current upload + mapping/inputs/chat history under
    the caller's identity, for the "Resume my saved session" picker -
    scripts/s3_store.py does the actual persistence (unmodified)."""
    upload_bytes, upload_name = _ingest_raw_bytes(body.ingestId)
    try:
        s3_store.save_profile(
            identity,
            body.sessionId,
            upload_bytes=upload_bytes,
            upload_name=upload_name,
            label=body.label or upload_name,
            mapping=body.mapping,
            currency=None,
            gi_overrides=body.generalInputs,
            chat_history=[m.model_dump() for m in body.chatHistory],
            analysis_context=body.analysisContext,
            analysis_result=body.analysisResult,
            ingest_info=INGEST_INFO.get(body.ingestId),
            derived_columns=_derived_dicts(body.derivedColumns),
            view_state=body.viewState,
        )
    except Exception as exc:
        raise _storage_failure("save this run", identity, exc) from exc
    _PROFILES_CACHE.pop(identity, None)
    return {"ok": True}


# Each S3 round trip from this process costs roughly a second (network RTT,
# not something a warm boto3 client avoids - see s3_store.py), and listing
# profiles now also feeds the sidebar's "Runs" list, which is opened far
# more often than the old resume-picker was. app.py hits the exact same cost
# and solves it the same way: a short TTL cache, invalidated on save so a
# just-saved run shows up immediately rather than after the TTL - see its
# _cached_list_profiles/_store_list_profiles.
_PROFILES_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}


_PROFILES_CACHE_TTL = 30.0


@router.get("/api/profiles")
def list_profiles(identity: str = Depends(_require_identity)) -> list[dict[str, Any]]:
    cached = _PROFILES_CACHE.get(identity)
    if cached and time.time() - cached[0] < _PROFILES_CACHE_TTL:
        return cached[1]
    try:
        result = s3_store.list_profiles(identity, strict=True)
    except Exception as exc:
        # An unreadable bucket used to look exactly like "no saved runs", so say so
        # (and say where we looked) instead of returning an empty list.
        logging.getLogger("uvicorn.error").warning(
            "Could not list saved runs for %r (bucket %r, prefix %r): %s: %s",
            identity,
            s3_store._bucket(),
            s3_store._user_sessions_prefix(identity),
            type(exc).__name__,
            exc,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Could not read saved runs from storage ({type(exc).__name__}).",
        ) from exc
    _PROFILES_CACHE[identity] = (time.time(), result)
    return result


@router.get("/api/profiles/{session_id}")
def load_profile(session_id: str, identity: str = Depends(_require_identity)) -> dict[str, Any]:
    profile = s3_store.load_profile(identity, session_id, lazy_data=True)
    if profile is None:
        raise HTTPException(status_code=404, detail="No saved session found under that id.")
    return _restore_payload(profile)


class CreateShareBody(BaseModel):
    ingestId: str
    mapping: dict[str, str] = Field(default_factory=dict)
    generalInputs: dict[str, Any] = Field(default_factory=dict)
    chatHistory: list[ChatMessage] = Field(default_factory=list)
    analysisContext: str = ""
    analysisResult: dict[str, Any] | None = None
    # LTV calculator / UE Model / cohort selection / custom charts / dedupe.
    viewState: dict[str, Any] = Field(default_factory=dict)
    derivedColumns: list[DerivedColumn] = Field(default_factory=list)


@router.post("/api/share")
def create_share(
    body: CreateShareBody, identity: str = Depends(_require_identity)
) -> dict[str, str]:
    """Snapshot this deal under a new random token anyone with the link can
    load (no allow-list - matches s3_store.create_share's documented
    behaviour). Returns the token; the frontend turns it into a link."""
    upload_bytes, upload_name = _ingest_raw_bytes(body.ingestId)
    try:
        token = s3_store.create_share(
            identity,
            upload_bytes=upload_bytes,
            upload_name=upload_name,
            mapping=body.mapping,
            currency=None,
            gi_overrides=body.generalInputs,
            chat_history=[m.model_dump() for m in body.chatHistory],
            analysis_context=body.analysisContext,
            analysis_result=body.analysisResult,
            ingest_info=INGEST_INFO.get(body.ingestId),
            view_state=body.viewState,
            derived_columns=_derived_dicts(body.derivedColumns),
        )
    except Exception as exc:
        raise _storage_failure("create the share link", identity, exc) from exc
    return {"token": token}


@router.get("/api/share/{token}")
def load_share(token: str) -> dict[str, Any]:
    profile = s3_store.load_share(token, lazy_data=True)
    if profile is None:
        raise HTTPException(status_code=404, detail="This share link is invalid or has expired.")
    return _restore_payload(profile)
