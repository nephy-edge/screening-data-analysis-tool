"""LTV Analysis sheet: asset recoverability + MRR cash-flow multiplier.

Extends the workbook's "LTV Inputs" sheet with the Guide's asset-value LTV
waterfall per the "LTV for Asset Subscriptions & Rentals" slides (max 95% vs asset
value; resale value after stressed loss and FX x (1 + subscription support))
and the DSLP30 / Receivables coverage covenant inputs.
"""

import numpy as np
import pandas as pd


class LtvAnalysis:
    def __init__(self, df, churn, gi, av=None):
        self.df = df
        self.churn = churn
        self.gi = gi
        self.av = av

    def avg_useful_life_m(self):
        df = self.df
        total_cost = df["cost_of_asset"].sum()
        if not total_cost:
            return np.nan
        return (df["term_days"] * df["cost_of_asset"]).sum() / total_cost / 30.5

    def n_defaulted_gt_3m(self):
        return (self.df["defaulted_gt_nmo"] == True).sum()  # noqa: E712

    def _defaulted_last_12m(self):
        """Contracts defaulted/cancelled in the last 12 months, at least 3 months
        prior to the testing date (Guide Recovery Rate population)."""
        defaulted = self.df[self.df["defaulted_gt_nmo"] == True]  # noqa: E712
        cutoff = self.gi["extraction_date"] - pd.Timedelta(days=365)
        return defaulted[defaulted["closed_date"] >= cutoff]

    def n_defaulted_last_12m(self):
        return len(self._defaulted_last_12m())

    def pct_recovered(self):
        n_defaulted = self.n_defaulted_gt_3m()
        if not n_defaulted:
            return np.nan
        n_recovered = ((self.df["defaulted_gt_nmo"] == True) & self.df["recovered"]).sum()  # noqa: E712
        return n_recovered / n_defaulted

    def pct_recovered_last_12m(self):
        """Guide Recovery Rate: of the contracts defaulted/cancelled in the last 12
        months (>= 3 months prior to the testing date), the share repossessed or
        insurance-recovered (see data_input.recovered) - same contracts on both
        sides of the ratio."""
        d = self._defaulted_last_12m()
        return d["recovered"].mean() if len(d) else np.nan

    def loss_non_recoverability(self):
        pr = self.pct_recovered()
        return 1 - pr if pd.notna(pr) else np.nan

    def has_12m_history(self):
        """LTV slides: with less than 12 months of history the sector minimum loss
        is used and the MRR multiplier is set to 0."""
        first = self.df["start_date"].min()
        return pd.notna(first) and (self.gi["extraction_date"] - first).days >= 365

    def cohort_losses(self):
        """Non-recoverability per monthly contract cohort aged >= 12 months, over its
        contracts defaulted > N months ago: 1 - recovered value / Lendable value at
        default. Insured/sold assets recover their recovery_amount; repossessed or
        re-leased assets 85% of their depreciated value (SC template's 15%
        haircut when no recovery amount is given); lost assets 0. A cohort whose
        defaulted assets are all fully depreciated falls back to the count. Cohorts
        with fewer than min_defaults_per_cohort (10) defaults are left out."""
        cutoff = self.gi["extraction_date"] - pd.DateOffset(months=12)
        d = self.df[(self.df["defaulted_gt_nmo"] == True) & (self.df["contract_cohort"] <= cutoff)]  # noqa: E712
        if d.empty:
            return pd.Series(dtype=float)
        value = d["lendable_asset_value"].fillna(0)
        amount = d["recovery_amount"].fillna(0)
        rec = np.where(amount > 0, amount, np.where(d["recovered"], value * 0.85, 0.0))
        g = pd.DataFrame(
            {
                "c": d["contract_cohort"],
                "rec": np.minimum(rec, value),
                "val": value,
                "n_rec": d["recovered"].astype(float),
            }
        ).groupby("c")
        sums = g[["rec", "val"]].sum()
        by_value = 1 - sums["rec"] / sums["val"].replace(0, np.nan)
        losses = by_value.fillna(1 - g["n_rec"].mean())
        return losses[g.size() >= self.gi.get("min_defaults_per_cohort", 10)]

    def recovery_basis(self):
        """Whether 'recovered' rests on repossession / insurance evidence or only on
        the asset being re-leased (no recovery columns in the tape)."""
        cols = ("asset_recovery_date", "recovery_date", "recovery_amount")
        has = any(c in self.df.columns and self.df[c].notna().any() for c in cols)
        return "repossession/insurance + re-leased" if has else "re-leased only"

    def loss_pctile_95(self):
        losses = self.cohort_losses()
        return float(losses.quantile(0.95)) if len(losses) else np.nan

    def loss_override(self):
        v = self.gi.get("loss_override")
        return None if v is None or pd.isna(v) else float(v)

    def loss_used(self):
        """Analyst-entered loss when given, else the 95th %ile cohort loss."""
        override = self.loss_override()
        return self.loss_pctile_95() if override is None else override

    def stressed_asset_loss(self):
        """(Loss used + loss adjustment) x stress (1.7x), capped at 100% - LTV
        Calculator v3 Assets row 32: MAX(0, (D8 + D9) * D31)."""
        loss = self.loss_used()
        if pd.isna(loss):
            return np.nan
        adj = self.gi.get("additional_loss_adj", 0.0) or 0.0
        return min(max(0.0, (loss + adj) * self.gi.get("asset_loss_stress", 1.7)), 1.0)

    def expected_resale_value(self):
        """LTV slides step 5: 1 - MAX(sector min, stressed loss), where the stressed
        loss already includes the loss adjustment. Sector minimum alone when history
        < 12 months or no loss is observable, unless the analyst entered a loss."""
        sector_min = self.gi.get("sector_min_loss", 0.15)
        loss = self.stressed_asset_loss()
        no_history = not self.has_12m_history() and self.loss_override() is None
        if no_history or pd.isna(loss):
            return 1 - sector_min
        return 1 - max(sector_min, loss)

    def expected_resale_value_after_fx(self):
        return self.expected_resale_value() / (1 + self.fx_deval())

    def mrr_multiplier_override(self):
        v = self.gi.get("mrr_multiplier_override")
        return None if v is None or pd.isna(v) else float(v)

    def mrr_multiplier(self):
        """Analyst-entered MRR multiplier (e.g. the LTV Calculator's typed-in
        Assets row 10), else the stressed-churn 3-year MRR multiple."""
        override = self.mrr_multiplier_override()
        return self.churn.multiplier_3y() if override is None else override

    def mrr_over_avg_cost(self):
        total_cost = self.df["cost_of_asset"].sum()
        if not total_cost:
            return np.nan
        return self.df["monthly_expected_payment"].sum() / total_cost

    def pct_value_recovered_company(self):
        recovered = self.df[self.df["recovered"]]
        denom = recovered["current_asset_value"].sum()
        return recovered["recovery_amount"].sum() / denom if denom else np.nan

    def pct_recovered_of_current_value_company(self):
        return self.pct_value_recovered_company() * self.pct_recovered()

    def pct_value_recovered_lendable(self):
        recovered = self.df[self.df["recovered"]]
        denom = recovered["lendable_asset_value"].sum()
        return recovered["recovery_amount"].sum() / denom if denom else np.nan

    def pct_recovered_of_current_value_lendable(self):
        return self.pct_value_recovered_lendable() * self.pct_recovered()

    def _open_df(self):
        return self.df[self.df["status_mapping"] == self.gi["open_label"]]

    def mrr(self):
        """MRR on all open contracts (unfiltered - workbook definition)."""
        return self._open_df()["monthly_expected_payment"].sum()

    def mrr_dslp30(self):
        """MRR on open contracts that are active & performing (days since last
        payment <= 30) - the Guide's collateral eligibility. n/a when no
        payment-date data is available."""
        open_df = self._open_df()
        if "days_since_last_payment" not in open_df.columns:
            return np.nan
        dslp = open_df["days_since_last_payment"]
        if not dslp.notna().any():
            return np.nan
        return open_df[dslp <= 30]["monthly_expected_payment"].sum()

    def monthly_mrr_over_cost(self):
        """MRR / cost of the distinct assets on contracts active at each of the last
        12 month-ends. A contract is active at a month-end if it started on or
        before it and is still open, or closed / ended after it."""
        df = self.df
        never = pd.Series(pd.NaT, index=df.index)
        end = df.get("closed_date", never).fillna(df.get("expected_end_date", never))
        is_open = df["status_mapping"] == self.gi["open_label"]
        rows = []
        for m in pd.date_range(end=self.gi["extraction_date"], periods=12, freq="ME"):
            active = df[(df["start_date"] <= m) & (is_open | (end > m))]
            cost = active.drop_duplicates("asset_id")["cost_of_asset"].sum()
            if cost:
                rows.append((m, active["monthly_expected_payment"].sum() / cost))
        return pd.DataFrame(rows, columns=["month_end", "mrr_over_cost"])

    def subscription_margin(self):
        """MRR / average asset cost (LTV slides step 10: "MRR last 12 months over
        average cost"; LTV Calculator: avg collections per month over average
        cost). Tapes carry no monthly payments, so collections = the 12-month
        average contracted MRR / cost x the collection rate on open contracts.
        An analyst-entered mrr_over_cost_override replaces it (e.g. a haircut MRR
        such as the LTV Calculator's Mottu 11.27% / 1.7)."""
        override = self.mrr_over_cost_override()
        if override is not None:
            return override
        monthly = self.monthly_mrr_over_cost()
        if monthly.empty:
            return np.nan
        rate = self.avg_collection_rate()
        return monthly["mrr_over_cost"].mean() * (1.0 if pd.isna(rate) else min(rate, 1.0))

    def mrr_over_cost_override(self):
        v = self.gi.get("mrr_over_cost_override")
        return None if v is None or pd.isna(v) else float(v)

    def mrr_multiplier_used(self):
        """Stressed churn MRR multiple capped at the max (600%); 0 with < 12 months
        of history (LTV slides)."""
        if not self.has_12m_history():
            return 0.0
        mult = self.mrr_multiplier()
        cap = self.gi.get("max_mrr_multiplier", 6.0)
        return cap if pd.isna(mult) else min(mult, cap)

    def subscription_support(self):
        """LTV slides step 11: MRR multiplier x MRR / average asset cost."""
        m = self.subscription_margin()
        if pd.isna(m):
            return np.nan
        return m * self.mrr_multiplier_used()

    # LTV Calculator v3 Inputs!AR29:AY32 - FX deval discount by macro FX risk
    # rating (flat across 12-60 month tenors).
    FX_DISCOUNT_BY_RATING = {"Green": 0.5, "Orange": 0.5, "Red": 0.25}

    def fx_tenor_m(self):
        """FX lookup tenor (months): the cost-weighted useful life, capped at 24
        months per the Guide ("95th %ile FX devaluation up to 24 months") unless
        fx_tenor_basis is "useful_life" (LTV Calculator v3: full life)."""
        life = self.avg_useful_life_m()
        if self.gi.get("fx_tenor_basis", "guide_24m") == "useful_life":
            return life
        return min(life, 24)

    def _fx_tenor_idx(self):
        from template_analysis import ltv_calculator as calc

        return calc.TENORS.index(calc.nearest_tenor_bucket(self.fx_tenor_m()))

    def fx_tenor_bucket(self):
        from template_analysis import ltv_calculator as calc

        return calc.TENORS[self._fx_tenor_idx()]

    def fx_build_up(self):
        """LTV Calculator FX build-up for fx_country over the FX tenor bucket:
        country 99th %ile deval x 1.2 (6-month figure as a floor), capped at the
        hedge rate when hedged, + basis slippage + roll risk (high; 0 for a term
        hedge). Before the FX discount. None without a country."""
        country = self.gi.get("fx_country")
        if not country:
            return None
        from template_analysis import ltv_calculator as calc

        idx, six = self._fx_tenor_idx(), calc.TENORS.index(6)
        hist = calc.FX_DEVAL_TABLE[country][idx]
        stressed = max(hist, calc.FX_DEVAL_TABLE[country][six]) * calc.FX_STRESS_FACTOR
        hedge = self.gi.get("fx_hedge_rate") or 0.0
        base = min(stressed, hedge) if hedge else stressed
        return base + calc.FX_SLIPPAGE[country] + self.roll_risk()

    def roll_risk(self):
        """Roll-risk adjustment (high) for this deal's own FX risk rating and tenor;
        0 for a term hedge or without a country."""
        if not self.gi.get("fx_country") or self.gi.get("fx_hedge_type", "Roll") == "Term":
            return 0.0
        from template_analysis import ltv_calculator as calc

        return calc.ROLL_RISK_HIGH[self.gi.get("fx_risk_rating", "Orange")][self._fx_tenor_idx()]

    # The LTV Calculator v3 Assets tab looks roll risk up from the Test column
    # ($D$5/$D$7: Red, 36m), so every deal column there carries 5%.
    SHEET_ROLL_RISK = 0.05

    def roll_risk_note(self):
        """Reconciliation note when this deal's roll risk differs from the 5% every
        LTV Calculator v3 Assets column inherits from its Test column."""
        if self._fx_entered() is not None or not self.gi.get("fx_country"):
            return None
        # A term hedge gives 0% roll risk in the sheet too (IF(..="Term",0%,...)).
        if self.gi.get("fx_hedge_type", "Roll") == "Term":
            return None
        rr = self.roll_risk()
        if abs(rr - self.SHEET_ROLL_RISK) < 1e-9:
            return None
        return (
            f"Roll risk {rr:.1%} uses this deal's own FX rating and tenor; the LTV "
            f"Calculator v3 Assets tab shows {self.SHEET_ROLL_RISK:.0%} for every deal "
            "because it looks up the Test column ($D$5/$D$7). Before the FX discount, "
            f"expect the FX deval to differ from the sheet by {rr - self.SHEET_ROLL_RISK:+.1%}."
        )

    def _fx_entered(self):
        pct = self.gi.get("fx_deval_pct")
        return None if pct is None or pd.isna(pct) else float(pct)

    def fx_discount(self):
        """FX deval discount (LTV Calculator v3 Assets row 14): analyst-entered
        fx_discount_pct (capped at 50%; applies to a typed-in FX deval too), else
        by macro FX risk rating - Green / Orange 50%, Red 25% - on the build-up
        only. A typed-in FX deval with no analyst discount is taken as final (0)."""
        v = self.gi.get("fx_discount_pct")
        if v is not None and not pd.isna(v):
            return min(max(float(v), 0.0), 0.5)
        if self._fx_entered() is not None:
            return 0.0
        return self.FX_DISCOUNT_BY_RATING.get(self.gi.get("fx_risk_rating", "Orange"), 0.5)

    def fx_discount_source(self):
        v = self.gi.get("fx_discount_pct")
        if v is not None and not pd.isna(v):
            return "analyst"
        return "none (FX deval entered)" if self._fx_entered() is not None else "by FX risk rating"

    def fx_deval(self):
        """FX devaluation used (Assets row 28): (entered fx_deval_pct, else the
        calculator build-up for fx_country) x (1 - FX discount). Neither -> no FX
        component (0.0)."""
        pct = self._fx_entered()
        if pct is None:
            pct = self.fx_build_up()
        if pct is None:
            return 0.0
        return pct * (1 - self.fx_discount())

    def ltv_no_fx(self):
        """Expected resale value x (1 + subscription support), before FX."""
        sub = self.subscription_support()
        return self.expected_resale_value() * (1 + (0.0 if pd.isna(sub) else sub))

    def ltv_uncapped(self):
        """LTV slides step 12: resale value after FX x (1 + subscription support)."""
        sub = self.subscription_support()
        return self.expected_resale_value_after_fx() * (1 + (0.0 if pd.isna(sub) else sub))

    def roll_risk_low(self):
        """Roll-risk adjustment (low end of the range); 0 for a term hedge."""
        if not self.gi.get("fx_country") or self.gi.get("fx_hedge_type", "Roll") == "Term":
            return 0.0
        from template_analysis import ltv_calculator as calc

        return calc.ROLL_RISK_LOW[self.gi.get("fx_risk_rating", "Orange")][self._fx_tenor_idx()]

    def fx_steps(self):
        """FX build-up step by step (LTV Calculator v3 Assets rows 18-29), for the
        FX Backup. None without a country (or when the FX deval is typed in)."""
        country = self.gi.get("fx_country")
        if not country or self._fx_entered() is not None:
            return None
        from template_analysis import ltv_calculator as calc

        idx, six = self._fx_tenor_idx(), calc.TENORS.index(6)
        hist = calc.FX_DEVAL_TABLE[country][idx]
        utilized = max(hist, calc.FX_DEVAL_TABLE[country][six])
        stressed = utilized * calc.FX_STRESS_FACTOR
        hedge = self.gi.get("fx_hedge_rate") or 0.0
        base = min(stressed, hedge) if hedge else stressed
        slip = calc.FX_SLIPPAGE[country]
        disc = self.fx_discount()
        high = base + slip + self.roll_risk()
        low = base + slip + self.roll_risk_low()
        return {
            "tenor_bucket": calc.TENORS[idx],
            "historical": hist,
            "utilized": utilized,
            "stress_factor": calc.FX_STRESS_FACTOR,
            "stressed": stressed,
            "base": base,
            "slippage": slip,
            "roll_risk_high": self.roll_risk(),
            "roll_risk_low": self.roll_risk_low(),
            "selected_high": high,
            "selected_low": low,
            "discount": disc,
            "adjusted_high": high * (1 - disc),
            "adjusted_low": low * (1 - disc),
            "curve_tenors": list(calc.TENORS),
            "curve_values": list(calc.FX_DEVAL_TABLE[country]),
        }

    def ltv_matrix(self):
        """Suggested-LTV matrix, LTV Calculator v3 Assets rows 40-47: FX High /
        No FX / FX Low x advance on asset value (no future cash flows) and LTV
        with future cash flows (x (1 + subscription support)). No cap, as in
        the LTV Calculator (the slides' 95% cap was dropped 2026-11-20)."""
        resale = self.expected_resale_value()
        sub = self.subscription_support()
        sub = 0.0 if pd.isna(sub) else sub
        steps = self.fx_steps()
        if steps is not None:
            fx_high, fx_low = steps["adjusted_high"], steps["adjusted_low"]
        else:  # typed-in deval or no FX: one scenario
            fx_high = fx_low = self.fx_deval()
        rows = []
        for label, fx in (("FX High", fx_high), ("No FX", 0.0), ("FX Low", fx_low)):
            advance = resale / (1 + fx)
            ltv = advance * (1 + sub)
            rows.append(
                {
                    "scenario": label,
                    "fx_deval": fx,
                    "advance_asset_value": advance,
                    "ltv_with_cash_flows": ltv,
                }
            )
        return rows

    def cohort_loss_rows(self):
        """Loss per cohort for the Credit Stress Backup chart."""
        losses = self.cohort_losses()
        return [
            {"cohort": pd.Timestamp(c).strftime("%Y-%m"), "loss": float(v)}
            for c, v in losses.items()
        ]

    def ltv_asset_value(self):
        """Calculated LTV. Uncapped, as in the LTV Calculator: the slides' 95%
        cap was dropped on 2026-11-20 (analyst decision)."""
        return self.ltv_uncapped()

    def ltv_proposed(self):
        """LTV Calculator "proposed LTV": analyst-set when given, else calculated."""
        v = self.gi.get("proposed_ltv")
        return self.ltv_asset_value() if v is None or pd.isna(v) else float(v)

    def asset_dslp30(self):
        """Guide Asset DSLP30: initial asset value of active Secured Assets that
        received no payment in the last 30 days / initial asset value of all active
        Secured Assets. n/a when no payment-date data is available. Active assets
        without a known payment date are treated as delinquent - conservative for
        the covenant (a partial-data figure must not flatter the borrower)."""
        if self.av is None:
            return np.nan
        active = self.av[self.av["is_active_asset"]]
        if active.empty:
            return np.nan
        denom = active["initial_asset_value"].sum()
        if not denom:
            return np.nan
        if not active["dslp_days"].notna().any():
            return np.nan
        num = active[(active["dslp_days"] > 30) | active["dslp_days"].isna()][
            "initial_asset_value"
        ].sum()
        return num / denom

    def receivables_value_180d(self):
        """Guide Receivables Coverage numerator: aggregate value of Secured
        Receivables = daily price x 180 days (monthly_expected_payment / 30 x 180
        = monthly payment x 6), over open performing (<= DSLP30) contracts."""
        open_df = self._open_df()
        if open_df.empty:
            return 0.0
        has_dslp = (
            "days_since_last_payment" in open_df.columns
            and open_df["days_since_last_payment"].notna().any()
        )
        if has_dslp:
            open_df = open_df[open_df["days_since_last_payment"] <= 30]
        return open_df["monthly_expected_payment"].sum() * 6

    def avg_monthly_churn(self):
        return self.churn.avg_churn()

    def avg_collection_rate(self):
        open_df = self._open_df()
        if "amount_expected_to_date" not in open_df.columns:
            return np.nan
        denom = open_df["amount_expected_to_date"].sum()
        return open_df["total_paid"].sum() / denom if denom else np.nan

    def as_dict(self):
        return {
            "avg_useful_life_m": self.avg_useful_life_m(),
            "n_defaulted_gt_3m": self.n_defaulted_gt_3m(),
            "n_defaulted_last_12m": self.n_defaulted_last_12m(),
            "pct_recovered": self.pct_recovered(),
            "pct_recovered_last_12m": self.pct_recovered_last_12m(),
            "loss_non_recoverability": self.loss_non_recoverability(),
            "loss_pctile_95": self.loss_pctile_95(),
            "recovery_basis": self.recovery_basis(),
            "n_open_with_close_date": (
                int(self.df["dq_open_with_close"].sum())
                if "dq_open_with_close" in self.df.columns
                else 0
            ),
            "loss_used": self.loss_used(),
            "loss_source": "analyst" if self.loss_override() is not None else "95th %ile cohorts",
            "stressed_asset_loss": self.stressed_asset_loss(),
            "expected_resale_value": self.expected_resale_value(),
            "expected_resale_value_after_fx": self.expected_resale_value_after_fx(),
            "mrr_multiplier_used": self.mrr_multiplier_used(),
            "mrr_multiplier": self.mrr_multiplier(),
            "mrr_multiplier_source": (
                "analyst" if self.mrr_multiplier_override() is not None else "churn 3y"
            ),
            "mrr_over_avg_cost": self.mrr_over_avg_cost(),
            "pct_value_recovered_company": self.pct_value_recovered_company(),
            "pct_recovered_of_current_value_company": self.pct_recovered_of_current_value_company(),
            "pct_value_recovered_lendable": self.pct_value_recovered_lendable(),
            "pct_recovered_of_current_value_lendable": (
                self.pct_recovered_of_current_value_lendable()
            ),
            "mrr": self.mrr(),
            "mrr_dslp30": self.mrr_dslp30(),
            "subscription_margin": self.subscription_margin(),
            "subscription_margin_source": (
                "analyst" if self.mrr_over_cost_override() is not None else "tape"
            ),
            "subscription_support": self.subscription_support(),
            "fx_deval_used": self.fx_deval(),
            "fx_build_up": self.fx_build_up(),
            "fx_discount": self.fx_discount(),
            "fx_discount_source": self.fx_discount_source(),
            "fx_tenor_bucket": self.fx_tenor_bucket(),
            "fx_tenor_basis": self.gi.get("fx_tenor_basis", "guide_24m"),
            "roll_risk": self.roll_risk(),
            "roll_risk_note": self.roll_risk_note(),
            "roll_risk_low": self.roll_risk_low(),
            "fx_steps": self.fx_steps(),
            "ltv_matrix": self.ltv_matrix(),
            "cohort_loss_rows": self.cohort_loss_rows(),
            "has_12m_history": self.has_12m_history(),
            "ltv_no_fx": self.ltv_no_fx(),
            "ltv_uncapped": self.ltv_uncapped(),
            "ltv_asset_value": self.ltv_asset_value(),
            "ltv_proposed": self.ltv_proposed(),
            "asset_type": self.gi.get("asset_type"),
            "sector_min_loss": self.gi.get("sector_min_loss", 0.15),
            "max_mrr_multiplier": self.gi.get("max_mrr_multiplier", 6.0),
            "asset_dslp30": self.asset_dslp30(),
            "receivables_value_180d": self.receivables_value_180d(),
            "avg_monthly_churn": self.avg_monthly_churn(),
            "avg_collection_rate": self.avg_collection_rate(),
            "pctile_95_churn": self.churn.pctile_95(),
            "stressed_churn": self.churn.stress_churn(),
            "multiplier_1y": self.churn.multiplier_1y(),
            "multiplier_2y": self.churn.multiplier_2y(),
            "multiplier_3y": self.churn.multiplier_3y(),
            "multiplier_total": self.churn.multiplier_total(),
        }
