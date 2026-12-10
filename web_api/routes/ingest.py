"""Upload and data-preparation routes: ingest, sheets, merge, data grid,
field aliases, tamper checks and context documents."""

from __future__ import annotations

from typing import Any, Literal

import document_text
import fx_history
import pandas as pd
import requests
import warehouse
from data_normalize import _coerce_dates as _coerce_lending_dates
from fastapi import APIRouter, File, HTTPException, UploadFile
from pydantic import BaseModel, Field
from rental_analysis.general_inputs import DEFAULT_STATUS_MAP as RENTAL_DEFAULT_STATUS_MAP
from tamper_checks import run_tamper_checks

from config import (
    FIELD_ALIASES,
)
from web_api import core
from web_api.core import (
    INGEST_RAW,
    DerivedColumn,
    LendingAnalyseBody,
    LendingAnalyseIngest,
    RentalAnalyseBody,
    RentalAnalyseIngest,
    RevolvingAnalyseBody,
    _canonical_rows_from_mapping,
    _derived_dicts,
    _get_ingest,
    _ingest_raw_bytes,
    _json_safe,
    _register_ingest,
    _rental_pipeline,
    _revolving_pipeline,
    _status_text,
)

router = APIRouter()


@router.get("/api/field-aliases/{model_key}")
def field_aliases(model_key: str) -> dict[str, list[str]]:
    """Known header aliases per template field (config.toml [field_aliases]),
    so the mapping screen can pre-fill obvious columns without an AI call."""
    return FIELD_ALIASES.get(model_key, {})


@router.post("/api/ingest")
async def ingest_file(file: UploadFile = File(...)) -> dict[str, Any]:
    """Accept a real uploaded CSV/XLSX, parse it server-side (the same pandas
    path the Streamlit app uses), and return its columns/preview plus an
    ``ingestId`` that the analyse endpoints use to run the engine on the
    actual uploaded data. Nothing here re-implements parsing logic - it wraps
    the shared pandas read helpers."""
    name = file.filename or "upload"
    file_bytes = await file.read()
    if not file_bytes:
        raise HTTPException(status_code=400, detail="Empty file.")
    if not name.lower().endswith((".csv", ".xlsx", ".xls")):
        raise HTTPException(
            status_code=400, detail="Only CSV or Excel (.xlsx/.xls) files are supported."
        )
    return _json_safe(_register_ingest(file_bytes, name))


class SelectSheetBody(BaseModel):
    sheet: str = Field(..., description="Sheet name to re-parse this upload at.")


@router.post("/api/ingest/{ingest_id}/sheet")
def select_ingest_sheet(ingest_id: str, body: SelectSheetBody) -> dict[str, Any]:
    """Re-parse an already-uploaded workbook at a different sheet, for the
    "this file has multiple sheets - which one has your loan-level data?"
    picker (app.py's `_read_tabular_file` shows the same choice). Re-uses the
    stored original bytes rather than making the browser upload the file
    again, and keeps the same ingestId."""
    file_bytes, name = _ingest_raw_bytes(ingest_id)
    # An invalid sheet name surfaces as a 422 from _parse_upload's own check
    # (via _register_ingest's existing try/except) rather than a separate
    # pre-check here - that used to mean opening the workbook (expensive on
    # a large one, see _parse_upload's docstring) an extra time just to
    # validate before opening it again to actually parse.
    return _json_safe(_register_ingest(file_bytes, name, sheet=body.sheet, ingest_id=ingest_id))


class MergeIngestBody(BaseModel):
    primaryIngestId: str
    secondaryIngestId: str
    mode: Literal["join", "stack"] = Field(
        ...,
        description=(
            "'join': add the secondary file's columns onto the primary file's rows, matched by a "
            "key column in each (e.g. a loan tape + a separate payments file) - row count stays "
            "the primary file's row count. 'stack': append the secondary file's rows onto the "
            "primary file's rows as more rows (e.g. two months of the same loan-tape export) - "
            "row count is primary + secondary; mismatched columns are unioned, blank where a file "
            "doesn't have that column."
        ),
    )
    primaryKey: str | None = Field(
        None, description="Join-key column in the primary file (mode='join')."
    )
    secondaryKey: str | None = Field(
        None, description="Join-key column in the secondary file (mode='join')."
    )
    aggregation: Literal["sum", "last"] = Field(
        "sum",
        description=(
            "mode='join' only: how to collapse the secondary file to one row per key before "
            "joining, when it has more than one row per key (e.g. a raw payments/transactions "
            "file): 'sum' adds up numeric columns and takes the first non-key value of the rest "
            "(a payments file -> one 'total paid'-style row per loan); 'last' just keeps each "
            "key's last row as-is (a snapshot/status file where only the latest "
            "row per key matters)."
        ),
    )


@router.post("/api/ingest/merge")
def merge_ingest(body: MergeIngestBody) -> dict[str, Any]:
    """Combine two already-ingested files into one dataset, either 'stack'ed
    as more rows (two exports of the same shape) or 'join'ed as more columns
    matched by a key (the template engines want one row per loan with fields
    like Total Paid already aggregated - see config.py's field_aliases - so a
    raw second file like payment transactions can't just sit side by side
    with the loan tape; it has to be collapsed to one row per join key
    first, then left-joined on). Produces a normal CSV ingest (new
    ingestId) from the result, so nothing downstream - column mapping,
    save/resume/share, analysis - needs any special handling for a merged
    dataset; it's indistinguishable from a single-file upload from here."""
    df1 = _get_ingest(body.primaryIngestId)
    df2 = _get_ingest(body.secondaryIngestId)
    if df1 is None or df2 is None:
        raise HTTPException(status_code=404, detail="ingestId not found (upload may have expired).")

    if body.mode == "stack":
        merged = pd.concat([df1, df2], ignore_index=True)
    else:
        if not body.primaryKey or not body.secondaryKey:
            raise HTTPException(
                status_code=422, detail="primaryKey and secondaryKey are required to join."
            )
        if body.primaryKey not in df1.columns:
            raise HTTPException(
                status_code=422, detail=f"'{body.primaryKey}' isn't a column in the primary file."
            )
        if body.secondaryKey not in df2.columns:
            raise HTTPException(
                status_code=422, detail=f"'{body.secondaryKey}' isn't a column in the second file."
            )

        other_cols = [c for c in df2.columns if c != body.secondaryKey]
        if body.aggregation == "sum":
            agg_map = {
                c: ("sum" if pd.api.types.is_numeric_dtype(df2[c]) else "first") for c in other_cols
            }
        else:
            agg_map = {c: "last" for c in other_cols}
        agg_df2 = (
            df2.groupby(body.secondaryKey, as_index=False).agg(agg_map)
            if agg_map
            else df2[[body.secondaryKey]].drop_duplicates()
        )

        merged = df1.merge(
            agg_df2,
            how="left",
            left_on=body.primaryKey,
            right_on=body.secondaryKey,
            suffixes=("", "_2"),
        )
        if body.secondaryKey != body.primaryKey and body.secondaryKey in merged.columns:
            merged = merged.drop(columns=[body.secondaryKey])

    primary_name = INGEST_RAW.get(body.primaryIngestId, (None, "upload.csv"))[1]
    merged_name = (
        primary_name
        if primary_name.lower().endswith(".csv")
        else f"{primary_name.rsplit('.', 1)[0]}_merged.csv"
    )
    return _json_safe(_register_ingest(None, merged_name, df=merged))


@router.post("/api/context-docs")
async def extract_context_docs(files: list[UploadFile] = File(...)) -> list[dict[str, Any]]:
    """Extract readable text from supporting documents (PDF/Excel/Word/text)
    uploaded for "Additional context for the AI" - the same parsers app.py's
    uploader uses (scripts/document_text.py), so an unsupported file type or
    a parse failure comes back as a per-file error instead of failing the
    whole request."""
    out = []
    for f in files:
        data = await f.read()
        doc = document_text.extract_document_text(f.filename or "document", data)
        doc["tamperChecks"] = run_tamper_checks(f.filename or "document", data)
        out.append(doc)
    return out


@router.get("/api/tamper-checks/{ingest_id}")
def tamper_checks(ingest_id: str) -> dict[str, Any]:
    """Pass/fail document tampering tests (scripts/tamper_checks.py) on the
    dataset file behind an ingest. Merged or warehouse-fetched data has no
    original file, so only the generic tests apply to it."""
    file_bytes, name = _ingest_raw_bytes(ingest_id)
    return {"name": name, "checks": run_tamper_checks(name, file_bytes)}


# Cap on rows returned to the Data-Checks "Data Input" grid - the React
# Table isn't virtualised like Streamlit's ag-grid, so a huge tape is shown
# in full only up to this many rows (the true total is still reported).
_DATA_GRID_LIMIT = 5000


class DataGridBody(BaseModel):
    ingestId: str = Field(..., description="Id returned by POST /api/ingest.")
    mapping: dict[str, str] = Field(
        ..., description="Template field key -> raw source column name."
    )
    derivedColumns: list[DerivedColumn] = Field(default_factory=list)


@router.post("/api/ingest-data")
def ingest_data(body: DataGridBody) -> dict[str, Any]:
    """Return the mapped canonical rows for the current ingest + mapping, so
    the Data-Checks "Data Input" nested tab can render the uploaded data grid
    (mirrors app.py's `_render_data_input_grid(raw)`)."""
    raw = _get_ingest(body.ingestId)
    if raw is None:
        raise HTTPException(status_code=404, detail="ingestId not found (upload may have expired).")
    rows = _canonical_rows_from_mapping(raw, body.mapping, _derived_dicts(body.derivedColumns))
    row_count = len(rows)
    truncated = row_count > _DATA_GRID_LIMIT
    return _json_safe(
        {
            "columns": list(rows.columns) if not rows.empty else [],
            "rows": rows.head(_DATA_GRID_LIMIT).to_dict("records") if not rows.empty else [],
            "rowCount": row_count,
            "truncated": truncated,
        }
    )


@router.post("/api/data-grid/{model}")
def data_grid(model: str, body: dict[str, Any]) -> dict[str, Any]:
    """Data Checks > Data Input after a run: the engine's per-row table (the
    template's Data Input sheet), i.e. the mapped inputs plus every column the
    engine computes. Same payload as /api/analyse/{model}, so it reuses the
    cached run. `calculated` names the engine's columns; `derived` maps each
    field fed by an AI-derived column to its formula."""
    runs = {
        "lending": (LendingAnalyseBody, core._lending_pipeline, "processed"),
        "rental": (RentalAnalyseBody, _rental_pipeline, "processed"),
        "revolving": (RevolvingAnalyseBody, _revolving_pipeline, "monthly"),
    }
    if model not in runs:
        raise HTTPException(status_code=404, detail="Unknown model.")
    cls, pipeline, key = runs[model]
    parsed = cls.model_validate(body)
    frame = pipeline(parsed)[2][key]
    mapping = parsed.ingest.mapping if parsed.ingest else {}
    formulas = {d.name: d.formula for d in parsed.ingest.derivedColumns} if parsed.ingest else {}
    return _json_safe(
        {
            "columns": list(frame.columns),
            "rows": frame.head(_DATA_GRID_LIMIT).to_dict("records"),
            "rowCount": len(frame),
            "truncated": len(frame) > _DATA_GRID_LIMIT,
            "calculated": [c for c in frame.columns if c not in mapping],
            "derived": {f: formulas[s] for f, s in mapping.items() if s in formulas},
        }
    )


class StatusValuesBody(BaseModel):
    ingest: RentalAnalyseIngest


# A status column with more distinct values than this is almost certainly the
# wrong column (e.g. a free-text note), not something to map row by row.
_STATUS_VALUES_CAP = 200


@router.post("/api/ingest/status-values")
def ingest_status_values(body: StatusValuesBody) -> dict[str, Any]:
    """Every distinct value (with count) of the column mapped to ``status``,
    for the rental General Inputs status table - it needs all raw statuses,
    not the few preview rows the ingest response carries. ``suggested`` is
    DEFAULT_STATUS_MAP matched ignoring case (as the workbook's MATCH does),
    or "" when the value has no default and the user must pick."""
    raw = _get_ingest(body.ingest.ingestId)
    if raw is None:
        raise HTTPException(status_code=404, detail="ingestId not found (upload may have expired).")
    src = body.ingest.mapping.get("status")
    if not src:
        raise HTTPException(status_code=422, detail="No column is mapped to status.")
    mapped = _canonical_rows_from_mapping(
        raw, {"status": src}, _derived_dicts(body.ingest.derivedColumns)
    )
    counts = _status_text(mapped["status"]).value_counts()
    defaults = {k.casefold(): v for k, v in RENTAL_DEFAULT_STATUS_MAP.items()}
    return {
        "values": [
            {"value": v, "count": int(n), "suggested": defaults.get(v.casefold(), "")}
            for v, n in counts.head(_STATUS_VALUES_CAP).items()
        ],
        "truncated": len(counts) > _STATUS_VALUES_CAP,
    }


class CurrencyProfileBody(BaseModel):
    ingest: LendingAnalyseIngest


@router.post("/api/ingest/currency-profile")
def ingest_currency_profile(body: CurrencyProfileBody) -> dict[str, Any]:
    """Lending mapping-screen helper. ``suggestedCurrency``: the first source
    column whose values are mostly known currency codes (only when nothing
    is mapped to Currency yet). ``currencies``/``countries``/``products``:
    distinct values with counts of whatever is mapped to each, with
    ``unknownCurrencies`` listing codes the FX history doesn't hold."""
    raw = _get_ingest(body.ingest.ingestId)
    if raw is None:
        raise HTTPException(status_code=404, detail="ingestId not found (upload may have expired).")
    try:
        codes = fx_history.known_currencies()
    except (requests.RequestException, warehouse.WarehouseError) as exc:
        raise HTTPException(
            status_code=502, detail=f"Couldn't load currency codes from Snowflake: {exc}"
        ) from exc
    mapping = {
        k: v
        for k, v in body.ingest.mapping.items()
        if k in ("Currency", "Country", "Product", "Disbursement Date") and v
    }
    suggested = None
    if "Currency" not in mapping:
        suggested = next(
            (
                c
                for c in raw.columns
                if not pd.api.types.is_numeric_dtype(raw[c])
                and fx_history.looks_like_currency(raw[c], codes)
            ),
            None,
        )
    out: dict[str, Any] = {"suggestedCurrency": suggested}
    mapped = (
        _canonical_rows_from_mapping(raw, mapping, _derived_dicts(body.ingest.derivedColumns))
        if mapping
        else pd.DataFrame()
    )
    profiled = (("Currency", "currencies"), ("Country", "countries"), ("Product", "products"))
    for field, key in profiled:
        out[key] = fx_history.column_profile(mapped[field]) if field in mapped.columns else []
    out["unknownCurrencies"] = [
        v["value"] for v in out["currencies"] if v["value"].upper() not in codes | {"USD"}
    ]
    # Latest disbursement date: the default extraction date (the tape's cut-off).
    out["maxDisbursementDate"] = None
    if "Disbursement Date" in mapped.columns:
        latest = _coerce_lending_dates(
            mapped[["Disbursement Date"]], {"Disbursement Date"}, dayfirst=True
        )["Disbursement Date"].max()
        out["maxDisbursementDate"] = None if pd.isna(latest) else str(latest.date())
    return out
