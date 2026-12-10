"""Lending Excel export: derived columns land on 'Data Input' as live formulas."""

import io
import sys

from fastapi.testclient import TestClient
from openpyxl import load_workbook

sys.path.insert(0, "scripts")
import web_api.main as m  # noqa: E402
from web_api.derive_columns import excel_formula  # noqa: E402

TAPE = (
    b"id,disb,end,princ,glv,fee,due,paid\n"
    b"L1,2024-01-01,2024-04-01,1000,1100,10,1110,1110\n"
    b"L2,2024-02-01,2024-05-01,2000,2300,20,2320,500\n"
    b"L3,2024-03-01,2024-06-01,1500,1600,15,1615,1615\n"
)
MAPPING = {
    "Loan ID": "id",
    "Currency": "typed:USD",
    "Disbursement Date": "disb",
    "Expected Completion Date": "end",
    "Principal Value": "princ",
    "Gross Loan Value": "glv",
    "Expected Interest": "Expected Interest",
    "Expected Fee": "fee",
    "Total Due": "due",
    "Total Paid": "paid",
}


def _cell(n):
    return {"princ": "D", "glv": "E"}[n] + "{r}"


def test_excel_formula_translation():
    f, is_date = excel_formula("glv - princ", _cell, lambda n: "$E:$E")
    assert (f, is_date) == ("=(E{r}-D{r})", False)
    assert (
        excel_formula("princ / SUM(glv)", _cell, lambda n: f"${_cell(n)[0]}:${_cell(n)[0]}")[0]
        == '=IFERROR(D{r}/SUM($E:$E),"")'
    )
    assert excel_formula("glv > 1200", _cell, None)[0] == "=IF((E{r}>1200),1,0)"


def test_export_writes_derived_column_as_formula():
    client = TestClient(m.app, base_url="https://testserver")
    client.post("/api/auth/dummy", json={"email": "a@lendable.io"})
    ingest_id = client.post("/api/ingest", files={"file": ("t.csv", TAPE, "text/csv")}).json()[
        "ingestId"
    ]
    body = {
        "ingest": {
            "ingestId": ingest_id,
            "mapping": MAPPING,
            "derivedColumns": [
                {"name": "Expected Interest", "formula": "glv - princ"},
                {"name": "Share", "formula": "princ / SUM(princ)"},
            ],
        },
        "generalInputs": {
            "extractionDate": "2025-01-01",
            "daysAfterTerm": 0,
            "minLoansPerCohort": 1,
        },
    }
    res = client.post("/api/export/lending", json=body)
    assert res.status_code == 200, res.text
    wb = load_workbook(io.BytesIO(res.content))
    names = [n for n in wb.sheetnames if n in ("Summary", "Data Checks", "Data Input", "Cohorts")]
    assert names == ["Summary", "Data Checks", "Data Input", "Cohorts"]
    ws = wb["Data Input"]
    headers = {ws.cell(row=1, column=c).value: c for c in range(1, ws.max_column + 1)}
    ei = ws.cell(row=2, column=headers["Expected Interest"]).value
    assert ei.startswith("=") and "-" in ei
    gl = headers["glv"] if "glv" in headers else headers["Gross Loan Value"]
    assert ws.cell(row=1, column=gl).value  # referenced source column present
    share = ws.cell(row=3, column=headers["Share"]).value
    assert share.startswith("=IFERROR(") and "SUM(" in share


def test_missing_source_error_reports_derived_columns_received():
    client = TestClient(m.app, base_url="https://testserver")
    client.post("/api/auth/dummy", json={"email": "a@lendable.io"})
    ingest_id = client.post("/api/ingest", files={"file": ("t.csv", TAPE, "text/csv")}).json()[
        "ingestId"
    ]
    body = {
        "ingest": {"ingestId": ingest_id, "mapping": MAPPING},
        "generalInputs": {"extractionDate": "2025-01-01"},
    }
    res = client.post("/api/export/lending", json=body)
    assert res.status_code == 422
    assert "carried 0 derived column(s)" in res.json()["detail"]


def test_export_is_formatted_and_charts_do_not_cover_data():
    client = TestClient(m.app, base_url="https://testserver")
    client.post("/api/auth/dummy", json={"email": "a@lendable.io"})
    ingest_id = client.post("/api/ingest", files={"file": ("t.csv", TAPE, "text/csv")}).json()[
        "ingestId"
    ]
    body = {
        "ingest": {"ingestId": ingest_id, "mapping": {**MAPPING, "Expected Interest": "glv"}},
        "generalInputs": {
            "extractionDate": "2025-01-01",
            "daysAfterTerm": 0,
            "minLoansPerCohort": 1,
        },
    }
    wb = load_workbook(io.BytesIO(client.post("/api/export/lending", json=body).content))
    names = wb.sheetnames
    visible = [n for n in names if wb[n].sheet_state == "visible"]
    # one sheet per app tab / sub-tab, in the app's order; engine-only sheets are gone
    assert (
        visible
        == [
            "Summary",
            "Data Checks",
            "Data Input",
            "Cohorts",
            "LTV Analysis",
            "Unit Economics",
            "UE Model",
        ][: len(visible)]
    )
    assert {"Summary", "Data Input", "Cohorts", "Unit Economics"} <= set(visible)
    for gone in ("Data Questionnaire", "General Analysis", "Cohorts for X or more loans"):
        assert gone not in names
    di = wb["Data Input"]
    assert di["A1"].font.b and di.column_dimensions["A"].width > 8 and di.freeze_panes == "A2"
    assert di["B2"].number_format == "dd mmm yy"
    for ws in wb.worksheets:
        for ch in ws._charts:
            col, row = ch.anchor._from.col, ch.anchor._from.row
            # beside the table (col D+), or in Unit Economics' grid below its metric cards
            assert col >= 3 or (ws.title == "Unit Economics" and row >= 9), (ws.title, col, row)
    assert len(wb["Unit Economics"]._charts) == 4
