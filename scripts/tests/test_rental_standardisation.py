"""Rental rules aligned to the Guide / LTV slides, LTV Calculator and SC / UE
templates (asset-type floors, FX build-up, proposed LTV, recovery rate, initial
value, churn end date, % collected choice, UE-breakeven covenants)."""

import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, "rental_and_subscription")
from rental_analysis.data_input import process_data_input  # noqa: E402
from rental_analysis.general_inputs import GeneralInputs  # noqa: E402
from rental_analysis.ltv_analysis import LtvAnalysis  # noqa: E402
from rental_analysis.ts_covenants import build_ts_covenants  # noqa: E402

T = pd.Timestamp
EXTRACTION = T("2025-12-31")


def _gi_df():
    return pd.DataFrame({"start_date": [EXTRACTION]})


def test_asset_type_sets_sector_min_and_max_mrr():
    gi = GeneralInputs(_gi_df(), asset_type="Car - Non-productive Asset")
    assert (gi.sector_min_loss, gi.max_mrr_multiplier) == (0.25, 6.0)
    gi = GeneralInputs(_gi_df(), asset_type="Large Solar Asset")
    assert (gi.sector_min_loss, gi.max_mrr_multiplier) == (0.15, 36.0)
    gi = GeneralInputs(_gi_df())
    assert (gi.sector_min_loss, gi.max_mrr_multiplier) == (0.15, 6.0)
    # An explicit value beats the asset type.
    assert (
        GeneralInputs(_gi_df(), asset_type="Property", sector_min_loss=0.4).sector_min_loss == 0.4
    )


def _ltv_tape():
    return pd.DataFrame(
        {
            "start_date": [T("2024-01-01")],
            "status_mapping": ["Open"],
            "term_days": [1000],  # ~33 months -> FX tenor capped at 24
            "cost_of_asset": [1000.0],
        }
    )


def test_fx_build_up_from_country():
    gi = {"extraction_date": EXTRACTION, "open_label": "Open", "fx_country": "Kenya"}
    ltv = LtvAnalysis(_ltv_tape(), None, gi)
    # 24m 99th %ile 40.27% x 1.2 + slippage 2% + Orange roll risk (high) 2.5%
    build_up = 0.4026554777 * 1.2 + 0.02 + 0.025
    assert ltv.fx_build_up() == pytest.approx(build_up)
    # LTV Calculator v3 FX discount by rating: Orange 50%.
    assert ltv.fx_deval() == pytest.approx(build_up * 0.5)
    hedged = LtvAnalysis(_ltv_tape(), None, {**gi, "fx_hedge_rate": 0.10, "fx_hedge_type": "Term"})
    assert hedged.fx_build_up() == pytest.approx(0.10 + 0.02)
    assert hedged.fx_deval() == pytest.approx((0.10 + 0.02) * 0.5)
    # A typed-in devaluation wins over the build-up.
    assert LtvAnalysis(_ltv_tape(), None, {**gi, "fx_deval_pct": 0.05}).fx_deval() == 0.05


def test_recovery_rate_uses_the_same_contracts_both_sides():
    df = pd.DataFrame(
        {
            "defaulted_gt_nmo": [True, True, True],
            "recovered": [True, False, True],
            # Only the first two defaulted in the last 12 months.
            "closed_date": [T("2025-06-01"), T("2025-07-01"), T("2023-01-01")],
        }
    )
    ltv = LtvAnalysis(df, None, {"extraction_date": EXTRACTION})
    assert ltv.n_defaulted_last_12m() == 2
    assert ltv.pct_recovered_last_12m() == 0.5


def _raw(**kw):
    row = {
        "contract_id": 1,
        "asset_id": "A",
        "start_date": T("2024-01-01"),
        "expected_end_date": T("2025-01-01"),
        "closed_date": pd.NaT,
        "status": "Repaid",
        "downpayment": 200.0,
        "monthly_expected_payment": 100.0,
        "total_paid": 1200.0,
        "cost_of_asset": 1000.0,
        "current_asset_value": np.nan,
        "recovery_amount": np.nan,
        "recovery_date": pd.NaT,
        "asset_recovery_date": pd.NaT,
    }
    row.update(kw)
    return pd.DataFrame([row])


def _process(df):
    return process_data_input(df, GeneralInputs(df, extraction_date=EXTRACTION).as_calc_dict())


def test_initial_asset_value_is_net_of_downpayment():
    assert _process(_raw())["initial_asset_value"].iloc[0] == 800.0


def test_undated_paid_off_contract_churns_at_its_expected_end():
    # Not in the extraction month, which would inflate the latest month's churn.
    assert _process(_raw())["last_active_date"].iloc[0] == T("2025-01-01")
    still_running = _raw(expected_end_date=T("2026-06-01"))
    assert _process(still_running)["last_active_date"].iloc[0] == T("2025-12-01")


def test_proposed_covenants_follow_the_breakeven_pct_collected():
    curve = pd.DataFrame(
        {"mob": [6, 12], "total_paid": [300.0, 600.0], "cost_of_assets": [1000.0] * 2}
    )
    ue = {
        "monthly_observed_repayment": 0.05,
        "lease_tenor_m": 24.0,
        "pct_collected_for_breakeven": 1.35,
    }
    ltv = {"pct_recovered_last_12m": 0.5, "asset_dslp30": np.nan, "receivables_value_180d": 0.0}
    ts = build_ts_covenants(ue, ltv, curve)
    assert ts["paid_at_6m_over_cost"] == 0.3
    assert np.isnan(ts["paid_at_36m_over_cost"])
    assert ts["option2_proposed"] == pytest.approx(1.35 / 24)
    assert ts["paid_at_12m_over_cost_proposed"] == pytest.approx(1.35 * 0.5)
    assert ts["paid_at_36m_over_cost_proposed"] == pytest.approx(1.35)


def test_churn_uses_the_last_12_months_only():
    from rental_analysis.churn_analysis import ChurnAnalysis

    months = pd.date_range("2023-01-01", "2025-12-01", freq="MS")
    # Start-up months churn 50%; the last 12 months churn 2%.
    rates = [0.5 if m <= T("2024-12-01") else 0.02 for m in months]
    cohorts = pd.DataFrame({"cohort": months, "active_leases_in_month": 100, "churn_rate": rates})
    churn = ChurnAnalysis(cohorts, {"extraction_date": EXTRACTION, "min_loans_per_cohort": 20})
    assert churn.n_months_used() == 12
    assert churn.pctile_95() == pytest.approx(0.02)
    # None of the last 12 qualify -> all qualifying months.
    cohorts.loc[cohorts["cohort"] > T("2024-12-01"), "active_leases_in_month"] = 5
    churn = ChurnAnalysis(cohorts, {"extraction_date": EXTRACTION, "min_loans_per_cohort": 20})
    assert churn.n_months_used() == 24


def test_resale_added_only_for_assets_back_in_hand_and_not_re_leased():
    from rental_analysis.ue_analysis import UeAnalysis

    df = pd.DataFrame(
        {
            "original_asset_reached_term": True,
            "first_asset_lease": True,
            "reached_t": True,
            "cost_of_asset": 1000.0,
            "total_paid": 900.0,
            "recovery_amount": [np.nan, np.nan, 300.0, np.nan],
            "status_mapping": ["Closed", "Closed", "Closed", "Paid-off"],
            "redeployed": [False, True, False, False],
            "recovered": True,
            "closed_date": T("2025-01-01"),
            "expected_end_date": T("2025-01-01"),
            "lendable_asset_value": 200.0,
        }
    )
    ue = UeAnalysis(df, None, None, {"closed_label": "Closed"}, resale_rate=0.5)
    # Only row 0 qualifies: re-leased (1), already has a recovery amount (2),
    # sold to the customer (3) are excluded. 200 x 50% = 100.
    assert ue.resale_value() == pytest.approx(100.0)
    assert ue.sale_pct() == pytest.approx(100 / 4000)
    # Template C48: % collected excludes sale values (sale is its own line).
    assert ue.pct_collected_historical() == pytest.approx((3600 + 300) / 4000)


def test_reproduces_the_ue_model_template_product_1():
    """UE Model template, Product 1: cost 4,000, down-payment 6.88%, historical
    % collected 105%, 36-month term, asset sale 10%, Avg Total GBV Leased 4,500,
    upfront 8% / ongoing 13% / end 0%, finance 12% + facility 2%/3 + hedge 0.5%."""
    from rental_analysis.ue_analysis import UeAnalysis

    gi = {
        "upfront_cost_pct": 0.08,
        "ongoing_cost_pct": 0.13,
        "end_cost_pct": 0.0,
        "funding_cost_pct": 0.12,
        "facility_fee_pct": 0.02 / 3,
        "hedge_cost_pct": 0.005,
    }
    ue = UeAnalysis(pd.DataFrame({"total_paid": [1.0]}), None, None, gi)
    ue.historical_pct_collected_on_principal = lambda: 1.05
    ue.downpayment_pct = lambda: 0.0688
    ue.lease_tenor_m = lambda: 36.0
    ue.resale_pct_of_cost = lambda: 0.10
    ue.margin = lambda: 4500 / 4000 - 1
    # Exact template cells (no time value of money).
    assert ue.total_revenue_pct() * 4000 == pytest.approx(5175.2)  # E5
    assert ue.actual_income_pct() * 4000 == pytest.approx(875.2)  # E62
    assert ue.product_margin() == pytest.approx(0.006801669501)  # E26
    assert ue.product_margin_annualised() == pytest.approx(0.002267223167)  # E27
    assert ue.net_margin() == pytest.approx(-0.1293994435)  # E38
    cf = ue.cashflows()
    assert cf[0] * 4000 == pytest.approx(-4044.8)  # E215: -4,000 + 275.20 - 320
    assert cf[1] * 4000 == pytest.approx(116.6666667 - 14.44444444)  # E81 + E149
    assert cf[36] * 4000 == pytest.approx(116.6666667 + 400 - 14.44444444)  # + sale at term
    # IRRs: the template uses XIRR on month-end dates; (1 + monthly IRR)^12 - 1
    # differs by a few basis points.
    assert ue.irr_before_costs() == pytest.approx(0.1398254998, abs=0.003)  # E77
    # Gross IRR is standardised with lending: after variable costs (E30).
    assert ue.irr_gross() == pytest.approx(0.005163058738, abs=0.001)  # E30
    assert ue.irr_cash_flow() == ue.irr_gross()
    t = ue.cashflow_table()
    assert t["net_cash_flow"].tolist() == pytest.approx(cf)
    assert (
        t["asset_cost"]
        + t["downpayment"]
        + t["collections"]
        + t["asset_sale"]
        + t["variable_costs"]
    ).tolist() == pytest.approx(cf)
    assert t["asset_sale"].iloc[-1] * 4000 == pytest.approx(400)
    assert ue.net_ue_cash_flow() == pytest.approx(-0.1265036079, abs=0.001)  # E37
    assert ue.npv_pct_of_cost() * 4000 == pytest.approx(-710.2363823, abs=10)  # E39


def _ue_irr(curve_months, paid=900.0):
    from rental_analysis.ue_analysis import UeAnalysis

    df = pd.DataFrame(
        {
            "cost_of_asset": [1000.0],
            "downpayment": [0.0],
            "monthly_expected_payment": [50.0],  # 5% of cost a month
            "total_paid": [paid],
            "amount_expected_to_date": [1000.0],  # paid / due = 90%
            "term_days": [12 * 30.5],  # 12-month tenor
        }
    )
    curve = pd.DataFrame(
        {
            "mob": range(1, curve_months + 1),
            "pct_paid_over_cost": [0.1 * m for m in range(1, curve_months + 1)],
            "pct_avg_collection": 0.1,
            "cost_of_assets": 1000.0,
            "include_in_calc": True,
        }
    )
    ue = UeAnalysis(df, None, curve, {"useful_life_years": 1.0}, resale_rate=0.85)
    ue.resale_pct_of_cost = lambda: np.nan  # no sale
    return ue


def test_template_irr_is_pct_collected_in_equal_monthly_amounts():
    import numpy_financial as npf

    ue = _ue_irr(6)
    ue.historical_pct_collected_on_principal = lambda: 1.2
    assert ue.irr_basis() == "template"
    # 120% of cost over a 12-month tenor = 10% a month; no residual value.
    cf = [-1.0] + [0.1] * 12
    assert ue.cashflows() == pytest.approx(cf)  # no costs set
    assert ue.irr_gross() == pytest.approx((1 + npf.irr(cf)) ** 12 - 1)
    assert ue.breakeven_month() == 10


def test_curve_irr_is_a_sensitivity_only():
    ue = _ue_irr(6)
    ue.historical_pct_collected_on_principal = lambda: 1.2
    # Curve 10% a month for 6 months, then the 10% observed average to month 12.
    assert ue.cashflows(basis="curve") == pytest.approx([-1.0] + [0.1] * 12)
    assert np.isnan(_ue_irr(3).irr_curve_net())  # fewer than 6 curve months


def test_no_payments_gives_no_irr():
    ue = _ue_irr(6, paid=0.0)
    assert ue.irr_basis() is None
    assert np.isnan(ue.irr_gross())
    assert np.isnan(ue.irr_curve_net())


def test_depreciation_life_choice():
    # 1-year first lease; the asset is 6 months old at the extraction date.
    raw = _raw(
        start_date=T("2025-06-30"),
        expected_end_date=T("2026-06-30"),
        status="Active",
        downpayment=0.0,
    )
    first = _process(raw)
    assert first["lendable_asset_value"].iloc[0] == pytest.approx(1000 * (1 - 184 / 365))
    gi = GeneralInputs(
        raw, extraction_date=EXTRACTION, depreciation_basis="useful_life", useful_life_years=4
    )
    useful = process_data_input(raw, gi.as_calc_dict())
    assert useful["lendable_asset_value"].iloc[0] == pytest.approx(1000 * (1 - 184 / 1460))


def test_historical_only_up_to_18_month_terms_else_implied():
    from rental_analysis.ue_analysis import UeAnalysis

    ue = UeAnalysis(pd.DataFrame(), None, None, {"min_loans_per_cohort": 20})
    ue.n_first_leases_at_term = lambda: 50
    ue._pct_collected_options = lambda: {
        "historical": 1.1,
        "estimate II": 1.3,
        "estimate I": 1.2,
        "estimate III": 1.0,
    }
    ue.lease_tenor_m = lambda: 18.0
    assert ue.pct_collected_source() == "historical"
    ue.lease_tenor_m = lambda: 24.0  # Guide: term > 18 months -> implied
    assert ue.pct_collected_source() == "estimate II"
    ue.lease_tenor_m = lambda: 12.0
    ue.n_first_leases_at_term = lambda: 5  # not enough history -> implied
    assert ue.pct_collected_source() == "estimate II"


def test_no_payments_gives_no_product_margin():
    ue = _ue_irr(6, paid=0.0)
    assert np.isnan(ue.net_margin())


def test_breakeven_pct_collected_makes_net_ue_cash_flow_zero():
    from rental_analysis.ue_analysis import UeAnalysis

    gi = {
        "upfront_cost_pct": 0.08,
        "ongoing_cost_pct": 0.13,
        "end_cost_pct": 0.02,
        "funding_cost_pct": 0.12,
        "facility_fee_pct": 0.02 / 3,
        "hedge_cost_pct": 0.005,
    }
    ue = UeAnalysis(pd.DataFrame({"total_paid": [1.0]}), None, None, gi)
    ue.downpayment_pct = lambda: 0.0688
    ue.lease_tenor_m = lambda: 36.0
    ue.resale_pct_of_cost = lambda: 0.10
    be = ue.pct_collected_for_breakeven()
    ue.historical_pct_collected_on_principal = lambda: be
    assert ue.net_ue_cash_flow() == pytest.approx(0.0, abs=1e-9)
