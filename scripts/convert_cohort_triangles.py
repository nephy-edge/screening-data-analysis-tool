"""Convert wide cohort triangles into the long Aggregate cohort / monthly
upload (the same conversion the app runs; see rental_cohort/triangles.py).

    python scripts/convert_cohort_triangles.py OUT.csv \
        --active not_archived.csv --collected revenue.csv \
        [--written-off wo.csv] [--customers customers.csv]
"""

import argparse
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "rental_and_subscription"))
from rental_cohort.triangles import to_long  # noqa: E402

if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("out")
    p.add_argument("--active", required=True)
    p.add_argument("--collected", required=True)
    p.add_argument("--written-off")
    p.add_argument("--customers")
    a = p.parse_args()
    paths = {
        "active_assets": a.active,
        "amount_collected": a.collected,
        "written_off_assets": a.written_off,
        "active_customers": a.customers,
    }
    frames = {k: pd.read_csv(v, encoding="utf-8-sig") for k, v in paths.items() if v}
    out, notes = to_long(frames)
    out.to_csv(a.out, index=False)
    print("\n".join(notes))
