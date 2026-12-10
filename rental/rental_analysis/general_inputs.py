DEFAULT_STATUS_MAP = {
    "Closed": "Closed",
    "Open": "Open",
    "Repaid": "Paid-off",
    "Active": "Open",
    "Write-off": "Closed",
}

# LTV Calculator v3 Inputs!C6:E11: sector minimum (stress) loss and max MRR
# multiplier by asset type. No asset type -> the slides' 15% / 600%.
ASSET_TYPES = {
    "Car - Productive Asset": (0.20, 6.0),
    "Car - Non-productive Asset": (0.25, 6.0),
    "Motorbike - Productive Asset": (0.20, 6.0),
    "Motorbike - Non-productive Asset": (0.25, 6.0),
    "Property": (0.15, 36.0),
    "Large Solar Asset": (0.15, 36.0),
}


class GeneralInputs:
    """Mirrors the workbook's General Inputs sheet. Defaults match the
    Template workbook; pass overrides for a specific deal (e.g. Astranova
    used days_after_term=0, months_since_default=3, min_loans_per_cohort=1,
    useful_life_years=5)."""

    def __init__(self, df, **overrides):
        self.extraction_date = overrides.get("extraction_date") or df["start_date"].max()
        self.days_after_term = overrides.get("days_after_term", 0)
        self.months_since_default = overrides.get("months_since_default", 3)
        self.min_loans_per_cohort = overrides.get("min_loans_per_cohort", 20)
        self.useful_life_years = overrides.get("useful_life_years", 3.0)
        self.churn_stress_multiplier = overrides.get("churn_stress_multiplier", 1.7)
        self.status_map = overrides.get("status_map", DEFAULT_STATUS_MAP)
        self.open_label = overrides.get("open_label", "Open")
        self.closed_label = overrides.get("closed_label", "Closed")
        self.paidoff_label = overrides.get("paidoff_label", "Paid-off")
        # UE cost assumptions (Guide: UE = cash margin after Lendable's cost of
        # funding and direct costs). Percentages are per annum, applied to the
        # asset cost over the useful life.
        self.funding_cost_pct = overrides.get("funding_cost_pct", 0.13)
        # UE Model template costs (defaults = the Lending UE Model's): variable
        # costs as % of asset cost over the life - upfront (acquisition), ongoing
        # (collections/servicing), end (recovery/closure); facility fee and hedge
        # cost annualised, % p.a., added to the finance cost above.
        self.upfront_cost_pct = overrides.get("upfront_cost_pct", 0.01)
        self.ongoing_cost_pct = overrides.get("ongoing_cost_pct", 0.02)
        self.end_cost_pct = overrides.get("end_cost_pct", 0.0)
        self.facility_fee_pct = overrides.get("facility_fee_pct", 0.02)
        self.hedge_cost_pct = overrides.get("hedge_cost_pct", 0.03)
        # LTV (asset-value path): FX risk per the Guide - 95th %ile FX devaluation.
        # fx_deval_pct typed in is used as-is (no discount); None = build up from
        # fx_country. FX discount on the build-up: fx_discount_pct (capped at 50%),
        # None = LTV Calculator v3 by risk rating (Green/Orange 50%, Red 25%).
        # FX tenor: "guide_24m" (useful life capped at 24m) or "useful_life"
        # (LTV Calculator v3, full life).
        self.fx_deval_pct = overrides.get("fx_deval_pct")
        self.fx_discount_pct = overrides.get("fx_discount_pct")
        self.fx_tenor_basis = overrides.get("fx_tenor_basis") or "guide_24m"
        # Analyst MRR / asset cost for the subscription margin; None = from tape.
        self.mrr_over_cost_override = overrides.get("mrr_over_cost_override")
        # Analyst MRR multiplier (before the asset-type cap); None = churn 3y multiple.
        self.mrr_multiplier_override = overrides.get("mrr_multiplier_override")
        # LTV slides ("LTV for Asset Subscriptions & Rentals"): asset loss stress,
        # sector minimum loss, IC additional loss adjustment, max MRR multiple.
        self.asset_loss_stress = overrides.get("asset_loss_stress", 1.7)
        self.asset_type = overrides.get("asset_type")
        type_min, type_max_mrr = ASSET_TYPES.get(self.asset_type, (0.15, 6.0))
        self.sector_min_loss = overrides.get("sector_min_loss") or type_min
        self.additional_loss_adj = overrides.get("additional_loss_adj", 0.0)
        # Cohorts need at least this many defaulted contracts to feed the 95th %ile loss.
        self.min_defaults_per_cohort = overrides.get("min_defaults_per_cohort", 10)
        # Analyst-entered asset loss (before stress); None = use the 95th %ile
        # cohort loss computed from the tape.
        self.loss_override = overrides.get("loss_override")
        self.max_mrr_multiplier = overrides.get("max_mrr_multiplier") or type_max_mrr
        # FX build-up (LTV Calculator Receivables sheet) when fx_deval_pct is not
        # entered directly: country 99th %ile deval x 1.2, capped at the hedge
        # rate, + slippage + roll risk (high), over min(useful life, 24) months.
        self.fx_country = overrides.get("fx_country")
        self.fx_risk_rating = overrides.get("fx_risk_rating", "Orange")
        self.fx_hedge_rate = overrides.get("fx_hedge_rate", 0.0)
        self.fx_hedge_type = overrides.get("fx_hedge_type", "Roll")
        # Analyst-set LTV (the calculator's "proposed LTV"); None = calculated.
        self.proposed_ltv = overrides.get("proposed_ltv")
        # Receivables Coverage Ratio covenant: total debt service due to the Lender
        # under the facility over the following 180 days (facility-level input, not
        # derivable from the borrower tape). None leaves the ratio n/a.
        self.debt_service_180d = overrides.get("debt_service_180d")
        # Depreciation life for the Lendable asset value: "first_lease" (template:
        # the asset's first lease term) or "useful_life" (useful_life_years above).
        # Guide: either is allowed; the Data Team / IC approve the choice.
        self.depreciation_basis = overrides.get("depreciation_basis") or "first_lease"

    def as_dict(self):
        return {
            "Date of extraction": self.extraction_date,
            "Days after term": self.days_after_term,
            "Months since default": self.months_since_default,
            "Minimum loans per cohort": self.min_loans_per_cohort,
            "Useful life of asset (years)": self.useful_life_years,
            "Churn stress multiplier": self.churn_stress_multiplier,
            "Status used for active": self.open_label,
            "Status used for canceled": self.closed_label,
            "Status used for paid-off": self.paidoff_label,
            "Finance cost (% p.a.)": self.funding_cost_pct,
            "Facility fee - annualised (% p.a.)": self.facility_fee_pct,
            "Hedge cost - annualised (% p.a.)": self.hedge_cost_pct,
            "Upfront costs (% of asset cost)": self.upfront_cost_pct,
            "Ongoing costs (% of asset cost over life)": self.ongoing_cost_pct,
            "Costs at term end (% of asset cost)": self.end_cost_pct,
            "FX devaluation (95th %ile, %)": self.fx_deval_pct,
            "FX discount (blank = by rating)": self.fx_discount_pct,
            "FX tenor basis": self.fx_tenor_basis,
            "MRR / cost override (blank = tape)": self.mrr_over_cost_override,
            "MRR multiplier override (blank = churn)": self.mrr_multiplier_override,
            "Asset loss stress (x)": self.asset_loss_stress,
            "Asset type": self.asset_type,
            "Sector minimum loss": self.sector_min_loss,
            "Additional loss adjustment": self.additional_loss_adj,
            "Min defaults per cohort (LTV loss)": self.min_defaults_per_cohort,
            "Loss override (blank = 95th %ile)": self.loss_override,
            "Max MRR multiplier": self.max_mrr_multiplier,
            "FX country": self.fx_country,
            "FX macro risk rating": self.fx_risk_rating,
            "FX hedge rate": self.fx_hedge_rate,
            "FX hedge type": self.fx_hedge_type,
            "Proposed LTV": self.proposed_ltv,
            "Debt service due over 180d": self.debt_service_180d,
            "Depreciation life": self.depreciation_basis,
        }

    def as_calc_dict(self):
        """Shape expected by the compute_* functions in this package."""
        return {
            "extraction_date": self.extraction_date,
            "days_after_term": self.days_after_term,
            "months_since_default": self.months_since_default,
            "min_loans_per_cohort": self.min_loans_per_cohort,
            "useful_life_years": self.useful_life_years,
            "churn_stress_multiplier": self.churn_stress_multiplier,
            "status_map": self.status_map,
            "open_label": self.open_label,
            "closed_label": self.closed_label,
            "paidoff_label": self.paidoff_label,
            "funding_cost_pct": self.funding_cost_pct,
            "facility_fee_pct": self.facility_fee_pct,
            "hedge_cost_pct": self.hedge_cost_pct,
            "upfront_cost_pct": self.upfront_cost_pct,
            "ongoing_cost_pct": self.ongoing_cost_pct,
            "end_cost_pct": self.end_cost_pct,
            "fx_deval_pct": self.fx_deval_pct,
            "fx_discount_pct": self.fx_discount_pct,
            "fx_tenor_basis": self.fx_tenor_basis,
            "mrr_over_cost_override": self.mrr_over_cost_override,
            "mrr_multiplier_override": self.mrr_multiplier_override,
            "asset_loss_stress": self.asset_loss_stress,
            "asset_type": self.asset_type,
            "sector_min_loss": self.sector_min_loss,
            "additional_loss_adj": self.additional_loss_adj,
            "min_defaults_per_cohort": self.min_defaults_per_cohort,
            "loss_override": self.loss_override,
            "max_mrr_multiplier": self.max_mrr_multiplier,
            "fx_country": self.fx_country,
            "fx_risk_rating": self.fx_risk_rating,
            "fx_hedge_rate": self.fx_hedge_rate,
            "fx_hedge_type": self.fx_hedge_type,
            "proposed_ltv": self.proposed_ltv,
            "debt_service_180d": self.debt_service_180d,
            "depreciation_basis": self.depreciation_basis,
        }
