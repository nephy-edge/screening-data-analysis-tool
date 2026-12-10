"""Synthetic Rental & Subscription contract tapes for testing the rental engine.

Deterministic (fixed seed). Writes to data/test/ (untracked):
  rental_test_tape.csv               ~30 months of history
  rental_test_tape_short_history.csv ~8 months of history (sector-min / no-MRR path)

Every case the LTV / recovery review raised is present, tagged in `scenario`:
  open                    running contract (some > 30 days since last payment)
  paid_off                asset sold to customer (half with a closed_date, half without)
  returned_at_term        term ended, asset handed back and re-leased
  default_released        defaulted, repossessed, re-leased to a new customer
  default_repossessed     defaulted, repossessed, not yet re-leased
  default_insured         defaulted, insurance pay-out (recovery_date + recovery_amount)
  default_lost            defaulted, asset never recovered
  dq_open_with_close      status still "Active" but has a closed_date (template-bug case)

Usage: .venv\\Scripts\\python.exe scripts\\make_rental_test_data.py
"""

from pathlib import Path

import numpy as np
import pandas as pd

EXTRACTION = pd.Timestamp("2025-12-31")
TERM_M = 24
OUT = Path(__file__).resolve().parents[1] / "data" / "test"


def _month(ts, n):
    return ts + pd.DateOffset(months=int(n))


def make_tape(n_assets, history_months, seed):
    rng = np.random.default_rng(seed)
    rows = []
    contract_id = 1
    for asset in range(1, n_assets + 1):
        cost = round(float(rng.uniform(1500, 3000)), 2)
        monthly = round(cost * 1.3 / TERM_M, 2)
        start = _month(EXTRACTION, -rng.integers(1, history_months + 1))
        start = start - pd.Timedelta(days=int(rng.integers(0, 28)))
        while start < EXTRACTION:
            end = _month(start, TERM_M)
            r = {
                "contract_id": contract_id,
                "asset_id": f"A{asset:04d}",
                "start_date": start,
                "expected_end_date": end,
                "closed_date": pd.NaT,
                "asset_recovery_date": pd.NaT,
                "status": "Active",
                "downpayment": monthly,
                "total_contract_value": round(monthly * TERM_M, 2),
                "monthly_expected_payment": monthly,
                "cost_of_asset": cost,
                "recovery_date": pd.NaT,
                "recovery_amount": np.nan,
                "last_payment_date": pd.NaT,
            }
            contract_id += 1
            u = rng.random()
            next_start = None
            if u < 0.30:
                # Default somewhere in the term (only if it has happened by now).
                close = _month(start, rng.integers(2, TERM_M - 1))
                if close >= EXTRACTION:
                    close = None
            else:
                close = None

            if close is not None:
                r["closed_date"] = close
                r["status"] = "Closed"
                v = rng.random()
                if v < 0.05:
                    r["scenario"] = "dq_open_with_close"
                    r["status"] = "Active"
                elif v < 0.40:
                    r["scenario"] = "default_released"
                    r["asset_recovery_date"] = close + pd.Timedelta(days=10)
                    next_start = close + pd.Timedelta(days=int(rng.integers(30, 61)))
                elif v < 0.60:
                    r["scenario"] = "default_repossessed"
                    r["asset_recovery_date"] = close + pd.Timedelta(days=10)
                elif v < 0.75:
                    r["scenario"] = "default_insured"
                    r["status"] = "Write-off"
                    r["recovery_date"] = close + pd.Timedelta(days=45)
                    age = (close - start).days / (TERM_M * 30.4)
                    r["recovery_amount"] = round(cost * max(1 - age, 0) * 0.6, 2)
                else:
                    r["scenario"] = "default_lost"
                months_active = (close - start).days / 30.4
                paid_share = rng.uniform(0.5, 0.9)
                r["last_payment_date"] = close
            elif end <= EXTRACTION:
                if u < 0.50:
                    r["scenario"] = "paid_off"
                    r["status"] = "Repaid"
                    if rng.random() < 0.5:
                        r["closed_date"] = end
                else:
                    r["scenario"] = "returned_at_term"
                    r["status"] = "Closed"
                    r["closed_date"] = end
                    next_start = end + pd.Timedelta(days=int(rng.integers(15, 46)))
                months_active = TERM_M
                paid_share = 1.0
                r["last_payment_date"] = end
            else:
                r["scenario"] = "open"
                months_active = (EXTRACTION - start).days / 30.4
                paid_share = rng.choice([1.0, rng.uniform(0.6, 0.95)], p=[0.7, 0.3])
                lag = int(rng.choice([rng.integers(0, 30), rng.integers(31, 120)], p=[0.85, 0.15]))
                r["last_payment_date"] = EXTRACTION - pd.Timedelta(days=lag)

            expected = monthly * months_active
            r["amount_expected_to_date"] = round(expected, 2)
            r["total_paid"] = round(expected * paid_share, 2)
            rows.append(r)
            if next_start is None or next_start >= EXTRACTION:
                break
            start = next_start

    df = pd.DataFrame(rows)
    for c in (
        "start_date",
        "expected_end_date",
        "closed_date",
        "asset_recovery_date",
        "recovery_date",
        "last_payment_date",
    ):
        df[c] = pd.to_datetime(df[c]).dt.strftime("%Y-%m-%d")
    return df


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    for name, n, hist, seed in (
        ("rental_test_tape.csv", 400, 30, 42),
        ("rental_test_tape_short_history.csv", 120, 8, 7),
    ):
        df = make_tape(n, hist, seed)
        df.to_csv(OUT / name, index=False)
        print(f"{name}: {len(df)} contracts, {df['asset_id'].nunique()} assets")
        print(df["scenario"].value_counts().to_string(), "\n")
