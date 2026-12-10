"""Ask AI what-ifs: the AI only names which input to change; the app re-runs
the engine with it, so every what-if figure comes from code."""

import sys

import pandas as pd
import pytest

sys.path.insert(0, "shared")
import ai_client  # noqa: E402

import web_api.core as api_core  # noqa: E402
import web_api.main as m  # noqa: E402
from web_api.routes import ai as api_ai  # noqa: E402


def _rental_body(question):
    tape = pd.DataFrame(
        {
            "contract_id": ["c0", "c1"],
            "asset_id": ["a0", "a1"],
            "start_date": ["2024-01-01", "2024-02-01"],
            "expected_end_date": ["2027-01-01", "2027-02-01"],
            "status": ["Open", "Open"],
            "downpayment": [0.0, 0.0],
            "monthly_expected_payment": [100.0, 100.0],
            "total_paid": [500.0, 400.0],
            "cost_of_asset": [3000.0, 3000.0],
        }
    )
    return api_ai.RentalChatBody(
        rows=tape.to_dict("records"),
        generalInputs=api_core.RentalGeneralInputsBody(extractionDate="2025-01-01"),
        question=question,
    )


def test_whatif_fields_are_the_numeric_inputs_with_current_values():
    fields = api_ai._whatif_fields(_rental_body("q"), "rental")
    assert fields["generalInputs.fundingCostPct"] == 0.13
    assert fields["generalInputs.fxDevalPct"] is None
    assert "generalInputs.extractionDate" not in fields
    assert "generalInputs.statusMap" not in fields


def test_lending_offers_ue_model_costs_even_when_untouched():
    body = api_ai.LendingChatBody(question="q")
    fields = api_ai._whatif_fields(body, "lending")
    assert fields["ueModelInputs.financingCostPct"] == pytest.approx(0.13)
    assert "ltvCalculator.hedgeRate" in fields


def test_apply_whatif_overrides_a_copy_and_rejects_out_of_range():
    body = api_ai.RevolvingChatBody(question="q")
    new, applied, rejected = api_ai._apply_whatif(
        body, "revolving", {"generalInputs.costOfFundsPct": 0.1, "generalInputs.lgd": "x"}
    )
    assert new.generalInputs.costOfFundsPct == 0.1
    assert body.generalInputs.costOfFundsPct != 0.1 or body is not new
    assert applied == {"generalInputs.costOfFundsPct": 0.1}
    assert rejected == ["generalInputs.lgd"]
    _, applied, rejected = api_ai._apply_whatif(
        body, "revolving", {"generalInputs.advanceHaircut": 5}
    )
    assert applied == {} and rejected == ["generalInputs.advanceHaircut"]


def test_extract_whatif_keeps_only_known_numeric_fields(monkeypatch):
    monkeypatch.setattr(ai_client, "_get_deepinfra_api_key", lambda: "k")
    monkeypatch.setattr(
        ai_client,
        "_chat_json",
        lambda *a, **k: {
            "overrides": {"generalInputs.fundingCostPct": 0.1, "made.up": 1, "x": "y"}
        },
    )
    out = ai_client._extract_whatif(
        "what if funding were 10%?", [], {"generalInputs.fundingCostPct": 0.13}
    )
    assert out == {"generalInputs.fundingCostPct": 0.1}


def test_rental_chat_recomputes_the_whatif_in_code(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        api_ai, "_extract_whatif", lambda q, h, f: {"generalInputs.fundingCostPct": 0.05}
    )
    monkeypatch.setattr(
        api_ai, "_ask_data_chatbot", lambda q, ctx, h: seen.setdefault("ctx", ctx) and "ok"
    )
    body = _rental_body("What if funding cost were 5%?")
    base = api_core._compute_rental(*api_core._resolve_rental_df(body)[:1], body.generalInputs)[
        "ue"
    ].net_margin()
    res = api_ai.ai_chat_rental(body)
    assert res["whatif"] == {
        "changes": [{"input": "General Inputs: Funding Cost %", "from": "13%", "to": "5%"}],
        "rejected": [],
    }
    ctx = seen["ctx"]
    assert "## What-if scenario" in ctx
    assert "generalInputs.fundingCostPct: 0.13 -> 0.05" in ctx
    alt = api_core._compute_rental(
        *api_core._resolve_rental_df(body)[:1],
        body.generalInputs.model_copy(update={"fundingCostPct": 0.05}),
    )["ue"].net_margin()
    assert alt > base
    assert f"{alt:.1%}" in ctx.split("## What-if scenario", 1)[1]


def test_plain_question_has_no_whatif_banner(monkeypatch):
    monkeypatch.setattr(api_ai, "_extract_whatif", lambda q, h, f: {})
    monkeypatch.setattr(api_ai, "_ask_data_chatbot", lambda q, ctx, h: "ok")
    assert api_ai.ai_chat_rental(_rental_body("What is the PvD?"))["whatif"] is None


def test_ai_status_reports_without_revealing_the_key(monkeypatch):
    def status(key, code=None):
        monkeypatch.setattr(ai_client, "_get_deepinfra_api_key", lambda: key)
        monkeypatch.setattr(
            ai_client.requests, "post", lambda *a, **k: type("R", (), {"status_code": code})
        )
        return ai_client._ai_status()

    assert status(None)["error"] == "DEEPINFRA_API_KEY is not set in this server's environment."
    s = status(' "sk-secret"\n', 401)
    assert not s["keyLooksClean"] and s["providerStatus"] == 401 and not s["ok"]
    assert "sk-secret" not in str(s)
    assert status("sk-abc123", 200)["ok"] is True


def test_ai_status_endpoint_needs_sign_in(monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(api_ai, "_ai_status", lambda: {"ok": True})
    client = TestClient(m.app, base_url="https://testserver")
    assert client.get("/api/ai/status").status_code == 401
    client.post("/api/auth/dummy", json={"email": "a@lendable.io"})
    assert client.get("/api/ai/status").json() == {"ok": True}
