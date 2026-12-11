"""Shared state and helpers for the web API: the upload store, sessions,
request models and the engine pipelines several route modules use."""

from __future__ import annotations

import io
import itertools
import json
import math
import os
import secrets
import threading
import time
import uuid
from typing import Any, Literal

import fx_history
import numpy as np
import pandas as pd
import requests
import warehouse
from ca_bundle import _ca_bundle_path
from data_normalize import _clean_numeric
from data_normalize import _coerce_dates as _coerce_lending_dates
from fastapi import HTTPException, Request, Response
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from pydantic import BaseModel, Field
from quality_checks import (
    excel_swapped_dates_check,
    unswap_excel_dates,
)
from rental_analysis.asset_view import build_asset_view
from rental_analysis.churn_analysis import ChurnAnalysis
from rental_analysis.cohorts_for_x_or_more_loans import filter_cohorts as rental_filter_cohorts
from rental_analysis.data_input import OPTIONAL_COLUMNS as RENTAL_OPTIONAL_COLUMNS
from rental_analysis.data_input import REQUIRED_COLUMNS as RENTAL_REQUIRED_COLUMNS_LIST
from rental_analysis.data_input import (
    apply_fallbacks as rental_apply_fallbacks,
)
from rental_analysis.data_input import process_data_input as rental_process_data_input
from rental_analysis.general_analysis import describe as rental_general_analysis
from rental_analysis.general_inputs import DEFAULT_STATUS_MAP as RENTAL_DEFAULT_STATUS_MAP
from rental_analysis.general_inputs import GeneralInputs as RentalGeneralInputs
from rental_analysis.lease_cohorts import build_cohorts as rental_build_cohorts
from rental_analysis.ltv_analysis import LtvAnalysis as RentalLtvAnalysis
from rental_analysis.monthly_views import build_views as rental_build_views
from rental_analysis.repayment_curve import build_repayment_curve
from rental_analysis.ts_covenants import build_ts_covenants
from rental_analysis.ue_analysis import UeAnalysis as RentalUeAnalysis
from report_pdf import build_report_pdf
from revolving_analysis.engine import RevolvingInputs
from revolving_analysis.engine import run as run_revolving
from revolving_analysis.facility import EXTRA_METRICS as _REVOLVING_EXTRA_METRICS
from revolving_analysis.metrics import BY_KEY as REVOLVING_METRICS
from revolving_analysis.monthly_input import REQUIRED_COLUMNS as REVOLVING_REQUIRED_COLUMNS
from revolving_analysis.settings import WINDOW_LENGTHS as REVOLVING_WINDOWS
from share_html import build_share_html
from summary_metrics import lending_summary_metrics, principal_outstanding_by_loan
from template_analysis.cohorts import build_cohorts
from template_analysis.cohorts_for_x_or_more_loans import filter_cohorts
from template_analysis.data_input import process_data_input
from template_analysis.date_detection import detect_date
from template_analysis.general_inputs import GeneralInputs
from template_analysis.ltv_analysis import LtvAnalysis
from template_analysis.ltv_calculator import (
    COUNTRIES as LTV_CALC_COUNTRIES,
)
from template_analysis.ltv_calculator import (
    DATA_INPUT_SOURCES as LTV_CALC_DATA_SOURCES,
)
from template_analysis.ltv_calculator import (
    FX_DEVAL_TABLE as LTV_CALC_FX_DEVAL_TABLE,
)
from template_analysis.ltv_calculator import (
    FX_RISK_RATINGS as LTV_CALC_FX_RISK_RATINGS,
)
from template_analysis.ltv_calculator import (
    HEDGE_TYPES as LTV_CALC_HEDGE_TYPES,
)
from template_analysis.ltv_calculator import (
    SEGMENTATIONS as LTV_CALC_SEGMENTATIONS,
)
from template_analysis.ltv_calculator import (
    TENORS as LTV_CALC_TENORS,
)
from template_analysis.ltv_calculator import (
    compute_ltv as ltv_calculator_compute,
)
from template_analysis.ltv_calculator import (
    nearest_tenor_bucket as ltv_calculator_nearest_tenor,
)
from template_analysis.ltv_calculator import (
    sector_min_loss_rate as ltv_calculator_sector_min_loss_rate,
)
from template_analysis.ue_analysis import UeAnalysis

from config import (
    FX,
    LTV_COUNTRY_CODES,
    REVOLVING_DEFAULTS,
    UE_MODEL_COST_DEFAULTS,
)

_OAUTH_STATE_TTL_SECONDS = 600


# Persistent "remember me" session cookie for the React app. On a successful
# sign-in (Google or the dummy fallback) the server issues this HttpOnly,
# signed cookie; on every app load the frontend calls /api/auth/me, which
# returns the stored identity when the cookie is valid - so a refresh, a new
# tab, or a browser restart within the lifetime never shows the login screen
# again. The cookie holds only the verified identity (email + display name)
# plus an opaque per-session id (`sid`) that keys the server-side Google
# token store below - the cookie never carries the access/refresh token
# itself (a stolen HttpOnly cookie still can't touch Drive, because the
# token only lives in the server's memory for that sid). It is HMAC-signed
# so a client cannot forge an identity it was never granted. Secret comes
# from SC_REACT_SESSION_SECRET, then APP_SESSION_SECRET (what the ECS Express
# module injects), falls back to GOOGLE_CLIENT_SECRET (already a server-only
# secret), else a per-process random - which is safe but means cookies stop
# validating if this process restarts.
_REACT_SESSION_COOKIE = "sc_react_session"


_REACT_SESSION_MAX_AGE_SECONDS = int(os.environ.get("SC_REACT_SESSION_DAYS", "30")) * 86400


_REACT_SESSION_SECRET = (
    os.environ.get("SC_REACT_SESSION_SECRET")
    or os.environ.get("APP_SESSION_SECRET")
    or os.environ.get("GOOGLE_CLIENT_SECRET")
    or secrets.token_urlsafe(32)
)


_react_session_serializer = URLSafeTimedSerializer(_REACT_SESSION_SECRET, salt="sc-react-session")


def _read_react_session(request: Request) -> dict[str, str] | None:
    """Return {"sid", "email", "name"} when the request carries a valid,
    unexpired signed session cookie, else None (missing/invalid/forged/
    expired)."""
    raw = request.cookies.get(_REACT_SESSION_COOKIE)
    if not raw:
        return None
    try:
        return _react_session_serializer.loads(raw, max_age=_REACT_SESSION_MAX_AGE_SECONDS)
    except (BadSignature, SignatureExpired):
        return None


def _require_identity(request: Request) -> str:
    """The caller's VERIFIED identity, from the HMAC-signed session cookie.

    Every endpoint that reads or writes per-user storage must key off this
    rather than an `identity` the client sends. s3_store enforces access
    control in application code - a user's data is private only because
    nothing reads outside their own users/<safe_id>/ prefix - so letting the
    client name the prefix let anyone list and load anyone else's saved deal
    by changing an email in a query string.

    Note this is only as strong as the sign-in that issued the cookie: under
    the "temporary sign-in" fallback (/api/auth/dummy, used when Google isn't
    configured) the email is self-declared and unverified by design. With
    Google configured the identity is verified, and the cookie is signed
    either way, so a user can no longer read a DIFFERENT identity's data
    without having signed in as them.
    """
    session = _read_react_session(request)
    if session is None:
        raise HTTPException(status_code=401, detail="Not signed in.")
    return session["email"]


# Every metric a covenant can test: the catalogue plus the ECL / net-yield figures.
REVOLVING_COVENANT_METRICS = {
    **{k: (m.label, m.kind) for k, m in REVOLVING_METRICS.items()},
    **_REVOLVING_EXTRA_METRICS,
}


# Canonical template fields the Lending engine requires (see LENDING_CONFIG).
REQUIRED_FIELDS = [
    "Loan ID",
    "Currency",
    "Disbursement Date",
    "Expected Completion Date",
    "Principal Value",
    "Expected Interest",
    "Total Paid",
]


class GeneralInputsBody(BaseModel):
    extractionDate: str | None = None
    daysAfterTerm: int = 90
    minLoansPerCohort: int = 10
    # Optional "YYYY-MM" cohort range for the LTV Calculator's interest and
    # 95th %ile loss inputs only (UeAnalysis.avg_interest_pct,
    # LtvAnalysis.percentile_95_losses) - the cohorts table and every other
    # tab still use the whole book. Blank = no limit on that end.
    ltvCohortFrom: str | None = None
    ltvCohortTo: str | None = None
    # Which date each row's money columns convert to USD at (the row's
    # currency comes from the mapped "Currency" field): "as_of" = the
    # extraction date for every row, "row" = the row's Disbursement Date.
    fxBasis: str = "as_of"


class DerivedColumn(BaseModel):
    name: str = Field(..., description="New column label (used as a mapping source).")
    formula: str = Field(
        ...,
        description=(
            "Safe arithmetic formula over source columns, "
            "e.g. 'Gross Loan Value - Principal Value'."
        ),
    )


class LendingAnalyseIngest(BaseModel):
    ingestId: str = Field(..., description="Id returned by POST /api/ingest.")
    mapping: dict[str, str] = Field(
        ..., description="Template field key -> raw source column name."
    )
    derivedColumns: list[DerivedColumn] = Field(
        default_factory=list,
        description=(
            "Columns to derive server-side (name + formula) and add to the source "
            "columns the mapping can reference."
        ),
    )


class ChartSpecBody(BaseModel):
    """One Custom Visualizations chart card, already aggregated client-side
    (web/src/lib/chartAggregate.ts) - only used by the /api/export/*
    endpoints, which turn these into scripts/export_workbook.py's
    _write_custom_charts_sheet input format. Ignored by the analyse
    endpoints (charts render straight from the analyse response client-side)."""

    title: str
    kind: str = Field(..., description="'Line', 'Bar', 'Area', or 'Scatter'.")
    xCol: str
    yCol: str
    colorCol: str | None = None
    data: list[dict[str, Any]] = Field(
        default_factory=list, description="Aggregated rows keyed by xCol/yCol[/colorCol]."
    )


class UeSegmentCostsBody(BaseModel):
    """One country's UE cost assumptions (decimals, as UeModelInputsBody)."""

    upfrontCostPct: float = Field(0, ge=0)
    ongoingCostPct: float = Field(0, ge=0)
    financingCostPct: float = Field(0, ge=0)
    facilityFeePct: float = Field(0, ge=0)
    hedgeCostPct: float = Field(0, ge=0)


class UeSegmentInputsBody(BaseModel):
    """UE > By Country & Product's inputs, written to the export's
    'UE Inputs by Country' tab so its formulas start from what's on screen."""

    countries: dict[str, UeSegmentCostsBody] = Field(default_factory=dict)
    lossChoice: Literal["Actual", "Proxy", "Input"] = "Actual"
    lossInputPct: float | None = Field(None, ge=0)
    minMatured: int = Field(50, ge=0)


class LendingAnalyseBody(BaseModel):
    rows: list[dict[str, Any]] = Field(
        default_factory=list, description="Mapped rows keyed by canonical template field names."
    )
    generalInputs: GeneralInputsBody = Field(default_factory=GeneralInputsBody)
    ingest: LendingAnalyseIngest | None = None
    exportCharts: list[ChartSpecBody] = Field(default_factory=list)
    dedupeById: bool = False
    segmentFilter: dict[str, list[str]] = Field(
        default_factory=dict,
        description="Summary tab filter: {'Country'|'Product': values to keep}. A missing or "
        "empty list keeps every value. Applied before anything is computed.",
    )
    selectedCohorts: list[str] | None = Field(
        default=None,
        description="Cohort month labels (e.g. '2025-06-01') to restrict the analysis to - "
        "the Cohorts tab's selection. None/empty means every cohort, same as today.",
    )
    # Optional [{role, content}] chat turns, so /api/export/lending can include
    # the Ask AI transcript as an extra sheet (mirrors app.py's opt-in
    # "Include the Ask AI chat history" download). Ignored by /api/analyse.
    chatHistory: list[dict[str, Any]] = Field(default_factory=list)
    # The UE by Country & Product inputs (export only; ignored by /api/analyse).
    ueSegmentInputs: UeSegmentInputsBody | None = None


class RentalGeneralInputsBody(BaseModel):
    extractionDate: str | None = None
    daysAfterTerm: int = 0
    monthsSinceDefault: int = 3
    minLoansPerCohort: int = 20
    usefulLifeYears: float = 3.0
    churnStressMultiplier: float = 1.7
    # UE Model template costs: finance / facility fee / hedge in % p.a.;
    # upfront / ongoing / end as % of asset cost over the life.
    fundingCostPct: float = 0.13
    facilityFeePct: float = 0.02
    hedgeCostPct: float = 0.03
    upfrontCostPct: float = 0.01
    ongoingCostPct: float = 0.02
    endCostPct: float = 0.0
    fxDevalPct: float | None = None
    # FX discount, max 50%; None = by risk rating (Green/Orange 50%, Red 25%).
    fxDiscountPct: float | None = None
    # FX tenor: "guide_24m" (useful life capped at 24m) or "useful_life".
    fxTenorBasis: str = "guide_24m"
    # Analyst MRR / asset cost for the subscription margin; None = from tape.
    mrrOverCostOverride: float | None = None
    # Analyst MRR multiplier before the asset-type cap; None = churn 3y multiple.
    mrrMultiplierOverride: float | None = None
    # Analyst asset loss before stress; None = 95th %ile cohort loss.
    lossOverride: float | None = None
    # Cohorts need this many defaulted contracts to feed the 95th %ile LTV loss.
    minDefaultsPerCohort: int = 10
    # LTV Calculator asset type -> sector minimum loss and max MRR multiplier.
    assetType: str | None = None
    # FX build-up when fxDevalPct is not entered (LTV Calculator Receivables sheet).
    fxCountry: str | None = None
    fxRiskRating: str = "Orange"
    fxHedgeRate: float = 0.0
    fxHedgeType: str = "Roll"
    # Analyst-set LTV; None = the calculated LTV.
    proposedLtv: float | None = None
    # Depreciation life: "first_lease" (template) or "useful_life" (usefulLifeYears).
    depreciationBasis: str = "first_lease"
    # Data Checks "fix swapped dates": swap day/month back on the real-date
    # cells Excel converted month-first (see excel_swapped_dates_check).
    fixSwappedDates: bool = False
    debtService180d: float | None = None
    # Portfolio currency for the mapped monetary columns - see
    # app.py's portfolio_currency selectbox. Rescaled to USD (live rate,
    # _convert_to_usd) before the engine runs.
    currency: str | None = None
    # Client status value -> Lendable status (Open / Closed / Paid-off), from
    # the General Inputs status table (app.py's "Status mapping" editor).
    # None falls back to the engine's DEFAULT_STATUS_MAP.
    statusMap: dict[str, str] | None = None


class RentalAnalyseIngest(BaseModel):
    ingestId: str = Field(..., description="Id returned by POST /api/ingest.")
    mapping: dict[str, str] = Field(
        ..., description="Template field key -> raw source column name."
    )
    derivedColumns: list[DerivedColumn] = Field(default_factory=list)


class RentalAnalyseBody(BaseModel):
    rows: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Mapped rows keyed by canonical rental template field names.",
    )
    generalInputs: RentalGeneralInputsBody = Field(default_factory=RentalGeneralInputsBody)
    ingest: RentalAnalyseIngest | None = None
    exportCharts: list[ChartSpecBody] = Field(default_factory=list)
    dedupeById: bool = False
    # Optional Ask AI transcript for /api/export/rental - see LendingAnalyseBody.
    chatHistory: list[dict[str, Any]] = Field(default_factory=list)


class RevolvingScenarioBody(BaseModel):
    name: str
    rollRateMultiplier: float = Field(..., gt=0)
    lgdMultiplier: float = Field(..., gt=0)


class RevolvingCovenantBody(BaseModel):
    metric: str = Field(..., description="A revolving metric key, e.g. 'par91_total'.")
    operator: Literal["<=", ">="]
    limit: float


class RevolvingGeneralInputsBody(BaseModel):
    """Revolving model tunables; defaults from config.toml [revolving_defaults]."""

    asOfMonth: str | None = Field(None, description="'YYYY-MM'; None = last month in the data.")
    lgd: float = REVOLVING_DEFAULTS["lgd"]
    rollRateWindow: str = Field(
        REVOLVING_DEFAULTS["roll_rate_window"],
        description="A window name from config.toml [revolving_defaults.roll_rate_windows].",
    )
    ratioWindowMonths: int = Field(REVOLVING_DEFAULTS["ratio_window_months"], ge=1)
    writeoffWindowMonths: int = Field(REVOLVING_DEFAULTS["writeoff_window_months"], ge=1)
    minOutstandingInSample: float = REVOLVING_DEFAULTS["min_outstanding_in_sample"]
    minOutstandingPctOfPeak: float = Field(
        REVOLVING_DEFAULTS["min_outstanding_in_sample_pct_of_peak"], ge=0, le=1
    )
    ltvWindowMonths: int = Field(REVOLVING_DEFAULTS["ltv_window_months"], ge=1)
    stressPercentile: float = Field(REVOLVING_DEFAULTS["stress_percentile"], ge=0, le=1)
    denominatorLagMonths: int = Field(REVOLVING_DEFAULTS["denominator_lag_months"], ge=0)
    laggedBlendWeight: float = Field(REVOLVING_DEFAULTS["lagged_blend_weight"], ge=0, le=1)
    lossRateBasis: Literal["Naive", "Blended", "Lagged"] = REVOLVING_DEFAULTS["loss_rate_basis"]
    lgdBasis: Literal["Input", "Recoveries"] = REVOLVING_DEFAULTS["lgd_basis"]
    costOfFundsPct: float = Field(REVOLVING_DEFAULTS["cost_of_funds_pct"], ge=0)
    opexPct: float = Field(REVOLVING_DEFAULTS["opex_pct"], ge=0)
    advanceHaircut: float = Field(REVOLVING_DEFAULTS["advance_haircut"], ge=0, le=1)
    backtestMinHistoryMonths: int = Field(REVOLVING_DEFAULTS["backtest_min_history_months"], ge=1)
    earlyWarningLookbackMonths: int = Field(
        REVOLVING_DEFAULTS["early_warning_lookback_months"], ge=1
    )
    earlyWarningThreshold: float = Field(REVOLVING_DEFAULTS["early_warning_threshold"], ge=0)
    scenarios: list[RevolvingScenarioBody] = Field(
        default_factory=lambda: [
            RevolvingScenarioBody(
                name=s["name"],
                rollRateMultiplier=s["roll_rate_multiplier"],
                lgdMultiplier=s["lgd_multiplier"],
            )
            for s in REVOLVING_DEFAULTS["scenarios"]
        ]
    )
    covenants: list[RevolvingCovenantBody] = Field(
        default_factory=lambda: [
            RevolvingCovenantBody(**c) for c in REVOLVING_DEFAULTS.get("covenants", [])
        ]
    )


class RevolvingAnalyseBody(BaseModel):
    rows: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Monthly rows keyed by the Outputs field names (report_month, ...).",
    )
    generalInputs: RevolvingGeneralInputsBody = Field(default_factory=RevolvingGeneralInputsBody)
    ingest: LendingAnalyseIngest | None = None


RENTAL_REQUIRED_COLUMNS = [
    "contract_id",
    "asset_id",
    "start_date",
    "status",
    "downpayment",
    "monthly_expected_payment",
    "total_paid",
    "cost_of_asset",
]


# Minimal mirrors of app.py's LENDING_CONFIG/RENTAL_CONFIG, holding only the
# 3 keys quality_checks.py's _step2_data_quality_checks actually reads
# (id_field, input_columns, primary_date_field). app.py itself can't be
# imported here - it's a top-level Streamlit script that renders UI on
# import - so these are kept in sync by hand with app.py's definitions.
LENDING_DQ_CONFIG = {
    "id_field": "Loan ID",
    "input_columns": [
        ("Loan ID", True),
        ("Disbursement Date", True),
        ("Expected Completion Date", True),
        ("Principal Value", True),
        ("Expected Interest", True),
        ("Gross Loan Value", False),
        ("Expected Fee", False),
        ("Total Paid", True),
        ("Total Due", False),
        ("Loan Status", False),
        ("Days Late", False),
        ("Term (days)", False),
    ],
    "primary_date_field": "Disbursement Date",
}


RENTAL_DQ_CONFIG = {
    "id_field": "contract_id",
    "input_columns": [(c, True) for c in RENTAL_REQUIRED_COLUMNS_LIST]
    + [(c, False) for c in RENTAL_OPTIONAL_COLUMNS],
    "primary_date_field": "start_date",
}


# In-memory registry of ingested uploads. A real file upload stores its parsed
# DataFrame here keyed by a short-lived id; the analyse endpoints then look it
# up, apply the user's column mapping, and run the engine. Kept tiny so we do
# not linger on the user's data longer than the interaction needs it.
INGESTS: dict[str, pd.DataFrame] = {}


# Parallel registry of each ingest's original bytes/filename - kept
# alongside the parsed DataFrame only so a save/share snapshot can persist
# and later re-parse the exact original upload (s3_store.py stores the
# raw file, matching app.py's own save/resume/share model). bytes is None
# for an ingest with no original file (a merge or warehouse-fetch result) -
# see _ingest_raw_bytes, which fills it in lazily on first actual need.
INGEST_RAW: dict[str, tuple[bytes | None, str]] = {}


# Each ingest's _register_ingest payload (columns/rowCount/preview/sheet),
# stored with a save/share so restoring it needn't download the data.
INGEST_INFO: dict[str, dict[str, Any]] = {}


# Restored saved runs whose data hasn't been downloaded yet:
# ingestId -> (load_bytes, info, lock). _get_ingest moves one into INGESTS on
# first read; the lock stops two concurrent first reads loading it twice.
_PENDING_INGESTS: dict[str, tuple[Any, dict[str, Any], threading.Lock]] = {}


# Both registries are bounded, because nothing else ever removes from them:
# an ingest has no "session ended" signal (the browser can close mid-deal, and
# a save/share may re-register the same id much later), so without a cap a
# long-running task accumulates every loan tape and every original upload it
# has ever seen until it is OOM-killed. That also contradicts the intent
# above - "we do not linger on the user's data longer than the interaction
# needs it" - which was a comment, not behaviour.
#
# Eviction is oldest-first by last use, and additionally drops anything idle
# past the TTL, so a busy hour cannot push out an ingest someone is still
# working on while an abandoned one survives. Both registries are keyed
# identically and evicted together, so _ingest_raw_bytes can never find raw
# bytes for a DataFrame that is gone (or vice versa).
# Largest upload accepted, before parsing. The parse is fully in memory and a
# DataFrame is several times its source file, so without a ceiling one large
# upload can OOM the task regardless of how few are retained.
_MAX_UPLOAD_BYTES = int(os.environ.get("SC_MAX_UPLOAD_MB", "200")) * 1024 * 1024


_INGEST_MAX = int(os.environ.get("SC_INGEST_MAX", "32"))


_INGEST_TTL_SECONDS = int(os.environ.get("SC_INGEST_TTL_HOURS", "8")) * 3600


# Two clocks on purpose. LRU order uses a monotonic counter, not the wall
# clock: time.time() has ~15ms resolution on Windows, so several ingests
# registered in the same tick share a timestamp and min() then evicts an
# arbitrary one - including the one the user is actively analysing. The wall
# clock is kept only for the TTL, where coarse resolution is irrelevant.
_INGEST_LAST_USED: dict[str, float] = {}


_INGEST_USE_SEQ: dict[str, int] = {}


_ingest_use_counter = itertools.count()


# Sync routes run on a threadpool, so eviction's walk over these dicts can race
# another request's insert ("dictionary changed size during iteration").
# Reentrant because _register_ingest holds it while calling touch/evict.
_INGEST_LOCK = threading.RLock()


# ingestId -> (settings key, raw frame it was computed from, (df, fx_warning, c)).
# Only the LAST engine run per upload is kept, so memory is bounded by the
# ingest cap: analyse -> chat -> export on the same settings runs the engine
# once instead of per request. Dropped with its ingest (see _drop_ingest).
_ENGINE_CACHE: dict[str, tuple[str, pd.DataFrame, tuple[Any, ...]]] = {}


# The body fields the engine result depends on; export charts, chat history
# and the chat-only fields don't change it, so they stay out of the key.
_ENGINE_KEY_FIELDS = {"ingest", "generalInputs", "dedupeById", "selectedCohorts", "segmentFilter"}


def _cached_pipeline(model: str, body: BaseModel, run) -> tuple[Any, ...]:
    """(df, fx_warning, c) for this ingest + settings, computing via `run()`
    only on a miss. Consumers only read these objects (verified: nothing
    downstream mutates them in place), so sharing one result is safe."""
    ingest = getattr(body, "ingest", None)
    # Direct `rows` payload (nothing stable to key on), or an Ask AI what-if.
    if ingest is None or getattr(body, "_skip_cache", False):
        return run()
    key = model + json.dumps(
        body.model_dump(include=_ENGINE_KEY_FIELDS, mode="json"), sort_keys=True, default=str
    )
    raw = _get_ingest(ingest.ingestId)
    hit = _ENGINE_CACHE.get(ingest.ingestId)
    # Identity check on the raw frame: a sheet re-parse re-registers the same id.
    if hit is not None and hit[0] == key and raw is not None and hit[1] is raw:
        _touch_ingest(ingest.ingestId)
        return hit[2]
    result = run()
    with _INGEST_LOCK:
        # Only if the upload wasn't evicted/replaced while the engine ran.
        if raw is not None and INGESTS.get(ingest.ingestId) is raw:
            _ENGINE_CACHE[ingest.ingestId] = (key, raw, result)
    return result


def _touch_ingest(ingest_id: str) -> None:
    """Mark an ingest as in-use so eviction treats it as live."""
    with _INGEST_LOCK:
        _INGEST_LAST_USED[ingest_id] = time.time()
        _INGEST_USE_SEQ[ingest_id] = next(_ingest_use_counter)


def _evict_ingests() -> None:
    """Drop expired ingests, then the least-recently-used until under cap."""
    with _INGEST_LOCK:
        now = time.time()
        for key in [k for k, t in _INGEST_LAST_USED.items() if now - t > _INGEST_TTL_SECONDS]:
            _drop_ingest(key)
        while len(INGESTS.keys() | _PENDING_INGESTS.keys()) > _INGEST_MAX:
            oldest = min(_INGEST_USE_SEQ, key=_INGEST_USE_SEQ.get, default=None)
            if oldest is None:
                break
            _drop_ingest(oldest)


def _drop_ingest(ingest_id: str) -> None:
    with _INGEST_LOCK:
        INGESTS.pop(ingest_id, None)
        INGEST_RAW.pop(ingest_id, None)
        INGEST_INFO.pop(ingest_id, None)
        _PENDING_INGESTS.pop(ingest_id, None)
        _ENGINE_CACHE.pop(ingest_id, None)
        _INGEST_LAST_USED.pop(ingest_id, None)
        _INGEST_USE_SEQ.pop(ingest_id, None)


def _get_ingest(ingest_id: str) -> pd.DataFrame | None:
    """INGESTS.get + keep-alive, so an ingest being actively analysed is not
    evicted out from under the user by other uploads. Downloads and parses a
    restored run's data here on first read (see _register_pending_ingest)."""
    pending = _PENDING_INGESTS.get(ingest_id)
    if pending is not None:
        load_bytes, info, lock = pending
        with lock:
            if ingest_id in _PENDING_INGESTS:
                try:
                    file_bytes = load_bytes()
                except Exception as exc:
                    # Stays pending, so a retry can succeed after a blip.
                    raise HTTPException(
                        status_code=502, detail=f"Could not download this saved run's data: {exc}"
                    ) from exc
                _register_ingest(
                    file_bytes,
                    info["name"],
                    sheet=info.get("sheet"),
                    ingest_id=ingest_id,
                    enforce_size_cap=False,
                )
                _PENDING_INGESTS.pop(ingest_id, None)
    df = INGESTS.get(ingest_id)
    if df is not None:
        _touch_ingest(ingest_id)
    return df


def _default_sheet(sheets: list[str]) -> str | None:
    """Prefer "Data Input" when present (e.g. re-uploading this app's own
    export) rather than blindly taking whichever sheet is first."""
    if not sheets:
        return None
    return "Data Input" if "Data Input" in sheets else sheets[0]


def _parse_upload(
    file_bytes: bytes, name: str, sheet: str | None = None
) -> tuple[pd.DataFrame, list[str]]:
    """Parse an uploaded CSV or XLSX the same way the Streamlit app does
    (see app.py `_parse_uploaded` / `_read_tabular_file`): CSV straight via
    read_csv; XLSX reads `sheet` (defaulting to "Data Input" when present,
    else the first non-"_App Session" sheet - "_App Session" is this app's
    own hidden bookkeeping sheet in its exports, never loan-level data), and
    falls back to a lower header row when the parse leaves a majority of
    "Unnamed: N" columns (i.e. a title/banner row above the real headers).
    Returns (df, pickable_sheets) - pickable_sheets is always [] for a CSV.

    `pd.ExcelFile()` reads the whole workbook's shared-strings table and
    sheet index up front, not just the one sheet asked for - on a large,
    many-sheet workbook that open can cost far more than parsing the sheet
    itself (measured ~11s open vs ~6s parse on a 23MB, 12-sheet file). This
    used to run twice per request (once here, once in a separate sheet-list
    helper called right before/after it) for no benefit; returning the sheet
    list from this same open means every caller pays that cost once.

    engine="calamine" (python-calamine, a Rust reader) vs pandas' openpyxl
    default: ~16x faster end-to-end on a real 23.8MB/39k-row/27-col upload
    (49.7s -> 3.0s; the open alone was 38.7s under openpyxl), with output
    verified byte-identical (df.equals() True across every row/column) on
    that same file - openpyxl's slowness scales badly with workbook size
    since it eagerly builds an in-memory object model of the whole file."""
    if name.lower().endswith(".csv"):
        return _drop_blank_rows(pd.read_csv(io.BytesIO(file_bytes))), []
    xls = pd.ExcelFile(io.BytesIO(file_bytes), engine="calamine")
    pickable = [s for s in xls.sheet_names if s != "_App Session"]
    if sheet is not None and sheet not in pickable:
        raise ValueError(
            f"'{sheet}' isn't a sheet in this file. Available: {', '.join(pickable) or 'none'}"
        )
    if sheet is None:
        sheet = _default_sheet(pickable)
    df = xls.parse(sheet)
    unnamed_frac = sum(str(c).startswith("Unnamed:") for c in df.columns) / max(len(df.columns), 1)
    if unnamed_frac >= 0.5:
        preview = xls.parse(sheet, header=None, nrows=10)
        for i in range(1, len(preview)):
            row = preview.iloc[i]
            if (
                row.notna().mean() > 0.7
                and row.dropna().map(lambda v: isinstance(v, str)).mean() > 0.7
            ):
                df = xls.parse(sheet, header=i)
                break
    return _drop_blank_rows(df), pickable


def _drop_blank_rows(df: pd.DataFrame) -> pd.DataFrame:
    """Drop rows with nothing in them. The SC templates pre-fill helper
    formulas (Reached T+n?, Cohort, Term) far below the data; their cached
    value on an empty row is "", so those rows used to count as loans with
    no dates (45k phantom loans on one real tape) and crashed the export."""
    blank = df.isna()
    for col in df.columns:
        s = df[col]
        if s.dtype == object or pd.api.types.is_string_dtype(s):
            blank[col] = blank[col] | s.astype(str).str.strip().eq("")
    keep = ~blank.all(axis=1)
    return df if keep.all() else df[keep].reset_index(drop=True)


def _frame_to_records(df: pd.DataFrame) -> list[dict[str, Any]]:
    """Serialize a DataFrame to JSON-safe records.

    Converts pandas scalars (Timestamp, numpy numbers, NaN) into plain Python
    values so the result is valid JSON for the React client.
    """
    out: list[dict[str, Any]] = []
    for rec in df.where(pd.notna(df), None).to_dict(orient="records"):
        cleaned: dict[str, Any] = {}
        for k, v in rec.items():
            col = str(k)
            # A datetime column can't hold None, so the .where above leaves NaT,
            # which the response serializer rejects (500).
            if v is None or v is pd.NaT:
                cleaned[col] = None
            elif isinstance(v, pd.Timestamp):
                cleaned[col] = v.isoformat()
            elif hasattr(v, "item"):
                try:
                    cleaned[col] = v.item()
                except (ValueError, OverflowError):
                    cleaned[col] = v
            else:
                cleaned[col] = v
        out.append(cleaned)
    return out


def _json_safe(value: Any) -> Any:
    """Recursively convert numpy/pandas objects to JSON-safe Python values."""
    if isinstance(value, pd.DataFrame):
        return _frame_to_records(value)
    if isinstance(value, pd.Series):
        return [_json_safe(v) for v in value.tolist()]
    if isinstance(value, np.ndarray):
        return [_json_safe(v) for v in value.tolist()]
    if value is None:
        return None
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v) for v in value]
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    if isinstance(value, np.generic):
        try:
            value = value.item()
        except (ValueError, OverflowError):
            return None
    # math.isnan explicitly, before the plain-scalar passthrough below: a
    # Python float('nan') - from scripts/summary_metrics.py's own division
    # guards (native floats, not numpy/pandas scalars) or from unwrapping
    # np.generic just above - would otherwise serialize as the bare `NaN`
    # token, which Python's json module accepts but JS JSON.parse rejects
    # outright, breaking every fetch() call that hits this field.
    if isinstance(value, float) and math.isnan(value):
        return None
    if isinstance(value, (str, int, float, bool)):
        return value
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return value


def _register_ingest(
    file_bytes: bytes | None,
    name: str,
    sheet: str | None = None,
    ingest_id: str | None = None,
    df: pd.DataFrame | None = None,
    enforce_size_cap: bool = True,
) -> dict[str, Any]:
    """Parse+register a raw upload (new, re-parsed at a different sheet, or
    restored from a save/share snapshot) and return the ingest response
    payload. Shared by /api/ingest, the sheet picker and the profile/share
    restore endpoints so all of them produce a real, independently-analysable
    ingestId the same way. Passing `ingest_id` re-uses that id (the sheet
    picker re-parsing the same upload) instead of minting a new one.

    Passing `df` skips parsing `file_bytes` and registers that DataFrame
    directly - for merge_ingest/redshift_table, which already have the
    result DataFrame in memory and would otherwise pay to serialize it to
    CSV just to have "file bytes" to store, and (before `df` existed at all)
    immediately re-parse those same bytes right back into a DataFrame for no
    benefit. `file_bytes` may be None in this case - see _ingest_raw_bytes,
    which computes and caches it lazily the first time something (Save/
    Share) actually needs real bytes, instead of paying to_csv()'s cost
    (measured ~190s for a 2M-row fetch) on every such ingest whether or not
    it's ever saved/shared.

    `enforce_size_cap=False` is for save/share restores only: those bytes
    were already accepted once (a capped upload, or a warehouse/merge frame
    serialized at save time, which can be far past the cap)."""
    if df is None:
        # Every byte-based source (upload, Drive, link, save/share restore)
        # lands here, so the cap is checked once, before the in-memory parse.
        # ponytail: Drive/link downloads are still buffered whole before this
        # check; stream with a byte limit if remote files that big turn up.
        if enforce_size_cap and len(file_bytes) > _MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=(
                    f"File is too large ({len(file_bytes) / 1024 / 1024:.0f}MB). "
                    f"The limit is {_MAX_UPLOAD_BYTES // 1024 // 1024}MB."
                ),
            )
        try:
            df, sheets = _parse_upload(file_bytes, name, sheet)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"Could not parse file: {exc}") from exc
    else:
        sheets = []
    if df.empty:
        raise HTTPException(status_code=422, detail="File parsed with no rows.")
    df.columns = [str(c) for c in df.columns]
    ingest_id = ingest_id or uuid.uuid4().hex[:12]
    info = _json_safe(
        {
            "ingestId": ingest_id,
            "name": name,
            "columns": list(df.columns),
            "rowCount": int(len(df)),
            "preview": _frame_preview(df),
            # Which sheets the user may switch between, and which one produced
            # the columns/preview above. Both empty/None for a CSV.
            "sheets": sheets,
            "sheet": sheet if (sheet and sheet in sheets) else _default_sheet(sheets),
        }
    )
    with _INGEST_LOCK:
        INGESTS[ingest_id] = df
        INGEST_RAW[ingest_id] = (file_bytes, name)
        INGEST_INFO[ingest_id] = info
        _ENGINE_CACHE.pop(ingest_id, None)
        _touch_ingest(ingest_id)
        _evict_ingests()
    return info


def _ingest_raw_bytes(ingest_id: str) -> tuple[bytes, str]:
    """Return (file_bytes, name) for a registered ingest, only used by
    Save/Share (and the sheet picker, for a real upload). A normal file
    upload already has real bytes from the moment it's registered; a merge
    or warehouse-fetch result doesn't (see _register_ingest), so this
    computes and caches its CSV serialization here, the first time it's
    actually needed, rather than eagerly for every such ingest regardless of
    whether anyone ever saves or shares it.

    A restored run that hasn't been read yet hands back its saved bytes
    as-is: parsing the whole file into a DataFrame just to return the bytes
    it came from spiked memory enough to kill the task when sharing a large
    saved deal."""
    pending = _PENDING_INGESTS.get(ingest_id)
    if pending is not None:
        load_bytes, info, _ = pending
        _touch_ingest(ingest_id)
        try:
            return load_bytes(), info["name"]
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Could not download this saved run's data: {exc}"
            ) from exc
    raw = INGEST_RAW.get(ingest_id)
    if raw is None:
        raise HTTPException(status_code=404, detail="ingestId not found (upload may have expired).")
    _touch_ingest(ingest_id)
    file_bytes, name = raw
    if file_bytes is not None:
        return file_bytes, name
    df = _get_ingest(ingest_id)
    if df is None:
        raise HTTPException(status_code=404, detail="ingestId not found (upload may have expired).")
    file_bytes = df.to_csv(index=False).encode("utf-8")
    with _INGEST_LOCK:
        if ingest_id in INGESTS:  # not evicted while to_csv ran
            INGEST_RAW[ingest_id] = (file_bytes, name)
    return file_bytes, name


def _frame_preview(df: pd.DataFrame) -> list[list[Any]]:
    """First ~6 rows as lists, JSON-safe (used for the client's preview grid).

    Slices to 6 rows *before* computing the null mask - `pd.notna(df)` scans
    every cell of whatever's passed in, so doing it on the full frame first
    (as this used to) meant a 2M-row Snowflake fetch paid for a 2M-row null
    scan just to preview 6 rows of it."""
    head = df.head(6)
    rows: list[list[Any]] = []
    for rec in head.where(pd.notna(head), None).to_dict(orient="records"):
        row = []
        for v in rec.values():
            if v is None:
                row.append(None)
            elif isinstance(v, pd.Timestamp):
                row.append(v.isoformat())
            elif hasattr(v, "item"):
                try:
                    row.append(v.item())
                except (ValueError, OverflowError):
                    row.append(v)
            else:
                row.append(v)
        rows.append(list(row))
    return rows


# A mapping value starting with this is a typed-in constant for every row
# (e.g. "typed:KES" for Currency), not a source column name.
TYPED_VALUE_PREFIX = "typed:"


def _canonical_rows_from_mapping(
    raw: pd.DataFrame,
    mapping: dict[str, str],
    derived_columns: list[dict[str, Any]] | None = None,
) -> pd.DataFrame:
    """Build the canonical (template-field-keyed) DataFrame from a raw uploaded
    DataFrame and the user's field->source-column mapping. Mirrors app.py's
    mapping form: each template field pulls its source column's values into a
    canonical key. Missing columns / unmapped required fields surface as
    validation errors. This only selects/reorders columns - no analysis math
    lives here. Optional ``derived_columns`` ([{name, formula}]) are computed
    deterministically onto the raw frame first, so a derived name becomes a
    first-class source column the mapping can reference (see derive_columns.py)."""
    if derived_columns:
        from .derive_columns import FormulaError, apply_derived_columns

        try:
            raw = apply_derived_columns(raw, derived_columns)
        except FormulaError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not mapping:
        raise HTTPException(status_code=422, detail="No column mapping provided.")
    reverse: dict[str, list[str]] = {}
    typed: dict[str, str] = {}
    for field, src in mapping.items():
        if not src:
            continue
        if src.startswith(TYPED_VALUE_PREFIX):
            typed[field] = src[len(TYPED_VALUE_PREFIX) :].strip()
            continue
        reverse.setdefault(src, []).append(field)
    missing_srcs = [src for src in reverse if src not in raw.columns]
    if missing_srcs:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Mapping references missing source columns: {', '.join(missing_srcs)}. "
                f"This request carried {len(derived_columns or [])} derived column(s)"
                + (f" ({', '.join(d['name'] for d in derived_columns)})" if derived_columns else "")
                + f"; the file has {len(raw.columns)} columns. If these were AI-derived "
                "columns, their formulas were lost (typical of a deal saved before derived "
                "columns were stored): re-create them under Column Mapping > Ask AI to derive "
                "a column, then map them again."
            ),
        )
    # Build the canonical frame by selecting/renaming whole columns - never by
    # materialising Python lists of 3M+ values (the old `raw[src].tolist()` +
    # `[dict(zip(...))...]` + `pd.DataFrame(rows)` round-trip took ~20s and a
    # ~1GB dict spike on a 3M-row tape for exactly the same result). Column
    # order here matches the mapping's insertion order, as before.
    if not reverse:
        return pd.DataFrame()
    out = pd.DataFrame({f: raw[src] for src, fields in reverse.items() for f in fields})
    for field, value in typed.items():
        out[field] = value
    return out


def _derived_dicts(derived: list | None) -> list[dict[str, Any]]:
    """Normalise a list of DerivedColumn pydantic models (or plain dicts) into
    [{name, formula}] for apply_derived_columns."""
    if not derived:
        return []
    out = []
    for d in derived:
        name = getattr(d, "name", None) or (d.get("name") if isinstance(d, dict) else None)
        formula = getattr(d, "formula", None) or (d.get("formula") if isinstance(d, dict) else None)
        if name and formula:
            out.append({"name": name, "formula": formula})
    return out


LENDING_DATE_FIELDS = {"Disbursement Date", "Expected Completion Date"}


# Monetary canonical fields rescaled when a non-USD portfolio currency is
# selected - mirrors app.py's CURRENCY_FIELDS. Covers both models; only
# whichever columns are present in the loaded file are touched.
CURRENCY_FIELDS = {
    "Principal Value",
    "Expected Interest",
    "Gross Loan Value",
    "Expected Fee",
    "Total Paid",
    "Total Due",
    "Principal Outstanding",
    "downpayment",
    "total_contract_value",
    "monthly_expected_payment",
    "amount_expected_to_date",
    "total_paid",
    "cost_of_asset",
    "current_asset_value",
    "recovery_amount",
}


# Process-level FX cache, keyed by the API URL. A plain dict+timestamp rather
# than Streamlit's @st.cache_data (integrations.py is imported by app.py and
# pulls in streamlit at module load, so it can't be used here). One entry for
# the one configured endpoint; TTL from config.FX["cache_ttl_seconds"].
_FX_CACHE: dict[str, tuple[float, dict]] = {}


def _fetch_usd_fx_rates() -> dict:
    """Live USD rates from the same free, keyless endpoint app.py uses
    (config.FX["api_url"]). Returns {currency_code: units per 1 USD}, cached
    for config.FX["cache_ttl_seconds"] so repeated runs don't re-hit it."""
    url = FX["api_url"]
    now = time.time()
    cached = _FX_CACHE.get(url)
    if cached and now - cached[0] < FX["cache_ttl_seconds"]:
        return cached[1]
    resp = requests.get(url, timeout=FX["request_timeout_seconds"], verify=_ca_bundle_path())
    resp.raise_for_status()
    data = resp.json()
    if data.get("result") != "success":
        raise ValueError(f"FX API returned {data.get('result', 'an error')}")
    rates = data["rates"]
    _FX_CACHE[url] = (now, rates)
    return rates


def _convert_to_usd(df: pd.DataFrame, currency: str | None) -> tuple[pd.DataFrame, str | None]:
    """Rescale the monetary columns of `df` from `currency` to USD in place,
    returning (df, warning). USD/None/blank is a no-op.

    Matches app.py: the rate is units of `currency` per 1 USD, so each money
    column is divided by it. A missing rate or a failed lookup does NOT abort
    the run - the figures stay in the original currency and a warning is
    returned for the UI, exactly as Streamlit shows a st.warning there."""
    code = (currency or "").strip().upper()
    if not code or code == "USD":
        return df, None
    try:
        rate = _fetch_usd_fx_rates().get(code)
    except (requests.RequestException, ValueError) as exc:
        return df, (
            f"Couldn't fetch a live {code}/USD exchange rate ({exc}) - "
            f"figures are in {code}, not converted."
        )
    if not rate:
        return df, (
            f"No live rate available for {code} right now - figures are in {code}, not converted."
        )
    converted = [c for c in CURRENCY_FIELDS if c in df.columns]
    for col in converted:
        df[col] = df[col] / rate
    return df, None


# Canonical money/numeric fields the engine does arithmetic on directly (UE
# analysis divides these; process_data_input only coerces a couple itself).
# Mirrors app.py's LENDING_CONFIG["numeric_fields"] - and the Streamlit path
# coerces with the same _clean_numeric()/_coerce_dates() helpers, so this keeps
# the two entry points consistent when a source file formats money as quoted,
# comma-separated strings like "85,000" instead of plain numbers.
LENDING_NUMERIC_FIELDS = {
    "Principal Value",
    "Expected Interest",
    "Gross Loan Value",
    "Expected Fee",
    "Total Paid",
    "Total Due",
    "Principal Outstanding",
    "Days Late",
    "Term (days)",
}


def _resolve_lending_df(body: LendingAnalyseBody) -> tuple[pd.DataFrame, str | None]:
    """Return the canonical template-field-keyed DataFrame to analyse, from
    either a direct ``rows`` payload or an ``ingest`` (raw upload + mapping),
    plus any non-fatal FX-conversion warning (None when converted/not needed).

    Date columns are coerced here, before returning - not left to
    process_data_input's own internal coercion - because GeneralInputs'
    extraction_date default (df["Disbursement Date"].max(), used whenever
    the caller omits extractionDate) reads the date column before
    process_data_input ever runs. A raw string column there breaks with a
    plain "str - Timedelta" TypeError deep in date arithmetic; mirrors
    app.py's own _coerce_dates(raw, DATE_FIELDS, dayfirst) call, which runs
    on the raw upload for the same reason."""
    if body.ingest:
        raw = _get_ingest(body.ingest.ingestId)
        if raw is None:
            raise HTTPException(
                status_code=404, detail="ingestId not found (upload may have expired)."
            )
        mapped = _canonical_rows_from_mapping(
            raw, body.ingest.mapping, _derived_dicts(body.ingest.derivedColumns)
        )
        missing = [f for f in REQUIRED_FIELDS if f not in mapped.columns]
        if missing:
            raise HTTPException(
                status_code=422,
                detail=f"Missing required template fields in your mapping: {', '.join(missing)}",
            )
        df = mapped
    else:
        if not body.rows:
            raise HTTPException(status_code=400, detail="No rows provided.")
        missing = [f for f in REQUIRED_FIELDS if not any(f in (r or {}) for r in body.rows)]
        if missing:
            raise HTTPException(
                status_code=422,
                detail=f"Missing required template fields in payload rows: {', '.join(missing)}",
            )
        data = {f: [r.get(f) for r in body.rows] for f in REQUIRED_FIELDS}
        # Include any optional canonical columns present in the payload.
        for f in body.rows[0]:
            if f not in data:
                data[f] = [r.get(f) for r in body.rows]
        df = pd.DataFrame(data)
    # Data-Checks "Deduplicate" action (mirrors app.py's
    # raw.drop_duplicates(subset=id_field, keep="first") when the
    # duplicate_loan_id checkbox is checked) - applied to the canonical ID
    # field before dates are coerced, exactly like Streamlit.
    if body.dedupeById and "Loan ID" in df.columns:
        df = df.drop_duplicates(subset=["Loan ID"], keep="first")
    for field in ("Country", "Product"):
        keep = body.segmentFilter.get(field)
        if keep and field in df.columns:
            df = df[df[field].astype("string").str.strip().isin(keep)]
    if df.empty:
        raise HTTPException(status_code=422, detail="No loans match the Country/Product filter.")
    # Coerce the canonical money/numeric fields, same as app.py's Streamlit path
    # (app.py:2981-2983): a source file that quotes money with commas/thousands
    # separators ("85,000") parses as text, and the UE analysis divides these
    # columns bare - leaving them as strings blows up with a 500.
    for col in LENDING_NUMERIC_FIELDS:
        if col not in df.columns or df[col].dtype == "float64":
            continue
        if df[col].dtype.kind in "iuf":
            # Already numeric (read_csv infers int/float) - coerce without the
            # astype(str)+regex detour in _clean_numeric, which dominated wall
            # time on multi-million-row tapes. Dtype matches the old string
            # round-trip exactly: integer columns stay int64, float16/32 upcast
            # to float64 (pd.to_numeric on the raw numeric column would leave a
            # float32 alone, unlike the old str->to_numeric path).
            if df[col].dtype.kind == "f":
                df[col] = df[col].astype("float64")
            else:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        else:
            # Money-with-commas/percent text ("85,000", "$1,200"): strip the
            # currency junk, then parse - same as the previous behaviour.
            df[col] = pd.to_numeric(_clean_numeric(df[col]), errors="coerce")
    df = _coerce_lending_dates(df, LENDING_DATE_FIELDS, dayfirst=True)
    gi = body.generalInputs
    as_of = pd.Timestamp(gi.extractionDate) if gi.extractionDate else df["Disbursement Date"].max()
    try:
        df, fx_warning, currencies = fx_history.convert_to_usd(
            df, sorted(CURRENCY_FIELDS), gi.fxBasis, as_of, "Disbursement Date"
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Currency conversion: {exc}") from exc
    except (requests.RequestException, warehouse.WarehouseError) as exc:
        raise HTTPException(
            status_code=502, detail=f"Couldn't load FX rates from Snowflake: {exc}"
        ) from exc
    df.attrs["fx_currencies"] = currencies
    df.attrs["fx_rates"] = df.attrs.get("fx_rates", [])
    return df, fx_warning


def _compute_lending(
    df: pd.DataFrame,
    gi_body: GeneralInputsBody,
    selected_cohorts: list[str] | None = None,
) -> dict[str, Any]:
    """Run the lending engine pipeline once and return every raw
    intermediate object (real DataFrames/GeneralInputs, not yet JSON-safe) -
    shared by both /api/analyse/lending (serializes to JSON) and
    /api/export/lending (feeds export_workbook.py's real Excel builder), so
    the pipeline itself runs in exactly one place."""
    gi_kwargs: dict[str, Any] = {
        "days_after_term": gi_body.daysAfterTerm,
        "min_loans_per_cohort": gi_body.minLoansPerCohort,
    }
    if gi_body.extractionDate:
        gi_kwargs["extraction_date"] = pd.Timestamp(gi_body.extractionDate)

    gi = GeneralInputs(df, **gi_kwargs)
    # A real per-loan "Term (days)" column supplied by the source file changes
    # which columns export_workbook.py writes as formulas vs raw values (see
    # its term_supplied param) - decided from the pre-process_data_input frame,
    # since process_data_input always adds a derived "Term (days)" itself.
    term_supplied = "Term (days)" in df.columns

    try:
        processed = process_data_input(df, gi.extraction_date, gi.days_after_term)
        # Cohorts-tab selection: restricts every downstream figure (cohorts
        # table itself, UE, LTV, Summary, checks, chat context) to just the
        # selected cohort-months, by filtering here - before build_cohorts/
        # UeAnalysis/LtvAnalysis ever see the rest. extraction_date above is
        # deliberately computed from the FULL, unfiltered df first (an
        # "as of" date for the whole portfolio, not scoped to the selection).
        if selected_cohorts:
            processed = processed[processed["Cohort"].isin(pd.to_datetime(selected_cohorts))]
        cohorts = build_cohorts(processed, min_matured=gi.min_loans_per_cohort)
        filtered = filter_cohorts(cohorts, gi.min_loans_per_cohort)
        ue = UeAnalysis(processed)
        ltv = LtvAnalysis(processed, filtered)
        ltv_range = (gi_body.ltvCohortFrom or None, gi_body.ltvCohortTo or None)
        ltv_interest = ue.avg_interest_pct(*ltv_range)
        ltv_loss = ltv.percentile_95_losses(*ltv_range)
        # The LTV tab's "include unfinished loans" option (Salmon-sheet basis).
        all_loans_losses = ltv.all_loans_cohort_losses(gi.min_loans_per_cohort)
        ltv_loss_all_loans = ltv.percentile_95_losses_all_loans(gi.min_loans_per_cohort, *ltv_range)
    except Exception as exc:  # engine failures -> 422 so the UI can surface them
        raise HTTPException(status_code=422, detail=f"Analysis failed: {exc}") from exc

    chart_data = cohorts.dropna(subset=["Loss Rate"]).copy()
    if not chart_data.empty:
        chart_data["Fee %"] = chart_data["Total Fee"] / chart_data["Total Principal"]
        chart_data["Interest %"] = chart_data["Total Interest"] / chart_data["Total Principal"]

    # The Summary tab's chart plots principal disbursed per cohort across ALL
    # loans (true origination volume) with the matured-only loss rate on top -
    # a different view from `cohorts` above, which is the Excel-faithful
    # matured-only pivot. Same call app.py's Summary tab makes.
    summary_cohorts = build_cohorts(
        processed, min_matured=gi.min_loans_per_cohort, matured_only=False
    )

    return {
        "gi": gi,
        "processed": processed,
        "cohorts": cohorts,
        "filtered": filtered,
        "ue": ue,
        "ltv": ltv,
        "ltv_interest": ltv_interest,
        "ltv_loss": ltv_loss,
        "ltv_loss_all_loans": ltv_loss_all_loans,
        "all_loans_losses": all_loans_losses,
        "gi_body": gi_body,
        "chart_data": chart_data,
        "summary_cohorts": summary_cohorts,
        "term_supplied": term_supplied,
    }


def _ltv_by_country(df: pd.DataFrame, c: dict, body: LendingAnalyseBody) -> list[dict]:
    """LTV Calculator inputs per mapped Country. One country: a single row
    with the portfolio figures (no extra run), so the UI can pick its FX
    country. 2+ countries: the same engine run on each country's loans, at the
    whole book's extraction date. ``weight`` = share of principal
    outstanding. ``fallback`` = too little matured data, so the portfolio's
    interest/loss/term are used instead. ``ltvCountry`` = the calculator's
    country name, or None when it has no FX history for this country."""
    if "Country" not in df.columns:
        return []
    names = df["Country"].astype("string").str.strip()
    codes = sorted(names.dropna().unique())
    if not codes:
        return []
    known = {k.casefold(): k for k in LTV_CALC_FX_DEVAL_TABLE}
    if len(codes) == 1:
        code = codes[0]
        return [
            {
                "country": code,
                "ltvCountry": known.get(LTV_COUNTRY_CODES.get(code.upper(), code).casefold()),
                "loans": int(len(df)),
                "fallback": False,
                "interest": c["ltv_interest"],
                "loss": c["ltv_loss"],
                "lossAllLoans": c["ltv_loss_all_loans"],
                "termDays": c["ltv"].as_dict().get("Average Term"),
                "outstanding": 0.0,
                "weight": 1.0,
            }
        ]
    gi_body = body.generalInputs.model_copy(
        update={"extractionDate": str(c["gi"].extraction_date.date())}
    )
    rows = []
    for code in codes:
        sub = df[names == code]
        row: dict[str, Any] = {
            "country": code,
            "ltvCountry": known.get(LTV_COUNTRY_CODES.get(code.upper(), code).casefold()),
            "loans": int(len(sub)),
        }
        try:
            sc = _compute_lending(sub, gi_body, body.selectedCohorts)
            metrics = lending_summary_metrics(
                sc["processed"], sc["gi"], sc["ue"].as_dict(), sc["ltv"].as_dict()
            )
            figures = {
                "interest": sc["ltv_interest"],
                "loss": sc["ltv_loss"],
                "lossAllLoans": sc["ltv_loss_all_loans"],
                "termDays": sc["ltv"].as_dict().get("Average Term"),
            }
            outstanding = metrics.get("principalOutstanding") or 0.0
        except HTTPException:
            figures, outstanding = {}, 0.0
        row["fallback"] = any(v is None or pd.isna(v) for v in figures.values()) or not figures
        if row["fallback"]:
            figures = {
                "interest": c["ltv_interest"],
                "loss": c["ltv_loss"],
                "lossAllLoans": c["ltv_loss_all_loans"],
                "termDays": c["ltv"].as_dict().get("Average Term"),
            }
        rows.append({**row, **figures, "outstanding": float(outstanding)})
    total = sum(r["outstanding"] for r in rows)
    for r in rows:
        r["weight"] = r["outstanding"] / total if total else 1 / len(rows)
    return rows


def _lending_pipeline(body: LendingAnalyseBody) -> tuple[pd.DataFrame, str | None, dict]:
    def run():
        df, fx_warning = _resolve_lending_df(body)
        c = _compute_lending(df, body.generalInputs, body.selectedCohorts)
        c["currencies"] = df.attrs.get("fx_currencies", [])
        c["fx_rates"] = df.attrs.get("fx_rates", [])
        c["ltv_by_country"] = _ltv_by_country(df, c, body)
        return df, fx_warning, c

    return _cached_pipeline("lending", body, run)


def _ue_model_payload(processed: pd.DataFrame, ue_data: dict) -> dict[str, Any]:
    """Served to the React UE Model sub-tab. Mirrors app.py's
    _render_ue_model_ai_tab's data-derived inputs so the browser can recompute
    every dependent figure on the fly when the user edits the manual cost /
    loss-rate assumptions (the IRR and derived tables all derive from these
    raw matured-loan aggregates + the UE metric set)."""
    principal = float(processed["Principal Value"].sum())
    revenue = float(processed["Expected Interest"].sum())
    origination_income = float(processed["Expected Fee"].sum())

    matured = processed[processed["Reached T+3?"]]
    matured_principal = float(matured["Principal Value"].sum())
    matured_revenue = float(matured["Expected Interest"].sum())
    matured_origination_income = float(matured["Expected Fee"].sum())
    matured_owed = matured_principal + matured_revenue + matured_origination_income
    matured_paid = float(matured["Total Paid"].sum())

    n_matured = int(len(matured))

    def _nan_safe(v: float) -> float | None:
        return None if (v is None or (isinstance(v, float) and np.isnan(v))) else v

    actual_loss_rate = (
        (matured_owed - matured_paid) / matured_owed if matured_owed else float("nan")
    )
    matured_term_m = (
        (matured["Term (days)"] * matured["Principal Value"]).sum() / matured_principal / 30.4375
        if matured_principal
        else float("nan")
    )

    return {
        "averageInterestPct": ue_data["Average Interest %"],
        "averageFeePct": ue_data["Average Fee %"],
        "averageExpectedTerm": ue_data["Average Expected Term"],
        "lossRateProxy": ue_data["Loss Rate Proxy (1-PvD)"],
        "principal": _nan_safe(principal),
        "revenue": _nan_safe(revenue),
        "originationIncome": _nan_safe(origination_income),
        "actualLossRate": _nan_safe(actual_loss_rate),
        "maturedPrincipal": _nan_safe(matured_principal),
        "maturedRevenue": _nan_safe(matured_revenue),
        "maturedOriginationIncome": _nan_safe(matured_origination_income),
        "maturedOwed": _nan_safe(matured_owed),
        "maturedPaid": _nan_safe(matured_paid),
        "maturedTermM": _nan_safe(matured_term_m),
        "nMatured": n_matured,
        "nTotal": int(len(processed)),
        "maturedGbvPct": (_nan_safe(matured_principal / principal) if principal else None),
        "costDefaults": {k: float(v) for k, v in UE_MODEL_COST_DEFAULTS.items()},
    }


def _ue_by_segment(processed: pd.DataFrame) -> list[dict[str, Any]]:
    """The UE Model's matured-loan aggregates (_ue_model_payload) per Country x
    Product (the screen and export add their own overall Total). Empty unless
    the book has 2+ countries or 2+ products - one group would only repeat the
    UE Model."""
    cols = [c for c in ("Country", "Product") if c in processed.columns]
    if not cols:
        return []
    keys = processed[cols].astype("string").apply(lambda s: s.str.strip()).fillna("(blank)")
    country = keys["Country"] if "Country" in keys else pd.Series("All", index=keys.index)
    product = keys["Product"] if "Product" in keys else pd.Series("All", index=keys.index)
    if country.nunique() < 2 and product.nunique() < 2:
        return []
    rows = []
    for c in sorted(country.unique()):
        in_c = country == c
        for p in sorted(product[in_c].unique()):
            sub = processed[in_c & (product == p)]
            payload = _ue_model_payload(sub, UeAnalysis(sub).as_dict())
            payload.pop("costDefaults", None)
            # For the export's values fallback (tape too large for Data Input).
            payload["totalDue"] = float(sub["Total Due"].sum()) if "Total Due" in sub else None
            payload["totalPaid"] = float(sub["Total Paid"].sum())
            # As the Summary page: loans not yet matured.
            payload["principalOutstanding"] = float(
                principal_outstanding_by_loan(sub[~sub["Reached T+3?"]]).sum()
            )
            rows.append({"country": c, "product": p, **payload})
    return rows


def _irr(cashflows: list[float]) -> float | None:
    """Newton-Raphson IRR, ported 1:1 from the React UE Model tab's `irr()`
    (AnalysisSession.tsx) so a figure the analyst reads off the workbook cell
    matches the same figure on screen. Returns None when it can't converge,
    same as the client and numpy_financial's npf.irr."""
    if not cashflows:
        return None
    rate = 0.1
    for _ in range(200):
        f = 0.0
        fd = 0.0
        try:
            for i, cf in enumerate(cashflows):
                f += cf / (1 + rate) ** i
                fd -= (i * cf) / (1 + rate) ** (i + 1)
        except (OverflowError, ZeroDivisionError):
            # JS yields Infinity/NaN here and the client returns null; match it.
            return None
        if abs(f) < 1e-9:
            return rate
        if not math.isfinite(fd) or fd == 0:
            return None
        rate = rate - f / fd
        if not math.isfinite(rate):
            return None
    return None


class UeModelInputsBody(BaseModel):
    """The UE Model sub-tab's manual assumptions as the tab holds them (costs
    as decimals), so Ask AI quotes the figures on screen, not the defaults."""

    upfrontCostPct: float = Field(..., ge=0)
    ongoingCostPct: float = Field(..., ge=0)
    financingCostPct: float = Field(..., ge=0)
    facilityFeePct: float = Field(..., ge=0)
    hedgeCostPct: float = Field(..., ge=0)
    lossChoice: Literal["Actual", "Proxy", "Input"] = "Actual"
    lossInputPct: float | None = Field(
        None, ge=0, description="Loss Rate (%) typed in when lossChoice is 'Input'."
    )


def _ue_model_metrics(
    ue_model: dict[str, Any], inputs: UeModelInputsBody | None = None
) -> dict[str, Any]:
    """The lending UE Model sub-tab's derived figures (Gross/Net IRR, Estimated
    APR, Implied Monthly Interest %, Loss %, Income/cost breakdown), ported 1:1
    from AnalysisSession.tsx's LendingUeModelTab so the export's UE Model sheet
    carries the same numbers the app shows at the default assumptions.

    Mirrors the client: loss rate = Actual, costs = the engine's UE_MODEL_COST_
    DEFAULTS. The app lets the user override these interactively; the export
    records the defaults the analysis ran with (same values the sheet's own
    input cells carry, so a reader can see the basis). `inputs` carries the
    user's overrides instead (Ask AI), with the same Actual/Proxy/Input loss
    choice the tab offers."""
    m = ue_model
    loss_choice = "Actual"
    if inputs is None:
        defaults = m.get("costDefaults") or {}
        upfront = defaults.get("upfront_cost_pct", 0) / 100
        ongoing = defaults.get("ongoing_cost_pct", 0) / 100
        financing = defaults.get("financing_cost_pct", 0) / 100
        facility = defaults.get("facility_fee_pct", 0) / 100
        hedge = defaults.get("hedge_cost_pct", 0) / 100
    else:
        upfront, ongoing = inputs.upfrontCostPct, inputs.ongoingCostPct
        financing, facility, hedge = (
            inputs.financingCostPct,
            inputs.facilityFeePct,
            inputs.hedgeCostPct,
        )
        loss_choice = inputs.lossChoice

    if loss_choice == "Proxy":
        loss_rate = m.get("lossRateProxy")
    elif loss_choice == "Input" and inputs.lossInputPct is not None:
        loss_rate = inputs.lossInputPct / 100
    else:
        loss_rate = m.get("actualLossRate")
    principal = m.get("principal")
    matured_owed = m.get("maturedOwed")
    matured_principal = m.get("maturedPrincipal")
    nMatured = m.get("nMatured")
    matured_term_m = m.get("maturedTermM")
    avg_interest = m.get("averageInterestPct")
    avg_term_days = m.get("averageExpectedTerm")

    def _f(v):
        return v if isinstance(v, (int, float)) and math.isfinite(v) else None

    losses_dollar = (
        loss_rate * matured_owed
        if _f(loss_rate) is not None and _f(matured_owed) is not None
        else None
    )
    losses_pct_of_gbv = (
        losses_dollar / principal
        if losses_dollar is not None and _f(principal) and principal
        else None
    )
    term_m = _f(avg_term_days) / 30.4375 if _f(avg_term_days) is not None else None
    implied_interest = (
        (_f(avg_interest) / term_m) * 12 * 2 if _f(avg_interest) is not None and term_m else None
    )
    implied_monthly = implied_interest / 12 if implied_interest is not None else None

    avg_principal_matured = matured_principal / nMatured if nMatured else None
    avg_fee_matured = m.get("maturedOriginationIncome") / nMatured if nMatured else None
    avg_gbv_matured = matured_owed / nMatured if nMatured and _f(matured_owed) is not None else None
    n_periods = (
        round(matured_term_m) + 3 if _f(matured_term_m) is not None and matured_term_m > 0 else None
    )

    gross_irr = None
    if (
        n_periods is not None
        and _f(avg_principal_matured) is not None
        and _f(avg_gbv_matured) is not None
        and _f(loss_rate) is not None
        and _f(matured_owed) is not None
    ):
        cf0 = -avg_principal_matured + avg_fee_matured - upfront * avg_principal_matured
        monthly_cf = (avg_gbv_matured / n_periods) * (1 - loss_rate) - (
            ongoing * avg_principal_matured
        ) / n_periods
        monthly_irr = _irr([cf0] + [monthly_cf] * n_periods)
        if monthly_irr is not None:
            gross_irr = (1 + monthly_irr) ** 12 - 1

    cost_of_finance = financing + facility + hedge
    net_irr = gross_irr - cost_of_finance if gross_irr is not None else None
    variable_costs = upfront + ongoing
    cost_of_finance_over_term = (
        cost_of_finance * (matured_term_m / 12) if _f(matured_term_m) is not None else None
    )

    matured_revenue = m.get("maturedRevenue")
    matured_origination_income = m.get("maturedOriginationIncome")
    income_net_losses = (
        matured_revenue + matured_origination_income - losses_dollar
        if _f(matured_revenue) is not None
        and _f(matured_origination_income) is not None
        and losses_dollar is not None
        else None
    )
    income_net_losses_margin = (
        income_net_losses / matured_principal
        if income_net_losses is not None and _f(matured_principal) and matured_principal
        else None
    )
    variable_costs_dollar = (
        variable_costs * matured_principal if _f(matured_principal) is not None else None
    )
    product_contribution = (
        income_net_losses - variable_costs_dollar
        if income_net_losses is not None and variable_costs_dollar is not None
        else None
    )
    product_margin = (
        product_contribution / matured_principal
        if product_contribution is not None and _f(matured_principal) and matured_principal
        else None
    )

    return {
        f"Loss Rate used ({loss_choice})": loss_rate,
        "Loss % of GBV": losses_pct_of_gbv,
        "Estimated APR": implied_interest,
        "Implied Monthly Interest %": implied_monthly,
        "Gross IRR": gross_irr,
        "Cost of Finance (% p.a.)": cost_of_finance,
        "Net IRR": net_irr,
        "Cost of Finance (over loan life)": cost_of_finance_over_term,
        "Income (net of losses)": income_net_losses,
        "Income (net of losses) margin": income_net_losses_margin,
        "Variable costs": variable_costs_dollar,
        "Product contribution": product_contribution,
        "Product contribution margin": product_margin,
        "Upfront cost (% of principal)": upfront,
        "Ongoing cost (% of principal)": ongoing,
        "Financing cost (% p.a.)": financing,
        "Facility fee (% p.a.)": facility,
        "Hedge cost (% p.a.)": hedge,
    }


def _export_charts_payload(specs: list[ChartSpecBody]) -> list[dict[str, Any]]:
    """Convert the request's chart-card specs into the
    {data, x_col, y_col, color_col, kind, title, y_title} shape
    scripts/export_workbook.py's _write_custom_charts_sheet expects, with
    "data" turned into a real DataFrame - no chart-embedding logic
    re-implemented here."""
    return [
        {
            "data": pd.DataFrame(spec.data),
            "x_col": spec.xCol,
            "y_col": spec.yCol,
            "color_col": spec.colorCol,
            "kind": spec.kind,
            "title": spec.title,
            "y_title": spec.yCol,
        }
        for spec in specs
        if spec.data
    ]


def _resolve_rental_df(body: RentalAnalyseBody) -> tuple[pd.DataFrame, str | None]:
    """Return the canonical rental DataFrame from either ``ingest`` (raw
    upload + mapping) or direct ``rows``, with date columns coerced to
    datetime and absent optional date columns pre-declared as NaT so the
    engine's date arithmetic works under pandas 3.0, plus any non-fatal
    FX-conversion warning (None when converted/not needed)."""
    if body.ingest:
        raw = _get_ingest(body.ingest.ingestId)
        if raw is None:
            raise HTTPException(
                status_code=404, detail="ingestId not found (upload may have expired)."
            )
        mapped = _canonical_rows_from_mapping(
            raw, body.ingest.mapping, _derived_dicts(body.ingest.derivedColumns)
        )
        missing = [c for c in RENTAL_REQUIRED_COLUMNS if c not in mapped.columns]
        if missing:
            raise HTTPException(
                status_code=422,
                detail=f"Missing required rental fields in your mapping: {', '.join(missing)}",
            )
        df = mapped
    else:
        if not body.rows:
            raise HTTPException(status_code=400, detail="No rows provided.")
        missing = [c for c in RENTAL_REQUIRED_COLUMNS if not any(c in (r or {}) for r in body.rows)]
        if missing:
            raise HTTPException(
                status_code=422,
                detail=f"Missing required rental fields in payload rows: {', '.join(missing)}",
            )
        data = {c: [r.get(c) for r in body.rows] for c in RENTAL_REQUIRED_COLUMNS}
        for c in body.rows[0]:
            if c not in data:
                data[c] = [r.get(c) for r in body.rows]
        df = pd.DataFrame(data)

    # Data-Checks "Deduplicate" action (mirrors app.py's
    # raw.drop_duplicates(subset=id_field, keep="first") when the duplicate
    # contract checkbox is checked) - applied to the canonical ID field.
    if body.dedupeById and "contract_id" in df.columns:
        df = df.drop_duplicates(subset=["contract_id"], keep="first")

    # Money fields stored as text ("45,75,165", "3,05,01,099") reached the engine
    # as strings and crashed apply_fallbacks; parse them like the lending path.
    # Non-numeric notes in a money cell ("Off B/s") become blank, so the
    # engine's missing-value fallbacks apply.
    for c in (
        "downpayment",
        "monthly_expected_payment",
        "total_paid",
        "cost_of_asset",
        "total_contract_value",
        "amount_expected_to_date",
        "current_asset_value",
        "recovery_amount",
    ):
        if c in df.columns and df[c].dtype.kind not in "iuf":
            df[c] = pd.to_numeric(_clean_numeric(df[c]), errors="coerce")

    # The rental engine expects date columns as datetime (the Streamlit app
    # normalises them during ingestion); coerce here the same way, and ensure
    # absent optional date columns are real datetime64 (NaT) so the engine's
    # date arithmetic and .fillna paths work under pandas 3.0. detect_date
    # (shared with app.py) handles a column mixing formats, e.g. "11/28/2024"
    # beside "2024-08-11 00:00:00" - a bare to_datetime locks onto one format
    # and turns the rest into NaT.
    date_cols = (
        "start_date",
        "expected_end_date",
        "closed_date",
        "asset_recovery_date",
        "recovery_date",
        "last_payment_date",
    )
    # Must see the uploaded cells before parsing: text vs real Excel dates.
    swap_checks = excel_swapped_dates_check(df, date_cols)
    if body.generalInputs.fixSwappedDates:
        swap_checks = [unswap_excel_dates(df, c) for c in swap_checks]
    for c in df.columns:
        if c in date_cols:
            df[c] = pd.to_datetime(detect_date(df[c]), errors="coerce")
    for c in {
        "expected_end_date",
        "closed_date",
        "asset_recovery_date",
        "recovery_date",
        "last_payment_date",
    }:
        if c not in df.columns:
            df[c] = pd.Series(pd.NaT, index=df.index, dtype="datetime64[ns]")
    df, fx_warning = _convert_to_usd(df, body.generalInputs.currency)
    df.attrs["date_swap_checks"] = swap_checks  # read by _rental_data_quality_checks
    return df, fx_warning


def _status_text(series: pd.Series) -> pd.Series:
    """Status values as text (blanks stay NaN), so they match the string keys
    of a JSON statusMap - a numeric status column (1/0) would otherwise never
    match. Shared by the status gate and /api/ingest/status-values."""
    return series.map(lambda v: v if pd.isna(v) else str(v).strip()).replace("", np.nan)


def _compute_rental(df: pd.DataFrame, gi_body: RentalGeneralInputsBody) -> dict[str, Any]:
    """Run the rental engine pipeline once and return every raw intermediate
    object - shared by /api/analyse/rental (serializes to JSON) and
    /api/export/rental (feeds export_workbook.py's real Excel builder), so
    the pipeline itself runs in exactly one place (same pattern as
    _compute_lending)."""
    status_map = gi_body.statusMap or RENTAL_DEFAULT_STATUS_MAP
    # Same gate as app.py's status editor: an unmapped status would reach the
    # engine as NaN and silently zero MRR / utilisation / loss, not fail.
    if "status" in df.columns:
        df = df.assign(status=_status_text(df["status"]))
        present = df["status"].dropna().unique().tolist()
        unmapped = sorted(s for s in present if not status_map.get(s))
        if unmapped:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"{len(unmapped)} status value(s) aren't mapped to a Lendable status yet. "
                    "Map them in General Inputs, then run again. Unmapped: " + ", ".join(unmapped)
                ),
            )
    gi = RentalGeneralInputs(
        df,
        status_map=status_map,
        extraction_date=(pd.Timestamp(gi_body.extractionDate) if gi_body.extractionDate else None),
        days_after_term=gi_body.daysAfterTerm,
        months_since_default=gi_body.monthsSinceDefault,
        min_loans_per_cohort=gi_body.minLoansPerCohort,
        useful_life_years=gi_body.usefulLifeYears,
        churn_stress_multiplier=gi_body.churnStressMultiplier,
        funding_cost_pct=gi_body.fundingCostPct,
        facility_fee_pct=gi_body.facilityFeePct,
        hedge_cost_pct=gi_body.hedgeCostPct,
        upfront_cost_pct=gi_body.upfrontCostPct,
        ongoing_cost_pct=gi_body.ongoingCostPct,
        end_cost_pct=gi_body.endCostPct,
        fx_deval_pct=gi_body.fxDevalPct,
        fx_discount_pct=gi_body.fxDiscountPct,
        fx_tenor_basis=gi_body.fxTenorBasis,
        mrr_over_cost_override=gi_body.mrrOverCostOverride,
        mrr_multiplier_override=gi_body.mrrMultiplierOverride,
        loss_override=gi_body.lossOverride,
        min_defaults_per_cohort=gi_body.minDefaultsPerCohort,
        asset_type=gi_body.assetType,
        fx_country=gi_body.fxCountry,
        fx_risk_rating=gi_body.fxRiskRating,
        fx_hedge_rate=gi_body.fxHedgeRate,
        fx_hedge_type=gi_body.fxHedgeType,
        proposed_ltv=gi_body.proposedLtv,
        depreciation_basis=gi_body.depreciationBasis,
        debt_service_180d=gi_body.debtService180d,
    )
    gi_calc = gi.as_calc_dict()

    try:
        fallback_df, _fallback_notes = rental_apply_fallbacks(
            df, gi_calc["useful_life_years"], gi_calc["extraction_date"]
        )
        processed = rental_process_data_input(fallback_df, gi_calc)
        av = build_asset_view(processed, gi_calc)
        curve = build_repayment_curve(av, gi_calc)
        cohorts = rental_build_cohorts(processed, gi_calc)
        filtered = rental_filter_cohorts(cohorts, gi_calc["min_loans_per_cohort"])
        churn = ChurnAnalysis(cohorts, gi_calc)
        ltv = RentalLtvAnalysis(processed, churn, gi_calc, av)
        ue = RentalUeAnalysis(
            processed, av, curve, gi_calc, churn, resale_rate=ltv.expected_resale_value()
        )
        ts = build_ts_covenants(
            ue.as_dict(), ltv.as_dict(), curve, gi_calc.get("debt_service_180d")
        )
        general_data = rental_general_analysis(processed)
        # Views tab: the Tableau asset-subscription monthly series that a
        # snapshot tape can reproduce (see rental_analysis.monthly_views).
        views = rental_build_views(processed, av, gi_calc)
    except Exception as exc:  # engine failures -> 422 so the UI can surface them
        raise HTTPException(status_code=422, detail=f"Analysis failed: {exc}") from exc

    return {
        "gi": gi,
        "gi_calc": gi_calc,
        "processed": processed,
        "av": av,
        "curve": curve,
        "cohorts": cohorts,
        "filtered": filtered,
        "ue": ue,
        "ltv": ltv,
        "churn": churn,
        "ts": ts,
        "general_data": general_data,
        "views": views,
    }


def _rental_pipeline(body: RentalAnalyseBody) -> tuple[pd.DataFrame, str | None, dict]:
    def run():
        df, fx_warning = _resolve_rental_df(body)
        return df, fx_warning, _compute_rental(df, body.generalInputs)

    return _cached_pipeline("rental", body, run)


def _ltv_calc_options() -> dict[str, Any]:
    return {
        "dataInputSources": LTV_CALC_DATA_SOURCES,
        "countries": LTV_CALC_COUNTRIES,
        "fxRiskRatings": LTV_CALC_FX_RISK_RATINGS,
        "segmentations": LTV_CALC_SEGMENTATIONS,
        "hedgeTypes": LTV_CALC_HEDGE_TYPES,
        "tenors": LTV_CALC_TENORS,
    }


class LtvCalcBody(BaseModel):
    dataSource: str = Field("Observed", description="'Observed' or 'Self-reported'.")
    country: str = Field(
        "Ghana",
        description="Alt Lender Country (default = first option, as Streamlit's selectbox).",
    )
    macroFxRisk: str = Field("Green", description="Macro FX Risk Rating: Green/Orange/Red.")
    segmentation: str = Field("Asset Lending", description="Segmentation.")
    hedgeRate: float = Field(
        0.0, ge=0.0, le=1.0, description="Hedge rate (0 if unhedged, else % OTM as a decimal)."
    )
    rolledHedge: str = Field("Roll", description="'Roll' or 'Term'.")
    averageInterest: float | None = Field(
        None, description="Weighted avg gross interest (decimal), from the analysis."
    )
    termDays: float | None = Field(
        None, description="Weighted avg receivable term (days), from the analysis."
    )
    lossRate: float | None = Field(
        None, description="95th %ile loss rate (decimal) at T+3, from the analysis."
    )
    includeUnfinishedLoans: bool = Field(
        False,
        description="The LTV tab's checkbox: count every loan in a cohort for the loss, "
        "finished or not. Only read by Ask AI, which recomputes the loss from the analysis.",
    )


def _ltv_calc_country(body: LtvCalcBody, by_country: list[dict]) -> LtvCalcBody:
    """The LTV tab's "Blended (all countries)" pick arrives as the UI sentinel
    '__blended__', which is no calculator country. Swap in the biggest country
    by weight, as LtvTabs.tsx's calcCountry does for its single run."""
    if body.country != "__blended__":
        return body
    rows = sorted((r for r in by_country if r.get("ltvCountry")), key=lambda r: -r["weight"])
    return body.model_copy(
        update={"country": rows[0]["ltvCountry"] if rows else LtvCalcBody().country}
    )


def _ltv_calculator_payload(body: LtvCalcBody) -> dict[str, Any]:
    """Mirror app.py's lending "LTV Analysis" tab (the LTV Calculator): snap
    the portfolio's weighted-avg term to a tenor bucket, pick the 95th %ile
    loss (falling back to the sector-minimum floor when it's n/a), then run
    the Receivables-sheet waterfall via template_analysis.ltv_calculator and
    return every output plus the dropdown options and the FX-by-tenor table
    so the React tab can render the waterfall matrix, backup tables and
    charts exactly like Streamlit.

    Shared by the /api/ltv-calculator route and /api/export/lending (which
    records the same matrix in the workbook), so the two can't drift."""
    green_interest = body.averageInterest
    green_term_days = body.termDays
    green_loss = body.lossRate
    green_term_bucket = None
    if green_term_days is not None and not pd.isna(green_term_days):
        green_term_bucket = ltv_calculator_nearest_tenor(green_term_days / 30.4375)

    loss_rate_fallback_notes: list[str] = []
    if green_loss is None or pd.isna(green_loss):
        green_loss, floor_notes = ltv_calculator_sector_min_loss_rate(
            body.segmentation, body.dataSource
        )
        loss_rate_fallback_notes = [
            "No computable Loss Rate for this portfolio (95th %ile Loss is n/a) - using the "
            f"Min Sector Loss Rate for '{body.segmentation}' ({body.dataSource}) instead: "
            f"{green_loss:.1%}."
        ] + floor_notes

    if (
        green_interest is None
        or pd.isna(green_interest)
        or green_loss is None
        or pd.isna(green_loss)
        or green_term_bucket is None
    ):
        return {
            "options": _ltv_calc_options(),
            "ok": False,
            "warning": (
                "Can't compute the LTV waterfall - one of the green inputs above "
                "is n/a for this portfolio."
            ),
            "greenInterest": green_interest,
            "greenTermBucket": green_term_bucket,
            "greenLoss": green_loss,
            "lossRateFallbackNotes": loss_rate_fallback_notes,
            "result": None,
            "fxCountryData": None,
        }

    result = ltv_calculator_compute(
        gross_interest=green_interest,
        term_months=green_term_bucket,
        loss_rate=green_loss,
        country=body.country,
        macro_fx_risk=body.macroFxRisk,
        segmentation=body.segmentation,
        hedge_rate=body.hedgeRate,
        rolled_hedge=body.rolledHedge,
        data_source=body.dataSource,
    )
    return {
        "options": _ltv_calc_options(),
        "ok": True,
        "warning": None,
        # Echo the choices the run used, so the export sheet can record them
        # (the React tab keeps them in local state and doesn't need this, but
        # the workbook has no other record of which scenario was computed).
        "dataSource": body.dataSource,
        "country": body.country,
        "macroFxRisk": body.macroFxRisk,
        "segmentation": body.segmentation,
        "hedgeRate": body.hedgeRate,
        "rolledHedge": body.rolledHedge,
        "greenInterest": green_interest,
        "greenTermBucket": green_term_bucket,
        "greenLoss": green_loss,
        "lossRateFallbackNotes": loss_rate_fallback_notes,
        "result": result,
        "fxCountryData": {
            "tenors": LTV_CALC_TENORS,
            "values": LTV_CALC_FX_DEVAL_TABLE[body.country],
        },
    }


def _resolve_revolving_df(body: RevolvingAnalyseBody) -> pd.DataFrame:
    """The canonical monthly DataFrame from ``ingest`` (upload + mapping) or
    direct ``rows``. No FX rescale: the loss-rate sample threshold is in the
    source currency, and every Outputs ratio is currency-free."""
    if body.ingest:
        raw = _get_ingest(body.ingest.ingestId)
        if raw is None:
            raise HTTPException(
                status_code=404, detail="ingestId not found (upload may have expired)."
            )
        df = _canonical_rows_from_mapping(
            raw, body.ingest.mapping, _derived_dicts(body.ingest.derivedColumns)
        )
    elif body.rows:
        df = pd.DataFrame(body.rows)
    else:
        raise HTTPException(status_code=400, detail="No rows provided.")
    missing = [c for c in REVOLVING_REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        raise HTTPException(
            status_code=422,
            detail=f"Missing required revolving fields in your mapping: {', '.join(missing)}",
        )
    # Drop rows blank in every mapped field (trailing summary rows) before the
    # text cleaning below turns their blanks into "nan" strings.
    df = df.replace(r"^\s*$", np.nan, regex=True).dropna(how="all").reset_index(drop=True)
    df["report_month"] = pd.to_datetime(detect_date(df["report_month"]), errors="coerce")
    for c in df.columns:
        if c != "report_month":
            df[c] = _clean_numeric(df[c])
    return df


def _revolving_pipeline(body: RevolvingAnalyseBody) -> tuple[pd.DataFrame, None, dict]:
    def run():
        df = _resolve_revolving_df(body)
        gi = body.generalInputs
        if gi.rollRateWindow not in REVOLVING_WINDOWS:
            raise HTTPException(
                status_code=422,
                detail=f"Roll-rate window must be one of {', '.join(REVOLVING_WINDOWS)}",
            )
        unknown = [c.metric for c in gi.covenants if c.metric not in REVOLVING_COVENANT_METRICS]
        if unknown:
            raise HTTPException(
                status_code=422, detail=f"Unknown covenant metric(s): {', '.join(unknown)}"
            )
        inputs = RevolvingInputs(
            as_of_month=gi.asOfMonth or None,
            lgd=gi.lgd,
            roll_rate_window=gi.rollRateWindow,
            ratio_window_months=gi.ratioWindowMonths,
            writeoff_window_months=gi.writeoffWindowMonths,
            min_outstanding_in_sample=gi.minOutstandingInSample,
            min_outstanding_pct_of_peak=gi.minOutstandingPctOfPeak,
            ltv_window_months=gi.ltvWindowMonths,
            stress_percentile=gi.stressPercentile,
            denominator_lag_months=gi.denominatorLagMonths,
            lagged_blend_weight=gi.laggedBlendWeight,
            loss_rate_basis=gi.lossRateBasis,
            balance_tolerance=REVOLVING_DEFAULTS["balance_tolerance"],
            unexplained_warning_pct=REVOLVING_DEFAULTS["unexplained_warning_pct"],
            lgd_basis=gi.lgdBasis,
            cost_of_funds_pct=gi.costOfFundsPct,
            opex_pct=gi.opexPct,
            advance_haircut=gi.advanceHaircut,
            backtest_min_history_months=gi.backtestMinHistoryMonths,
            early_warning_lookback_months=gi.earlyWarningLookbackMonths,
            early_warning_threshold=gi.earlyWarningThreshold,
            scenarios=[sc.model_dump() for sc in gi.scenarios],
            covenants=[cv.model_dump() for cv in gi.covenants],
            stress_roll_rate_cap=REVOLVING_DEFAULTS["stress_roll_rate_cap"],
        )
        try:
            return df, None, run_revolving(df, inputs)
        except ValueError as exc:  # bad input shape -> 422 so the UI can surface it
            raise HTTPException(status_code=422, detail=f"Analysis failed: {exc}") from exc

    return _cached_pipeline("revolving", body, run)


# Standalone read-only HTML report (what Share downloads until the app is
# deployed). Each route reruns the model's own (cached) analyse endpoint and
# hands that exact JSON to scripts/share_html.py - no figures recomputed. The
# LTV choices are the user's LTV-tab dropdowns; the green inputs are filled in
# here from the analysis, the same way each LTV tab does.
def _html_response(
    model: str,
    result: dict,
    inputs: dict | None,
    ltv_calc: dict | None = None,
    pdf: bool = False,
    label: str | None = None,
) -> Response:
    ltv_calc = _json_safe(ltv_calc) if ltv_calc else None
    if pdf:
        # Same analysis, rendered as the PDF report (screenshots of each tab +
        # AI explanations, scripts/report_pdf.py). Playwright is blocking, so
        # this runs in the threadpool like every other sync endpoint.
        try:
            content, by_ai = build_report_pdf(model, _json_safe(result), inputs, ltv_calc, label)
        except Exception as exc:
            raise HTTPException(
                status_code=500,
                detail=f"Could not build the PDF report: {type(exc).__name__}: {exc}",
            ) from exc
        return Response(
            content=content,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="SC_Analysis_{model}.pdf"',
                "X-Report-Explanations": "ai" if by_ai else "standard",
            },
        )
    return Response(
        content=build_share_html(model, _json_safe(result), inputs, ltv_calc),
        media_type="text/html; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="SC_Analysis_{model}.html"'},
    )


class ChatMessage(BaseModel):
    role: str
    content: str


def _ai_error(exc: Exception) -> HTTPException:
    if isinstance(exc, RuntimeError):
        return HTTPException(status_code=503, detail=str(exc))
    return HTTPException(status_code=502, detail=f"AI request failed: {exc}")
