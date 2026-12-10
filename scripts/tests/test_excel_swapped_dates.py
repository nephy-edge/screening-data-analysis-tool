"""Excel day/month swap warning (Astranova: "11-04-2026" typed day-first was
stored by Excel as 4 November 2026 and became the as-of date)."""

import sys
from datetime import datetime

import pandas as pd

sys.path.insert(0, "scripts")
from quality_checks import excel_swapped_dates_check  # noqa: E402


def _check(values):
    return excel_swapped_dates_check(pd.DataFrame({"start_date": values}), ["start_date"])


def test_flags_text_dayfirst_beside_real_dates_with_day_le_12():
    out = _check(["25-06-2025", datetime(2026, 11, 4), "30-10-2025", None])
    assert len(out) == 1 and out[0]["check_id"] == "excel_swapped_dates"
    assert "2026-11-04" in out[0]["message"] and "2026-04-11" in out[0]["message"]


def test_iso_strings_count_as_real_dates():
    # The JSON rows path sends Excel's real dates as ISO strings.
    assert _check(["25-06-2025", "2026-11-04T00:00:00"])


def test_no_flag_without_both_kinds_or_when_unambiguous():
    assert not _check(["25-06-2025", "11-04-2026"])  # all text: parsed day-first
    assert not _check([datetime(2026, 11, 4), datetime(2025, 3, 2)])  # no day-first evidence
    assert not _check(["25-06-2025", datetime(2025, 12, 25)])  # day > 12 can't be swapped
    assert not _check(["25-06-2025", datetime(2025, 5, 5)])  # day == month: same either way


def test_unswap_swaps_only_real_dates_with_day_le_12():
    from quality_checks import unswap_excel_dates

    df = pd.DataFrame(
        {"start_date": ["25-06-2025", datetime(2026, 11, 4), "2025-03-02", datetime(2025, 12, 25)]}
    )
    (check,) = excel_swapped_dates_check(df, ["start_date"])
    out = unswap_excel_dates(df, check)
    assert out["level"] == "info" and "2 date(s)" in out["message"]
    assert list(df["start_date"]) == [
        "25-06-2025",
        pd.Timestamp(2026, 4, 11),
        pd.Timestamp(2025, 2, 3),
        datetime(2025, 12, 25),
    ]
