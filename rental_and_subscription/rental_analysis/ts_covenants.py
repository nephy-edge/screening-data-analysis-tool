"""TS Covenants sheet: proposed performance and recoverability covenants,
read off the Unit Economics / LTV outputs and the repayment curve.

Guide-aligned: the Recovery Rate covenant now reports the actual recovery rate
(pct_recovered_last_12m - the Guide's ratio) rather than the loss rate that the
workbook's TS Covenants C20 pointed at. Asset DSLP30 and Receivables Coverage
Ratio (Guide's remaining rental covenants) are added.
"""

import numpy as np


def build_ts_covenants(ue, ltv, curve, debt_service_180d=None):
    ts = {
        # Guide Recovery Rate: repossessed/insurance-recovered contracts over
        # contracts defaulted/cancelled in the last 12 months (>= 3 months prior
        # to the testing date).
        "recovery_rate_observed": ltv["pct_recovered_last_12m"],
        "option2_observed": ue["monthly_observed_repayment"],
        # Guide Asset DSLP30: % of active asset value with no payment in 30 days.
        "asset_dslp30_observed": ltv["asset_dslp30"],
        # Guide Receivables Coverage Ratio: 180 days of performing receivables over
        # the facility's debt service due over the next 180 days. debt_service_180d
        # is a facility-level input (not in the borrower tape); n/a when absent.
        "receivables_coverage_observed": (
            ltv["receivables_value_180d"] / debt_service_180d if debt_service_180d else np.nan
        ),
    }
    # Collection on Cost (covenant workbook): cash paid over asset cost on assets
    # that reached m months on book within the last 6 months (MOB m..m+5). Tapes
    # carry cash paid to date, not by month, so this is paid to date on that group.
    for m in (6, 12, 24, 36):
        rows = curve[(curve["mob"] >= m) & (curve["mob"] <= m + 5)]
        cost = rows["cost_of_assets"].sum()
        ts[f"paid_at_{m}m_over_cost"] = rows["total_paid"].sum() / cost if cost else np.nan

    # Proposed covenants (SC template TS Covenants: "Proposed <- based on UE
    # breakeven"): the % collected on principal at which the UE Model's Net UE
    # (Cash Flow) is 0, collected evenly over the lease tenor.
    tenor = ue["lease_tenor_m"]
    required = ue["pct_collected_for_breakeven"]
    if tenor and not np.isnan(tenor) and not np.isnan(required):
        ts["option2_proposed"] = required / tenor
        for m in (6, 12, 24, 36):
            ts[f"paid_at_{m}m_over_cost_proposed"] = required * min(m / tenor, 1.0)
    return ts
