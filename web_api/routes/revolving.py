"""Revolving model routes: defaults, options, analysis and exports."""

from __future__ import annotations

from typing import Any

import pandas as pd
from export_workbook import (
    _build_revolving_export_workbook,
)
from fastapi import APIRouter, Response
from revolving_analysis.metrics import BY_KEY as REVOLVING_METRICS
from revolving_analysis.settings import WINDOW_LENGTHS as REVOLVING_WINDOWS

from web_api.core import (
    REVOLVING_COVENANT_METRICS,
    LtvCalcBody,
    RevolvingAnalyseBody,
    RevolvingGeneralInputsBody,
    _frame_to_records,
    _html_response,
    _json_safe,
    _ltv_calculator_payload,
    _revolving_pipeline,
)

router = APIRouter()


@router.get("/api/revolving/defaults")
def revolving_defaults() -> dict[str, Any]:
    """The revolving General Inputs defaults (config.toml), so the UI shows the
    values a run will use without keeping its own copy of them."""
    return RevolvingGeneralInputsBody().model_dump()


@router.get("/api/revolving/options")
def revolving_options() -> dict[str, Any]:
    """The General Inputs pickers' choices, from config / the metric
    catalogue: roll-rate window names and the metrics a covenant can test."""
    return {
        "rollRateWindows": list(REVOLVING_WINDOWS),
        "covenantMetrics": [
            {"key": k, "label": label} for k, (label, _) in REVOLVING_COVENANT_METRICS.items()
        ],
    }


@router.post("/api/analyse/revolving")
def analyse_revolving(body: RevolvingAnalyseBody) -> dict[str, Any]:
    _, _, c = _revolving_pipeline(body)

    def records(frame: pd.DataFrame) -> list[dict[str, Any]]:
        return _frame_to_records(frame.reset_index())

    return _json_safe(
        {
            "summary": {"rows": int(len(c["monthly"])), "cohorts": 0},
            "availableMonths": c["availableMonths"],
            "facts": _frame_to_records(c["facts"]),
            "ratios": c["ratios"],
            "warnings": c["warnings"],
            "qualityChecks": c["qualityChecks"],
            "balances": records(c["balances"]),
            "rollRates": records(c["rollRates"]),
            "lossFactors": records(c["lossFactors"]),
            "ecl": _frame_to_records(c["ecl"]),
            "eclSummary": c["eclSummary"],
            "checks": records(c["checks"]),
            "lossRates": _frame_to_records(c["pit"]),
            "lossRateDistribution": records(c["distribution"]),
            "lgdUsed": c["lgdUsed"],
            "lgdBasis": c["lgdBasis"],
            "standardMetrics": c["standardMetrics"],
            "overTime": _revolving_over_time_records(c["overTime"]),
            "unitEconomics": c["unitEconomics"],
            "performance": c["performance"],
            "ltvInterest": c["ltvInterest"],
            "tenorInputs": c["tenorInputs"],
            "ageingMix": c["ageingMix"],
            "largestCustomerShare": c["largestCustomerShare"],
            "earlyWarnings": c["earlyWarnings"],
            "backtest": _frame_to_records(c["backtest"]),
            "backtestSummary": c["backtestSummary"],
            "stress": c["stress"],
            "advance": c["advance"],
            "covenants": c["covenants"],
            "generalInputs": body.generalInputs.model_dump(),
        }
    )


def _revolving_over_time_records(frame: pd.DataFrame) -> list[dict[str, Any]]:
    """Metrics-by-month rows, each labelled and typed for display."""
    labelled = frame.copy()
    labelled.insert(0, "kind", [REVOLVING_METRICS[k].kind for k in labelled.index])
    labelled.insert(0, "Metric", [REVOLVING_METRICS[k].label for k in labelled.index])
    return _frame_to_records(labelled.reset_index(names="key"))


@router.post("/api/export/revolving")
def export_revolving(body: RevolvingAnalyseBody) -> Response:
    """Same request shape as /api/analyse/revolving; returns the .xlsx with the
    Outputs and Transition Matrices sheets."""
    _, _, c = _revolving_pipeline(body)
    xlsx_bytes = _build_revolving_export_workbook(c, body.generalInputs.model_dump())
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="SC_Analysis_Revolving.xlsx"'},
    )


@router.post("/api/export/html/revolving")
def export_html_revolving(
    body: RevolvingAnalyseBody,
    ltv: LtvCalcBody | None = None,
    pdf: bool = False,
    label: str | None = None,
) -> Response:
    result = analyse_revolving(body)
    perf = result.get("performance") or {}
    avg_term = perf.get("avgTerm")
    ltv_calc = _ltv_calculator_payload(
        (ltv or LtvCalcBody()).model_copy(
            update={
                "averageInterest": result.get("ltvInterest"),
                "termDays": avg_term * 30.4375 if avg_term is not None else None,
                "lossRate": perf.get("lossRate95"),
            }
        )
    )
    return _html_response(
        "revolving", result, body.generalInputs.model_dump(), ltv_calc, pdf, label
    )
