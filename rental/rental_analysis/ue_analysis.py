"""Unit Economics Analysis sheet."""

import numpy as np
import numpy_financial as npf
import pandas as pd

# Curve-based IRR needs at least this many repayment-curve months (above the
# minimum loans per cohort); fewer -> flat-rate IRR.
MIN_CURVE_MONTHS = 6
# Guide: historical % collected is not used for terms over 18 months.
HISTORICAL_MAX_TERM_M = 18


class UeAnalysis:
    def __init__(self, df, asset_view, curve, gi, churn=None, resale_rate=None):
        self.df = df
        # Share of an asset's value at close expected back on resale: the LTV's
        # expected resale value; the template's 15% haircut (85%) when not given.
        self.resale_rate = 0.85 if resale_rate is None or pd.isna(resale_rate) else resale_rate
        self.av = asset_view
        self.curve = curve
        self.gi = gi
        self.churn = churn
        # Guide: "Monthly Avg Churn ... Input for implied % Collected on Principal".
        self.avg_churn = churn.avg_churn() if churn is not None else np.nan

    def avg_original_asset_value(self):
        return self.df[self.df["first_asset_lease"]]["cost_of_asset"].mean()

    def downpayment_pct(self):
        total_cost = self.df["cost_of_asset"].sum()
        if not total_cost:
            return np.nan
        return self.df["downpayment"].sum() / total_cost

    def lease_tenor_m(self):
        df = self.df
        total_cost = df["cost_of_asset"].sum()
        if not total_cost:
            return np.nan
        return (df["term_days"] * df["cost_of_asset"]).sum() / total_cost / 30.5

    def monthly_avg_contractual_payment(self):
        df = self.df
        total_cost = df["cost_of_asset"].sum()
        if not total_cost:
            return np.nan
        return (df["monthly_expected_payment"] * df["cost_of_asset"]).sum() / total_cost

    def avg_total_gbv_leased(self):
        return self.monthly_avg_contractual_payment() * self.lease_tenor_m()

    def margin(self):
        avg_cost = self.avg_original_asset_value()
        if not avg_cost or pd.isna(avg_cost):
            return np.nan
        return self.avg_total_gbv_leased() / avg_cost - 1

    def pvd(self):
        total_expected = self.df["amount_expected_to_date"].sum()
        if not total_expected:
            return np.nan
        return self.df["total_paid"].sum() / total_expected

    def utilisation_rate(self):
        return (self.av["open_count"] == 1).sum() / len(self.av)

    def pct_collected_historical(self):
        """Workbook Unit Economics C11:
        (SUMIFS(L, W=TRUE) + SUMIFS(P, W=TRUE)) / SUMIFS(M, U=TRUE, V=TRUE)
        i.e. paid + recovered on every contract whose *asset* has reached term
        (W = original_asset_reached_term), over the acquisition cost of the first
        leases that themselves reached term (U & V). The asymmetric W vs U&V
        filter is the template's, not a typo on our side - reproducing it keeps
        this tied to the source of truth."""
        df = self.df
        matured = df[df["original_asset_reached_term"]]
        denom = df[df["first_asset_lease"] & df["reached_t"]]["cost_of_asset"].sum()
        if not denom:
            return np.nan
        paid = matured["total_paid"].sum() + matured["recovery_amount"].fillna(0).sum()
        return paid / denom

    def resale_value(self, rows=None):
        """UE Model template "Asset Sale %" (row 52), kept out of % collected
        (C48: "excluding sale values") and received at the end of the term.
        Expected resale on assets back in hand and not leased again (closed last
        contract, repossessed or returned at/after term) with no recovery amount
        already counted: value at close x resale rate. Re-leased assets are
        excluded - their next lease's payments are already in total_paid."""
        df = self.df[self.df["original_asset_reached_term"]] if rows is None else rows
        back = df["recovered"] | (df["closed_date"] >= df["expected_end_date"])
        mask = (
            (df["status_mapping"] == self.gi.get("closed_label", "Closed"))
            & ~df["redeployed"]
            & back
            & ~(df["recovery_amount"].fillna(0) > 0)
        )
        return df.loc[mask, "lendable_asset_value"].fillna(0).sum() * self.resale_rate

    def resale_pct_of_cost(self):
        denom = self.df[self.df["first_asset_lease"] & self.df["reached_t"]]["cost_of_asset"].sum()
        return self.resale_value() / denom if denom else np.nan

    def pct_collected_estimate(self):
        return (self.margin() + 1) * self.pvd() * self.utilisation_rate()

    def monthly_observed_repayment(self):
        curve = self.curve
        fixed = curve[(curve["mob"] >= 1) & (curve["mob"] <= 19) & curve["include_in_calc"]]
        weight = fixed["cost_of_assets"]
        if not weight.sum():
            return np.nan
        return (fixed["pct_avg_collection"] * weight).sum() / weight.sum()

    def pct_collected_estimate_ii(self):
        return self.monthly_observed_repayment() * self.lease_tenor_m()

    def pct_collected_estimate_iii(self):
        """Implied % collected from the monthly observed repayment run off at the
        average monthly churn over the useful life - the Guide's "Monthly Avg
        Churn is an input for implied % Collected on Principal"."""
        c = self.avg_churn
        tenor = self.lease_tenor_m()
        monthly = self.monthly_observed_repayment()
        if pd.isna(c) or pd.isna(tenor) or pd.isna(monthly) or tenor <= 0:
            return np.nan
        n = max(int(round(tenor)), 1)
        survival_sum = sum((1 - c) ** t for t in range(n))
        return monthly * survival_sum

    def n_first_leases_at_term(self):
        df = self.df
        return int((df["first_asset_lease"] & df["reached_t"]).sum())

    def _pct_collected_options(self):
        return {
            "historical": self.pct_collected_historical(),
            "estimate II": self.pct_collected_estimate_ii(),
            "estimate I": self.pct_collected_estimate(),
            "estimate III": self.pct_collected_estimate_iii(),
        }

    def pct_collected_source(self):
        """Guide (UE key inputs): use the historical % collected only when there
        is a history (more than min_loans_per_cohort first leases reached term)
        and the term is <= 18 months; otherwise the implied % collected. The Guide
        builds the implied figure from the monthly collection per active contract
        run off at the average churn; the tape only gives the monthly collection
        per ASSET across all its leases (already net of churn and re-leasing), so
        applying churn again double-counts it - on the sample deals estimate III
        came out below cash already collected (e.g. [FM] 67% vs 107% by 24m).
        So implied = estimate II (monthly observed repayment x tenor). A
        significant change in product terms also rules historical out - an
        analyst judgement the tape can't show. Falls back to the next estimate
        that can be computed."""
        opts = self._pct_collected_options()
        enough = self.n_first_leases_at_term() > self.gi.get("min_loans_per_cohort", 20)
        tenor = self.lease_tenor_m()
        use_historical = enough and pd.notna(tenor) and tenor <= HISTORICAL_MAX_TERM_M
        order = ["historical", "estimate II"] if use_historical else ["estimate II", "historical"]
        for k in order + ["estimate I", "estimate III"]:
            if pd.notna(opts[k]):
                return k
        return None

    def historical_pct_collected_on_principal(self):
        src = self.pct_collected_source()
        return self._pct_collected_options()[src] if src else np.nan

    def expected_monthly_collection(self):
        return self.monthly_observed_repayment() * self.avg_original_asset_value()

    def monthly_avg_contractual_payment_pct(self):
        total_cost = self.df["cost_of_asset"].sum()
        if not total_cost:
            return np.nan
        return self.df["monthly_expected_payment"].sum() / total_cost

    def monthly_avg_actual_payment_pct(self):
        return self.monthly_avg_contractual_payment_pct() * self.pvd()

    # UE Model template costs. Variable costs are % of asset cost over the life
    # (rows 71-73: upfront at month 0, ongoing spread evenly, end at the term);
    # cost of finance is % p.a. (rows 33-35).
    def _cost(self, key):
        v = self.gi.get(key, 0.0)
        return 0.0 if v is None or pd.isna(v) else float(v)

    def variable_costs_pct(self):
        return sum(self._cost(k) for k in ("upfront_cost_pct", "ongoing_cost_pct", "end_cost_pct"))

    def cost_of_finance_pct(self):
        """Finance cost + facility fee (annualised) + hedge cost, % p.a."""
        return sum(
            self._cost(k) for k in ("funding_cost_pct", "facility_fee_pct", "hedge_cost_pct")
        )

    def sale_pct(self):
        s = self.resale_pct_of_cost()
        return 0.0 if pd.isna(s) else s

    def total_revenue_pct(self):
        """Template E5 as % of asset cost: origination (down-payment) + lease
        revenue (Avg Total GBV Leased) + sale revenue."""
        return self.downpayment_pct() + self.margin() + 1 + self.sale_pct()

    def actual_income_pct(self):
        """Template E62: % collected + down-payment + sale - asset cost."""
        return (
            self.historical_pct_collected_on_principal()
            + self.downpayment_pct()
            + self.sale_pct()
            - 1
        )

    def product_margin(self):
        """Template E26: (actual income - variable costs) / total revenue."""
        if self.irr_basis() is None:  # no payments: n/a
            return np.nan
        rev = self.total_revenue_pct()
        if not rev or pd.isna(rev):
            return np.nan
        return (self.actual_income_pct() - self.variable_costs_pct()) / rev

    def product_margin_annualised(self):
        """Template E27: product margin / term x 12."""
        tenor = self.lease_tenor_m()
        return self.product_margin() / tenor * 12 if tenor else np.nan

    def net_margin(self):
        """Template E38 Net Unit Economics (Product Margin): annualised product
        margin - cost of finance."""
        return self.product_margin_annualised() - self.cost_of_finance_pct()

    def pct_collected_for_breakeven(self):
        """% collected on principal at which Net UE (Cash Flow) is 0, i.e. the IRR
        of the cash flows after variable costs equals the cost of finance (TS
        Covenants "Proposed <- based on UE breakeven"). The flows are linear in
        % collected, so: discount them at the cost of finance with % collected =
        0, then solve for the % collected whose equal monthly instalments
        offset that value."""
        tenor = self.lease_tenor_m()
        if pd.isna(tenor) or tenor < 1:
            return np.nan
        n = int(round(tenor))
        r = (1 + self.cost_of_finance_pct()) ** (1 / 12) - 1
        dp = self.downpayment_pct()
        flows = [-1 + (0.0 if pd.isna(dp) else dp) - self._cost("upfront_cost_pct")]
        flows += [-self._cost("ongoing_cost_pct") / n] * n
        flows[-1] += self.sale_pct() - self._cost("end_cost_pct")
        base = sum(c / (1 + r) ** t for t, c in enumerate(flows))
        annuity = sum(1 / n / (1 + r) ** t for t in range(1, n + 1))
        return -base / annuity

    def avg_days_to_recovery(self):
        """Guide UE key input "time of recovery after default": mean days from the
        close of a defaulted contract that was recovered to its asset's next lease
        (or the extraction date if not yet re-leased)."""
        df = self.df
        d = df[(df["defaulted_gt_nmo"] == True) & df["recovered"]]  # noqa: E712
        return d["days_to_recovery"].mean() if len(d) else np.nan

    def has_payments(self):
        return self.df["total_paid"].fillna(0).sum() > 0

    def irr_basis(self):
        """'template' when the tape has payments; None (n/a) when it has none -
        the template derives % collected from the tape, so nothing is assumed."""
        if self.has_payments() and pd.notna(self.historical_pct_collected_on_principal()):
            return "template"
        return None

    def _curve_rows(self):
        c = self.curve
        return c[(c["mob"] >= 1) & c["include_in_calc"] & c["pct_paid_over_cost"].notna()]

    def cashflows(self, costs=True, basis=None):
        """UE Model template monthly cash flows for one average asset, as % of
        its cost. Month 0: -cost + down-payment - upfront costs. Months 1..term:
        % collected / term - ongoing costs / term. Term month also: + asset sale
        - end costs. costs=False gives the template's Gross IRR flows (E79:E140).
        basis="curve" (sensitivity, not in the template) replaces the equal
        collections with the repayment curve's monthly increases, then the
        average monthly rate to the term."""
        basis = basis or self.irr_basis()
        tenor = self.lease_tenor_m()
        if basis is None or pd.isna(tenor) or tenor < 1:
            return None
        n = int(round(tenor))
        if basis == "template":
            monthly = [self.historical_pct_collected_on_principal() / n] * n
        else:  # curve
            rows = self._curve_rows()
            if not self.has_payments() or len(rows) < MIN_CURVE_MONTHS:
                return None
            cum = rows.set_index("mob")["pct_paid_over_cost"].cummax()
            last = int(min(cum.index.max(), n))
            cum = pd.concat([pd.Series({0: 0.0}), cum]).reindex(range(last + 1)).interpolate()
            monthly = list(cum.diff().iloc[1:].clip(lower=0))
            monthly += [self.monthly_observed_repayment()] * (n - last)
        dp = self.downpayment_pct()
        cf0 = -1 + (0.0 if pd.isna(dp) else dp)
        monthly[-1] += self.sale_pct()
        if costs:
            cf0 -= self._cost("upfront_cost_pct")
            monthly = [m - self._cost("ongoing_cost_pct") / n for m in monthly]
            monthly[-1] -= self._cost("end_cost_pct")
        return [cf0] + monthly

    def _irr(self, costs=True, basis=None):
        cf = self.cashflows(costs, basis)
        if cf is None:
            return np.nan
        m = npf.irr(cf)
        return (1 + m) ** 12 - 1 if pd.notna(m) else np.nan

    def irr_gross(self):
        """Gross IRR, standardised with the lending model: after variable costs,
        before cost of finance (template E30 "IRR of cash flow")."""
        return self._irr()

    def irr_cash_flow(self):
        """Template E30 IRR of cash flow; same figure as irr_gross."""
        return self.irr_gross()

    def irr_before_costs(self):
        """Template E77, which the sheet labels "Gross IRR": before variable
        costs. Kept as a reference figure only."""
        return self._irr(costs=False)

    def net_ue_cash_flow(self):
        """Template E37 Net Unit Economics (Cash Flow): Gross IRR (after
        variable costs) - cost of finance."""
        return self.irr_gross() - self.cost_of_finance_pct()

    def cashflow_table(self):
        """Month-by-month cash flows for one average asset behind the IRR, as %
        of cost and in currency (x average first-lease asset cost)."""
        gross = self.cashflows(costs=False)
        net = self.cashflows()
        if gross is None or net is None:
            return pd.DataFrame()
        n = len(net) - 1
        dp = self.downpayment_pct()
        dp = 0.0 if pd.isna(dp) else dp
        sale = self.sale_pct()
        sale = 0.0 if pd.isna(sale) else sale
        t = pd.DataFrame({"month": range(n + 1)})
        t["asset_cost"] = [-1.0] + [0.0] * n
        t["downpayment"] = [dp] + [0.0] * n
        t["collections"] = [0.0] + [g for g in gross[1:]]
        t.loc[n, "collections"] -= sale
        t["asset_sale"] = [0.0] * n + [sale]
        t["variable_costs"] = [n_ - g for n_, g in zip(net, gross)]
        t["net_cash_flow"] = net
        t["cumulative"] = t["net_cash_flow"].cumsum()
        try:
            cost = self.avg_original_asset_value()
        except KeyError:  # no first_asset_lease flag: % of cost only
            cost = np.nan
        cols = [
            "asset_cost",
            "downpayment",
            "collections",
            "asset_sale",
            "variable_costs",
            "net_cash_flow",
            "cumulative",
        ]
        if pd.notna(cost):
            for c in cols:
                t[c + "_amt"] = t[c] * cost
        return t

    def npv_pct_of_cost(self):
        """Template E39 NPV of cash flow @ WACC, WACC = cost of finance (D39)."""
        cf = self.cashflows()
        if cf is None:
            return np.nan
        w = self.cost_of_finance_pct()
        return float(sum(c / (1 + w) ** (t / 12) for t, c in enumerate(cf)))

    def irr_curve_net(self):
        """Sensitivity, not in the template: net UE (cash flow) on the actual
        repayment curve timing (>= MIN_CURVE_MONTHS usable months)."""
        return self._irr(basis="curve") - self.cost_of_finance_pct()

    def breakeven_month(self):
        cf = self.cashflows()
        if cf is None:
            return np.nan
        cum = np.cumsum(cf) + 1e-9  # float sums like 10 x 0.1 land just under 1
        return int(np.argmax(cum >= 0)) if cum[-1] >= 0 else np.nan

    def as_dict(self):
        return {
            "avg_original_asset_value": self.avg_original_asset_value(),
            "downpayment_pct": self.downpayment_pct(),
            "lease_tenor_m": self.lease_tenor_m(),
            "monthly_avg_contractual_payment": self.monthly_avg_contractual_payment(),
            "avg_total_gbv_leased": self.avg_total_gbv_leased(),
            "margin": self.margin(),
            "pvd": self.pvd(),
            "utilisation_rate": self.utilisation_rate(),
            "pct_collected_historical": self.pct_collected_historical(),
            "resale_pct_of_cost": self.resale_pct_of_cost(),
            "sale_pct": self.sale_pct(),
            "resale_rate": self.resale_rate,
            "pct_collected_estimate": self.pct_collected_estimate(),
            "monthly_observed_repayment": self.monthly_observed_repayment(),
            "pct_collected_estimate_ii": self.pct_collected_estimate_ii(),
            "pct_collected_estimate_iii": self.pct_collected_estimate_iii(),
            "historical_pct_collected_on_principal": self.historical_pct_collected_on_principal(),
            "pct_collected_source": self.pct_collected_source(),
            "avg_days_to_recovery": self.avg_days_to_recovery(),
            "n_first_leases_at_term": self.n_first_leases_at_term(),
            "expected_monthly_collection": self.expected_monthly_collection(),
            "monthly_avg_contractual_payment_pct": self.monthly_avg_contractual_payment_pct(),
            "monthly_avg_actual_payment_pct": self.monthly_avg_actual_payment_pct(),
            "upfront_cost_pct": self._cost("upfront_cost_pct"),
            "ongoing_cost_pct": self._cost("ongoing_cost_pct"),
            "end_cost_pct": self._cost("end_cost_pct"),
            "variable_costs_pct": self.variable_costs_pct(),
            "funding_cost_pct": self._cost("funding_cost_pct"),
            "facility_fee_pct": self._cost("facility_fee_pct"),
            "hedge_cost_pct": self._cost("hedge_cost_pct"),
            "cost_of_finance_pct": self.cost_of_finance_pct(),
            "total_revenue_pct": self.total_revenue_pct(),
            "product_margin": self.product_margin(),
            "product_margin_annualised": self.product_margin_annualised(),
            "net_margin": self.net_margin(),
            "pct_collected_for_breakeven": self.pct_collected_for_breakeven(),
            "irr_basis": self.irr_basis(),
            "irr_gross": self.irr_gross(),
            "irr_cash_flow": self.irr_cash_flow(),
            "irr_before_costs": self.irr_before_costs(),
            "net_ue_cash_flow": self.net_ue_cash_flow(),
            "npv_pct_of_cost": self.npv_pct_of_cost(),
            "breakeven_month": self.breakeven_month(),
            "irr_curve_net": self.irr_curve_net(),
        }


def ue_by_cohort(df, gi):
    """Margin and lease tenor per contract cohort, each the portfolio formula
    above applied to that cohort's contracts alone (UE Overview charts)."""
    rows = []
    for cohort, sub in df.groupby("contract_cohort", sort=True):
        ue = UeAnalysis(sub, None, None, gi)
        rows.append({"cohort": cohort, "margin": ue.margin(), "lease_tenor_m": ue.lease_tenor_m()})
    return pd.DataFrame(rows, columns=["cohort", "margin", "lease_tenor_m"])
