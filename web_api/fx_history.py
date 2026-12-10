"""Historical FX for the Lending model: converts each row's money columns to
USD using Lendable's daily rate history in Snowflake (config.FX
["history_table"], columns CURRENCY_TYPE, DATE, USD = local units per 1 USD).

CONFIRMED live 2026-12-09 via warehouse.query() with the app's PAT: rows come
back as strings, DATE as days since 1970-01-01 (e.g. '18631' = 2021-01-04).

Deterministic only: rates are looked up, never estimated. A missing rate or
an unknown code is an error, not a silent pass-through."""

from __future__ import annotations

import time

import pandas as pd
import warehouse

from config import FX

# A move bigger than GLITCH_RATIO that reverses within GLITCH_MAX_DAYS rows is
# a data-entry slip (e.g. NGN 151.0 -> 1.51 -> 151.75), replaced by the last
# good rate - see clean_rates.
GLITCH_RATIO = 1.5
GLITCH_MAX_DAYS = 7

_CACHE: dict[tuple, tuple[float, object]] = {}


def _cached(key: tuple, fn):
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < FX["cache_ttl_seconds"]:
        return hit[1]
    value = fn()
    _CACHE[key] = (time.time(), value)
    return value


def known_currencies() -> set[str]:
    """Every currency code the history table holds."""

    def load() -> set[str]:
        r = warehouse.query(f"select distinct currency_type from {FX['history_table']}", limit=1000)
        return {str(row[0]).upper() for row in r["rows"] if row[0]}

    return _cached(("codes",), load)


def fetch_rates(codes: list[str], start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """Daily rates for `codes` from 30 days before `start` (so the first rows
    have an earlier rate to fall back on) to `end`. Columns: currency, date, usd."""
    codes = sorted(codes)
    lo = (start - pd.Timedelta(days=30)).date().isoformat()
    hi = end.date().isoformat()
    in_list = ", ".join(f"'{c}'" for c in codes)  # codes are validated A-Z only
    sql = (
        f"select currency_type, date, usd from {FX['history_table']} "
        f"where currency_type in ({in_list}) and date between '{lo}' and '{hi}'"
    )

    def load() -> pd.DataFrame:
        r = warehouse.query(sql, limit=5_000_000)
        df = pd.DataFrame(r["rows"], columns=["currency", "date", "usd"])
        df["currency"] = df["currency"].str.upper()
        df["date"] = pd.to_datetime(pd.to_numeric(df["date"]), unit="D")
        df["usd"] = pd.to_numeric(df["usd"], errors="coerce")
        return df.dropna()

    return _cached(("rates", tuple(codes), lo, hi), load)


def clean_rates(rates: pd.DataFrame) -> tuple[pd.DataFrame, list[str]]:
    """Replace data-entry glitches with the last good rate. A rate is a
    glitch when it is more than GLITCH_RATIO away from the last good rate,
    yet the rate GLITCH_MAX_DAYS rows later is back within it - i.e. a short
    run that reverses (NGN 151 -> 1.51, 1.52 -> 151.75), unlike a real
    devaluation, which stays. Returns (rates, ["CODE yyyy-mm-dd", ...])."""
    out, notes = [], []
    for code, g in rates.sort_values("date").groupby("currency", sort=False):
        vals, dates = g["usd"].to_numpy(copy=True), g["date"].to_numpy()
        good = None
        for k in range(len(vals)):
            if good is not None and not _close(vals[k], good):
                ahead = vals[min(k + GLITCH_MAX_DAYS, len(vals) - 1)]
                if k + 1 < len(vals) and _close(ahead, good):
                    notes.append(f"{code} {pd.Timestamp(dates[k]).date()}")
                    vals[k] = good
                    continue
            good = vals[k]
        out.append(g.assign(usd=vals))
    return (pd.concat(out) if out else rates), notes


def _close(a: float, b: float) -> bool:
    return 1 / GLITCH_RATIO <= a / b <= GLITCH_RATIO


RATE_COL = "FX Rate (per USD)"


def convert_to_usd(
    df: pd.DataFrame,
    money_cols: list[str],
    basis: str,
    as_of: pd.Timestamp,
    date_col: str,
) -> tuple[pd.DataFrame, str | None, list[str]]:
    """Divide `money_cols` by each row's rate. `basis` "as_of" uses `as_of` for
    every row; "row" uses the row's own `date_col`. The rate is the latest one
    on or before that date. Returns (df, warning or None, source currencies).
    Raises ValueError with a user-facing message on any unconvertible row."""
    codes = df["Currency"].astype("string").str.strip().str.upper()
    if codes.isna().any() or (codes == "").any():
        raise ValueError(f"{int((codes.isna() | (codes == '')).sum()):,} row(s) have no currency.")
    present = sorted(codes.unique())
    bad = [c for c in present if c != "USD" and not (len(c) == 3 and c.isalpha())]
    if bad:
        raise ValueError(f"Not valid currency codes: {', '.join(bad[:10])}.")
    foreign = [c for c in present if c != "USD"]
    df = df.assign(Currency=codes)
    if not foreign:
        return df, None, present
    unknown = sorted(set(foreign) - known_currencies())
    if unknown:
        raise ValueError(f"No FX history for: {', '.join(unknown)}.")

    if basis == "row":
        when = pd.to_datetime(df[date_col], errors="coerce")
        if when.isna().any():
            raise ValueError(f"{int(when.isna().sum()):,} row(s) have no {date_col} to convert at.")
    else:
        when = pd.Series(as_of, index=df.index)
    rates, glitches = clean_rates(fetch_rates(foreign, when.min(), when.max()))

    keys = pd.DataFrame(
        {"currency": codes.to_numpy(), "date": when.to_numpy(), "_i": range(len(df))}
    )
    need, rates = (
        f.astype({"currency": "str", "date": "datetime64[ns]"}).sort_values("date")
        for f in (keys[keys["currency"] != "USD"], rates)
    )
    hit = pd.merge_asof(need, rates, on="date", by="currency", direction="backward")
    if hit["usd"].isna().any():
        miss = hit[hit["usd"].isna()]
        first = miss.groupby("currency")["date"].min()
        raise ValueError(
            "No FX rate on or before: "
            + ", ".join(f"{c} {d.date()}" for c, d in first.items())
            + "."
        )
    rate = pd.Series(1.0, index=range(len(df)))
    rate[hit["_i"].to_numpy()] = hit["usd"].to_numpy()
    for col in money_cols:
        if col in df.columns:
            df[col] = df[col].to_numpy() / rate.to_numpy()
    # Each row's rate, so the data grid / export show what was applied.
    df[RATE_COL] = rate.to_numpy()
    df.attrs["fx_rates"] = rate_summary(codes.to_numpy(), when.to_numpy(), rate.to_numpy())
    warning = None
    if glitches:
        shown = ", ".join(sorted(set(glitches))[:5])
        warning = (
            f"{len(set(glitches))} bad FX rate(s) in the history used were replaced with "
            f"the previous good rate, e.g. {shown}."
        )
    return df, warning, present


def rate_summary(codes, when, rate) -> list[dict]:
    """Per currency: rows converted, the date range converted at, and the
    rate (local units per 1 USD) - lowest, highest and the row average."""
    f = pd.DataFrame({"currency": codes, "date": pd.to_datetime(when), "rate": rate})
    out = []
    for code, g in f.groupby("currency", sort=True):
        out.append(
            {
                "currency": str(code),
                "rows": int(len(g)),
                "dateFrom": str(g["date"].min().date()),
                "dateTo": str(g["date"].max().date()),
                "rateLow": float(g["rate"].min()),
                "rateHigh": float(g["rate"].max()),
                "rateAvg": float(g["rate"].mean()),
            }
        )
    return out


def column_profile(series: pd.Series, cap: int = 500) -> list[dict]:
    """Distinct values with counts, most common first."""
    counts = series.astype("string").str.strip().replace("", pd.NA).dropna().value_counts()
    return [{"value": str(v), "count": int(n)} for v, n in counts.head(cap).items()]


def looks_like_currency(series: pd.Series, codes: set[str]) -> bool:
    """True when >= 90% of a column's non-blank values are known codes."""
    s = series.dropna().astype("string").str.strip().str.upper()
    s = s[s != ""].head(5000)
    return len(s) > 0 and s.isin(codes | {"USD"}).mean() >= 0.9
