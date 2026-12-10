"""Uploads drop rows with nothing in them - the SC templates pre-fill helper
formulas far below the data, whose cached value on an empty row is ""."""

import sys

import numpy as np
import pandas as pd

sys.path.insert(0, "shared")
import web_api.core as api_core  # noqa: E402


def test_formula_only_rows_are_dropped():
    df = pd.DataFrame(
        {
            "Loan ID": ["L1", None, "  ", "L2"],
            "Principal": [100.0, np.nan, np.nan, np.nan],
            "Cohort": ["2025-01", "", "", ""],
        }
    )
    out = api_core._drop_blank_rows(df)
    assert list(out["Loan ID"]) == ["L1", "L2"]


def test_csv_upload_counts_only_real_rows():
    csv = b"id,amt,helper\nL1,10,x\n,,\n,,\nL2,20,y\n"
    df, _ = api_core._parse_upload(csv, "t.csv")
    assert len(df) == 2
