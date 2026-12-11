"""Lending currency mapping + historical FX (web_api/fx_history.py), with the
Snowflake rate table stubbed so these run without warehouse access."""

import io
import sys

import pandas as pd
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, "shared")
import web_api.fx_history as fx  # noqa: E402
import web_api.main as m  # noqa: E402

D = pd.Timestamp


def _rates(code, start, values):
    return pd.DataFrame(
        {
            "currency": code,
            "date": pd.date_range(start, periods=len(values), freq="D"),
            "usd": values,
        }
    )


RATES = pd.concat(
    [
        _rates("KES", "2024-01-01", [100.0, 100.0, 1.0, 1.0, 110.0, 110.0]),  # 2-day slip
        _rates("EGP", "2024-03-01", [30.0, 30.0, 49.0, 49.0, 49.0, 49.0]),  # real devaluation
    ]
)


@pytest.fixture(autouse=True)
def stub_snowflake(monkeypatch):
    for mod in (fx, sys.modules.get("fx_history")):
        if mod is None:
            continue
        monkeypatch.setattr(mod, "known_currencies", lambda: {"KES", "EGP", "NGN"})
        monkeypatch.setattr(
            mod, "fetch_rates", lambda codes, s, e: RATES[RATES.currency.isin(codes)].copy()
        )


def test_short_glitch_is_replaced_but_a_devaluation_is_kept():
    cleaned, notes = fx.clean_rates(RATES)
    kes = cleaned[cleaned.currency == "KES"]["usd"].tolist()
    egp = cleaned[cleaned.currency == "EGP"]["usd"].tolist()
    assert kes == [100.0, 100.0, 100.0, 100.0, 110.0, 110.0]
    assert egp == [30.0, 30.0, 49.0, 49.0, 49.0, 49.0]
    assert notes == ["KES 2024-01-03", "KES 2024-01-04"]


def _loans():
    return pd.DataFrame(
        {
            "Currency": [" kes", "EGP", "USD"],
            "Disbursement Date": [D("2024-01-04"), D("2024-03-02"), D("2024-01-01")],
            "Principal Value": [1000.0, 300.0, 50.0],
        }
    )


def test_row_basis_uses_each_loans_date_and_latest_earlier_rate():
    out, warning, codes = fx.convert_to_usd(
        _loans(), ["Principal Value"], "row", None, "Disbursement Date"
    )
    # KES on 2024-01-04 is a cleaned slip -> 100; EGP 2024-03-02 -> 30; USD untouched.
    assert out["Principal Value"].tolist() == [10.0, 10.0, 50.0]
    assert codes == ["EGP", "KES", "USD"]
    assert "KES 2024-01-03" in warning


def test_as_of_basis_uses_one_date_for_every_row():
    out, _, _ = fx.convert_to_usd(
        _loans(), ["Principal Value"], "as_of", D("2024-03-10"), "Disbursement Date"
    )
    # After each series ends the last rate carries forward: KES 110, EGP 49.
    assert out["Principal Value"].round(4).tolist() == [
        round(1000 / 110, 4),
        round(300 / 49, 4),
        50.0,
    ]


@pytest.mark.parametrize(
    "currency, when, message",
    [
        ("XYZ", "2024-01-02", "No FX history for: XYZ"),
        ("KSH1", "2024-01-02", "Not valid currency codes"),
        (None, "2024-01-02", "have no currency"),
        ("KES", "2020-01-01", "No FX rate on or before: KES 2020-01-01"),
    ],
)
def test_unconvertible_rows_stop_the_run(currency, when, message):
    df = pd.DataFrame(
        {"Currency": [currency], "Disbursement Date": [D(when)], "Principal Value": [1.0]}
    )
    with pytest.raises(ValueError, match=message):
        fx.convert_to_usd(df, ["Principal Value"], "row", None, "Disbursement Date")


TAPE = b"id,ccy,country,disb,end,princ,int,paid\n" + b"".join(
    f"L{i},{'KES' if i % 4 else 'EGP'},{'Kenya' if i % 4 else 'Egypt'},"
    f"2024-01-0{1 + i % 6},2024-06-01,1000,100,900\n".encode()
    for i in range(24)
)


def _ingest(client):
    return client.post("/api/ingest", files={"file": ("t.csv", TAPE, "text/csv")}).json()[
        "ingestId"
    ]


def _client():
    client = TestClient(m.app, base_url="https://testserver")
    client.post("/api/auth/dummy", json={"email": "a@lendable.io"})
    return client


def test_profile_detects_the_currency_column_and_summarises_values():
    client = _client()
    ingest_id = _ingest(client)
    r = client.post(
        "/api/ingest/currency-profile", json={"ingest": {"ingestId": ingest_id, "mapping": {}}}
    )
    assert r.status_code == 200, r.text
    assert r.json()["suggestedCurrency"] == "ccy"

    mapping = {"Currency": "ccy", "Country": "country"}
    body = client.post(
        "/api/ingest/currency-profile",
        json={"ingest": {"ingestId": ingest_id, "mapping": mapping}},
    ).json()
    assert body["suggestedCurrency"] is None
    assert body["currencies"] == [{"value": "KES", "count": 18}, {"value": "EGP", "count": 6}]
    assert [c["value"] for c in body["countries"]] == ["Kenya", "Egypt"]
    assert body["unknownCurrencies"] == []
    assert body["maxDisbursementDate"] is None  # Disbursement Date not mapped yet
    with_date = client.post(
        "/api/ingest/currency-profile",
        json={
            "ingest": {"ingestId": ingest_id, "mapping": {**mapping, "Disbursement Date": "disb"}}
        },
    ).json()
    assert with_date["maxDisbursementDate"] == "2024-01-06"


def test_analyse_converts_a_typed_in_currency():
    client = _client()
    mapping = {
        "Loan ID": "id",
        "Currency": "typed:kes",
        "Disbursement Date": "disb",
        "Expected Completion Date": "end",
        "Principal Value": "princ",
        "Expected Interest": "int",
        "Total Paid": "paid",
    }
    usd = dict(mapping, Currency="typed:USD")
    runs = {}
    for name, mp in (("kes", mapping), ("usd", usd)):
        body = {
            "ingest": {"ingestId": _ingest(client), "mapping": mp},
            "generalInputs": {"extractionDate": "2024-01-02"},
        }
        r = client.post("/api/analyse/lending", json=body)
        assert r.status_code == 200, r.text
        runs[name] = r.json()
    # KES at the 2024-01-02 rate (100) is 1/100th of the same tape read as USD.
    k = runs["kes"]["summaryMetrics"]["outstandingGbv"]
    u = runs["usd"]["summaryMetrics"]["outstandingGbv"]
    assert k == pytest.approx(u / 100)


def test_segment_filter_keeps_only_the_selected_countries():
    client = _client()
    mapping = {
        "Loan ID": "id",
        "Currency": "ccy",
        "Country": "country",
        "Disbursement Date": "disb",
        "Expected Completion Date": "end",
        "Principal Value": "princ",
        "Expected Interest": "int",
        "Total Paid": "paid",
    }
    ingest = {"ingestId": _ingest(client), "mapping": mapping}
    rows = {}
    for name, flt in (("all", {}), ("kenya", {"Country": ["Kenya"]}), ("none", {"Country": ["X"]})):
        r = client.post(
            "/api/analyse/lending",
            json={
                "ingest": ingest,
                "generalInputs": {"extractionDate": "2024-03-10"},
                "segmentFilter": flt,
            },
        )
        rows[name] = r.json()["summary"]["rows"] if r.status_code == 200 else r.status_code
    assert rows == {"all": 24, "kenya": 18, "none": 422}


def test_ltv_inputs_are_split_by_country_for_a_multi_country_book():
    client = _client()
    mapping = {
        "Loan ID": "id",
        "Currency": "ccy",
        "Country": "country",
        "Disbursement Date": "disb",
        "Expected Completion Date": "end",
        "Principal Value": "princ",
        "Expected Interest": "int",
        "Total Paid": "paid",
    }
    ingest = {"ingestId": _ingest(client), "mapping": mapping}
    gi = {"extractionDate": "2024-03-10"}
    both = client.post("/api/analyse/lending", json={"ingest": ingest, "generalInputs": gi})
    rows = both.json()["ltvByCountry"]
    assert [(r["country"], r["ltvCountry"], r["loans"]) for r in rows] == [
        ("Egypt", "Egypt", 6),
        ("Kenya", "Kenya", 18),
    ]
    assert sum(r["weight"] for r in rows) == pytest.approx(1.0)
    one = client.post(
        "/api/analyse/lending",
        json={"ingest": ingest, "generalInputs": gi, "segmentFilter": {"Country": ["Kenya"]}},
    )
    assert [(r["country"], r["ltvCountry"]) for r in one.json()["ltvByCountry"]] == [
        ("Kenya", "Kenya")
    ]
    html = client.post(
        "/api/export/html/lending", json={"body": {"ingest": ingest, "generalInputs": gi}}
    ).text
    assert "LTV by country" in html and "Blended (all countries)" in html
    # The LTV tab's "Blended" pick is sent as the UI sentinel '__blended__';
    # the report must not look it up as a calculator country (KeyError).
    blended = client.post(
        "/api/export/html/lending",
        json={"body": {"ingest": ingest, "generalInputs": gi}, "ltv": {"country": "__blended__"}},
    )
    assert blended.status_code == 200 and "Blended (all countries)" in blended.text
    xlsx = client.post("/api/export/lending", json={"ingest": ingest, "generalInputs": gi})
    sheet = pd.read_excel(io.BytesIO(xlsx.content), sheet_name="LTV by Country", index_col=0)
    assert list(sheet.columns) == ["Egypt", "Kenya"]
    assert sheet.loc["Weight"].sum() == pytest.approx(1.0)


def test_rates_used_are_returned_and_kept_on_each_row():
    client = _client()
    mapping = {
        "Loan ID": "id",
        "Currency": "ccy",
        "Country": "country",
        "Disbursement Date": "disb",
        "Expected Completion Date": "end",
        "Principal Value": "princ",
        "Expected Interest": "int",
        "Total Paid": "paid",
    }
    body = {
        "ingest": {"ingestId": _ingest(client), "mapping": mapping},
        "generalInputs": {"extractionDate": "2024-03-10"},
    }
    r = client.post("/api/analyse/lending", json=body).json()
    assert r["fxBasis"] == "as_of"
    got = {
        x["currency"]: (x["rows"], x["rateLow"], x["rateHigh"], x["dateTo"]) for x in r["fxRates"]
    }
    assert got == {"EGP": (6, 49.0, 49.0, "2024-03-10"), "KES": (18, 110.0, 110.0, "2024-03-10")}
    grid = client.post("/api/data-grid/lending", json=body).json()
    by_ccy = {(row["Currency"], row["FX Rate (per USD)"]) for row in grid["rows"]}
    assert by_ccy == {("EGP", 49.0), ("KES", 110.0)}
    assert all(
        row["Principal Value"] * row["FX Rate (per USD)"] == pytest.approx(1000)
        for row in grid["rows"]
    )
