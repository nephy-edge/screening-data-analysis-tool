"""Views tab: the monthly monitoring series the Tableau "Asset Subscription
Metrics Summary" dashboard shows, rebuilt from the one-row-per-contract
snapshot tape.

The dashboard reads dbt's asset_subscription_monthly_metrics, which is built
from a daily asset history. A snapshot carries dates and cumulative totals but
no cash flow per month, so only the panels that depend on dates and the
straight-line depreciation rule are rebuilt here:

  current asset value, new assets, asset utilisation, churn, recovery rate by
  default cohort, product features of the latest 6 months, and asset DSLP30 at
  the extraction date.

Monthly collection rate, monthly PvD and the exact paid-at-MOB curve need a
payments-per-month file and are deliberately left out (see UNAVAILABLE).
"""

import numpy as np
import pandas as pd

from .lease_cohorts import active_contracts_mask
from .panel import build_panel_from_contracts

UNAVAILABLE = [
    "Monthly collection rate on initial cost (needs collections per month)",
    "Monthly PvD on active contracts (needs paid and due per month)",
    "% collected on cost at MOB 6/12/18/24/30/36 (needs paid as of each milestone)",
]


def _month_end(ts):
    return ts + pd.offsets.MonthEnd(0)


def _asset_facts(df):
    """One row per asset: first start, net initial value, useful life (days)
    and the earliest date the asset came back in hand."""
    d = df[df["asset_id"].notna()]
    g = d.groupby("asset_id")
    facts = pd.DataFrame(
        {
            "asset_start": g["start_date"].min(),
            "initial_value": g["initial_asset_value"].first(),
            "life_d": g["asset_useful_life_d"].first(),
        }
    )
    # dbt's active asset: still carries depreciated value and has no recovery
    # proceeds (not sold / insurance-settled). A repossessed or re-leased asset
    # is still in hand and stays active; only recovery_date / recovery_amount
    # (sale or insurance proceeds) take it out. An amount with no date is
    # taken as settled when the contract closed.
    proceeds = pd.to_datetime(d["recovery_date"], errors="coerce").fillna(
        d["closed_date"].where(d["recovery_amount"].fillna(0) > 0)
    )
    facts["sold_date"] = proceeds.groupby(d["asset_id"]).min()
    return facts


def _contract_window(df, gi):
    """[start, end] of each contract's active life. Open contracts run to the
    extraction date; closed ones end at closed_date, or at the expected end
    when the close is undated (same rule as data_input.last_active_date)."""
    is_open = df["status_mapping"] == gi["open_label"]
    end = df["closed_date"].fillna(df["expected_end_date"])
    end = end.where(~is_open, pd.NaT)
    end = end.fillna(gi["extraction_date"]).clip(upper=gi["extraction_date"])
    return df["start_date"], end


def _asset_value_at(facts, month_end):
    """Straight-line value of every asset at a month-end (0 before it starts)."""
    days = (month_end - facts["asset_start"]).dt.days
    life = facts["life_d"].replace(0, np.nan)
    value = (facts["initial_value"] * (1 - days / life)).clip(lower=0).fillna(0)
    return value.where(facts["asset_start"] <= month_end, 0.0)


def build_monthly_views(df, gi):
    """Monthly series, one row per report month from the first contract start
    to the extraction month. Columns follow the dbt table's _full names."""
    extraction = gi["extraction_date"]
    facts = _asset_facts(df)
    start, end = _contract_window(df, gi)
    is_default = df["defaulted_gt_nmo"].notna()
    default_month = _month_end(df["closed_date"]).where(is_default)

    if facts.empty or df["start_date"].dropna().empty:
        return pd.DataFrame()

    first = _month_end(df["start_date"].min())
    months = pd.date_range(first, _month_end(extraction), freq="ME")

    # Per-month aggregates computed once, instead of re-masking the whole
    # tape five times inside the loop.
    start_month = _month_end(df["start_date"])
    collected_by_month = df.groupby(start_month)["total_paid"].sum().reindex(months, fill_value=0)
    asset_start_month = _month_end(facts["asset_start"])
    new_assets_by_month = asset_start_month.value_counts().reindex(months, fill_value=0)
    new_value_by_month = (
        facts.groupby(asset_start_month)["initial_value"].sum().reindex(months, fill_value=0)
    )
    defaults_by_month = default_month.value_counts().reindex(months, fill_value=0)

    # Cumulative counts at a month-end from sorted arrays (searchsorted):
    # contracts still running at the prior month-end, and assets on book.
    running = pd.DataFrame({"start": start, "end": end}).dropna(subset=["start", "end"])
    start_sorted = np.sort(running["start"].to_numpy())
    end_sorted = np.sort(np.maximum(running["end"], running["start"]).to_numpy())
    asset_start_sorted = np.sort(facts["asset_start"].dropna().to_numpy())

    asset_start = facts["asset_start"]
    sold_date = facts["sold_date"]

    rows = []
    for m in months:
        m_start = m - pd.offsets.MonthBegin(1)
        prev = m - pd.offsets.MonthEnd(1)
        value = _asset_value_at(facts, m)
        started = asset_start <= m
        not_sold = sold_date.isna() | (sold_date > m)
        active_asset = started & (value > 0) & not_sold
        # dbt: an asset is "on active contract" if any contract was active on
        # any day of the month.
        contract_in_month = (start <= m) & (end >= m_start)
        assets_on_contract = df.loc[contract_in_month, "asset_id"].dropna().unique()
        on_contract = facts.index.isin(assets_on_contract)
        active_prior = int(
            np.searchsorted(start_sorted, np.datetime64(prev), side="right")
            - np.searchsorted(end_sorted, np.datetime64(prev), side="right")
        )
        n_active = int(active_asset.sum())
        rows.append(
            {
                "report_month": m,
                "new_asset_count_full": int(new_assets_by_month[m]),
                "new_asset_value_full": float(new_value_by_month[m]),
                # Summary chart: what the contracts started in the month have
                # paid to date (a snapshot has no collections per month).
                "collected_to_date_full": float(collected_by_month[m]),
                "monthly_asset_base_full": int(
                    np.searchsorted(asset_start_sorted, np.datetime64(m), side="right")
                ),
                "total_current_asset_value_full": float(value.sum()),
                "total_active_assets_full": n_active,
                "assets_on_active_contract_full": int((on_contract & active_asset).sum()),
                "asset_utilization_rate_full": (
                    (on_contract & active_asset).sum() / n_active if n_active else np.nan
                ),
                # SC-template count (same as the churn denominator), not dbt.
                "active_contracts_sc": int(active_contracts_mask(df, m_start).sum()),
                "contracts_active_month_prior_full": active_prior,
                "contracts_defaulted_in_month_full": int(defaults_by_month[m]),
                "churn_rate_full": (
                    int(defaults_by_month[m]) / active_prior if active_prior else np.nan
                ),
            }
        )
    return pd.DataFrame(rows)


def build_recovery_cohorts(df, gi):
    """Recovery rate by default-month cohort, the dbt way: defaults are
    contracts closed before their expected end; recovered = asset back in hand
    (explicit recovery date or re-leased). The 3-month variant only counts
    defaults old enough to have had the chance (default + 3 months <= extraction)."""
    extraction = gi["extraction_date"]
    d = df[df["defaulted_gt_nmo"].notna() & df["closed_date"].notna()].copy()
    if d.empty:
        return pd.DataFrame()
    next_start = (d["closed_date"] + pd.to_timedelta(d["days_to_recovery"], unit="D")).where(
        d["redeployed"]
    )
    # apply_fallbacks leaves an absent optional date column as all-NaN floats,
    # which a row-wise min can't compare with Timestamps.
    candidates = [
        pd.to_datetime(d[c], errors="coerce") for c in ("asset_recovery_date", "recovery_date")
    ] + [next_start]
    rec = pd.concat(candidates, axis=1).min(axis=1)
    rec = rec.where(rec >= d["closed_date"])
    d["months_to_recovery"] = (rec.dt.year - d["closed_date"].dt.year) * 12 + (
        rec.dt.month - d["closed_date"].dt.month
    )
    d["cohort"] = _month_end(d["closed_date"])
    d["in_3m_window"] = d["closed_date"] + pd.DateOffset(months=3) <= extraction
    d["recovered_3m"] = d["in_3m_window"] & (d["months_to_recovery"] <= 3)
    d["recovered_ever"] = d["months_to_recovery"].notna()
    g = d.groupby("cohort")
    out = pd.DataFrame(
        {
            "defaulted_full_3m": g["in_3m_window"].sum().astype(int),
            "recovered_full_3m": g["recovered_3m"].sum().astype(int),
            "defaulted_full_ever": g.size().astype(int),
            "recovered_full_ever": g["recovered_ever"].sum().astype(int),
        }
    )
    out["recovery_rate_3m_full"] = out["recovered_full_3m"] / out["defaulted_full_3m"].replace(
        0, np.nan
    )
    out["recovery_rate_ever_full"] = out["recovered_full_ever"] / out["defaulted_full_ever"]
    return out.reset_index().rename(columns={"cohort": "report_month"})


def product_features(df, gi, months=6):
    """Dashboard "Product Features (latest 6mo assets)": averages over contracts
    started in the last `months` months. Down payment % = avg down payment over
    avg asset cost, as the dashboard computes it."""
    cutoff = gi["extraction_date"] - pd.DateOffset(months=months)
    recent = df[df["start_date"] > cutoff]
    if recent.empty:
        return {"n_contracts": 0}
    first = recent[recent["first_asset_lease"]]
    avg_dp = recent["downpayment"].fillna(0).mean()
    avg_cost = first["cost_of_asset"].mean() if len(first) else np.nan
    has_cost = pd.notna(avg_cost) and avg_cost > 0
    return {
        "n_contracts": int(len(recent)),
        "n_new_assets": int(len(first)),
        "avg_downpayment": float(avg_dp),
        "avg_asset_cost": float(avg_cost) if pd.notna(avg_cost) else None,
        "downpayment_pct": float(avg_dp / avg_cost) if has_cost else None,
        "avg_contract_value": float(recent["total_contract_value"].mean()),
        "avg_monthly_payment": float(recent["monthly_expected_payment"].mean()),
    }


def dslp30_at_extraction(df, av, gi):
    """% of current asset value on assets with no payment in 30+ days, at the
    extraction date only. Needs a client-supplied last_payment_date on open
    contracts (data_input only back-fills closed ones from closed_date);
    without it the metric is reported as unavailable rather than 0."""
    open_rows = df["status_mapping"] == gi["open_label"]
    if not df.loc[open_rows, "days_since_last_payment"].notna().any():
        return {"available": False, "pct": None, "value": None, "total": None}
    active = av[av["is_active_asset"]]
    known = active["dslp_days"].notna()
    total = float(active["lendable_asset_value"].sum())
    over = float(active.loc[known & (active["dslp_days"] > 30), "lendable_asset_value"].sum())
    return {
        "available": True,
        "pct": over / total if total else None,
        "value": over,
        "total": total,
        "n_assets_unknown": int((~known).sum()),
    }


def build_views(df, av, gi):
    return {
        "months": build_monthly_views(df, gi),
        "recovery": build_recovery_cohorts(df, gi),
        "features": product_features(df, gi),
        "dslp30": dslp30_at_extraction(df, av, gi),
        "unavailable": UNAVAILABLE,
        "panel": build_panel_from_contracts(df, gi),
    }
