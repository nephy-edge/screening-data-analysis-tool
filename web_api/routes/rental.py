"""Rental & Subscription routes: analysis, cohort triangles and exports."""

from __future__ import annotations

from typing import Any, Literal

from export_workbook import (
    _add_chat_history_sheet,
    _build_rental_export_workbook,
)
from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field
from quality_checks import (
    _rental_data_quality_checks,
)
from rental_analysis.general_inputs import ASSET_TYPES as RENTAL_ASSET_TYPES
from rental_analysis.ue_analysis import ue_by_cohort as rental_ue_by_cohort
from rental_cohort import engine as rental_cohort_engine
from rental_cohort import triangles as cohort_triangles
from summary_metrics import rental_summary_metrics
from tamper_checks import run_tamper_checks
from template_analysis.ltv_calculator import (
    COUNTRIES as LTV_CALC_COUNTRIES,
)
from template_analysis.ltv_calculator import (
    FX_RISK_RATINGS as LTV_CALC_FX_RISK_RATINGS,
)
from template_analysis.ltv_calculator import (
    HEDGE_TYPES as LTV_CALC_HEDGE_TYPES,
)

from config import (
    RENTAL_COHORT_DEFAULTS,
)
from web_api.core import (
    RENTAL_DQ_CONFIG,
    LendingAnalyseIngest,
    RentalAnalyseBody,
    _canonical_rows_from_mapping,
    _derived_dicts,
    _export_charts_payload,
    _frame_to_records,
    _get_ingest,
    _html_response,
    _ingest_raw_bytes,
    _json_safe,
    _register_ingest,
    _rental_pipeline,
)

router = APIRouter()


@router.post("/api/analyse/rental")
def analyse_rental(body: RentalAnalyseBody) -> dict[str, Any]:
    df, fx_warning, c = _rental_pipeline(body)
    ue_data, ltv_data, churn_data = c["ue"].as_dict(), c["ltv"].as_dict(), c["churn"].as_dict()
    checks = _rental_data_quality_checks(
        df, c["cohorts"], RENTAL_DQ_CONFIG, c["gi"], c["filtered"], ue_data
    )
    ue_data["cashflows"] = _frame_to_records(c["ue"].cashflow_table())

    return _json_safe(
        {
            "summary": {
                "rows": int(len(c["processed"])),
                "cohorts": int(len(c["filtered"])),
            },
            "ue": ue_data,
            "ltv": ltv_data,
            "churn": churn_data,
            "ts": c["ts"],
            "ltvOptions": {
                "assetTypes": list(RENTAL_ASSET_TYPES),
                "countries": LTV_CALC_COUNTRIES,
                "fxRiskRatings": LTV_CALC_FX_RISK_RATINGS,
                "hedgeTypes": LTV_CALC_HEDGE_TYPES,
            },
            "general": c["general_data"],
            "assetView": _frame_to_records(c["av"].reset_index()),
            # Per-contract rows behind each Asset View row (expandable there).
            "assetContracts": _frame_to_records(
                c["processed"]
                .loc[
                    c["processed"]["asset_id"].notna(),
                    [
                        col
                        for col in (
                            "asset_id",
                            "contract_id",
                            "start_date",
                            "expected_end_date",
                            "closed_date",
                            "status",
                            "monthly_expected_payment",
                            "amount_expected_to_date",
                            "total_paid",
                        )
                        if col in c["processed"].columns
                    ],
                ]
                .sort_values(["asset_id", "start_date"])
            ),
            "cohortRows": _frame_to_records(c["filtered"].reset_index()),
            # Margin / lease tenor per cohort for the UE Overview charts, on the
            # same cohorts as cohortRows.
            "ueCohortRows": _frame_to_records(
                rental_ue_by_cohort(c["processed"], c["gi_calc"]).pipe(
                    lambda u: u[u["cohort"].isin(c["filtered"]["cohort"])]
                )
            ),
            # High-level repayment curve (mob vs % avg collection) - the rental UE
            # tab's "High level repayment curve" chart + table, mirroring app.py's
            # tabs[3] (Unit Economics Analysis).
            "curveRows": _frame_to_records(c["curve"]),
            # Views tab: monthly asset value / utilisation / churn, recovery by
            # default cohort, latest-6-month product features, DSLP30 at
            # extraction, plus the dashboard panels a snapshot can't rebuild.
            "views": {
                "months": _frame_to_records(c["views"]["months"]),
                "recovery": _frame_to_records(c["views"]["recovery"]),
                "features": c["views"]["features"],
                "dslp30": c["views"]["dslp30"],
                "unavailable": c["views"]["unavailable"],
                "panel": _frame_to_records(c["views"]["panel"]),
            },
            "checks": checks,
            "summaryMetrics": rental_summary_metrics(
                c["processed"], c["av"], c["gi"], ue_data, ltv_data, c["ts"]
            ),
            "generalInputs": c["gi_calc"],
            # Non-fatal FX notice - see _run_lending_engine's fxWarning.
            "fxWarning": fx_warning,
        }
    )


def _rental_export_tamper(body: RentalAnalyseBody) -> list[dict] | None:
    """Data Checks -> Tamper Checks for the export; None without an upload."""
    if not body.ingest:
        return None
    try:
        file_bytes, name = _ingest_raw_bytes(body.ingest.ingestId)
    except Exception:  # merged / expired ingest: the sub-tab shows nothing either
        return None
    return run_tamper_checks(name, file_bytes)


@router.post("/api/export/rental")
def export_rental(body: RentalAnalyseBody) -> Response:
    """Same request shape as /api/analyse/rental (rows or ingest+mapping), but
    returns the real downloadable .xlsx from export_workbook.py's
    _build_rental_export_workbook instead of a JSON summary - no export logic
    re-implemented here (mirrors /api/export/lending)."""
    df, _, c = _rental_pipeline(body)
    ue_data, ltv_data, churn_data = c["ue"].as_dict(), c["ltv"].as_dict(), c["churn"].as_dict()
    mapping = body.ingest.mapping if body.ingest else None
    xlsx_bytes = _build_rental_export_workbook(
        c["gi"],
        c["processed"],
        c["av"],
        c["curve"],
        c["cohorts"],
        c["filtered"],
        ue_data,
        ltv_data,
        churn_data,
        c["ts"],
        _export_charts_payload(body.exportCharts),
        mapping=mapping,
        currency=body.generalInputs.currency,
        # Same Summary figures the React Summary tab shows (summary_metrics.py).
        summary_metrics=rental_summary_metrics(
            c["processed"], c["av"], c["gi"], ue_data, ltv_data, c["ts"]
        ),
        checks=_rental_data_quality_checks(
            c["processed"], c["cohorts"], RENTAL_DQ_CONFIG, c["gi"], c["filtered"], ue_data
        ),
        # The React tabs and sub-tabs the export mirrors.
        views=c["views"],
        ue_cohorts=rental_ue_by_cohort(c["processed"], c["gi_calc"]),
        cashflows=c["ue"].cashflow_table(),
        tamper=_rental_export_tamper(body),
    )
    if body.chatHistory:
        xlsx_bytes = _add_chat_history_sheet(xlsx_bytes, body.chatHistory)
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="SC_Analysis_Rental.xlsx"'},
    )


class RentalCohortInputsBody(BaseModel):
    """Typed-in averages for the Aggregate cohort / monthly format."""

    assetCost: float = Field(0.0, ge=0)
    usefulLifeMonths: int = Field(0, ge=0, le=240)
    charge: float = Field(0.0, ge=0)
    chargePeriod: Literal["day", "week", "month"] = "month"
    deposit: float = Field(0.0, ge=0)
    collectionsIncludeDeposit: bool = True
    opexPerActiveAsset: float = Field(0.0, ge=0)
    variableCostPct: float = Field(0.0, ge=0, le=100)


class RentalCohortAnalyseBody(BaseModel):
    ingest: LendingAnalyseIngest
    inputs: RentalCohortInputsBody = Field(default_factory=RentalCohortInputsBody)


class RentalCohortTrianglesBody(BaseModel):
    files: dict[str, str] = Field(
        ...,
        description="Measure (active_assets, amount_collected, ...) -> ingestId of its triangle.",
    )


@router.post("/api/rental-cohort/triangles")
def rental_cohort_triangles(body: RentalCohortTrianglesBody) -> dict[str, Any]:
    """Convert uploaded cohort triangles (one file per measure, columns M0..Mn)
    into one long cohort x report month dataset, registered as a normal ingest."""
    unknown = [k for k in body.files if k not in cohort_triangles.MEASURES]
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown measure(s): {', '.join(unknown)}")
    frames = {}
    for measure, ingest_id in body.files.items():
        df = _get_ingest(ingest_id)
        if df is None:
            raise HTTPException(
                status_code=404, detail=f"{measure}: upload not found (it may have expired)."
            )
        frames[measure] = df
    try:
        long, notes = cohort_triangles.to_long(frames)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    out = _json_safe(_register_ingest(None, "cohort_triangles_converted.csv", df=long))
    out["notes"] = notes
    return out


@router.post("/api/analyse/rental-cohort")
def analyse_rental_cohort(body: RentalCohortAnalyseBody) -> dict[str, Any]:
    """Aggregate cohort / monthly data: monthly, cohort and per-asset UE views
    (rental_and_subscription/rental_cohort/engine.py)."""
    raw = _get_ingest(body.ingest.ingestId)
    if raw is None:
        raise HTTPException(status_code=404, detail="ingestId not found (upload may have expired).")
    df = _canonical_rows_from_mapping(
        raw, body.ingest.mapping, _derived_dicts(body.ingest.derivedColumns)
    )
    gi = body.inputs
    try:
        r = rental_cohort_engine.run(
            df,
            asset_cost=gi.assetCost,
            useful_life_months=gi.usefulLifeMonths,
            charge=gi.charge,
            charge_period=gi.chargePeriod,
            deposit=gi.deposit,
            collections_include_deposit=gi.collectionsIncludeDeposit,
            projection_window_months=int(RENTAL_COHORT_DEFAULTS["projection_window_months"]),
            opex_per_active_asset=gi.opexPerActiveAsset,
            variable_cost_pct=gi.variableCostPct / 100,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _json_safe(
        {
            "summary": r["summary"],
            "monthly": _frame_to_records(r["monthly"]),
            "cohorts": _frame_to_records(r["cohorts"]),
            "curve": _frame_to_records(r["curve"]),
            "warnings": r["warnings"],
        }
    )


@router.post("/api/export/html/rental")
def export_html_rental(
    body: RentalAnalyseBody, pdf: bool = False, label: str | None = None
) -> Response:
    return _html_response("rental", analyse_rental(body), body.generalInputs.model_dump(), pdf=pdf)
