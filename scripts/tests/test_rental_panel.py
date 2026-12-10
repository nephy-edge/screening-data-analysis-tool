"""Cohort x report-month panel built from a per-contract tape (format 3).
Hand-computed on the same four-row tape as test_rental_pipeline, plus a check
that churn derived from the panel equals lease_cohorts.build_cohorts."""

import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, "rental_and_subscription")
from rental_analysis.data_input import apply_fallbacks, process_data_input  # noqa: E402
from rental_analysis.general_inputs import GeneralInputs  # noqa: E402
from rental_analysis.lease_cohorts import build_cohorts  # noqa: E402
from rental_analysis.panel import build_panel_from_contracts, churn_from_panel  # noqa: E402

T = pd.Timestamp


@pytest.fixture
def processed():
    raw = pd.DataFrame(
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
            "total_contract_value": [1200.0, 1200.0, 600.0, 400.0],
            "amount_expected_to_date": [400.0, 300.0, 100.0, 200.0],
            "total_paid": [400.0, 250.0, 100.0, 200.0],
        }
    )
    gi = GeneralInputs(raw, extraction_date=T("2025-01-01")).as_calc_dict()
    df, _ = apply_fallbacks(raw, gi["useful_life_years"], gi["extraction_date"])
    return process_data_input(df, gi), gi


def _row(panel, cohort, month):
    return panel[(panel["cohort_month"] == T(cohort)) & (panel["report_month"] == T(month))].iloc[0]


def test_panel_counts_by_cohort_and_month(processed):
    df, gi = processed
    p = build_panel_from_contracts(df, gi)
    # Jan-2024 to Jan-2025 report months.
    assert p["report_month"].min() == T("2024-01-01")
    assert p["report_month"].max() == T("2025-01-01")
    # April 2024: Jan (A1), Feb (B), Mar (no asset) cohorts all live; B ends.
    apr = p[p["report_month"] == T("2024-04-01")].set_index("cohort_month")
    assert apr["active_contracts"].tolist() == [1, 1, 1]
    assert apr["active_assets"].tolist() == [1, 1, 0]  # blank asset_id not counted
    assert apr["ended_contracts"].tolist() == [0, 1, 0]
    # B closed before term -> written off in its last active month.
    assert _row(p, "2024-02-01", "2024-04-01")["written_off_assets"] == 1
    # After ending, cohorts drop out of later months.
    assert T("2024-02-01") not in set(p[p["report_month"] == T("2024-05-01")]["cohort_month"])
    # No customer_id / per-month cash on a snapshot tape: left unknown, not guessed.
    assert p["active_customers"].isna().all()
    assert p["amount_collected"].isna().all()


def test_panel_churn_matches_lease_cohorts(processed):
    df, gi = processed
    old = build_cohorts(df, gi).set_index("cohort")
    new = churn_from_panel(build_panel_from_contracts(df, gi)).set_index("cohort").loc[old.index]
    for col in ["active_leases_in_month", "defaulted_leases_in_month"]:
        assert new[col].tolist() == old[col].tolist()
    np.testing.assert_allclose(new["churn_rate"], old["churn_rate"])


def test_customer_id_is_counted_when_present(processed):
    df, gi = processed
    df = df.assign(customer_id=["c1", "c1", "c2", "c3"])
    p = build_panel_from_contracts(df, gi)
    assert _row(p, "2024-01-01", "2024-01-01")["active_customers"] == 1
