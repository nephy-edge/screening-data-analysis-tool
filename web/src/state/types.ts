export type ModelKey = 'lending' | 'rental' | 'revolving';

export interface MappingField {
  key: string;
  label: string;
  required: boolean;
  description: string;
}

export interface ColumnMapping {
  fieldKey: string;
  sourceColumn: string | null;
}

export interface GeneralInputs {
  extractionDate: string;
  daysAfterTerm: number;
  minLoansPerCohort: number;
  currency: string;
  /** Lending only: convert each row to USD at the extraction date ('as_of') or its Disbursement Date ('row'). */
  fxBasis?: 'as_of' | 'row';
  /** "YYYY-MM" or '' - limits the LTV Calculator's interest and 95th %ile loss to these cohorts (lending only). */
  ltvCohortFrom?: string;
  ltvCohortTo?: string;
  /** Rental only: client status value -> Lendable status (Open / Closed / Paid-off). */
  statusMap?: Record<string, string>;
  /** Rental only: analyst asset loss for the LTV (0-1); null/undefined = 95th %ile cohort loss. */
  rentalLossOverride?: number | null;
  /** Rental only: min defaulted contracts for a cohort to feed the 95th %ile LTV loss (default 10). */
  rentalMinDefaults?: number;
  /** Rental only: LTV asset type / FX / proposed LTV inputs (LTV Calculator). */
  rentalLtv?: RentalLtvInputs;
  /** Rental only: depreciation life - 'first_lease' (template) or 'useful_life'. */
  rentalDepreciationBasis?: 'first_lease' | 'useful_life';
  /** Rental only: useful life of the asset in years (default 3). */
  rentalUsefulLifeYears?: number;
  /** Rental only: swap back day/month on dates Excel read month-first (Data Checks). */
  rentalFixSwappedDates?: boolean;
  /** Rental only: UE Model template costs. */
  rentalUe?: RentalUeInputs;
  /** Revolving only - null/undefined until the server defaults load (see
   * getRevolvingDefaults); names match web_api's RevolvingGeneralInputsBody. */
  revolving?: RevolvingGeneralInputs | null;
}

/** UE Model template inputs. Variable costs are % of asset cost over the life;
 * finance / facility fee / hedge are % p.a. Names match RentalGeneralInputsBody. */
export interface RentalUeInputs {
  upfrontCostPct: number;
  ongoingCostPct: number;
  endCostPct: number;
  fundingCostPct: number;
  facilityFeePct: number;
  hedgeCostPct: number;
}

/** Same defaults as the backend (the Lending UE Model's). */
export const RENTAL_UE_DEFAULTS: RentalUeInputs = {
  upfrontCostPct: 0.01,
  ongoingCostPct: 0.02,
  endCostPct: 0,
  fundingCostPct: 0.13,
  facilityFeePct: 0.02,
  hedgeCostPct: 0.03,
};

export interface RentalLtvInputs {
  /** LTV Calculator asset type; null = 15% sector minimum, 6x max MRR. */
  assetType: string | null;
  /** Typed-in FX devaluation (0-1); null = build up from fxCountry. */
  fxDevalPct: number | null;
  fxCountry: string | null;
  fxRiskRating: string;
  fxHedgeRate: number;
  fxHedgeType: string;
  /** Analyst-set LTV (0-1); null = calculated. */
  proposedLtv: number | null;
  /** FX discount (0-0.5); null = by risk rating (Green/Orange 50%, Red 25%). */
  fxDiscountPct?: number | null;
  /** 'guide_24m' (useful life capped at 24m) or 'useful_life' (full life). */
  fxTenorBasis?: 'guide_24m' | 'useful_life';
  /** Analyst MRR / asset cost (0-1); null = from tape. */
  mrrOverCostOverride?: number | null;
  /** Analyst MRR multiplier before the asset-type cap; null = churn 3y multiple. */
  mrrMultiplierOverride?: number | null;
}

export interface RevolvingGeneralInputs {
  /** "YYYY-MM" or '' / null = the last month in the data. */
  asOfMonth: string | null;
  lgd: number;
  /** A window name from config.toml [revolving_defaults.roll_rate_windows]. */
  rollRateWindow: string;
  ratioWindowMonths: number;
  writeoffWindowMonths: number;
  minOutstandingInSample: number;
  /** In sample also needs at least this share (0-1) of the book's peak outstanding. */
  minOutstandingPctOfPeak: number;
  /** Trailing months for the LTV / UE interest yield and the average term. */
  ltvWindowMonths: number;
  stressPercentile: number;
  denominatorLagMonths: number;
  laggedBlendWeight: number;
  lossRateBasis: 'Naive' | 'Blended' | 'Lagged';
  lgdBasis: 'Input' | 'Recoveries';
  costOfFundsPct: number;
  opexPct: number;
  advanceHaircut: number;
  backtestMinHistoryMonths: number;
  earlyWarningLookbackMonths: number;
  earlyWarningThreshold: number;
  scenarios: RevolvingScenario[];
  covenants: RevolvingCovenant[];
}

export interface RevolvingScenario {
  name: string;
  rollRateMultiplier: number;
  lgdMultiplier: number;
}

export interface RevolvingCovenant {
  /** A metric key from scripts/revolving_analysis/metrics.py (or coverage_perf / coverage_total / net_yield_annual). */
  metric: string;
  operator: '<=' | '>=';
  limit: number;
}

export interface AnalysisResult {
  rows: number;
  cohorts: number;
  lossRate: number;
  ltv: number;
  status: 'idle' | 'running' | 'done';
}
