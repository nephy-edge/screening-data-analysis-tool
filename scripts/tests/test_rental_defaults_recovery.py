"""Default / recovery definitions (Guide) checked scenario by scenario on the
synthetic tape from scripts/make_rental_test_data.py."""

import sys

import pandas as pd
import pytest

sys.path.insert(0, "rental_and_subscription")
sys.path.insert(0, "scripts")
from make_rental_test_data import EXTRACTION, make_tape  # noqa: E402
from rental_analysis.churn_analysis import ChurnAnalysis  # noqa: E402
from rental_analysis.data_input import apply_fallbacks, process_data_input  # noqa: E402
from rental_analysis.general_inputs import GeneralInputs  # noqa: E402
from rental_analysis.lease_cohorts import build_cohorts  # noqa: E402
from rental_analysis.ltv_analysis import LtvAnalysis  # noqa: E402

DATES = [
    "start_date",
    "expected_end_date",
    "closed_date",
    "asset_recovery_date",
    "recovery_date",
    "last_payment_date",
]


@pytest.fixture(scope="module")
def processed():
    raw = make_tape(400, 30, 42)
    for c in DATES:
        raw[c] = pd.to_datetime(raw[c])
    gi = GeneralInputs(raw, extraction_date=EXTRACTION, min_loans_per_cohort=5).as_calc_dict()
    df, _ = apply_fallbacks(raw, gi["useful_life_years"], gi["extraction_date"])
    return process_data_input(df, gi), gi


def test_only_early_closed_contracts_are_defaults(processed):
    df, _ = processed
    flagged = df[df["defaulted_gt_nmo"].notna()]
    assert set(flagged["scenario"]) <= {
        "default_released",
        "default_repossessed",
        "default_insured",
        "default_lost",
    }
    for s in ("paid_off", "returned_at_term", "open", "dq_open_with_close"):
        assert df.loc[df["scenario"] == s, "defaulted_gt_nmo"].isna().all(), s


def test_open_with_close_date_is_flagged(processed):
    df, _ = processed
    dq = df[df["scenario"] == "dq_open_with_close"]
    assert len(dq) and dq["dq_open_with_close"].all()


@pytest.mark.parametrize(
    "scenario,expected",
    [
        ("default_released", True),
        ("default_repossessed", True),
        ("default_insured", True),
        ("default_lost", False),
    ],
)
def test_recovered_needs_evidence(processed, scenario, expected):
    df, _ = processed
    rows = df[df["scenario"] == scenario]
    assert len(rows) and (rows["recovered"] == expected).all()


def test_repossessed_assets_count_as_recovered_value(processed):
    df, gi = processed
    churn = ChurnAnalysis(build_cohorts(df, gi), gi)
    ltv = LtvAnalysis(df, churn, {**gi, "min_defaults_per_cohort": 1})
    losses = ltv.cohort_losses()
    # Before: one insurance amount anywhere made every repossessed asset count as
    # 0% recovered, so every cohort lost 100%. Now only lost assets do.
    assert (losses < 1).sum() > (losses == 1).sum()
    assert losses.median() < 0.5
    assert ltv.recovery_basis() == "repossession/insurance + re-leased"


def test_small_default_cohorts_are_excluded_by_default(processed):
    df, gi = processed
    ltv = LtvAnalysis(df, ChurnAnalysis(build_cohorts(df, gi), gi), gi)
    # No synthetic cohort reaches 10 defaults -> sector minimum, LTV no longer 0%.
    assert ltv.cohort_losses().empty
    assert ltv.expected_resale_value() == pytest.approx(0.85)
    assert ltv.ltv_asset_value() > 0.8
