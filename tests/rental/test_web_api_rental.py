"""The React rental path (/api/analyse/rental) must match the Streamlit one on
two things it used to skip: the client-status -> Lendable-status mapping, and
mixed-format date parsing. Without the first, a tape whose statuses aren't
spelled exactly "Open"/"Closed"/... ran with every status NaN and reported
MRR 0 / loss 0% as if real (GoCab's lowercase "open"/"closed" did this)."""

import sys

import pandas as pd
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, "shared")
import web_api.core as api_core  # noqa: E402
import web_api.main as m  # noqa: E402
from web_api.routes import ai as api_ai  # noqa: E402
from web_api.routes import rental as api_rental  # noqa: E402


def _tape(statuses):
    n = len(statuses)
    return pd.DataFrame(
        {
            "contract_id": [f"c{i}" for i in range(n)],
            "asset_id": [f"a{i}" for i in range(n)],
            "start_date": pd.to_datetime(["2024-01-01"] * n),
            "expected_end_date": pd.to_datetime(["2026-01-01"] * n),
            "closed_date": pd.to_datetime([None] * n),
            "status": statuses,
            "downpayment": [0.0] * n,
            "monthly_expected_payment": [100.0] * n,
            "total_paid": [500.0] * n,
            "cost_of_asset": [1000.0] * n,
        }
    )


def test_unmapped_statuses_are_refused_not_silently_zeroed():
    with pytest.raises(api_ai.HTTPException) as exc:
        api_core._compute_rental(_tape(["open", "disabled"]), api_core.RentalGeneralInputsBody())
    assert exc.value.status_code == 422
    assert "disabled" in exc.value.detail and "open" in exc.value.detail


def test_status_map_from_the_request_reaches_the_engine():
    body = api_core.RentalGeneralInputsBody(
        extractionDate="2025-01-01", statusMap={"open": "Open", "1": "Open"}
    )
    c = api_core._compute_rental(_tape(["open", 1]), body)
    assert c["ltv"].mrr() == 200.0  # both rows counted as Open


def test_mixed_date_formats_all_parse():
    rows = _tape(["Open", "Open"]).astype({"start_date": object})
    rows["start_date"] = ["11/28/2024", "2024-08-11 00:00:00"]
    rows = rows.drop(columns=["expected_end_date", "closed_date"])
    df, _ = api_core._resolve_rental_df(api_core.RentalAnalyseBody(rows=rows.to_dict("records")))
    assert df["start_date"].tolist() == [pd.Timestamp("2024-11-28"), pd.Timestamp("2024-08-11")]


def test_blank_dates_serialize_as_null():
    """A NaT in a DQ-check detail row 500'd /api/analyse/rental (GoCab's blank
    last_payment_date) - .where(notna, None) can't put None in a datetime column."""
    df = pd.DataFrame({"d": pd.to_datetime(["2024-01-01", None])})
    assert api_core._frame_to_records(df) == [{"d": "2024-01-01T00:00:00"}, {"d": None}]


def test_status_values_lists_every_status_with_a_case_blind_suggestion():
    ingest_id = api_core._register_ingest(
        b"", "t.csv", df=pd.DataFrame({"St": ["open", "closed", "open", None, "disabled"]})
    )["ingestId"]
    client = TestClient(m.app, base_url="https://testserver")
    assert client.post("/api/auth/dummy", json={"email": "a@lendable.io"}).status_code == 200
    r = client.post(
        "/api/ingest/status-values",
        json={"ingest": {"ingestId": ingest_id, "mapping": {"status": "St"}}},
    )
    assert r.status_code == 200
    assert r.json() == {
        "values": [
            {"value": "open", "count": 2, "suggested": "Open"},
            {"value": "closed", "count": 1, "suggested": "Closed"},
            {"value": "disabled", "count": 1, "suggested": ""},
        ],
        "truncated": False,
    }


def test_status_values_requires_a_session():
    client = TestClient(m.app, base_url="https://testserver")
    assert client.post("/api/ingest/status-values", json={}).status_code == 401


def test_summary_data_up_to_is_the_last_contract_start_not_the_extraction_date():
    tape = _tape(["Open", "Open"])
    tape["start_date"] = pd.to_datetime(["2024-01-01", "2024-03-15"])
    c = api_core._compute_rental(
        tape, api_core.RentalGeneralInputsBody(extractionDate="2025-01-01")
    )
    s = api_rental.rental_summary_metrics(
        c["processed"], c["av"], c["gi"], c["ue"].as_dict(), c["ltv"].as_dict(), c["ts"]
    )
    assert s["dataUpTo"] == "2024-03-15"
    assert s["dateRangeEnd"] == "2025-01-01"


def test_ue_by_cohort_matches_the_portfolio_formulas_per_cohort():
    from rental_analysis.ue_analysis import UeAnalysis, ue_by_cohort

    tape = _tape(["Open"] * 3)
    tape["start_date"] = pd.to_datetime(["2024-01-05", "2024-01-20", "2024-02-10"])
    tape["cost_of_asset"] = [1000.0, 3000.0, 2000.0]
    c = api_core._compute_rental(
        tape, api_core.RentalGeneralInputsBody(extractionDate="2025-01-01")
    )
    df = c["processed"]
    rows = ue_by_cohort(df, c["gi_calc"]).set_index("cohort")
    jan = df[df["contract_cohort"] == pd.Timestamp("2024-01-01")]
    ue_jan = UeAnalysis(jan, None, None, c["gi_calc"])
    assert list(rows.index) == [pd.Timestamp("2024-01-01"), pd.Timestamp("2024-02-01")]
    assert rows.loc["2024-01-01", "margin"] == pytest.approx(ue_jan.margin())
    assert rows.loc["2024-01-01", "lease_tenor_m"] == pytest.approx(ue_jan.lease_tenor_m())


def test_rental_ltv_inputs_from_the_request_reach_the_engine():
    body = api_core.RentalGeneralInputsBody(
        extractionDate="2025-01-01",
        statusMap={"Open": "Open"},
        minDefaultsPerCohort=3,
        lossOverride=0.12,
    )
    c = api_core._compute_rental(_tape(["Open", "Open"]), body)
    assert c["ltv"].gi["min_defaults_per_cohort"] == 3
    assert c["ltv"].loss_used() == 0.12


def test_rental_ltv_asset_type_fx_and_proposed_ltv_reach_the_engine():
    body = api_core.RentalGeneralInputsBody(
        extractionDate="2025-01-01",
        statusMap={"Open": "Open"},
        assetType="Car - Non-productive Asset",
        fxCountry="Kenya",
        proposedLtv=0.5,
    )
    c = api_core._compute_rental(_tape(["Open", "Open"]), body)
    ltv = c["ltv"].as_dict()
    assert ltv["sector_min_loss"] == 0.25
    assert ltv["fx_deval_used"] > 0
    assert ltv["ltv_proposed"] == 0.5


def test_views_are_in_the_rental_response_and_json_safe():
    """The Views tab reads RentalResponse.views: monthly series with None (not
    NaN) for undefined rates, recovery cohorts, product features and DSLP30."""
    import json

    client = TestClient(m.app, base_url="https://testserver")
    assert client.post("/api/auth/dummy", json={"email": "a@lendable.io"}).status_code == 200
    rows = _tape(["Open", "Closed", "Open"])
    rows = rows.assign(
        **{c: rows[c].dt.strftime("%Y-%m-%d") for c in ("start_date", "expected_end_date")}
    )
    # Set the blanks after to_dict: a None in a pandas string column comes
    # back out as NaN, which the HTTP client refuses to encode.
    records = rows.drop(columns="closed_date").to_dict("records")
    for rec, closed in zip(records, [None, "2024-06-01", None]):  # early close = default
        rec["closed_date"] = closed
    r = client.post(
        "/api/analyse/rental",
        json={"rows": records, "generalInputs": {"extractionDate": "2025-01-01"}},
    )
    assert r.status_code == 200, r.text
    views = r.json()["views"]
    assert json.dumps(views)  # no NaN leaked through
    months = {mo["report_month"][:7]: mo for mo in views["months"]}
    assert months["2024-01"]["new_asset_count_full"] == 3
    assert months["2024-01"]["churn_rate_full"] is None
    assert months["2024-06"]["contracts_defaulted_in_month_full"] == 1
    assert months["2024-06"]["churn_rate_full"] == pytest.approx(1 / 3)
    assert views["recovery"][0]["report_month"][:7] == "2024-06"
    assert views["dslp30"]["available"] is False
    assert len(views["unavailable"]) == 3
    panel = views["panel"]
    assert panel and {"cohort_month", "report_month", "active_assets"} <= set(panel[0])
    # Asset View drill-down: every contract with an asset id, per asset.
    body = r.json()
    contracts = body["assetContracts"]
    assert json.dumps(contracts)
    assert len(contracts) == 3
    assert {c["asset_id"] for c in contracts} == {a["asset_id"] for a in body["assetView"]}
    assert {"start_date", "status", "total_paid"} <= set(contracts[0])


def test_rental_export_has_no_general_analysis_sheet():
    """The General Analysis tab was removed from the rental app; the export
    follows the app's tabs, so the sheet is gone too."""
    import io

    import openpyxl

    client = TestClient(m.app, base_url="https://testserver")
    assert client.post("/api/auth/dummy", json={"email": "a@lendable.io"}).status_code == 200
    rows = _tape(["Open", "Closed", "Open"])
    rows = rows.assign(
        **{c: rows[c].dt.strftime("%Y-%m-%d") for c in ("start_date", "expected_end_date")}
    )
    records = rows.drop(columns="closed_date").to_dict("records")
    for rec, closed in zip(records, [None, "2024-06-01", None]):
        rec["closed_date"] = closed
    r = client.post(
        "/api/export/rental",
        json={"rows": records, "generalInputs": {"extractionDate": "2025-01-01"}},
    )
    assert r.status_code == 200, r.text
    wb = openpyxl.load_workbook(io.BytesIO(r.content))
    assert "General Analysis" not in wb.sheetnames
    # Sheets mirror the React rental tabs and sub-tabs, in order.
    expected = [
        "General Inputs",
        "Summary",
        "Data Input",
        "Asset View",
        "Checks",
        "UE Overview",
        "Repayment Curve",
        "UE Model",
        "LTV Analysis",
        "Views",
    ]
    assert [n for n in wb.sheetnames if n in expected] == expected
    for gone in (
        "Churn Analysis",
        "TS Covenants",
        "Lease Cohorts",
        "Data Questionnaire",
        "Unit Economics Analysis",
        "Cohorts for X or more loans",
    ):
        assert gone not in wb.sheetnames
    cf = wb["UE Model"]
    assert cf.cell(row=1, column=4).value == "Monthly cash flows (average asset)"


def test_money_stored_as_text_is_parsed():
    """AMPL/Astranova: money cells stored as text with Indian digit grouping
    ("3,05,01,099") and notes ("Off B/s") crashed apply_fallbacks with
    "Invalid value ... for dtype float64". They now parse like the lending path."""
    client = TestClient(m.app, base_url="https://testserver")
    assert client.post("/api/auth/dummy", json={"email": "a@lendable.io"}).status_code == 200
    rows = _tape(["Open", "Closed", "Open"])
    rows = rows.assign(
        **{c: rows[c].dt.strftime("%Y-%m-%d") for c in ("start_date", "expected_end_date")}
    )
    records = rows.drop(columns="closed_date").to_dict("records")
    for rec, closed in zip(records, [None, "2024-06-01", None]):
        rec["closed_date"] = closed
        rec["cost_of_asset"] = "3,05,01,099"
        rec["monthly_expected_payment"] = "74,301"
        rec["current_asset_value"] = "Off B/s"
    r = client.post(
        "/api/analyse/rental",
        json={"rows": records, "generalInputs": {"extractionDate": "2025-01-01"}},
    )
    assert r.status_code == 200, r.text


def test_excel_swapped_dates_reach_data_checks():
    """An upload mixing day-first text dates with Excel-converted real dates
    gets a Data Checks warning through the ingest + mapping path."""
    from datetime import datetime

    raw = _tape(["Open", "Open", "Open"]).astype({"start_date": object})
    raw["start_date"] = ["25-06-2025", datetime(2026, 11, 4), "30-10-2025"]
    ingest_id = api_core._register_ingest(b"", "t.xlsx", df=raw)["ingestId"]
    client = TestClient(m.app, base_url="https://testserver")
    assert client.post("/api/auth/dummy", json={"email": "a@lendable.io"}).status_code == 200
    r = client.post(
        "/api/analyse/rental",
        json={
            "ingest": {"ingestId": ingest_id, "mapping": {c: c for c in raw.columns}},
            "generalInputs": {"extractionDate": "2026-02-28"},
        },
    )
    assert r.status_code == 200, r.text
    ids = [c.get("check_id") for c in r.json()["checks"]]
    assert "excel_swapped_dates" in ids
    # Data Checks "Fix swapped dates": same upload, flag on -> info note, and
    # 4 Nov 2026 is read as 11 Apr 2026 (no longer the latest start date).
    r = client.post(
        "/api/analyse/rental",
        json={
            "ingest": {"ingestId": ingest_id, "mapping": {c: c for c in raw.columns}},
            "generalInputs": {"extractionDate": "2026-02-28", "fixSwappedDates": True},
        },
    )
    assert r.status_code == 200, r.text
    swap = [c for c in r.json()["checks"] if c.get("check_id") == "excel_swapped_dates"]
    assert len(swap) == 1 and swap[0]["level"] == "info" and swap[0]["fixed"]
    assert "1 date(s)" in swap[0]["message"]
    assert raw["start_date"][1] == datetime(2026, 11, 4)  # stored upload untouched
