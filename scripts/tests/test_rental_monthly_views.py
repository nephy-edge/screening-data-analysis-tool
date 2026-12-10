"""The rental Views tab rebuilds the Tableau asset-subscription monthly series
from the snapshot tape. Hand-computed on the four-row tape test_rental_pipeline
uses: asset A leased 2024-01-01, closed early 2024-05-01 (a default), re-leased
2024-06-01 and still open; asset B leased 2024-02-01, closed early 2024-04-01,
never re-leased; one open row with no asset id. Extraction 2025-01-01, first
lease terms of 366 days set each asset's straight-line life."""

import sys

import pandas as pd
import pytest

sys.path.insert(0, "rental_and_subscription")
from rental_analysis.asset_view import build_asset_view  # noqa: E402
from rental_analysis.data_input import apply_fallbacks, process_data_input  # noqa: E402
from rental_analysis.general_inputs import GeneralInputs  # noqa: E402
from rental_analysis.monthly_views import (  # noqa: E402
    build_monthly_views,
    build_recovery_cohorts,
    build_views,
    dslp30_at_extraction,
    product_features,
)

T = pd.Timestamp


def _tape():
    return pd.DataFrame(
        {
            "asset_id": ["A", "A", "B", None],
            "start_date": [T("2024-01-01"), T("2024-06-01"), T("2024-02-01"), T("2024-03-01")],
            "expected_end_date": [
                T("2025-01-01"),
                T("2025-06-01"),
                T("2025-02-01"),
                T("2025-03-01"),
            ],
            "closed_date": [T("2024-05-01"), pd.NaT, T("2024-04-01"), pd.NaT],
            "status": ["Closed", "Open", "Closed", "Open"],
            "cost_of_asset": [1000.0, 0.0, 500.0, 300.0],
            "monthly_expected_payment": [100.0, 100.0, 50.0, 40.0],
            "total_contract_value": [1200.0, 1200.0, 600.0, 400.0],
            "amount_expected_to_date": [400.0, 300.0, 100.0, 200.0],
            "total_paid": [400.0, 250.0, 100.0, 200.0],
        }
    )


@pytest.fixture
def processed():
    raw = _tape()
    gi = GeneralInputs(raw, extraction_date=T("2025-01-01")).as_calc_dict()
    df, _ = apply_fallbacks(raw, gi["useful_life_years"], gi["extraction_date"])
    df = process_data_input(df, gi)
    return df, build_asset_view(df, gi), gi


def test_months_run_from_first_lease_to_extraction(processed):
    df, _, gi = processed
    months = build_monthly_views(df, gi).set_index("report_month")
    assert months.index[0] == T("2024-01-31")
    assert months.index[-1] == T("2025-01-31")
    assert len(months) == 13


def test_current_asset_value_is_straight_line_per_asset(processed):
    df, _, gi = processed
    months = build_monthly_views(df, gi).set_index("report_month")
    # 2024-06-30: A is 181 days into a 366-day life, B 150 days in.
    expected = 1000 * (1 - 181 / 366) + 500 * (1 - 150 / 366)
    assert months.loc["2024-06-30", "total_current_asset_value_full"] == pytest.approx(expected)
    assert months.loc["2024-01-31", "new_asset_count_full"] == 1
    assert months.loc["2024-01-31", "new_asset_value_full"] == 1000
    assert months.loc["2024-02-29", "new_asset_count_full"] == 1
    assert months.loc["2024-03-31", "monthly_asset_base_full"] == 2


def test_collected_to_date_is_summed_by_start_month(processed):
    df, _, gi = processed
    months = build_monthly_views(df, gi).set_index("report_month")
    # Jan: A's first lease (400); Mar: the no-asset row still counts as a
    # contract (200); Jun: A's second lease (250); Apr: nothing started.
    assert months.loc["2024-01-31", "collected_to_date_full"] == 400
    assert months.loc["2024-03-31", "collected_to_date_full"] == 200
    assert months.loc["2024-04-30", "collected_to_date_full"] == 0
    assert months.loc["2024-06-30", "collected_to_date_full"] == 250
    assert months["collected_to_date_full"].sum() == df["total_paid"].sum()


def test_utilisation_counts_assets_on_a_contract_any_day_of_the_month(processed):
    df, _, gi = processed
    months = build_monthly_views(df, gi).set_index("report_month")
    # April: A's first lease runs to 1 May, B's closed on 1 April (still a
    # day in April) -> both on contract; both still carry value and neither
    # was sold.
    assert months.loc["2024-04-30", "total_active_assets_full"] == 2
    assert months.loc["2024-04-30", "asset_utilization_rate_full"] == 1.0
    # June: only A is on its second lease; B sits idle but still has value.
    assert months.loc["2024-06-30", "assets_on_active_contract_full"] == 1
    assert months.loc["2024-06-30", "asset_utilization_rate_full"] == 0.5
    # The no-asset row never counts: the asset base stays at 2.
    assert months["monthly_asset_base_full"].max() == 2


def test_churn_is_defaults_in_month_over_contracts_active_at_prior_month_end(processed):
    df, _, gi = processed
    months = build_monthly_views(df, gi).set_index("report_month")
    # April: B defaulted; active at 31 March = A1, B, and the no-asset row.
    assert months.loc["2024-04-30", "contracts_defaulted_in_month_full"] == 1
    assert months.loc["2024-04-30", "contracts_active_month_prior_full"] == 3
    assert months.loc["2024-04-30", "churn_rate_full"] == pytest.approx(1 / 3)
    # May: A1 defaulted; active at 30 April = A1 and the no-asset row.
    assert months.loc["2024-05-31", "churn_rate_full"] == pytest.approx(1 / 2)
    assert months.loc["2024-07-31", "contracts_defaulted_in_month_full"] == 0


def test_recovery_cohorts_use_the_next_lease_as_the_recovery(processed):
    df, _, gi = processed
    rec = build_recovery_cohorts(df, gi).set_index("report_month")
    # A1 defaulted in May and the asset was re-leased on 1 June: recovered in
    # month 1. B defaulted in April and never came back.
    assert rec.loc["2024-05-31", "recovery_rate_3m_full"] == 1.0
    assert rec.loc["2024-05-31", "recovery_rate_ever_full"] == 1.0
    assert rec.loc["2024-04-30", "recovery_rate_3m_full"] == 0.0
    assert rec.loc["2024-04-30", "defaulted_full_ever"] == 1


def test_recent_default_is_excluded_from_the_3m_denominator_only():
    raw = _tape()
    raw.loc[2, "closed_date"] = T("2024-12-01")  # B defaulted a month before extraction
    gi = GeneralInputs(raw, extraction_date=T("2025-01-01")).as_calc_dict()
    df, _ = apply_fallbacks(raw, gi["useful_life_years"], gi["extraction_date"])
    rec = build_recovery_cohorts(process_data_input(df, gi), gi).set_index("report_month")
    assert rec.loc["2024-12-31", "defaulted_full_3m"] == 0
    assert pd.isna(rec.loc["2024-12-31", "recovery_rate_3m_full"])
    assert rec.loc["2024-12-31", "defaulted_full_ever"] == 1


def test_sold_asset_leaves_the_active_base():
    raw = _tape()
    raw["recovery_date"] = [pd.NaT, pd.NaT, T("2024-08-15"), pd.NaT]
    raw["recovery_amount"] = [None, None, 200.0, None]
    gi = GeneralInputs(raw, extraction_date=T("2025-01-01")).as_calc_dict()
    df, _ = apply_fallbacks(raw, gi["useful_life_years"], gi["extraction_date"])
    months = build_monthly_views(process_data_input(df, gi), gi).set_index("report_month")
    assert months.loc["2024-07-31", "total_active_assets_full"] == 2
    assert months.loc["2024-08-31", "total_active_assets_full"] == 1
    assert months.loc["2024-08-31", "asset_utilization_rate_full"] == 1.0


def test_dslp30_needs_a_last_payment_date_on_open_contracts(processed):
    df, av, gi = processed
    assert dslp30_at_extraction(df, av, gi)["available"] is False
    raw = _tape()
    raw["last_payment_date"] = [pd.NaT, T("2024-10-01"), pd.NaT, T("2024-11-20")]
    # Extract on 1 Dec: A's 366-day life has a month of value left (it is
    # fully depreciated by 1 Jan 2025, which would leave no active asset).
    gi2 = GeneralInputs(raw, extraction_date=T("2024-12-01")).as_calc_dict()
    d2, _ = apply_fallbacks(raw, gi2["useful_life_years"], gi2["extraction_date"])
    d2 = process_data_input(d2, gi2)
    out = dslp30_at_extraction(d2, build_asset_view(d2, gi2), gi2)
    # A is the only active asset and its last payment was 61 days ago.
    assert out["available"] is True
    assert out["pct"] == 1.0
    assert out["total"] == pytest.approx(1000 * (1 - 335 / 366))


def test_product_features_cover_the_last_six_months_only(processed):
    df, _, gi = processed
    assert product_features(df, gi)["n_contracts"] == 0
    raw = _tape()
    raw.loc[1, "start_date"] = T("2024-10-01")
    raw.loc[1, "downpayment"] = 100.0
    gi2 = GeneralInputs(raw, extraction_date=T("2025-01-01")).as_calc_dict()
    d2, _ = apply_fallbacks(raw, gi2["useful_life_years"], gi2["extraction_date"])
    f = product_features(process_data_input(d2, gi2), gi2)
    assert f["n_contracts"] == 1
    assert f["n_new_assets"] == 0  # A's second lease is not a new asset
    assert f["avg_downpayment"] == 100.0
    assert f["downpayment_pct"] is None


def test_build_views_bundles_every_panel(processed):
    df, av, gi = processed
    v = build_views(df, av, gi)
    assert set(v) == {"months", "recovery", "features", "dslp30", "unavailable", "panel"}
    assert len(v["unavailable"]) == 3


def test_active_contracts_per_month_matches_churn_denominator(processed):
    """Active = started by the month, last active in or after it. Jan: A1;
    Feb: +B; Mar-Apr: +no-id row; May: B gone (last active Apr); Jun: A1 gone
    (last active May), A2 starts."""
    from rental_analysis.lease_cohorts import build_cohorts

    df, _, gi = processed
    m = build_monthly_views(df, gi).set_index("report_month")["active_contracts_sc"]
    assert m[T("2024-01-31")] == 1
    assert m[T("2024-02-29")] == 2
    assert m[T("2024-03-31")] == 3
    assert m[T("2024-04-30")] == 3
    assert m[T("2024-05-31")] == 2
    assert m[T("2024-06-30")] == 2
    assert m[T("2024-12-31")] == 2
    cohorts = build_cohorts(df, gi).set_index("cohort")["active_leases_in_month"]
    for c, n in cohorts.items():
        assert m[c + pd.offsets.MonthEnd(0)] == n
