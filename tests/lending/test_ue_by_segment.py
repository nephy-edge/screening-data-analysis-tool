"""UE > By Country & Product: the per-group aggregates (web_api.core._ue_by_segment)
and the export's formula tabs (export_workbook._write_ue_segment_sheets)."""

import io
import sys

import openpyxl
import pandas as pd
import pytest

sys.path.insert(0, "shared")
from export_workbook import _build_lending_export_workbook  # noqa: E402
from summary_metrics import lending_summary_metrics  # noqa: E402
from template_analysis.ue_analysis import UeAnalysis  # noqa: E402

from web_api.core import (  # noqa: E402
    GeneralInputsBody,
    _compute_lending,
    _ue_by_segment,
    _ue_model_payload,
)

D = pd.Timestamp


def _book(countries, products):
    n = len(countries)
    return pd.DataFrame(
        {
            "Loan ID": [f"L{i}" for i in range(n)],
            "Currency": "USD",
            "Country": countries,
            "Product": products,
            "Disbursement Date": [D("2024-01-01")] * (n - 1) + [D("2024-06-01")],
            "Expected Completion Date": [D("2024-04-01")] * (n - 1) + [D("2024-12-01")],
            "Principal Value": [100.0 * (i + 1) for i in range(n)],
            "Expected Interest": [10.0] * n,
            "Expected Fee": [2.0] * n,
            "Total Paid": [100.0 * (i + 1) + 5.0 for i in range(n)],
        }
    )


def _processed(df):
    gi = GeneralInputsBody(extractionDate="2024-09-30", daysAfterTerm=3, minLoansPerCohort=0)
    return _compute_lending(df, gi)


def test_one_country_and_one_product_gives_no_groups():
    c = _processed(_book(["MY"] * 3, ["A"] * 3))
    assert _ue_by_segment(c["processed"]) == []


def test_one_row_per_product_and_they_add_up_to_the_book():
    df = _book(["MY", "MY", "MY", "SG"], ["A", "B", " A ", "A"])
    p = _processed(df)["processed"]
    rows = _ue_by_segment(p)
    assert [(r["country"], r["product"]) for r in rows] == [("MY", "A"), ("MY", "B"), ("SG", "A")]
    assert sum(r["nTotal"] for r in rows) == len(df)
    my_a = p[(p["Country"] == "MY") & (p["Product"].str.strip() == "A")]
    whole = _ue_model_payload(my_a, UeAnalysis(my_a).as_dict())
    assert rows[0]["maturedOwed"] == pytest.approx(whole["maturedOwed"])
    assert rows[0]["actualLossRate"] == pytest.approx(whole["actualLossRate"])


def test_principal_outstanding_adds_up_to_the_summary_page():
    c = _processed(_book(["MY", "MY", "SG"], ["A", "B", "A"]))
    rows = _ue_by_segment(c["processed"])
    sm = lending_summary_metrics(c["processed"], c["gi"], c["ue"].as_dict(), c["ltv"].as_dict())
    assert sm["principalOutstanding"] > 0
    assert sum(r["principalOutstanding"] for r in rows) == pytest.approx(sm["principalOutstanding"])


def _export(df, inputs):
    c = _processed(df)
    x = _build_lending_export_workbook(
        c["processed"],
        c["cohorts"],
        c["filtered"],
        3,
        0,
        c["ltv"].as_dict(),
        c["ue"].as_dict(),
        c["chart_data"],
        [],
        app_layout=True,
        ue_segments=_ue_by_segment(c["processed"]),
        ue_segment_inputs=inputs,
    )
    return openpyxl.load_workbook(io.BytesIO(x))


def test_export_writes_formula_tabs_driven_by_the_inputs_tab():
    # A gapped index, as a Country/Product filter leaves it.
    df = _book(["MY", "MY", "SG", "XX", "SG"], ["A", "B", "A", "A", "B"])
    df = df[df["Country"] != "XX"]
    inputs = {
        "countries": {"MY": {"financingCostPct": 0.13}},
        "lossChoice": "Actual",
        "minMatured": 1,
    }
    wb = _export(df, inputs)
    seg = ["UE Inputs by Country", "UE by Country-Product", "UE - MY", "UE - SG", "UE - Total"]
    at = wb.sheetnames.index(seg[0])
    assert wb.sheetnames[at : at + 5] == seg
    # Data Input stays aligned: one row per kept loan, no blank rows.
    di = wb["Data Input"]
    assert di.max_row == len(df) + 1 and all(
        di.cell(row=r, column=1).value for r in range(2, di.max_row + 1)
    )
    inp = wb["UE Inputs by Country"]
    assert [inp.cell(row=r, column=1).value for r in (2, 3, 4)] == ["MY", "SG", "Total"]
    assert inp["D2"].value == pytest.approx(0.13) and inp["G2"].value == "=D2+E2+F2"
    # Total's costs: weighted by each country's matured principal (column H).
    assert inp["D4"].value == "=IFERROR(SUMPRODUCT(D2:D3,$H$2:$H$3)/SUM($H$2:$H$3),0)"
    my = wb["UE - MY"]
    heads = [c.value for c in my[1]]
    # Every cell past Country/Product on a group row is a formula.
    for row in my.iter_rows(min_row=2, max_row=3):
        vals = [c.value for c in row[2 : heads.index("Flag") + 1]]
        assert all(isinstance(v, str) and v.startswith("=") for v in vals), vals
    assert [my.cell(row=r, column=2).value for r in (2, 3)] == ["A", "B"]
    assert "SUMIFS('Data Input'" in my.cell(row=2, column=heads.index("Principal") + 1).value
    assert "IRR(" in my.cell(row=2, column=heads.index("Gross IRR") + 1).value
    total = wb["UE - Total"]
    assert total["A2"].value == "Total" and total.max_row == 2
    assert ',"<>"' in total.cell(row=2, column=heads.index("Principal") + 1).value
    s = wb["UE by Country-Product"]
    assert s["A2"].value == "='UE - MY'!A2"
    assert s.cell(row=s.max_row, column=1).value == "='UE - Total'!A2"
