"""Cohort x report-month panel: the common shape every rental input format
(cohort aggregate, monthly aggregate, per contract, per asset) is transformed
into before churn / MRR / LTV.

One row per (cohort_month, report_month) with:
  active_contracts, active_assets, ended_contracts, written_off_assets,
  active_customers (NaN unless the tape has customer_id),
  amount_collected (NaN from a snapshot tape: it carries cumulative totals,
  not cash per month - never spread or estimated here).

This module only builds the panel from a per-contract tape (format 3) and
derives monthly churn from it; the rest of the model is not yet switched over.
"""

import numpy as np
import pandas as pd

PANEL_COLUMNS = [
    "cohort_month",
    "report_month",
    "active_contracts",
    "active_assets",
    "ended_contracts",
    "written_off_assets",
    "active_customers",
    "amount_collected",
]


def build_panel_from_contracts(df, gi):
    """df: output of data_input.process_data_input. Uses the same activity rule
    as lease_cohorts.active_contracts_mask (started on/before the month, last
    active on/after it or still open). Rows with no parsed start are excluded."""
    d = df[df["contract_cohort"].notna()]
    if d.empty:
        return pd.DataFrame(columns=PANEL_COLUMNS)
    ex = gi["extraction_date"]
    months = pd.date_range(
        d["contract_cohort"].min(), pd.Timestamp(ex.year, ex.month, 1), freq="MS"
    )
    written_off = d["defaulted_gt_nmo"].notna()
    has_customer = "customer_id" in d.columns
    frames = []
    for m in months:
        live = d[
            (d["contract_cohort"] <= m)
            & ((d["last_active_date"] >= m) | d["last_active_date"].isna())
        ]
        ended = live["last_active_date"] == m
        g = live.groupby("contract_cohort")
        f = pd.DataFrame(
            {
                "active_contracts": g.size(),
                "active_assets": g["asset_id"].nunique(),
                "ended_contracts": ended.groupby(live["contract_cohort"]).sum(),
                "written_off_assets": live[ended & written_off[live.index]]
                .groupby("contract_cohort")["asset_id"]
                .nunique(),
            }
        )
        f["active_customers"] = g["customer_id"].nunique() if has_customer else np.nan
        f["report_month"] = m
        frames.append(f)
    panel = pd.concat(frames).rename_axis("cohort_month").reset_index()
    panel["written_off_assets"] = panel["written_off_assets"].fillna(0).astype(int)
    panel["amount_collected"] = np.nan
    return panel[PANEL_COLUMNS].sort_values(["report_month", "cohort_month"], ignore_index=True)


def churn_from_panel(panel):
    """Monthly portfolio churn = contracts ending in the month / contracts
    active in it, summed over cohorts. Columns match lease_cohorts.build_cohorts
    so ChurnAnalysis can read either."""
    g = panel.groupby("report_month")[["active_contracts", "ended_contracts"]].sum()
    out = pd.DataFrame(
        {
            "cohort": g.index,
            "active_leases_in_month": g["active_contracts"].to_numpy(),
            "defaulted_leases_in_month": g["ended_contracts"].to_numpy(),
        }
    )
    active = out["active_leases_in_month"]
    out["churn_rate"] = np.where(
        active > 0, out["defaulted_leases_in_month"] / active.where(active > 0), np.nan
    )
    return out
