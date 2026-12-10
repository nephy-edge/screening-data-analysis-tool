"""Rental asset-value LTV per the "LTV for Asset Subscriptions & Rentals" slides,
checked against hand-computed numbers on a tiny processed tape."""

import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, "rental_and_subscription")
from rental_analysis.ltv_analysis import LtvAnalysis  # noqa: E402

T = pd.Timestamp
GI = {
    "extraction_date": T("2025-12-31"),
    "open_label": "Open",
    "fx_deval_pct": 0.10,
    "min_defaults_per_cohort": 2,  # tiny hand-checked tape
}


class _Churn:
    def multiplier_3y(self):
        return 10.0


def _row(cohort, status, defaulted, recovered, asset, cost, mrr):
    return {
        "start_date": T(cohort),
        "contract_cohort": T(cohort),
        "status_mapping": status,
        "defaulted_gt_nmo": defaulted,
        "recovered": recovered,
        "asset_id": asset,
        "cost_of_asset": cost,
        "monthly_expected_payment": mrr,
        "lendable_asset_value": 500.0,
        "recovery_amount": np.nan,
    }


def _tape():
    return pd.DataFrame(
        [
            # Cohort 2024-01: 2 defaults, 1 recovered at 85% -> loss 57.5%.
            _row("2024-01-01", "Closed", True, True, "A", 1000, 40),
            _row("2024-01-01", "Closed", True, False, "B", 1000, 40),
            # Cohort 2024-02: 2 defaults, both recovered at 85% -> loss 15%.
            _row("2024-02-01", "Closed", True, True, "C", 1000, 40),
            _row("2024-02-01", "Closed", True, True, "D", 1000, 40),
            # Cohort under 12 months old: excluded from the loss percentile.
            _row("2025-10-01", "Closed", True, False, "E", 1000, 40),
            # Open contracts: MRR 100 over 2 distinct assets costing 2,000.
            _row("2025-06-01", "Open", np.nan, True, "X", 1000, 50),
            _row("2025-06-01", "Open", np.nan, True, "Y", 1000, 50),
        ]
    )


def test_ltv_follows_slide_waterfall():
    ltv = LtvAnalysis(_tape(), _Churn(), GI)
    assert ltv.loss_pctile_95() == pytest.approx(0.55375)  # 95th %ile of [0.575, 0.15]
    assert ltv.stressed_asset_loss() == pytest.approx(0.941375)  # x 1.7
    assert ltv.expected_resale_value() == pytest.approx(0.058625)
    assert ltv.subscription_margin() == pytest.approx(0.05)
    assert ltv.mrr_multiplier_used() == 6.0  # 10x capped at 600%
    assert ltv.subscription_support() == pytest.approx(0.30)
    # 0.058625 / 1.10 x 1.30, no FX discount by default
    assert ltv.ltv_asset_value() == pytest.approx(0.058625 / 1.1 * 1.3)


def test_sector_minimum_floors_the_loss():
    tape = _tape()
    tape["recovered"] = True  # every default recovered at 85% -> loss 15%, stressed 25.5%
    tape["monthly_expected_payment"] = 5  # open MRR 10 / 2,000 -> support 3%
    ltv = LtvAnalysis(tape, _Churn(), {**GI, "fx_deval_pct": None, "sector_min_loss": 0.30})
    assert ltv.expected_resale_value() == pytest.approx(0.70)  # floored at 30%
    assert ltv.ltv_asset_value() == pytest.approx(0.70 * 1.03)


def test_short_history_uses_sector_min_and_no_mrr():
    tape = _tape()
    tape["start_date"] = T("2025-06-01")
    ltv = LtvAnalysis(tape, _Churn(), GI)
    assert ltv.expected_resale_value() == pytest.approx(0.85)
    assert ltv.mrr_multiplier_used() == 0.0
    assert ltv.ltv_asset_value() == pytest.approx(0.85 / 1.1)


def test_ltv_is_not_capped():
    """The slides' 95% cap was dropped (2026-11-20): strong subscription
    support can take the LTV past 95%, as in the LTV Calculator."""
    tape = _tape()
    tape["recovered"] = True
    tape["monthly_expected_payment"] = 400
    ltv = LtvAnalysis(tape, _Churn(), {**GI, "fx_deval_pct": None})
    assert ltv.ltv_asset_value() > 0.95
    assert ltv.ltv_asset_value() == ltv.ltv_uncapped()


def test_analyst_loss_override_replaces_the_cohort_loss():
    ltv = LtvAnalysis(_tape(), _Churn(), {**GI, "loss_override": 0.10})
    assert ltv.loss_used() == 0.10
    # max(0.10 x 1.7, 15%) = 17% -> resale 83%
    assert ltv.expected_resale_value() == pytest.approx(0.83)
    assert ltv.loss_override() == 0.10


def test_analyst_loss_override_applies_with_short_history():
    tape = _tape()
    tape["start_date"] = T("2025-06-01")
    ltv = LtvAnalysis(tape, _Churn(), {**GI, "loss_override": 0.20})
    assert ltv.expected_resale_value() == pytest.approx(1 - 0.34)


def test_cohorts_under_10_defaults_fall_back_to_sector_min():
    gi = {k: v for k, v in GI.items() if k != "min_defaults_per_cohort"}  # default 10
    ltv = LtvAnalysis(_tape(), _Churn(), gi)
    assert ltv.cohort_losses().empty
    assert ltv.expected_resale_value() == pytest.approx(0.85)


def test_mrr_over_cost_is_12m_average_times_collection_rate():
    tape = _tape()
    # A contract on asset Z (cost 1,000, MRR 100) active only until 2025-09-15:
    # month-ends Jun-Aug -> (100 + 100) / 3,000; Sep-Dec -> 100 / 2,000.
    z = _row("2025-06-01", "Closed", False, False, "Z", 1000, 100)
    tape = pd.concat([tape, pd.DataFrame([z])], ignore_index=True)
    tape["closed_date"] = pd.NaT
    tape.loc[tape["asset_id"] == "Z", "closed_date"] = T("2025-09-15")
    tape["amount_expected_to_date"] = 100.0
    tape["total_paid"] = 80.0  # open contracts collect 80%
    ltv = LtvAnalysis(tape, _Churn(), GI)
    monthly = ltv.monthly_mrr_over_cost()
    assert len(monthly) == 7  # nothing active before June
    expected = (3 * 200 / 3000 + 4 * 0.05) / 7
    assert ltv.subscription_margin() == pytest.approx(expected * 0.8)
