"""Rental LTV reconciles to LTV Calculator v3 (Assets tab) deal columns.

Each case feeds the sheet's own inputs (country, rating, useful life, loss, hedge,
MRR multiplier, MRR / cost) through LtvAnalysis and checks the sheet's asset
advance (row 41) and LTV with future cash flows (row 46).

Documented exceptions:
- Roll risk: the sheet looks it up from its Test column ($D$5/$D$7) so every deal
  carries 5%; the app uses the deal's own rating/tenor. Patched to 5% here.
- FX tenor: the sheet uses the full useful life -> fx_tenor_basis="useful_life".
- Leasy (MX) LTV: the sheet divides the margin by (1 + FX) a second time; the app
  uses the standard advance x (1 + margin).
"""

import sys

import pytest

sys.path.insert(0, "rental_and_subscription")
from rental_analysis.ltv_analysis import LtvAnalysis  # noqa: E402

sys.path.insert(0, "scripts")


class _Churn:
    def __init__(self, mult):
        self.mult = mult

    def multiplier_3y(self):
        return self.mult


# name: (country, rating, life_m, loss, hedge, hedge_type, mult, mrr_cost, sector_min,
#        sheet advance (row 41), sheet LTV (row 46) or None when not the standard formula)
DEALS = {
    "Ampersand": (
        "Kenya",
        "Red",
        36,
        0.125,
        0.10,
        "Roll",
        4.0,
        0.05,
        0.20,
        0.6984478936,
        0.8381374723,
    ),
    "Leasy (MX)": ("Mexico", "Green", 36, 0.05, 0.15, "Roll", 7.4, 0.03, 0.20, 0.7239819005, None),
    # Sheet hedge is 0.001% (shows as 0%): a workaround that zeroes the base FX
    # deval for the EUR-pegged XOF, leaving slippage + roll risk.
    "Fleetch": (
        "Senegal",
        "Orange",
        24,
        0.0,
        1e-05,
        "Roll",
        0.0,
        None,
        0.20,
        0.7692307692,
        0.7692307692,
    ),
    "Mottu": (
        "Mexico",
        "Green",
        24,
        0.045,
        0.10,
        "Roll",
        3.3391,
        0.1127 / 1.7,
        0.20,
        0.7407407407,
        0.9047,
    ),
}


def _ltv(country, rating, life, loss, hedge, htype, mult, mrr_cost, smin, monkeypatch):
    gi = {
        "extraction_date": None,
        "open_label": "Open",
        "fx_country": country,
        "fx_risk_rating": rating,
        "fx_hedge_rate": hedge,
        "fx_hedge_type": htype,
        "fx_tenor_basis": "useful_life",
        "loss_override": loss,
        "sector_min_loss": smin,
        "max_mrr_multiplier": 6.0,
        "mrr_over_cost_override": mrr_cost if mrr_cost is not None else 0.0,
    }
    la = LtvAnalysis(df=None, churn=_Churn(mult), gi=gi)
    monkeypatch.setattr(la, "avg_useful_life_m", lambda: life)
    monkeypatch.setattr(la, "has_12m_history", lambda: True)
    monkeypatch.setattr(la, "roll_risk", lambda: 0.0 if htype == "Term" else 0.05)
    return la


@pytest.mark.parametrize("name", DEALS)
def test_asset_advance_matches_sheet(name, monkeypatch):
    *inputs, advance, _ = DEALS[name]
    la = _ltv(*inputs, monkeypatch)
    assert la.expected_resale_value_after_fx() == pytest.approx(advance, abs=1e-3)


@pytest.mark.parametrize("name", [n for n, d in DEALS.items() if d[-1] is not None])
def test_ltv_with_future_cash_flows_matches_sheet(name, monkeypatch):
    *inputs, _, ltv = DEALS[name]
    la = _ltv(*inputs, monkeypatch)
    assert la.ltv_uncapped() == pytest.approx(ltv, abs=1e-3)


def test_leasy_mx_uses_standard_formula_not_sheet_double_fx(monkeypatch):
    *inputs, advance, _ = DEALS["Leasy (MX)"]
    la = _ltv(*inputs, monkeypatch)
    # Capped multiplier 6 x 3% = 18% margin; standard advance x (1 + margin).
    assert la.ltv_uncapped() == pytest.approx(advance * 1.18, abs=1e-3)


def test_fx_discount_by_rating_and_override(monkeypatch):
    la = _ltv(*DEALS["Ampersand"][:9], monkeypatch)
    assert la.fx_discount() == 0.25  # Red
    la.gi["fx_risk_rating"] = "Green"
    assert la.fx_discount() == 0.5
    la.gi["fx_discount_pct"] = 0.8  # analyst, capped at 50%
    assert la.fx_discount() == 0.5
    la.gi["fx_discount_pct"] = None
    la.gi["fx_deval_pct"] = 0.10  # typed in, no analyst discount -> as-is
    assert la.fx_deval() == pytest.approx(0.10)


def test_loss_adjustment_added_before_stress(monkeypatch):
    la = _ltv(*DEALS["Ampersand"][:9], monkeypatch)
    la.gi["additional_loss_adj"] = 0.05
    assert la.stressed_asset_loss() == pytest.approx((0.125 + 0.05) * 1.7)


def test_roll_risk_note_when_own_roll_risk_differs():
    gi = {"fx_country": "Mexico", "fx_risk_rating": "Green", "fx_hedge_type": "Roll"}
    la = LtvAnalysis(df=None, churn=_Churn(0), gi=gi)
    la.avg_useful_life_m = lambda: 24
    assert la.roll_risk() != 0.05
    assert "Test column" in la.roll_risk_note()


def test_no_roll_risk_note_for_term_hedge():
    gi = {"fx_country": "India", "fx_risk_rating": "Green", "fx_hedge_type": "Term"}
    la = LtvAnalysis(df=None, churn=_Churn(0), gi=gi)
    la.avg_useful_life_m = lambda: 36
    assert la.roll_risk_note() is None


def test_astranova_with_multiplier_override(monkeypatch):
    # Assets!AF: India / Green / 36m, loss 10%, hedge 4.5% term, mult 4.5, MRR/cost 5.5%.
    la = _ltv("India", "Green", 36, 0.10, 0.045, "Term", 37.0, 0.055, 0.20, monkeypatch)
    la.gi["mrr_multiplier_override"] = 4.5
    assert la.expected_resale_value_after_fx() == pytest.approx(0.7785888078, abs=1e-6)
    assert la.ltv_uncapped() == pytest.approx(0.9712895377, abs=1e-6)


def test_ltv_matrix_and_fx_steps_match_sheet(monkeypatch):
    # Ampersand (Assets!E): rows 28/29 adjusted FX 12.75%; rows 41/46 advance / LTV.
    la = _ltv(*DEALS["Ampersand"][:9], monkeypatch)
    monkeypatch.setattr(la, "roll_risk_low", lambda: 0.05)  # sheet Test column, row 25
    fx = la.fx_steps()
    assert fx["adjusted_high"] == pytest.approx(0.1275, abs=1e-6)
    assert fx["adjusted_low"] == pytest.approx(0.1275, abs=1e-6)
    m = {r["scenario"]: r for r in la.ltv_matrix()}
    assert m["FX High"]["advance_asset_value"] == pytest.approx(0.6984478936, abs=1e-6)
    assert m["FX High"]["ltv_with_cash_flows"] == pytest.approx(0.8381374723, abs=1e-6)
    assert m["No FX"]["advance_asset_value"] == pytest.approx(0.7875, abs=1e-6)  # row 40
    assert m["No FX"]["ltv_with_cash_flows"] == pytest.approx(0.945, abs=1e-6)  # row 45
    assert "ltv_with_cash_flows_capped" not in m["FX Low"]
