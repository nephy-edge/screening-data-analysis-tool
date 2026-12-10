"""Cohort triangles -> the long Aggregate cohort / monthly upload.

A triangle is one file per measure: one row per cohort, a cohort column
(YYYY-MM), an optional cohort-size column and month columns M0, M1, ...
where Mk is k months after the cohort month. Thousands separators are fine.
"""

import re

import pandas as pd

MEASURES = ["active_assets", "amount_collected", "written_off_assets", "active_customers"]
REQUIRED = ["active_assets", "amount_collected"]
_MONTH_COL = re.compile(r"^\s*m\s*(\d+)\s*$", re.IGNORECASE)


def _num(s):
    return pd.to_numeric(s.astype(str).str.replace(",", "").str.strip(), errors="coerce")


def _cohort_column(df, month_cols):
    """The first non-month column whose values read as months."""
    for c in df.columns:
        if c in month_cols:
            continue
        parsed = pd.to_datetime(df[c].astype(str), errors="coerce", format="mixed")
        if parsed.notna().mean() >= 0.8:
            return c
    return None


def _one(df, measure):
    month_cols = {
        c: int(_MONTH_COL.match(str(c)).group(1)) for c in df.columns if _MONTH_COL.match(str(c))
    }
    if not month_cols:
        raise ValueError(f"{measure}: no month columns (expected M0, M1, M2, ...).")
    cohort_col = _cohort_column(df, month_cols)
    if cohort_col is None:
        raise ValueError(f"{measure}: no cohort column with month values (e.g. 2024-01).")
    # Any other numeric column is taken as the cohort size (e.g. "Batteries").
    others = [c for c in df.columns if c not in month_cols and c != cohort_col]
    size_col = next((c for c in others if _num(df[c]).notna().mean() >= 0.8), None)
    cohort = pd.to_datetime(df[cohort_col].astype(str), errors="coerce", format="mixed")
    df = df[cohort.notna()].copy()
    df["_cohort"] = cohort[cohort.notna()].dt.to_period("M")
    long = df.melt(
        id_vars=["_cohort"] + ([size_col] if size_col else []),
        value_vars=list(month_cols),
        var_name="_m",
        value_name=measure,
    )
    long[measure] = _num(long[measure])
    long["mob"] = long["_m"].map(month_cols)
    long["cohort_month"] = long["_cohort"].astype(str)
    long["report_month"] = (long["_cohort"] + long["mob"].to_numpy()).astype(str)
    if size_col:
        long["assets_originated"] = _num(long[size_col])
    keep = ["cohort_month", "report_month", "mob", measure]
    return long[keep + (["assets_originated"] if size_col else [])], cohort_col, size_col


def to_long(frames):
    """{measure: wide DataFrame} -> (long DataFrame, notes). Raises ValueError
    if a required measure is missing or a file can't be read as a triangle."""
    missing = [m for m in REQUIRED if m not in frames]
    if missing:
        raise ValueError(f"Missing triangle(s): {', '.join(missing)}.")
    notes, out, size = [], None, None
    for measure in [m for m in MEASURES if m in frames]:
        long, cohort_col, size_col = _one(frames[measure], measure)
        notes.append(
            f"{measure}: cohort column '{cohort_col}'"
            + (f", cohort size column '{size_col}'" if size_col else "")
            + "."
        )
        if "assets_originated" in long.columns:
            if size is None:
                size = long[["cohort_month", "assets_originated"]].drop_duplicates("cohort_month")
            long = long.drop(columns="assets_originated")
        long = long.dropna(subset=[measure])
        if out is None:
            out = long
            continue
        keys = ["cohort_month", "report_month", "mob"]
        only_left = len(
            out.merge(long[keys], on=keys, how="left", indicator=True).query(
                "_merge == 'left_only'"
            )
        )
        only_right = len(
            long.merge(out[keys], on=keys, how="left", indicator=True).query(
                "_merge == 'left_only'"
            )
        )
        if only_left or only_right:
            notes.append(
                f"{measure}: {only_right} cell(s) have no match in the earlier file(s), "
                f"and {only_left} earlier cell(s) have no {measure} value."
            )
        out = out.merge(long, on=keys, how="outer")
    if size is not None:
        out = out.merge(size, on="cohort_month", how="left")
    out = out.sort_values(["cohort_month", "mob"]).drop(columns="mob").reset_index(drop=True)
    return out, notes
