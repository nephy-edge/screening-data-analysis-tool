"""Data Input sheet: raw contract data + Lendable-derived columns.

See docs/README_Data_Dictionary.md for the input schema and the "if missing"
fallback rules implemented in apply_fallbacks().
"""

import numpy as np
import pandas as pd

REQUIRED_COLUMNS = [
    "contract_id",
    "asset_id",
    "start_date",
    "status",
    "downpayment",
    "monthly_expected_payment",
    "total_paid",
    "cost_of_asset",
]
OPTIONAL_COLUMNS = [
    "expected_end_date",
    "closed_date",
    "asset_recovery_date",
    "total_contract_value",
    "amount_expected_to_date",
    "current_asset_value",
    "recovery_date",
    "recovery_amount",
    "last_payment_date",
]


def validate_columns(df):
    return [c for c in REQUIRED_COLUMNS if c not in df.columns]


def apply_fallbacks(df, useful_life_years, extraction_date):
    notes = []
    df = df.copy()
    for col in OPTIONAL_COLUMNS:
        if col not in df.columns:
            df[col] = np.nan

    missing_end = df["expected_end_date"].isna()
    if missing_end.any():
        df.loc[missing_end, "expected_end_date"] = df.loc[
            missing_end, "start_date"
        ] + pd.to_timedelta(useful_life_years * 365, unit="D")
        notes.append(
            f"{missing_end.sum()} row(s): expected_end_date inferred as start_date + useful life"
        )

    missing_tcv = df["total_contract_value"].isna()
    if missing_tcv.any():
        df.loc[missing_tcv, "total_contract_value"] = (
            df.loc[missing_tcv, "monthly_expected_payment"] * useful_life_years * 12
        )
        notes.append(
            f"{missing_tcv.sum()} row(s): total_contract_value inferred as "
            "monthly payment x useful life"
        )

    missing_aetd = df["amount_expected_to_date"].isna()
    if missing_aetd.any():
        end_of_activity = df.loc[missing_aetd, "closed_date"].fillna(extraction_date)
        end_of_activity = end_of_activity.clip(upper=extraction_date)
        months_elapsed = (end_of_activity - df.loc[missing_aetd, "start_date"]).dt.days / 30
        df.loc[missing_aetd, "amount_expected_to_date"] = df.loc[
            missing_aetd, "monthly_expected_payment"
        ] * months_elapsed.clip(lower=0)
        notes.append(
            f"{missing_aetd.sum()} row(s): amount_expected_to_date inferred from elapsed months"
        )

    return df, notes


def process_data_input(df, gi):
    """gi: dict with extraction_date, days_after_term, months_since_default,
    useful_life_years, status_map, open_label, closed_label, paidoff_label."""
    df = df.copy()
    extraction_date = gi["extraction_date"]

    df["status_mapping"] = df["status"].map(gi["status_map"])

    first_start = df.groupby("asset_id")["start_date"].transform("min")
    # Flag exactly one row per asset, even when two contracts tie for the
    # earliest start_date (same-day co-lease, date-only granularity) -
    # idxmin() resolves ties to the first occurrence in file order, so the
    # cost/term sums below never double-count a tied asset. Restrict to rows
    # with a parsed start_date first: idxmin() raises if an asset's entire
    # group is NaT (unparseable start date), where old comparison-based logic
    # just left first_asset_lease False for that asset.
    valid_start = df["start_date"].notna()
    first_idx = df[valid_start].groupby("asset_id")["start_date"].idxmin()
    df["first_asset_lease"] = False
    df.loc[first_idx, "first_asset_lease"] = True

    df["term_days"] = (df["expected_end_date"] - df["start_date"]).dt.days

    # UE Model template: principal = cost of asset net of the down-payment.
    first = df[df["first_asset_lease"]]
    downpayment = first["downpayment"].fillna(0) if "downpayment" in first else 0
    net_cost = (first["cost_of_asset"] - downpayment).clip(lower=0)
    initial_value = net_cost.groupby(first["asset_id"]).sum()
    df["initial_asset_value"] = df["asset_id"].map(initial_value).fillna(0)

    # Guide / LTV slides: straight-line over the expected useful life, "determined by
    # data analysis, the average subscription lengths, or market data". Template
    # default = the first lease's term; "useful_life" = the General Inputs setting.
    if gi.get("depreciation_basis", "first_lease") == "useful_life":
        df["asset_useful_life_d"] = gi["useful_life_years"] * 365
    else:
        asset_life_days = df[df["first_asset_lease"]].groupby("asset_id")["term_days"].sum()
        df["asset_useful_life_d"] = df["asset_id"].map(asset_life_days)

    end_of_life = df["closed_date"].fillna(extraction_date)
    df["days_past_initial_sale"] = (end_of_life - first_start).dt.days

    life = df["asset_useful_life_d"].replace(0, np.nan)
    df["lendable_asset_value"] = (
        (df["initial_asset_value"] * (1 - df["days_past_initial_sale"] / life))
        .clip(lower=0)
        .fillna(0)
    )

    if df["current_asset_value"].isna().any():
        missing_cav = df["current_asset_value"].isna()
        df.loc[missing_cav, "current_asset_value"] = df.loc[missing_cav, "lendable_asset_value"]
    if df["recovery_amount"].isna().any():
        missing_rec = df["recovery_amount"].isna() & df["recovery_date"].notna()
        df.loc[missing_rec, "recovery_amount"] = df.loc[missing_rec, "lendable_asset_value"] * 0.85

    df["reached_t"] = (
        df["expected_end_date"] + pd.to_timedelta(gi["days_after_term"], unit="D")
    ) <= extraction_date
    # .transform("any") drops rows whose asset_id is blank (pandas omits NaN
    # group keys), leaving original_asset_reached_term NaN on exactly those rows;
    # a row with no identifiable asset can't claim its asset reached term, so
    # coerce those to False. Without this, downstream boolean masks on the column
    # (ue_analysis.pct_collected_historical) raise "Cannot mask with non-boolean
    # array containing NA" on any tape with blank asset_ids (seen on real files).
    df["original_asset_reached_term"] = (
        df.groupby("asset_id")["reached_t"].transform("any").fillna(False)
    )

    # Guide: defaulted = terminated and the asset not sold to the customer. Only
    # Closed-mapped contracts that ended before their expected end date qualify -
    # paid-off (sold) and returned-at-term contracts are not defaults, unlike the
    # template's closed_date-only rule. Open contracts carrying a closed_date are
    # a data-quality flag, not a default.
    is_default = (
        (df["status_mapping"] == gi["closed_label"])
        & df["closed_date"].notna()
        & ~(df["closed_date"] >= df["expected_end_date"])
    )
    df["defaulted_gt_nmo"] = np.where(
        is_default,
        (df["closed_date"] + pd.to_timedelta(gi["months_since_default"] * 30, unit="D"))
        <= extraction_date,
        np.nan,
    )
    df["dq_open_with_close"] = (df["status_mapping"] == gi["open_label"]) & df[
        "closed_date"
    ].notna()

    df["rank_by_asset"] = df.groupby("asset_id")["start_date"].rank(method="min")
    max_rank = df.groupby("asset_id")["rank_by_asset"].transform("max")
    # Asset went on to another contract (idle-time metric below).
    df["redeployed"] = ~(
        (df["status_mapping"] == gi["closed_label"]) & (df["rank_by_asset"] == max_rank)
    )
    # Guide: recovered = repossessed or insurance/sale recovery. Re-leasing proves
    # repossession; otherwise needs asset_recovery_date / recovery_date / amount.
    df["recovered"] = (
        df["redeployed"]
        | df["asset_recovery_date"].notna()
        | df["recovery_date"].notna()
        | (df["recovery_amount"].fillna(0) > 0)
    )

    df["contract_cohort"] = df["start_date"].dt.to_period("M").dt.to_timestamp()

    # Two contracts can tie for the same rank_by_asset (identical start_date),
    # which would otherwise leave duplicate labels in the (asset_id, rank)
    # index below - once *any* duplicate label exists, Series.get() stops
    # returning scalars even for unrelated, unique keys. Collapse ties first;
    # tied rows share the same start_date by construction, so "first" is a
    # correct representative, not an arbitrary pick.
    next_rank_start = df.groupby(["asset_id", "rank_by_asset"])["start_date"].first()
    # One vectorised lookup of each contract's next-ranked start on the same
    # asset (a per-row .get loop was ~93% of this function on large tapes).
    next_key = pd.MultiIndex.from_arrays([df["asset_id"], df["rank_by_asset"] + 1])
    next_start = pd.Series(next_rank_start.reindex(next_key).to_numpy(), index=df.index)
    is_closed = df["status_mapping"] == gi["closed_label"]
    df["days_to_recovery"] = np.nan
    not_redeployed_end = is_closed & ~df["redeployed"]
    df.loc[not_redeployed_end, "days_to_recovery"] = (
        extraction_date - df.loc[not_redeployed_end, "closed_date"]
    ).dt.days
    redeployed_end = is_closed & df["redeployed"]
    df.loc[redeployed_end, "days_to_recovery"] = (
        next_start[redeployed_end] - df.loc[redeployed_end, "closed_date"]
    ).dt.days

    is_open = df["status_mapping"] == gi["open_label"]
    extraction_month = pd.Timestamp(extraction_date.year, extraction_date.month, 1)
    df["last_active_date"] = pd.NaT
    # Closed / paid-off: the close date; without one, the expected end date when
    # it has passed (else every undated paid-off contract churns in the extraction
    # month); otherwise the extraction month.
    past_end = df["expected_end_date"].where(df["expected_end_date"] <= extraction_date)
    ended = df["closed_date"].fillna(past_end)
    df.loc[~is_open, "last_active_date"] = (
        ended[~is_open].dt.to_period("M").dt.to_timestamp().fillna(extraction_month)
    )

    # Days since last payment (DSLP) - input for the Asset DSLP30 covenant and for
    # the MRR / Receivables collateral eligibility (Guide: active <= DSLP30).
    # Client-provided last_payment_date is authoritative; for closed contracts the
    # closed_date is a reasonable proxy for "last payment". Open contracts without
    # a last_payment_date stay unknown (NaN).
    if "last_payment_date" in df.columns:
        lp = pd.to_datetime(df["last_payment_date"], errors="coerce", dayfirst=True)
    else:
        lp = pd.Series(pd.NaT, index=df.index, dtype="datetime64[ns]")
    lp = lp.where(lp.notna(), df["closed_date"])
    df["last_payment_date"] = lp
    df["days_since_last_payment"] = (extraction_date - lp).dt.days

    return df
