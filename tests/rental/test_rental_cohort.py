"""Aggregate cohort / monthly format: hand-computed checks on a two-cohort
fixture, plus the /api/analyse/rental-cohort endpoint."""

import sys

import pandas as pd
import pytest

sys.path.insert(0, "shared")
sys.path.insert(0, "rental")
from rental_cohort.engine import run  # noqa: E402

import web_api.core as api_core  # noqa: E402
from web_api.routes import ai as api_ai  # noqa: E402
from web_api.routes import rental as api_rental  # noqa: E402

# Cohort A: 10 assets from 2024-01, observed MOB 0-2. Cohort B: 20 from 2024-02, MOB 0-1.
ROWS = pd.DataFrame(
    {
        "cohort_month": ["2024-01"] * 3 + ["2024-02"] * 2,
        "report_month": ["2024-01", "2024-02", "2024-03", "2024-02", "2024-03"],
        "active_assets": [10, 9, 8, 20, 20],
        "amount_collected": [1000, 900, 800, 2000, 1800],
        "written_off_assets": [0, 1, 1, 0, 0],
    }
)
KW = dict(
    asset_cost=500.0,
    useful_life_months=5,
    charge=100.0,
    charge_period="month",
    deposit=50.0,
    collections_include_deposit=False,
    projection_window_months=1,
)


def test_monthly_view():
    mth = run(ROWS, **KW)["monthly"].set_index("report_month")
    assert mth.loc["2024-02", "active_assets"] == 29
    assert mth.loc["2024-02", "amount_collected"] == 2900
    assert mth.loc["2024-02", "new_assets"] == 20  # cohort B starts
    assert mth.loc["2024-03", "new_assets"] == 0
    assert mth.loc["2024-02", "written_off_assets"] == 1
    assert mth.loc["2024-03", "collection_rate"] == pytest.approx(2600 / (28 * 100))
    # 2024-02: 10 last month + 20 new - 29 now = 1 lost of 10
    assert mth.loc["2024-02", "attrition_rate"] == pytest.approx(0.1)
    assert mth.loc["2024-03", "write_off_rate"] == pytest.approx(1 / 29)
    assert pd.isna(mth.loc["2024-01", "attrition_rate"])


def test_snapshot():
    s = run(ROWS, **KW)["summary"]["snapshot"]
    assert s["originated"] == 30
    assert s["activeShare"] == pytest.approx(28 / 30)
    assert s["latestCollected"] == 2600
    assert s["collectedPerActive"] == pytest.approx(2600 / 28)
    assert s["collectedPerActive3m"] == pytest.approx((100 + 2900 / 29 + 2600 / 28) / 3)
    # attrition: 2024-02 0.1, 2024-03 (29 - 28) / 29
    assert s["attrition12m"] == pytest.approx((0.1 + 1 / 29) / 2)
    assert s["writtenOffShare"] == pytest.approx(2 / 30)


def test_cohort_view():
    c = run(ROWS, **KW)["cohorts"]
    a = c[c["cohort_month"] == "2024-01"].set_index("mob")
    assert a.loc[2, "pct_active"] == pytest.approx(0.8)
    assert a.loc[2, "cum_pct_written_off"] == pytest.approx(0.2)
    # deposit 50 + (1000 + 900 + 800) / 10
    assert a.loc[2, "cum_collected_per_asset"] == pytest.approx(320)
    assert a.loc[2, "collected_per_asset"] == pytest.approx(80)  # 800 / 10 originated
    assert a.loc[2, "collected_per_active_asset"] == pytest.approx(100)  # 800 / 8 active
    assert a.loc[2, "cum_collected_to_cost"] == pytest.approx(320 / 500)


def test_curve_payback_and_projection():
    r = run(ROWS, **KW)
    cur = r["curve"].set_index("mob")
    # MOB 0: (1000 + 2000) / 30; MOB 1: (900 + 1800) / 30; MOB 2: cohort A only, 800 / 10
    assert cur.loc[0, "collected_per_asset"] == pytest.approx(100)
    assert cur.loc[1, "collected_per_asset"] == pytest.approx(90)
    assert cur.loc[2, "collected_per_asset"] == pytest.approx(80)
    # Projected MOB 3-5 at the last month's run-rate (window 1)
    assert cur.loc[3:5, "projected"].all() and not cur.loc[2, "projected"]
    assert cur.loc[5, "collected_per_asset"] == pytest.approx(80)
    # Cumulative incl. deposit: 150, 240, 320, 400, 480, 560 -> passes 500 at MOB 5
    assert cur.loc[5, "cum_collected_per_asset"] == pytest.approx(560)
    assert r["summary"]["payback"] == {"mob": 5, "projected": True}
    assert r["summary"]["lifetime"]["collectedToCost"] == pytest.approx(560 / 500)
    assert any("only 1 cohort" in w for w in r["warnings"])


def test_cumulative_write_offs_are_flagged():
    rows = ROWS.assign(written_off_assets=[0, 6, 8, 0, 0])
    assert any("running total" in w for w in run(rows, **KW)["warnings"])


def test_missing_required_field_is_refused():
    with pytest.raises(ValueError, match="amount_collected"):
        run(ROWS.drop(columns="amount_collected"), **KW)


def test_endpoint():
    api_core.INGESTS["cohort-test"] = ROWS
    body = api_rental.RentalCohortAnalyseBody(
        ingest={"ingestId": "cohort-test", "mapping": {c: c for c in ROWS.columns}},
        inputs={
            "assetCost": 500,
            "usefulLifeMonths": 5,
            "charge": 100,
            "deposit": 50,
            "collectionsIncludeDeposit": False,
        },
    )
    out = api_rental.analyse_rental_cohort(body)
    assert out["summary"]["activeAssets"] == 28
    assert len(out["monthly"]) == 3 and len(out["curve"]) == 6


def test_triangles_to_long():
    from rental_cohort.triangles import to_long

    active = pd.DataFrame(
        {"Cohort": ["2024-01", "2024-02"], "Units": [10, 20], "M0": [10, 20], "M1": [9, None]}
    )
    paid = pd.DataFrame(
        {"Cohort": ["2024-01", "2024-02"], "M0": ["1,000", "2,000"], "M1": [900, None]}
    )
    out, notes = to_long({"active_assets": active, "amount_collected": paid})
    out = out.set_index(["cohort_month", "report_month"])
    assert out.loc[("2024-01", "2024-02"), "active_assets"] == 9
    assert out.loc[("2024-01", "2024-01"), "amount_collected"] == 1000
    assert out.loc[("2024-02", "2024-02"), "assets_originated"] == 20
    assert ("2024-02", "2024-03") not in out.index  # blank cells dropped
    assert any("'Units'" in n for n in notes)


def test_triangles_endpoint_registers_a_long_ingest():
    api_core.INGESTS["tri-a"] = pd.DataFrame({"Cohort": ["2024-01"], "M0": [10], "M1": [9]})
    api_core.INGESTS["tri-c"] = pd.DataFrame({"Cohort": ["2024-01"], "M0": [100], "M1": [90]})
    out = api_rental.rental_cohort_triangles(
        api_rental.RentalCohortTrianglesBody(
            files={"active_assets": "tri-a", "amount_collected": "tri-c"}
        )
    )
    assert out["rowCount"] == 2
    assert {"cohort_month", "report_month", "active_assets", "amount_collected"} <= set(
        out["columns"]
    )
    with pytest.raises(api_ai.HTTPException):
        api_rental.rental_cohort_triangles(
            api_rental.RentalCohortTrianglesBody(files={"active_assets": "tri-a"})
        )


def test_costs_give_profit_per_asset():
    r = run(ROWS, **KW, opex_per_active_asset=10.0, variable_cost_pct=0.1)
    cur = r["curve"].set_index("mob")
    # MOB 0: 100 * 0.9 - 10 * 1.0 = 80; MOB 2: 80 * 0.9 - 10 * 0.8 = 64
    assert cur.loc[0, "net_per_asset"] == pytest.approx(80)
    assert cur.loc[2, "net_per_asset"] == pytest.approx(64)
    assert cur.loc[5, "net_per_asset"] == pytest.approx(64)  # projected at run-rate
    # 50 deposit + 80 + (90*0.9 - 10*29/30) + 64*4 - 500 cost
    mob1 = 90 * 0.9 - 10 * 29 / 30
    assert r["summary"]["lifetime"]["cumProfitPerAsset"] == pytest.approx(
        50 + 80 + mob1 + 256 - 500
    )
    assert r["summary"]["netPayback"] is None and r["summary"]["hasCosts"]
    # Net flows never recover the 500 cost, so the IRR is negative.
    assert r["summary"]["irr"]["net"]["monthly"] < 0


def test_irr_matches_npv_zero():
    import numpy as np

    r = run(ROWS, **KW)
    m = r["summary"]["irr"]["gross"]["monthly"]
    cur = r["curve"]
    flows = cur["collected_per_asset"].to_numpy(dtype=float).copy()
    flows[0] += 50 - 500  # deposit in, asset cost out at month 0
    assert float((flows / (1 + m) ** np.arange(len(flows))).sum()) == pytest.approx(0, abs=1e-6)
    assert r["summary"]["irr"]["gross"]["annual"] == pytest.approx((1 + m) ** 12 - 1)
