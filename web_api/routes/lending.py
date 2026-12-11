"""Lending model routes: analysis, LTV calculator, exports and escalation."""

from __future__ import annotations

from typing import Any

import pandas as pd
from ai_client import (
    _suggest_escalation_writeup,
)
from export_workbook import (
    _add_chat_history_sheet,
    _build_lending_export_workbook,
)
from fastapi import APIRouter, Response
from integrations import (
    _send_slack_feedback,
)
from pydantic import BaseModel, Field
from quality_checks import (
    _lending_data_quality_checks,
)
from summary_metrics import lending_summary_metrics

from web_api import core
from web_api.core import (
    LENDING_DQ_CONFIG,
    LendingAnalyseBody,
    LtvCalcBody,
    _derived_dicts,
    _export_charts_payload,
    _frame_to_records,
    _get_ingest,
    _html_response,
    _json_safe,
    _ltv_calc_country,
    _ltv_calculator_payload,
    _ue_by_segment,
    _ue_model_metrics,
    _ue_model_payload,
)

router = APIRouter()


def _run_lending_engine(
    df: pd.DataFrame, c: dict[str, Any], fx_warning: str | None = None
) -> dict[str, Any]:
    cohorts, filtered, chart_data = c["cohorts"], c["filtered"], c["chart_data"]
    ue_data, ltv_data = c["ue"].as_dict(), c["ltv"].as_dict()
    checks = _lending_data_quality_checks(df, cohorts, LENDING_DQ_CONFIG, c["gi"], filtered)

    return _json_safe(
        {
            "summary": {
                "rows": int(len(c["processed"])),
                "cohorts": int(len(filtered)),
                "lossRate": round(float(cohorts["Loss Rate"].mean()), 4)
                if "Loss Rate" in cohorts and len(cohorts)
                else None,
            },
            "ue": ue_data,
            "ltv": ltv_data,
            # The Cohorts tab's own table - every matured-only monthly cohort,
            # NOT pre-filtered by min_loans_per_cohort (that's `filtered`, used
            # only for the LTV/UE calc above and the quality checks below); the
            # tab applies its own adjustable "Minimum loans per cohort" filter
            # client-side, same as app.py's `cohort_view` does.
            # build_cohorts() already returns a plain RangeIndex frame with
            # "Cohort" as a real column (`.reset_index(drop=True)` internally) -
            # calling .reset_index() again here would turn that clean RangeIndex
            # into a spurious extra "index" column, since _frame_to_records's
            # to_dict("records") never serializes the index itself.
            "cohorts": _frame_to_records(cohorts),
            # The same table with matured_only=False - app.py's Cohorts tab shows
            # this instead when "Matured loans only" is unchecked.
            "cohortsAllLoans": _frame_to_records(c["summary_cohorts"]),
            "chart": _frame_to_records(chart_data),
            "checks": checks,
            # The UE Model sub-tab's raw inputs (matured-loan aggregates + cost
            # defaults) - the browser recomputes the derived figures/IRR from
            # these when the user edits the manual assumptions, mirroring app.py's
            # interactive _render_ue_model_ai_tab.
            "ueModel": _ue_model_payload(c["processed"], ue_data),
            # The same aggregates per Country x Product (UE > By Country &
            # Product); empty for a one-country, one-product book.
            "ueBySegment": _ue_by_segment(c["processed"]),
            # The processed frame, not the raw resolved one - app.py's Summary tab
            # reads the same post-process_data_input columns (Reached T+3?, Term).
            "summaryMetrics": lending_summary_metrics(c["processed"], c["gi"], ue_data, ltv_data),
            "summaryChart": _frame_to_records(
                c["summary_cohorts"][
                    ["Cohort", "Total Principal", "Loan Count", "Matured Count", "Loss Rate"]
                ]
            ),
            "generalInputs": c["gi"].as_dict(),
            # The LTV Calculator's interest and loss inputs: Average Interest %
            # and 95th %ile loss limited to the General Inputs cohort range
            # (equal to the whole-book figures when unset).
            "ltvInterest": c["ltv_interest"],
            "ltvLoss": c["ltv_loss"],
            # Per-country LTV inputs + weights (one row for a one-country book,
            # empty when no Country is mapped).
            "ltvByCountry": c.get("ltv_by_country", []),
            # The same 95th %ile with every loan counted, finished or not, and
            # the per-cohort losses behind it - the LTV tab's checkbox.
            "ltvLossAllLoans": c["ltv_loss_all_loans"],
            "cohortLossesAllLoans": _frame_to_records(c["all_loans_losses"]),
            # The range those figures were computed over, echoed back so the UI
            # labels them with what was run, not whatever is in the inputs now.
            "ltvCohortRange": {
                "from": c["gi_body"].ltvCohortFrom or None,
                "to": c["gi_body"].ltvCohortTo or None,
            },
            # Non-fatal FX notice (selected currency had no live rate) - the
            # React Summary tab shows it; None when USD or conversion succeeded.
            "fxWarning": fx_warning,
            # Rates used per currency (local units per 1 USD), for the banner.
            "fxRates": c.get("fx_rates", []),
            "fxBasis": c["gi_body"].fxBasis,
        }
    )


@router.post("/api/analyse/lending")
def analyse_lending(body: LendingAnalyseBody) -> dict[str, Any]:
    df, fx_warning, c = core._lending_pipeline(body)
    return _run_lending_engine(df, c, fx_warning)


def _lending_derived_data(
    body: LendingAnalyseBody, processed: pd.DataFrame, currencies: list[str]
) -> dict | None:
    """What the Lending export needs to write derived columns onto 'Data Input'
    as Excel formulas (see export_workbook._write_derived_data_input), or None.
    Skipped when a currency conversion was applied: the formulas would read the
    unconverted source columns."""
    if not (body.ingest and body.ingest.derivedColumns):
        return None
    from web_api.derive_columns import apply_derived_columns

    if any(code != "USD" for code in currencies):
        return None
    raw = _get_ingest(body.ingest.ingestId)
    if raw is None or not processed.index.is_unique:
        return None
    derived = _derived_dicts(body.ingest.derivedColumns)
    full = apply_derived_columns(raw, derived)
    if not processed.index.isin(full.index).all():
        return None
    mapping = body.ingest.mapping
    return {
        "frame": full.loc[processed.index],
        "columns": [
            {**d, "fields": [f for f, src in mapping.items() if src == d["name"]]} for d in derived
        ],
        "field_of_src": {src: f for f, src in mapping.items() if src},
    }


@router.post("/api/export/lending")
def export_lending(body: LendingAnalyseBody) -> Response:
    """Same request shape as /api/analyse/lending (rows or ingest+mapping),
    but returns the real downloadable .xlsx from export_workbook.py's
    _build_lending_export_workbook instead of a JSON summary - no export
    logic re-implemented here, just wiring the same real pipeline's raw
    outputs into the existing (Streamlit-independent, verified working
    outside a script run) builder."""
    df, _, c = core._lending_pipeline(body)
    ue_data, ltv_data = c["ue"].as_dict(), c["ltv"].as_dict()
    mapping = body.ingest.mapping if body.ingest else None
    ue_model = _ue_model_payload(c["processed"], ue_data)
    # The app's LTV Calculator tab runs /api/ltv-calculator with the analysis'
    # green inputs; reproduce the same call here (at its default dropdown
    # choices) so the workbook carries the suggested-LTV matrix + backups.
    ltv_calculator = _ltv_calculator_payload(
        LtvCalcBody(
            averageInterest=c["ltv_interest"],
            termDays=ltv_data.get("Average Term"),
            lossRate=c["ltv_loss"],
        )
    )
    ltv_calculator = _ltv_calc_blended(LtvCalcBody(), c["ltv_by_country"], False) or ltv_calculator
    xlsx_bytes = _build_lending_export_workbook(
        c["processed"],
        c["cohorts"],
        c["filtered"],
        body.generalInputs.daysAfterTerm,
        body.generalInputs.minLoansPerCohort,
        ltv_data,
        ue_data,
        c["chart_data"],
        _export_charts_payload(body.exportCharts),
        term_supplied=c["term_supplied"],
        mapping=mapping,
        currency=", ".join(c["currencies"]) + " (converted to USD)",
        extraction_date=c["gi"].extraction_date,
        # Same Summary figures the React Summary tab shows (summary_metrics.py),
        # so the workbook's Summary sheet can never drift from the app.
        summary_metrics=lending_summary_metrics(c["processed"], c["gi"], ue_data, ltv_data),
        ltv_calculator=ltv_calculator,
        ue_model=_ue_model_metrics(ue_model),
        checks=_lending_data_quality_checks(
            c["processed"], c["cohorts"], LENDING_DQ_CONFIG, c["gi"], c["filtered"]
        ),
        derived_data=_lending_derived_data(body, c["processed"], c["currencies"]),
        summary_cohorts=c["summary_cohorts"],
        app_layout=True,
        ue_segments=_ue_by_segment(c["processed"]),
        ue_segment_inputs=body.ueSegmentInputs.model_dump() if body.ueSegmentInputs else None,
    )
    if body.chatHistory:
        xlsx_bytes = _add_chat_history_sheet(xlsx_bytes, body.chatHistory)
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="SC_Analysis_Lending.xlsx"'},
    )


class EscalateVarianceBody(BaseModel):
    modelKey: str = Field(
        "lending", description="'lending' or 'rental' (labels the Slack message)."
    )
    modelName: str = Field(
        "Lending", description="Human label, e.g. 'Lending' or 'Rental & Subscription'."
    )
    metricLabel: str = Field(
        "Loss Rate (%)",
        description="Column in `detail` holding the swung metric, e.g. 'Loss Rate (%)'.",
    )
    filename: str = Field("", description="Uploaded file name, for the AI borrower guess.")
    detail: list[dict[str, Any]] = Field(
        default_factory=list,
        description=(
            "The unexplained_variance check's detail rows: Cohort, <metricLabel>, "
            "Swing vs Prior Cohort (pp), Likely Contributing Factor(s)."
        ),
    )


@router.post("/api/analyse/escalate")
def escalate_variance(body: EscalateVarianceBody) -> dict[str, Any]:
    """Draft and send the "escalate flagged cohorts to analytics" write-up for
    the Data-Checks unexplained_variance finding - mirrors app.py's
    _render_variance_escalation: format the flagged cohort facts, ask DeepSeek
    for a borrower-guessing Slack write-up (falling back to a plain summary
    when the AI call fails or no key is set), then POST to the configured
    Slack webhook. Returns the drafted message whether or not the send
    succeeded, plus `sent` and any send/AI errors so the UI can mirror
    Streamlit's "Sent to analytics." / "Could not escalate: ..." states."""
    lines = []
    for r in body.detail:
        cohort = str(r.get("Cohort", "")).strip()
        if not cohort:
            continue
        metric = r.get(body.metricLabel)
        swing = r.get("Swing vs Prior Cohort (pp)")
        factor = r.get("Likely Contributing Factor(s)") or "n/a"
        metric_s = "" if metric is None else f"{metric}%"
        swing_s = "" if swing is None else f"({float(swing):+.1f}pp swing)"
        lines.append(f"- {cohort}: {metric_s} {swing_s} - {factor}".replace("  ", " ").strip())

    if not lines:
        # No flagged cohorts to draft from - refuse rather than let the AI
        # fabricate facts out of nothing.
        return {
            "borrowerName": None,
            "message": "",
            "aiWarning": None,
            "sent": False,
            "error": "No flagged cohorts to escalate.",
        }

    borrower_name, message, ai_warning = None, None, None
    try:
        ai = _suggest_escalation_writeup(body.filename, lines, body.modelName)
        borrower_name = ai.get("borrower_name")
        message = ai.get("message")
    except Exception as exc:
        ai_warning = str(exc)
    if not message:
        message = (
            f"Unexplained variance flagged in {body.modelName} screening analysis:\n"
            + "\n".join(lines)
        )

    ok, err = _send_slack_feedback(message, borrower_name or body.modelName)
    return {
        "borrowerName": borrower_name,
        "message": message,
        "aiWarning": ai_warning,
        "sent": bool(ok),
        "error": None if ok else err,
    }


@router.post("/api/ltv-calculator")
def ltv_calculator(body: LtvCalcBody) -> dict[str, Any]:
    """Route wrapper - the maths lives in _ltv_calculator_payload so the export
    path reuses it (see that function)."""
    return _ltv_calculator_payload(body)


def _ltv_calc_blended(base: LtvCalcBody, rows: list[dict], use_all: bool) -> dict | None:
    """Exports for a multi-country book: run the LTV Calculator per country
    (as the React LTV tab does) and blend the numeric results by each
    country's principal-outstanding weight. Returns the blended payload with
    a "byCountry" list, or None for a single-country book."""
    if len(rows) < 2:
        return None
    per = []
    for r in rows:
        calc = None
        if r.get("ltvCountry"):
            calc = _ltv_calculator_payload(
                base.model_copy(
                    update={
                        "country": r["ltvCountry"],
                        "averageInterest": r.get("interest"),
                        "termDays": r.get("termDays"),
                        "lossRate": r.get("lossAllLoans") if use_all else r.get("loss"),
                    }
                )
            )
        per.append((r, calc))
    priced = [(r, c) for r, c in per if c and c.get("ok") and c.get("result")]
    total = sum(r["weight"] for r, _ in priced)
    if not priced or total <= 0:
        return None

    def avg(vals: list) -> Any:
        if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in vals):
            return sum(v * r["weight"] for v, (r, _) in zip(vals, priced)) / total
        return vals[0]

    first = priced[0][1]
    result = {k: avg([c["result"].get(k) for _, c in priced]) for k in first["result"]}
    result["notes"] = []
    return {
        **first,
        "country": "Blended (all countries)",
        "greenInterest": avg([c["greenInterest"] for _, c in priced]),
        "greenLoss": avg([c["greenLoss"] for _, c in priced]),
        "greenTermBucket": avg([c["greenTermBucket"] for _, c in priced]),
        "lossRateFallbackNotes": [],
        "result": result,
        "fxCountryData": None,
        "byCountry": [
            {
                "country": r["country"],
                "ltvCountry": r.get("ltvCountry"),
                "loans": r.get("loans"),
                "weight": r["weight"],
                "result": c.get("result") if c and c.get("ok") else None,
            }
            for r, c in per
        ],
    }


@router.post("/api/export/html/lending")
def export_html_lending(
    body: LendingAnalyseBody,
    ltv: LtvCalcBody | None = None,
    pdf: bool = False,
    label: str | None = None,
) -> Response:
    result = analyse_lending(body)
    ue, ltv_data = result.get("ue") or {}, result.get("ltv") or {}
    use_all = bool(ltv and ltv.includeUnfinishedLoans)
    ltv = _ltv_calc_country(ltv or LtvCalcBody(), result.get("ltvByCountry") or [])
    ltv_calc = _ltv_calculator_payload(
        ltv.model_copy(
            update={
                "averageInterest": result.get("ltvInterest", ue.get("Average Interest %")),
                "termDays": ltv_data.get("Average Term"),
                "lossRate": result.get("ltvLossAllLoans") if use_all else result.get("ltvLoss"),
            }
        )
    )
    ltv_calc = _ltv_calc_blended(ltv, result.get("ltvByCountry") or [], use_all) or ltv_calc
    return _html_response("lending", result, body.generalInputs.model_dump(), ltv_calc, pdf, label)
