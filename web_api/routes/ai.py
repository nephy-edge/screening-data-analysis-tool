"""AI routes: mapping suggestions, derived columns and the Ask AI chat."""

from __future__ import annotations

import json
import math
import re
import threading
import time
import typing
import uuid
from pathlib import Path
from typing import Any

import document_text
import pandas as pd
import requests
from ai_client import (
    _ai_status,
    _ask_data_chatbot,
    _extract_whatif,
    _get_deepinfra_api_key,
    _suggest_derived_column,
    _suggest_mapping,
)
from chat_context import _build_rental_chat_context
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, PrivateAttr, ValidationError
from quality_checks import (
    _lending_data_quality_checks,
    _rental_data_quality_checks,
)
from revolving_analysis.monthly_input import OPTIONAL_COLUMNS as REVOLVING_OPTIONAL_COLUMNS
from revolving_analysis.monthly_input import REQUIRED_COLUMNS as REVOLVING_REQUIRED_COLUMNS
from summary_metrics import lending_summary_metrics

from config import (
    UE_MODEL_COST_DEFAULTS,
)
from web_api import core
from web_api.core import (
    LENDING_DQ_CONFIG,
    RENTAL_DQ_CONFIG,
    ChatMessage,
    GeneralInputsBody,
    LendingAnalyseBody,
    LtvCalcBody,
    RentalAnalyseBody,
    RentalGeneralInputsBody,
    RevolvingAnalyseBody,
    RevolvingGeneralInputsBody,
    UeModelInputsBody,
    _ai_error,
    _ltv_calc_country,
    _ltv_calculator_payload,
    _rental_pipeline,
    _require_identity,
    _revolving_pipeline,
    _ue_model_metrics,
    _ue_model_payload,
)

router = APIRouter()


# Only input_columns is read for the revolving model (by /api/ai/suggest-mapping).
REVOLVING_DQ_CONFIG = {
    "input_columns": [(c, True) for c in REVOLVING_REQUIRED_COLUMNS]
    + [(c, False) for c in REVOLVING_OPTIONAL_COLUMNS],
}


@router.get("/api/ai/status")
def ai_status(identity: str = Depends(_require_identity)) -> dict[str, Any]:
    """Can Ask AI work on this server? Open in the browser to diagnose a
    deployment without log access; reports key presence/shape and a 1-token
    test call, never the key."""
    return _ai_status()


class ContextDocument(BaseModel):
    """One supporting document's extracted text, as returned by
    /api/context-docs and round-tripped back to the AI endpoints below."""

    name: str
    text: str = ""
    error: str | None = None


class SuggestMappingBody(BaseModel):
    modelKey: str = Field(..., description="'lending' or 'rental'.")
    columns: list[str] = Field(..., description="Raw uploaded file's column headers.")
    context: str = ""
    documents: list[ContextDocument] = Field(default_factory=list)
    knownLoanStatusColumn: str | None = None


@router.post("/api/ai/suggest-mapping")
def suggest_mapping(body: SuggestMappingBody) -> dict[str, Any]:
    """AI-assisted column-mapping auto-fill (ai_client._suggest_mapping), the
    same DeepSeek V4 Flash call app.py's "Auto-fill with AI" button makes -
    no mapping logic re-implemented here. Returns an empty mapping (not an
    error) when no DEEPINFRA_API_KEY is configured, exactly like the
    Streamlit app; the frontend falls back to its own name-matching
    heuristic in that case."""
    config = {
        "lending": LENDING_DQ_CONFIG,
        "revolving": REVOLVING_DQ_CONFIG,
    }.get(body.modelKey, RENTAL_DQ_CONFIG)
    # Same 20000/6000 truncation app.py's mapping-suggestion call uses
    # (_ai_context_text(max_chars=20000, per_doc=6000)) - keeps this cheaper,
    # more frequent call's tokens bounded tighter than the chat endpoints below.
    context_text = document_text.combine_context_text(
        body.context, [d.model_dump() for d in body.documents], max_chars=20000, per_doc=6000
    )
    mapping, exclude_suggestion, active_status_values = _suggest_mapping(
        body.columns, config["input_columns"], context_text, body.knownLoanStatusColumn
    )
    return {
        "mapping": mapping,
        "excludeSuggestion": exclude_suggestion,
        "activeStatusValues": active_status_values,
    }


class DeriveColumnBody(BaseModel):
    modelKey: str = Field(..., description="'lending' or 'rental'.")
    columns: list[str] = Field(
        ...,
        description="Raw uploaded file's column headers (the formula may only reference these).",
    )
    request: str = Field(
        ...,
        description=(
            "User's natural-language request, e.g. "
            "'Expected Interest = Gross Loan Value - Principal Value'."
        ),
    )


@router.post("/api/ai/derive-column")
def derive_column(body: DeriveColumnBody) -> dict[str, Any]:
    """AI-assisted column derivation (ai_client._suggest_derived_column): turn
    the user's natural-language request into a safe arithmetic formula over the
    file's real columns, e.g. {name: "Expected Interest", formula: "Gross Loan
    Value - Principal Value"}. The LLM only writes the formula - the value is
    computed deterministically server-side by web_api/derive_columns.py when the
    mapping is applied. Returns nulls (not an error) when no DEEPINFRA_API_KEY
    is configured, mirroring /api/ai/suggest-mapping; the frontend tells the
    user to type a formula manually in that case.

    `configured` distinguishes the two ways this returns no formula: no API
    key at all, versus a key that works but a request the model could not
    turn into one. Both used to come back as bare nulls, so the UI reported
    "AI isn't configured" even when it was - sending people to check server
    config when the fix was to rephrase the request."""
    try:
        result = _suggest_derived_column(body.columns, body.request)
    except requests.RequestException as exc:
        raise _ai_error(exc) from exc
    return {
        "name": result.get("name") if result else None,
        "formula": result.get("formula") if result else None,
        "configured": bool(_get_deepinfra_api_key()),
    }


class LendingChatBody(LendingAnalyseBody):
    question: str
    # Set on Ask AI what-if copies so they never replace the cached real run.
    _skip_cache: bool = PrivateAttr(default=False)
    history: list[ChatMessage] = Field(default_factory=list)
    userContext: str = ""
    documents: list[ContextDocument] = Field(default_factory=list)
    # The LTV Calculator dropdowns and UE Model assumptions currently on
    # screen. Both are user choices the analysis itself doesn't carry, so
    # without them the chat can't quote those tabs' figures. The green inputs
    # in ltvCalculator are ignored and recomputed from the analysis.
    ltvCalculator: LtvCalcBody | None = None
    ueModelInputs: UeModelInputsBody | None = None


class RentalChatBody(RentalAnalyseBody):
    question: str
    # Set on Ask AI what-if copies so they never replace the cached real run.
    _skip_cache: bool = PrivateAttr(default=False)
    history: list[ChatMessage] = Field(default_factory=list)
    userContext: str = ""
    documents: list[ContextDocument] = Field(default_factory=list)


class RevolvingChatBody(RevolvingAnalyseBody):
    question: str
    # Set on Ask AI what-if copies so they never replace the cached real run.
    _skip_cache: bool = PrivateAttr(default=False)
    history: list[ChatMessage] = Field(default_factory=list)
    userContext: str = ""
    documents: list[ContextDocument] = Field(default_factory=list)


# Ask AI what-ifs: the inputs a question may override, per model, as
# (body attribute, its model). Only numeric fields are offered, and the
# engine re-runs with them - the AI never supplies a figure.
_WHATIF_SECTIONS: dict[str, list[tuple[str, type[BaseModel]]]] = {
    "lending": [
        ("generalInputs", GeneralInputsBody),
        ("ueModelInputs", UeModelInputsBody),
        ("ltvCalculator", LtvCalcBody),
    ],
    "rental": [("generalInputs", RentalGeneralInputsBody)],
    "revolving": [("generalInputs", RevolvingGeneralInputsBody)],
}


def _default_ue_model_inputs() -> UeModelInputsBody:
    d = UE_MODEL_COST_DEFAULTS
    return UeModelInputsBody(
        upfrontCostPct=d["upfront_cost_pct"] / 100,
        ongoingCostPct=d["ongoing_cost_pct"] / 100,
        financingCostPct=d["financing_cost_pct"] / 100,
        facilityFeePct=d["facility_fee_pct"] / 100,
        hedgeCostPct=d["hedge_cost_pct"] / 100,
    )


def _whatif_section(body: BaseModel, attr: str, cls: type[BaseModel]) -> BaseModel:
    """The section as the user has it, or its defaults when untouched."""
    current = getattr(body, attr)
    if current is not None:
        return current
    return _default_ue_model_inputs() if cls is UeModelInputsBody else cls()


# Numeric, but only read when another (non-numeric) choice is set, so a
# what-if on it alone would change nothing.
_WHATIF_EXCLUDED = {"ueModelInputs.lossInputPct"}


def _is_numeric_field(annotation: Any) -> bool:
    args = typing.get_args(annotation) or (annotation,)
    return any(a in (int, float) for a in args)


def _whatif_fields(body: BaseModel, model: str) -> dict[str, Any]:
    """'section.field' -> current value, for every numeric input."""
    out: dict[str, Any] = {}
    for attr, cls in _WHATIF_SECTIONS[model]:
        section = _whatif_section(body, attr, cls)
        for name, field in cls.model_fields.items():
            key = f"{attr}.{name}"
            if _is_numeric_field(field.annotation) and key not in _WHATIF_EXCLUDED:
                out[key] = getattr(section, name)
    return out


def _apply_whatif(
    body: BaseModel, model: str, overrides: dict[str, Any]
) -> tuple[BaseModel, dict[str, Any], list[str]]:
    """A copy of `body` with the overrides that pass the input's own
    validation (ranges, types); returns (copy, applied, rejected names)."""
    allowed = _whatif_fields(body, model)
    applied: dict[str, Any] = {}
    rejected: list[str] = []
    update: dict[str, BaseModel] = {}
    for attr, cls in _WHATIF_SECTIONS[model]:
        data = _whatif_section(body, attr, cls).model_dump()
        for key, value in overrides.items():
            section, _, name = key.partition(".")
            if section != attr:
                continue
            ok = key in allowed and isinstance(value, (int, float)) and not isinstance(value, bool)
            if ok:
                try:
                    cls.model_validate({**data, name: value})
                except ValidationError:
                    ok = False
            if ok:
                data[name] = value
                applied[key] = value
            else:
                rejected.append(key)
        if any(k.startswith(f"{attr}.") for k in applied):
            update[attr] = cls.model_validate(data)
    rejected += [k for k in overrides if k not in applied and k not in rejected]
    new = body.model_copy(update=update)
    new._skip_cache = True
    return new, applied, rejected


def _chat_answer(body: BaseModel, model: str, build_context) -> dict[str, Any]:
    """Answer an Ask AI question. When it asks for a what-if on an input, the
    engine re-runs with that input changed and the AI is given both results."""
    history = [msg.model_dump() for msg in body.history]
    context = build_context(body)
    fields = _whatif_fields(body, model)
    overrides = _extract_whatif(body.question, history, fields)
    whatif = None
    if overrides:
        alt, applied, rejected = _apply_whatif(body, model, overrides)
        lines = [
            "",
            "## What-if scenario (hypothetical - recomputed by the app with the inputs below "
            "changed; the actual portfolio figures are the sections above)",
        ]
        lines += [f"Changed: {k}: {fields[k]} -> {v}" for k, v in applied.items()]
        if rejected:
            lines.append(
                "Could not apply (not an input, or outside its allowed range): "
                + ", ".join(rejected)
            )
        if applied:
            lines.append(build_context(alt, with_docs=False))
        context += "\n".join(lines)
        whatif = {
            "changes": [
                {
                    "input": _whatif_label(k),
                    "from": _whatif_value_text(k, fields[k]),
                    "to": _whatif_value_text(k, v),
                }
                for k, v in applied.items()
            ],
            "rejected": [_whatif_label(k) for k in rejected],
        }
    try:
        answer = _ask_data_chatbot(body.question, context, history)
    except (RuntimeError, requests.RequestException) as exc:
        raise _ai_error(exc) from exc
    # `whatif` drives the Ask AI tab's banner: which inputs the answer changed.
    return {"answer": answer, "whatif": whatif}


_WHATIF_SECTION_LABELS = {
    "generalInputs": "General Inputs",
    "ueModelInputs": "UE Model",
    "ltvCalculator": "LTV Calculator",
}


def _whatif_label(key: str) -> str:
    """'generalInputs.fundingCostPct' -> 'General Inputs: Funding Cost %'."""
    section, _, name = key.partition(".")
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name).replace("Pct", "%")
    words = re.sub(r"\b(lgd|ltv|ue|fx)\b", lambda w: w.group(0).upper(), words, flags=re.I)
    return f"{_WHATIF_SECTION_LABELS.get(section, section)}: {words[:1].upper()}{words[1:]}"


def _whatif_value_text(key: str, value: Any) -> str:
    """Rates as percentages (they are held as decimals), everything else as is."""
    if value is None:
        return "blank"
    name = key.partition(".")[2]
    if re.search(r"Pct|Rate|Percentile|Haircut|Weight|^lgd$", name):
        return f"{value * 100:g}%"
    return f"{value:g}"


# How each Lending figure is calculated, written from the engine code
# (template_analysis/*, summary_metrics.py, _ue_model_metrics,
# ltv_calculator.compute_ltv). The chat prompt tells the model to explain
# "why"/"how" questions from these notes only, so keep them in step with the
# code they describe.
_LENDING_CHAT_METHODOLOGY = """\
All rates below are decimals (0.1986 = 19.86%). Sums run over loans; "pooled" means the
figure is computed once over the summed loans, not averaged across cohorts.
- Cohort: the Disbursement Date's calendar month.
- Matured ("Reached T+3?"): maturity date <= extraction date - Days after term. Maturity date
  is Disbursement Date + Term (days) when a Term column is mapped, else Expected Completion
  Date. A loan with no maturity date is never matured.
- Term (days): the mapped Term column, else Expected Completion Date - Disbursement Date.
- Loss Rate (Summary tab) = Average Loss (Unit Economics tab) = 1 - sum(Total Paid) /
  sum(Principal Value + Expected Interest + Expected Fee), matured loans only, pooled. This is
  a GBV basis (unpaid principal AND unpaid interest/fees count as loss), not principal-only.
  Penalties count only if they are included in the column mapped to Expected Fee.
- Cohort Loss Rate: the same formula over one cohort's matured loans; blank when that cohort
  has fewer matured loans than Minimum loans per cohort.
- 95th %ile Loss Rate (95th Percentile Losses): 95th percentile, linearly interpolated (as
  Excel PERCENTILE), of the cohort Loss Rates of cohorts with at least Minimum loans per
  cohort matured loans.
- Loss Rate Proxy (1-PvD): 1 - sum(Total Paid) / sum(Total Due) over ALL loans.
- PvD (Summary tab): sum(Total Paid) / sum(Total Due), matured loans only. Cohort PvD Ratio:
  the same per cohort.
- Outstanding GBV: over loans NOT yet matured, sum(Principal + Expected Interest + Expected
  Fee) - sum(Total Paid).
- Expected Interest % = Average Interest % = Product Interest Rate: sum(Expected Interest) /
  sum(Principal Value), all loans. Expected Fee % = Average Fee %: sum(Expected Fee) /
  sum(Principal Value), all loans. Average Total Revenue %: (sum(Expected Interest) +
  sum(Expected Fee)) / sum(Principal Value), all loans.
- Average Term (LTV) = Average Expected Term (UE), days: sum(Term (days) x Principal) /
  sum(Principal), ALL loans. Weighted Avg Term (matured), Summary tab: the same, matured loans
  only. Cohort Weighted Avg Term: the same per cohort.
- APR Proxy: Average Interest % / (Weighted Avg Term (matured) / 30.4375) x 12.
- Avg Loan Value = Average Principal Amount: mean Principal Value per loan.
- Sense-check Margin: (Interest % + Fee %) - Average Loss x (1 + Interest % + Fee %).
- Cohort columns: Avg Loan Principal Size = Total Principal / Loan Count; Avg Loan Fee % per
  cohort = Total Fee / Total Principal; Avg Annualized Flat Interest Rate = (Total Interest /
  Total Principal) / (Weighted Avg Term / 30.4375) x 12.
- The matured-only cohort table is the Excel "Cohorts" pivot (Loan Count = matured loans).
  The all-loans cohort table aggregates every loan; its Loss Rate is still matured-only.
- UE Model sub-tab (matured loans): Losses = Loss Rate used x matured owed; Loss % of GBV =
  Losses / total principal; Estimated APR = (Average Interest % / (Average Expected Term /
  30.4375)) x 12 x 2; Implied Monthly Interest % = Estimated APR / 12. Gross IRR: monthly IRR
  of [-avg principal + avg fee - upfront cost x avg principal, then (matured term in months,
  rounded, + 3) equal monthly flows of avg matured owed / periods x (1 - Loss Rate used) -
  ongoing cost x avg principal / periods], annualised as (1 + r)^12 - 1. Cost of Finance
  (% p.a.) = financing + facility fee + hedge; Net IRR = Gross IRR - Cost of Finance.
  Income (net of losses) = matured interest + matured fees - Losses; Product contribution =
  that - (upfront + ongoing cost) x matured principal; margins divide by matured principal.
- LTV Calculator: term bucket = the tenor nearest Average Term / 30.4375 months. Stress Loss =
  95th %ile Loss x credit stress factor (the Min Sector Loss Rate replaces the 95th %ile when
  it is n/a). Selected Stress Loss = max(Stress Loss, Min Sector Loss Rate). Advance on GBV
  (No FX) = 1 - Selected Stress Loss; Advance on GBV (FX High/Low) = No FX / (1 + Selected FX
  Deval High/Low). Selected FX Deval = Base FX Deval + FX Slippage + roll risk (0 for a Term
  hedge). Advance on Principal = Advance on GBV x (1 + Product Interest Rate).
"""


_SUMMARY_METRIC_LABELS = {
    "dataUpTo": "Data up to (latest disbursement date)",
    "outstandingGbv": "Outstanding GBV",
    "lossRate": "Loss Rate",
    "pctile95LossRate": "95th %ile Loss Rate",
    "productInterestRate": "Product Interest Rate",
    "dateRangeStart": "Date Range start",
    "dateRangeEnd": "Date Range end (extraction date)",
    "loans": "Loans",
    "principalDisbursed": "Value of Principal Disbursed",
    "totalCollected": "Total Collected",
    "expectedInterestPct": "Expected Interest %",
    "expectedFeePct": "Expected Fee %",
    "avgLoanValue": "Avg Loan Value",
    "avgTotalRevenuePct": "Avg Total Revenue",
    "pvd": "PvD",
    "weightedAvgTermMatured": "Weighted Avg Term (matured), days",
    "aprProxy": "APR Proxy",
}


_LTV_RESULT_LABELS = {
    "tenor_bucket": "Term bucket (months)",
    "historical_fx_deval": "Historical Devaluation",
    "utilized_fx_deval": "Utilized Historical FX Deval",
    "stress_fx_factor": "FX stress factor",
    "stress_fx_deval": "Stress FX Devaluation",
    "base_fx_deval": "Base FX Deval",
    "fx_slippage": "FX Slippage Stress",
    "roll_risk_high": "Roll risk (High)",
    "roll_risk_low": "Roll risk (Low)",
    "selected_fx_deval_high": "Selected FX Deval (High)",
    "selected_fx_deval_low": "Selected FX Deval (Low)",
    "credit_stress_factor": "Credit stress factor",
    "stress_loss_rate": "Stress Loss",
    "minimum_stress_loss": "Min Sector Loss Rate",
    "selected_stress_loss": "Selected Stress Loss",
    "ltgbv_no_fx": "Advance on GBV - No FX",
    "ltgbv_high": "Advance on GBV - FX High",
    "ltgbv_low": "Advance on GBV - FX Low",
    "ltv_no_fx": "Advance on Principal - No FX",
    "ltv_high": "Advance on Principal - FX High",
    "ltv_low": "Advance on Principal - FX Low",
}


def _chat_value(v: Any) -> str:
    """One figure as chat-context text: n/a for missing, money with commas."""
    if v is None or (isinstance(v, float) and not math.isfinite(v)):
        return "n/a"
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return str(v)
    return f"{v:,.2f}" if abs(v) >= 1000 else f"{v:.6g}"


def _chat_items(values: dict[str, Any], labels: dict[str, str] | None = None) -> list[str]:
    labels = labels or {}
    return [f"- {labels.get(k, k)}: {_chat_value(v)}" for k, v in values.items()]


def _lending_chat_ltv_lines(
    c: dict[str, Any], ue_data: dict, ltv_data: dict, ltv_calc: LtvCalcBody | None
) -> list[str]:
    """The LTV Calculator exactly as the LTV Analysis tab runs it: the user's
    dropdowns, with the green inputs taken from the analysis the same way
    LtvTabs.tsx does (interest and loss limited to the General Inputs cohort
    range; a range with no data gives n/a, which the calculator handles)."""
    body = _ltv_calc_country(ltv_calc or LtvCalcBody(), c.get("ltv_by_country") or []).model_copy(
        update={
            "averageInterest": c["ltv_interest"],
            "termDays": ltv_data.get("Average Term"),
            "lossRate": c["ltv_loss_all_loans"]
            if ltv_calc is not None and ltv_calc.includeUnfinishedLoans
            else c["ltv_loss"],
        }
    )
    p = _ltv_calculator_payload(body)
    gi_body = c["gi_body"]
    ltv_range = (
        f" (cohorts {gi_body.ltvCohortFrom or 'first'} to {gi_body.ltvCohortTo or 'latest'} "
        "only, per General Inputs)"
        if gi_body.ltvCohortFrom or gi_body.ltvCohortTo
        else ""
    )
    lines = [
        "## LTV Analysis tab - LTV Calculator (at the dropdown choices currently on screen)",
        f"Choices: Data source {body.dataSource}; Alt Lender Country {body.country}; "
        f"Macro FX Risk {body.macroFxRisk}; Segmentation {body.segmentation}; "
        f"Hedge rate {_chat_value(body.hedgeRate)}; Rolled/Term hedge {body.rolledHedge}.",
        f"Green inputs: Product Interest Rate {_chat_value(p['greenInterest'])}{ltv_range}; "
        f"Average Term {_chat_value(body.termDays)} days -> term bucket "
        f"{_chat_value(p['greenTermBucket'])} months; 95th %ile Loss "
        f"{_chat_value(p['greenLoss'])}{ltv_range}"
        + (
            " - counting every loan, finished or not (LTV tab checkbox)"
            if body.includeUnfinishedLoans
            else " - matured loans only (T+3)"
        )
        + ".",
    ]
    lines += [f"Note: {n}" for n in p["lossRateFallbackNotes"]]
    if not p["ok"]:
        return lines + [f"Not computed: {p['warning']}"]
    result = dict(p["result"])
    notes = result.pop("notes", [])
    return lines + _chat_items(result, _LTV_RESULT_LABELS) + [f"Note: {n}" for n in notes]


def _build_lending_chat_context_lite(
    c: dict[str, Any],
    ue_data: dict,
    ltv_data: dict,
    checks: list,
    user_context: str = "",
    fx_warning: str | None = None,
    ltv_calc: LtvCalcBody | None = None,
    ue_model_inputs: UeModelInputsBody | None = None,
) -> str:
    """Every figure the React Lending screens compute, as text: Summary,
    Cohorts (matured-only and all-loans tables), Unit Economics Overview and
    UE Model, LTV Analysis and its Calculator, Data Checks - plus how each is
    calculated, which the chat prompt requires for "why" questions.

    Aggregates only, never loan rows: a check's detail table goes in only
    when it is per cohort (the duplicate-ID and negative-fee checks list
    individual loans and are left as their one-line message)."""
    gi, df, cohorts = c["gi"], c["processed"], c["cohorts"]
    ue_model = _ue_model_payload(df, ue_data)
    ue_basis = (
        "the assumptions currently entered on screen"
        if ue_model_inputs
        else "the default assumptions"
    )
    lines = [
        "## Lending portfolio - summary statistics",
        f"Loans: {len(df):,}. Mapped/computed columns: {', '.join(map(str, df.columns))}.",
        f"Data extraction date: {gi.extraction_date.date()}. "
        f"Days after term (T+3 cutoff): {gi.days_after_term}.",
        f"Minimum loans per cohort (template threshold): {gi.min_loans_per_cohort}.",
        f"Currency: {', '.join(c['currencies'])}, converted to USD at "
        + (
            "each loan's disbursement date."
            if c["gi_body"].fxBasis == "row"
            else "the extraction date."
        )
        + (f" FX warning: {fx_warning}" if fx_warning else ""),
        "",
        "## Summary tab",
        *_chat_items(lending_summary_metrics(df, gi, ue_data, ltv_data), _SUMMARY_METRIC_LABELS),
        "",
        "## Unit Economics tab - Overview",
        *_chat_items(ue_data),
        "",
        "## LTV Analysis tab - LTV Inputs",
        *_chat_items(ltv_data),
        "",
        *_lending_chat_ltv_lines(c, ue_data, ltv_data, ltv_calc),
        "",
        f"## Unit Economics tab - UE Model sub-tab (matured loans, at {ue_basis})",
        *_chat_items({k: v for k, v in ue_model.items() if k != "costDefaults"}),
        *_chat_items(_ue_model_metrics(ue_model, ue_model_inputs)),
        "",
        "## Cohorts tab - matured loans only (the Excel Cohorts pivot)",
        f"{len(cohorts)} monthly cohorts by Disbursement Date with at least one matured loan. "
        f"Columns: {', '.join(cohorts.columns)}.",
        cohorts.to_json(orient="records", date_format="iso"),
        "",
        "## Cohorts tab - all loans (shown when 'Matured loans only' is unticked)",
        c["summary_cohorts"].to_json(orient="records", date_format="iso"),
    ]
    chart = c["chart_data"]
    if not chart.empty:
        lines += [
            "",
            "## Unit Economics tab - per-cohort Interest % and Fee % (Overview charts)",
            chart[["Cohort", "Interest %", "Fee %"]].to_json(orient="records", date_format="iso"),
        ]
    if checks:
        lines += ["", "## Data Checks tab - checks flagged"]
        for chk in checks:
            lines.append(f"- ({chk.get('level', 'info')}) {chk.get('message', '')}")
            detail = chk.get("detail")
            if (
                isinstance(detail, pd.DataFrame)
                and not detail.empty
                and "Cohort" in detail.columns
                and LENDING_DQ_CONFIG["id_field"] not in detail.columns
            ):
                lines.append("  Detail: " + detail.to_json(orient="records", date_format="iso"))
    lines += ["", "## How each figure is calculated", _LENDING_CHAT_METHODOLOGY]
    if user_context.strip():
        lines += ["", "## User-provided context about this dataset", user_context.strip()]
    return "\n".join(lines)


def _chat_user_context(body: BaseModel, with_docs: bool) -> str:
    # Same 60000/15000 truncation app.py's chat tab uses
    # (_ai_context_text(max_chars=60000, per_doc=15000)). A what-if copy
    # skips it: the documents are already in the real run's context.
    if not with_docs:
        return ""
    return document_text.combine_context_text(
        body.userContext, [d.model_dump() for d in body.documents], max_chars=60000, per_doc=15000
    )


def _lending_chat_context(body: LendingChatBody, with_docs: bool = True) -> str:
    df, fx_warning, c = core._lending_pipeline(body)
    ue_data, ltv_data = c["ue"].as_dict(), c["ltv"].as_dict()
    checks = _lending_data_quality_checks(
        df, c["cohorts"], LENDING_DQ_CONFIG, c["gi"], c["filtered"]
    )
    return _build_lending_chat_context_lite(
        c,
        ue_data,
        ltv_data,
        checks,
        _chat_user_context(body, with_docs),
        fx_warning=fx_warning,
        ltv_calc=body.ltvCalculator,
        ue_model_inputs=body.ueModelInputs,
    )


@router.post("/api/ai/chat/lending")
def ai_chat_lending(body: LendingChatBody) -> dict[str, Any]:
    """Ask AI, Lending model. Builds an aggregate-only text context of every
    figure the Lending screens show (never raw loan rows - see
    _build_lending_chat_context_lite) and forwards the question to
    ai_client._ask_data_chatbot."""
    return _chat_answer(body, "lending", _lending_chat_context)


def _rental_chat_context(body: RentalChatBody, with_docs: bool = True) -> str:
    df, _, c = _rental_pipeline(body)
    ue_data, ltv_data, churn_data = c["ue"].as_dict(), c["ltv"].as_dict(), c["churn"].as_dict()
    checks = _rental_data_quality_checks(
        df, c["cohorts"], RENTAL_DQ_CONFIG, c["gi"], c["filtered"], ue_data
    )
    return _build_rental_chat_context(
        c["gi"],
        c["processed"],
        c["av"],
        c["cohorts"],
        ue_data,
        ltv_data,
        churn_data,
        c["ts"],
        checks,
        _chat_user_context(body, with_docs),
    )


@router.post("/api/ai/chat/rental")
def ai_chat_rental(body: RentalChatBody) -> dict[str, Any]:
    """Ask AI, Rental & Subscription model. Unlike the lending endpoint, this
    calls the real, unmodified scripts/chat_context.py builder directly -
    every object it needs (gi/df/av/cohorts/ue/ltv/churn/ts) already comes
    out of _compute_rental, no reduced version required."""
    return _chat_answer(body, "rental", _rental_chat_context)


# The Revolving calculation write-up, given to Ask AI so it can explain how
# each figure is built.
_REVOLVING_CALCULATIONS = (
    Path(__file__).resolve().parents[2] / "revolving" / "revolving_analysis" / "CALCULATIONS.md"
).read_text(encoding="utf-8")


def _revolving_chat_context(body: RevolvingChatBody, with_docs: bool = True) -> str:
    _, _, c = _revolving_pipeline(body)
    perf = c["performance"]
    s = c["eclSummary"]
    user_context = _chat_user_context(body, with_docs)
    lines = [
        "# Revolving Lending portfolio",
        f"As-of month {s['asOfMonth']}; roll-rate model {s['method']}; LGD {c['lgdUsed']}.",
        "",
        "## Summary tab - UE / LTV ratios",
        *[f"- {r['label']}: {_chat_value(r['value'])}" for r in c["ratios"]],
        "",
        "## Performance tab - one key per month (YYYY-MM)",
        json.dumps(perf["table"], default=str),
        "",
        "## LTV Calculator / Unit Economics inputs",
        f"- Avg term (mean of 1 / net collection ratio over the last {perf['termMonths']} "
        f"months): {_chat_value(perf['avgTerm'])}",
        f"- Interest yield (m, mean of the last {perf['interestYieldMonths']} months, "
        f"{perf['interestBasis']} interest): {_chat_value(perf['interestYield'])}",
        f"- Estimated loss rate at as-of: {_chat_value(perf['lossRateNow'])}",
        f"- Stress percentile loss rate ({perf['lossRateBasis']} basis, "
        f"{perf['lossRateMonths']} in-sample months): {_chat_value(perf['lossRate95'])} "
        "(the LTV Calculator stresses it by the credit stress factor)",
        f"- Product interest rate (interest yield x avg term): {_chat_value(c['ltvInterest'])}",
        *[f"- UE {u['item']}: monthly {_chat_value(u['monthly'])}" for u in c["unitEconomics"]],
        "",
        "## ECL at as-of",
        *_chat_items(s),
        "",
        "## Data Checks tab",
        *[f"- ({q['level']}) {q['message']}" for q in c["qualityChecks"]],
        *[f"- (warning) {w}" for w in c["warnings"]],
    ]
    if with_docs:
        lines += ["", "## How each figure is calculated", _REVOLVING_CALCULATIONS]
    if user_context.strip():
        lines += ["", "## User-provided context about this dataset", user_context.strip()]
    return "\n".join(lines)


@router.post("/api/ai/chat/revolving")
def ai_chat_revolving(body: RevolvingChatBody) -> dict[str, Any]:
    """Ask AI, Revolving Lending model. The context is the monthly aggregates
    and every figure the Revolving tabs show - the tape is already one row
    per month, so no loan-level data exists to leak."""
    return _chat_answer(body, "revolving", _revolving_chat_context)


# Ask AI as a background job the browser polls. An answer takes 5-30 s (two
# AI calls, plus an engine re-run for a what-if); a proxy or load balancer in
# front of the deployed app can give up on a request that long and return a
# bare 502/503. Start and status each return at once, so nothing times out.
# In memory: one worker, and a lost job just means asking again.
_CHAT_JOBS: dict[str, dict[str, Any]] = {}


_CHAT_JOBS_LOCK = threading.Lock()


_CHAT_JOB_TTL_SECONDS = 15 * 60


def _start_chat_job(identity: str, run) -> dict[str, str]:
    job_id = uuid.uuid4().hex
    now = time.time()
    with _CHAT_JOBS_LOCK:
        for old in [k for k, j in _CHAT_JOBS.items() if now - j["created"] > _CHAT_JOB_TTL_SECONDS]:
            del _CHAT_JOBS[old]
        _CHAT_JOBS[job_id] = {"owner": identity, "created": now, "state": {"status": "running"}}

    def work() -> None:
        try:
            state = {"status": "done", **run()}
        except HTTPException as exc:
            state = {"status": "error", "code": exc.status_code, "detail": exc.detail}
        except Exception as exc:  # surface it to the poller instead of losing it
            state = {"status": "error", "code": 500, "detail": f"Ask AI failed: {exc}"}
        with _CHAT_JOBS_LOCK:
            if job_id in _CHAT_JOBS:
                _CHAT_JOBS[job_id]["state"] = state

    threading.Thread(target=work, daemon=True).start()
    return {"jobId": job_id}


@router.post("/api/ai/chat/lending/start")
def ai_chat_lending_start(
    body: LendingChatBody, identity: str = Depends(_require_identity)
) -> dict[str, str]:
    return _start_chat_job(identity, lambda: ai_chat_lending(body))


@router.post("/api/ai/chat/rental/start")
def ai_chat_rental_start(
    body: RentalChatBody, identity: str = Depends(_require_identity)
) -> dict[str, str]:
    return _start_chat_job(identity, lambda: ai_chat_rental(body))


@router.post("/api/ai/chat/revolving/start")
def ai_chat_revolving_start(
    body: RevolvingChatBody, identity: str = Depends(_require_identity)
) -> dict[str, str]:
    return _start_chat_job(identity, lambda: ai_chat_revolving(body))


@router.get("/api/ai/chat/status/{job_id}")
def ai_chat_status(job_id: str, identity: str = Depends(_require_identity)) -> dict[str, Any]:
    """{"status": "running"}, then the answer ({"status": "done", "answer",
    "whatif"}) or the error ({"status": "error", "code", "detail"})."""
    with _CHAT_JOBS_LOCK:
        job = _CHAT_JOBS.get(job_id)
        if job is None or job["owner"] != identity:
            raise HTTPException(status_code=404, detail="That question has expired - ask again.")
        return dict(job["state"])
