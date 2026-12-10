"""Country/Product filter + per-country LTV blend, checked for every filter
combination against an independent recomputation:
  1. a filtered run == a fresh upload of only those rows (no filter);
  2. each country's LTV inputs == that country analysed on its own, and the
     weights == each country's share of principal outstanding;
  3. the blended export == principal-weighted average of separate
     /api/ltv-calculator runs, and the Excel "LTV by Country" sheet matches."""

import io
import itertools
import math
import sys

import pandas as pd
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, "shared")
import web_api.core as api_core  # noqa: E402
import web_api.main as m  # noqa: E402
from web_api.routes import lending as api_lending  # noqa: E402

COUNTRIES = ["Kenya", "Egypt", "Nigeria"]
PRODUCTS = ["Term", "Invoice"]
EXTRACTION = "2024-06-30"
MAPPING = {
    "Loan ID": "id",
    "Currency": "typed:USD",
    "Country": "country",
    "Product": "product",
    "Disbursement Date": "disb",
    "Expected Completion Date": "end",
    "Principal Value": "princ",
    "Expected Interest": "int",
    "Total Paid": "paid",
}


def _tape() -> pd.DataFrame:
    """Varied on purpose: rates, terms, sizes, months and defaults all differ
    by country and product, so a wrong weight or a leaked row moves a figure."""
    rows = []
    for i in range(240):
        country = COUNTRIES[i % 3]
        product = PRODUCTS[(i // 3) % 2]
        disb = pd.Timestamp("2023-01-01") + pd.DateOffset(months=i % 18, days=i % 7)
        term_m = {"Kenya": 3, "Egypt": 6, "Nigeria": 9}[country] + (
            1 if product == "Invoice" else 0
        )
        princ = 500 + 37 * (i % 11) + {"Kenya": 0, "Egypt": 400, "Nigeria": 900}[country]
        rate = {"Kenya": 0.08, "Egypt": 0.12, "Nigeria": 0.18}[country] * (term_m / 6)
        due = princ * (1 + rate)
        defaulted = i % {"Kenya": 9, "Egypt": 13, "Nigeria": 5}[country] == 0
        paid = due * (0.35 if defaulted else 1.0)
        rows.append(
            {
                "id": f"L{i}",
                "country": country,
                "product": product,
                "disb": disb.date().isoformat(),
                "end": (disb + pd.DateOffset(months=term_m)).date().isoformat(),
                "princ": round(princ, 2),
                "int": round(princ * rate, 2),
                "paid": round(paid, 2),
            }
        )
    return pd.DataFrame(rows)


TAPE = _tape()


@pytest.fixture(scope="module")
def client():
    c = TestClient(m.app, base_url="https://testserver")
    c.post("/api/auth/dummy", json={"email": "a@lendable.io"})
    return c


def _ingest(client, df):
    csv = df.to_csv(index=False).encode()
    r = client.post("/api/ingest", files={"file": ("t.csv", csv, "text/csv")})
    return {"ingestId": r.json()["ingestId"], "mapping": MAPPING}


def _analyse(client, ingest, flt=None):
    body = {"ingest": ingest, "generalInputs": {"extractionDate": EXTRACTION}}
    if flt:
        body["segmentFilter"] = flt
    r = client.post("/api/analyse/lending", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _close(a, b, path=""):
    """Recursive equality with float tolerance; None == NaN."""
    if isinstance(a, dict) and isinstance(b, dict):
        assert a.keys() == b.keys(), path
        for k in a:
            _close(a[k], b[k], f"{path}.{k}")
    elif isinstance(a, list) and isinstance(b, list):
        assert len(a) == len(b), path
        for i, (x, y) in enumerate(zip(a, b)):
            _close(x, y, f"{path}[{i}]")
    elif isinstance(a, (int, float)) and isinstance(b, (int, float)):
        if math.isnan(a) or math.isnan(b):
            assert math.isnan(a) and math.isnan(b), path
        else:
            assert a == pytest.approx(b, rel=1e-9, abs=1e-9), path
    else:
        assert a == b, path


def _combos(items):
    return [list(c) for n in range(1, len(items) + 1) for c in itertools.combinations(items, n)]


FILTERS = [
    {"Country": cs, **({"Product": ps} if ps else {})}
    for cs in _combos(COUNTRIES)
    for ps in [None, ["Term"], ["Invoice"]]
]
COMPARED = ("summary", "summaryMetrics", "ltv", "ue", "ltvInterest", "ltvLoss", "ltvLossAllLoans")


@pytest.mark.parametrize("flt", FILTERS, ids=lambda f: "+".join(sum(f.values(), [])))
def test_filtered_run_matches_a_fresh_upload_of_the_same_rows(client, flt):
    full = _ingest(client, TAPE)
    keep = TAPE["country"].isin(flt["Country"])
    if "Product" in flt:
        keep &= TAPE["product"].isin(flt["Product"])
    filtered = _analyse(client, full, flt)
    fresh = _analyse(client, _ingest(client, TAPE[keep]))
    assert filtered["summary"]["rows"] == int(keep.sum())
    for key in COMPARED:
        _close(filtered.get(key), fresh.get(key), key)

    # Per-country LTV inputs == each country analysed on its own.
    rows = filtered["ltvByCountry"]
    assert [r["country"] for r in rows] == sorted(flt["Country"])
    outstanding = {}
    for r in rows:
        alone = _analyse(client, _ingest(client, TAPE[keep & (TAPE["country"] == r["country"])]))
        assert r["ltvCountry"] == r["country"]
        assert r["loans"] == alone["summary"]["rows"]
        if len(rows) > 1:
            # A country with an n/a input on its own falls back to the whole
            # (filtered) book's inputs; otherwise its own figures are used.
            own = [alone["ltvInterest"], alone["ltvLoss"], alone["ltvLossAllLoans"]]
            own.append(alone["ltv"]["Average Term"])
            assert r["fallback"] == any(v is None for v in own)
            src = filtered if r["fallback"] else alone
            _close(r["interest"], src["ltvInterest"], "interest")
            _close(r["loss"], src["ltvLoss"], "loss")
            _close(r["lossAllLoans"], src["ltvLossAllLoans"], "lossAllLoans")
            _close(r["termDays"], src["ltv"]["Average Term"], "termDays")
        outstanding[r["country"]] = alone["summaryMetrics"]["principalOutstanding"]
    total = sum(outstanding.values())
    for r in rows:
        assert r["weight"] == pytest.approx(
            outstanding[r["country"]] / total if total else 1 / len(rows)
        )
    assert sum(r["weight"] for r in rows) == pytest.approx(1.0)


@pytest.mark.parametrize(
    "flt", [f for f in FILTERS if len(f["Country"]) > 1 and "Product" not in f]
)
@pytest.mark.parametrize("use_all", [False, True])
def test_blended_export_is_the_weighted_average_of_separate_country_runs(client, flt, use_all):
    full = _ingest(client, TAPE)
    rows = _analyse(client, full, flt)["ltvByCountry"]
    separate = [
        client.post(
            "/api/ltv-calculator",
            json={
                "country": r["ltvCountry"],
                "averageInterest": r["interest"],
                "termDays": r["termDays"],
                "lossRate": r["lossAllLoans"] if use_all else r["loss"],
            },
        ).json()
        for r in rows
    ]
    assert all(s["ok"] for s in separate)
    blended = api_lending._ltv_calc_blended(api_core.LtvCalcBody(), rows, use_all)
    for key, val in blended["result"].items():
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            expect = sum(s["result"][key] * r["weight"] for s, r in zip(separate, rows))
            assert val == pytest.approx(expect, rel=1e-9, abs=1e-12), key
    for s, bc in zip(separate, blended["byCountry"]):
        _close(api_core._json_safe(bc["result"]), s["result"], bc["country"])

    if not use_all:  # the Excel export always uses completed loans only
        xlsx = client.post(
            "/api/export/lending",
            json={
                "ingest": full,
                "generalInputs": {"extractionDate": EXTRACTION},
                "segmentFilter": flt,
            },
        )
        sheet = pd.read_excel(io.BytesIO(xlsx.content), sheet_name="LTV by Country", index_col=0)
        assert list(sheet.columns) == [r["country"] for r in rows]
        for s, r in zip(separate, rows):
            assert sheet.loc["Weight", r["country"]] == pytest.approx(r["weight"])
            assert sheet.loc["ltv_high", r["country"]] == pytest.approx(s["result"]["ltv_high"])


def test_a_fully_matured_country_gets_zero_weight(client):
    """Weights are principal outstanding: a country with nothing left
    outstanding (every loan past maturity) drops out of the blend."""
    old = TAPE[TAPE["country"] != "Kenya"].copy()
    kenya = TAPE[TAPE["country"] == "Kenya"].copy()
    kenya["disb"], kenya["end"] = "2023-01-05", "2023-04-05"
    rows = _analyse(client, _ingest(client, pd.concat([old, kenya])))["ltvByCountry"]
    weights = {r["country"]: r["weight"] for r in rows}
    assert weights["Kenya"] == 0
    assert weights["Egypt"] + weights["Nigeria"] == pytest.approx(1.0)
