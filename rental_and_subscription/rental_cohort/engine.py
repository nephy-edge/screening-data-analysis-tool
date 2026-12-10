"""Rental & Subscription, aggregate cohort / monthly data.

Input: one row per cohort month x report month with active_assets and
amount_collected (written_off_assets, active_customers, assets_originated
optional). Plus typed-in averages: asset cost, useful life, charge, deposit.

Output: a monthly view (by report month), a cohort view (cohort x months on
book) and a per-asset unit-economics curve (all cohorts weighted by size),
projected past the last observed month at the recent run-rate.
"""

import numpy as np
import pandas as pd

REQUIRED_COLUMNS = ["cohort_month", "report_month", "active_assets", "amount_collected"]
OPTIONAL_COLUMNS = ["written_off_assets", "active_customers", "assets_originated"]

# Monthly equivalent of one charge period.
PERIODS_PER_MONTH = {"day": 365 / 12, "week": 52 / 12, "month": 1.0}
MILESTONES = [12, 24, 36]


def _to_month(s):
    return pd.to_datetime(s, errors="coerce").dt.to_period("M")


def _num(s):
    return pd.to_numeric(s.astype(str).str.replace(",", "").str.strip(), errors="coerce")


def prepare(df):
    """Clean the mapped rows into one row per cohort x MOB. Returns (frame, warnings)."""
    missing = [c for c in REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(f"Missing required fields: {', '.join(missing)}")
    warnings = []
    d = df[[c for c in REQUIRED_COLUMNS + OPTIONAL_COLUMNS if c in df.columns]].copy()
    d["cohort_month"] = _to_month(d["cohort_month"])
    d["report_month"] = _to_month(d["report_month"])
    for c in d.columns:
        if c not in ("cohort_month", "report_month"):
            d[c] = _num(d[c])
    bad = d["cohort_month"].isna() | d["report_month"].isna()
    if bad.any():
        warnings.append(f"{int(bad.sum())} rows dropped: unreadable cohort or report month.")
    d = d[~bad]
    d["mob"] = (d["report_month"] - d["cohort_month"]).apply(lambda x: x.n)
    early = d["mob"] < 0
    if early.any():
        warnings.append(f"{int(early.sum())} rows dropped: report month before cohort month.")
    d = d[~early]
    # Rows that are blank in every measure carry nothing (cells past the data end).
    d = d.dropna(subset=["active_assets", "amount_collected"], how="all")
    dup = d.duplicated(["cohort_month", "mob"], keep=False)
    if dup.any():
        warnings.append(
            f"{int(dup.sum())} rows share a cohort and report month; "
            "their figures were added together."
        )
    agg = {c: "sum" for c in d.columns if c not in ("cohort_month", "report_month", "mob")}
    if "assets_originated" in agg:
        agg["assets_originated"] = "max"
    d = (
        d.groupby(["cohort_month", "mob"], as_index=False)
        .agg({**agg, "report_month": "first"})
        .sort_values(["cohort_month", "mob"])
    )
    # sum() turns all-NaN into 0; a missing month of collections counts as 0.
    if "assets_originated" in d.columns and d["assets_originated"].gt(0).any():
        size = d.groupby("cohort_month")["assets_originated"].transform("max")
    else:
        size = d.groupby("cohort_month")["active_assets"].transform("first")
        warnings.append(
            "No assets originated column: each cohort's size is its active assets "
            "in its first report month."
        )
    d["cohort_size"] = size
    if "written_off_assets" in d.columns:
        wo = d.groupby("cohort_month")["written_off_assets"].sum()
        sizes = d.groupby("cohort_month")["cohort_size"].first()
        over = (wo > sizes).sum()
        if over:
            warnings.append(
                f"In {int(over)} cohort(s) written-off assets add up to more than the cohort size; "
                "the column may be a running total rather than write-offs in the month."
            )
    return d.reset_index(drop=True), warnings


def monthly_view(d, monthly_charge):
    g = d.groupby("report_month")
    m = pd.DataFrame(
        {
            "active_assets": g["active_assets"].sum(),
            "amount_collected": g["amount_collected"].sum(),
        }
    )
    sizes = d.groupby("cohort_month")["cohort_size"].first()
    m["new_assets"] = sizes.reindex(m.index).fillna(0)
    if "written_off_assets" in d.columns:
        m["written_off_assets"] = g["written_off_assets"].sum()
    if "active_customers" in d.columns:
        m["active_customers"] = g["active_customers"].sum()
    m["collected_per_active_asset"] = m["amount_collected"] / m["active_assets"].replace(0, np.nan)
    if monthly_charge > 0:
        m["collection_rate"] = m["amount_collected"] / (
            m["active_assets"] * monthly_charge
        ).replace(0, np.nan)
    m = m.sort_index()
    # Attrition: assets active last month (plus this month's new ones) that are
    # no longer active, over last month's active. Negative when assets come back.
    prev = m["active_assets"].shift(1).replace(0, np.nan)
    m["attrition_rate"] = (prev + m["new_assets"] - m["active_assets"]) / prev
    if "written_off_assets" in m.columns:
        m["write_off_rate"] = m["written_off_assets"] / prev
    return m.reset_index()


def cohort_view(d, asset_cost, upfront):
    c = d.copy()
    size = c["cohort_size"].replace(0, np.nan)
    c["pct_active"] = c["active_assets"] / size
    if "written_off_assets" in c.columns:
        c["cum_pct_written_off"] = c.groupby("cohort_month")["written_off_assets"].cumsum() / size
    c["collected_per_asset"] = c["amount_collected"] / size
    c["collected_per_active_asset"] = c["amount_collected"] / c["active_assets"].replace(0, np.nan)
    c["cum_collected_per_asset"] = (
        upfront + c.groupby("cohort_month")["collected_per_asset"].cumsum()
    )
    if asset_cost > 0:
        c["cum_collected_to_cost"] = c["cum_collected_per_asset"] / asset_cost
    return c


def ue_curve(d, asset_cost, useful_life, upfront, window, opex=0.0, var_pct=0.0):
    """Per originated asset, all cohorts weighted by size. At each MOB only the
    cohorts observed at that MOB count, so the curve chains their increments.
    Net = collected less var_pct of it, less opex per active asset per month."""
    g = d.groupby("mob")
    w = pd.DataFrame(
        {
            "cohorts": g["cohort_month"].nunique(),
            "assets": g["cohort_size"].sum(),
            "active_assets": g["active_assets"].sum(),
            "amount_collected": g["amount_collected"].sum(),
        }
    ).sort_index()
    w["pct_active"] = w["active_assets"] / w["assets"]
    w["collected_per_asset"] = w["amount_collected"] / w["assets"]
    w["net_per_asset"] = w["collected_per_asset"] * (1 - var_pct) - opex * w["pct_active"]
    w["projected"] = False
    last = int(w.index.max())
    run_rate = float(w["collected_per_asset"].tail(window).mean())
    net_rate = float(w["net_per_asset"].tail(window).mean())
    if useful_life > last:
        proj = pd.DataFrame(
            {"collected_per_asset": run_rate, "net_per_asset": net_rate, "projected": True},
            index=pd.RangeIndex(last + 1, int(useful_life) + 1),
        )
        w = pd.concat([w, proj])
    w = w.reindex(range(0, int(w.index.max()) + 1))
    w["collected_per_asset"] = w["collected_per_asset"].fillna(0)
    w["net_per_asset"] = w["net_per_asset"].fillna(0)
    w["projected"] = w["projected"].astype("boolean").fillna(False).astype(bool)
    w["cum_collected_per_asset"] = upfront + w["collected_per_asset"].cumsum()
    w["cum_net_per_asset"] = upfront + w["net_per_asset"].cumsum()
    w["cum_profit_per_asset"] = w["cum_net_per_asset"] - asset_cost
    if asset_cost > 0:
        w["cum_collected_to_cost"] = w["cum_collected_per_asset"] / asset_cost
    w.index.name = "mob"
    return w.reset_index(), last, run_rate


def _point(curve, mob, asset_cost):
    row = curve[curve["mob"] == mob]
    if row.empty:
        return None
    r = row.iloc[0]
    return {
        "mob": int(mob),
        "cumCollectedPerAsset": float(r["cum_collected_per_asset"]),
        "collectedToCost": float(r["cum_collected_per_asset"] / asset_cost)
        if asset_cost > 0
        else None,
        "pctActive": None if pd.isna(r.get("pct_active")) else float(r["pct_active"]),
        "cumCostsPerAsset": float(r["cum_collected_per_asset"] - r["cum_net_per_asset"]),
        "cumProfitPerAsset": float(r["cum_profit_per_asset"]),
        "projected": bool(r["projected"]),
    }


def _irr(flows):
    """Monthly IRR by bisection on NPV; None when the flows never pay back."""
    flows = np.asarray(flows, dtype=float)
    t = np.arange(len(flows))

    def npv(r):
        return float((flows / (1 + r) ** t).sum())

    lo, hi = -0.99, 10.0
    if npv(lo) * npv(hi) > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        if npv(lo) * npv(mid) <= 0:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


def _irr_pair(monthly):
    if monthly is None:
        return None
    return {"monthly": monthly, "annual": (1 + monthly) ** 12 - 1}


def _f(x):
    return None if pd.isna(x) else float(x)


def run(
    df,
    asset_cost,
    useful_life_months,
    charge,
    charge_period,
    deposit,
    collections_include_deposit,
    projection_window_months,
    opex_per_active_asset=0.0,
    variable_cost_pct=0.0,
):
    d, warnings = prepare(df)
    if d.empty:
        raise ValueError("No usable rows after cleaning.")
    monthly_charge = charge * PERIODS_PER_MONTH[charge_period]
    upfront = 0.0 if collections_include_deposit else deposit
    monthly = monthly_view(d, monthly_charge)
    cohorts = cohort_view(d, asset_cost, upfront)
    curve, last_mob, run_rate = ue_curve(
        d,
        asset_cost,
        useful_life_months,
        upfront,
        projection_window_months,
        opex_per_active_asset,
        variable_cost_pct,
    )
    tail = curve[~curve["projected"]].tail(projection_window_months)
    if useful_life_months > last_mob and tail["cohorts"].max() < 3:
        warnings.append(
            f"The projection after month {last_mob} rests on the last {projection_window_months} "
            f"months of data, which come from only {int(tail['cohorts'].max())} cohort(s) "
            f"({int(tail['assets'].max())} assets); treat the projected figures with care."
        )
    payback = None
    if asset_cost > 0:
        hit = curve[curve["cum_collected_per_asset"] >= asset_cost]
        if not hit.empty:
            payback = {"mob": int(hit.iloc[0]["mob"]), "projected": bool(hit.iloc[0]["projected"])}
    net_payback = None
    if asset_cost > 0:
        hit = curve[curve["cum_profit_per_asset"] >= 0]
        if not hit.empty:
            net_payback = {
                "mob": int(hit.iloc[0]["mob"]),
                "projected": bool(hit.iloc[0]["projected"]),
            }
    irr = {"gross": None, "net": None}
    if asset_cost > 0 and useful_life_months > 0:
        life_curve = curve[curve["mob"] <= useful_life_months]
        for key, col in (("gross", "collected_per_asset"), ("net", "net_per_asset")):
            flows = life_curve[col].to_numpy(dtype=float).copy()
            flows[0] += upfront - asset_cost
            irr[key] = _irr_pair(_irr(flows))
    milestones = [p for p in (_point(curve, m, asset_cost) for m in MILESTONES) if p]
    life = _point(curve, int(useful_life_months), asset_cost) if useful_life_months > 0 else None
    latest = monthly.iloc[-1]
    originated = float(d.groupby("cohort_month")["cohort_size"].first().sum())
    cpa = monthly["collected_per_active_asset"]
    snapshot = {
        "originated": originated,
        "activeShare": float(latest["active_assets"]) / originated if originated else None,
        "latestCollected": float(latest["amount_collected"]),
        "collectedPerActive": _f(latest["collected_per_active_asset"]),
        "collectedPerActive3m": _f(cpa.tail(3).mean()),
        "attrition12m": _f(monthly["attrition_rate"].tail(12).mean()),
        "writtenOffShare": float(monthly["written_off_assets"].sum()) / originated
        if "written_off_assets" in monthly.columns and originated
        else None,
    }
    summary = {
        "latestMonth": str(latest["report_month"]),
        "activeAssets": float(latest["active_assets"]),
        "totalCollected": float(monthly["amount_collected"].sum()),
        "cohorts": int(d["cohort_month"].nunique()),
        "lastObservedMob": last_mob,
        "runRatePerAsset": run_rate,
        "monthlyCharge": monthly_charge,
        "upfrontPerAsset": upfront,
        "payback": payback,
        "netPayback": net_payback,
        "irr": irr,
        "hasCosts": bool(opex_per_active_asset or variable_cost_pct),
        "milestones": milestones,
        "lifetime": life,
        "snapshot": snapshot,
    }
    for frame in (monthly, cohorts):
        for col in ("report_month", "cohort_month"):
            if col in frame.columns:
                frame[col] = frame[col].astype(str)
    return {
        "summary": summary,
        "monthly": monthly,
        "cohorts": cohorts,
        "curve": curve,
        "warnings": warnings,
    }
