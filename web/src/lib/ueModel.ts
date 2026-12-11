import type { UeModelAssumptions, UeModelInputs } from '../api/engine';

/** The UE Model's inputs as served (whole book or one Country x Product group). */
export type UeAggregates = Omit<UeModelInputs, 'costDefaults'>;

/** Several groups' aggregates added up into one (the By Country & Product
 * Total): sums, with each ratio rebuilt from the sums - the same figures
 * _ue_model_payload would give for the combined loans. */
export function sumAggregates(rows: Array<UeAggregates & { totalDue?: number | null; totalPaid?: number | null }>): UeAggregates {
  const tot = (f: (r: (typeof rows)[number]) => number | null | undefined) => rows.reduce((a, r) => a + (f(r) ?? 0), 0);
  const div = (a: number, b: number) => (b ? a / b : null);
  const principal = tot((r) => r.principal);
  const revenue = tot((r) => r.revenue);
  const originationIncome = tot((r) => r.originationIncome);
  const maturedPrincipal = tot((r) => r.maturedPrincipal);
  const maturedOwed = tot((r) => r.maturedOwed);
  const maturedPaid = tot((r) => r.maturedPaid);
  const totalDue = rows.every((r) => r.totalDue != null) ? tot((r) => r.totalDue) : null;
  return {
    averageInterestPct: div(revenue, principal),
    averageFeePct: div(originationIncome, principal),
    averageExpectedTerm: div(tot((r) => (r.averageExpectedTerm ?? 0) * (r.principal ?? 0)), principal),
    lossRateProxy: totalDue ? 1 - tot((r) => r.totalPaid) / totalDue : null,
    principal,
    revenue,
    originationIncome,
    actualLossRate: div(maturedOwed - maturedPaid, maturedOwed),
    maturedPrincipal,
    maturedRevenue: tot((r) => r.maturedRevenue),
    maturedOriginationIncome: tot((r) => r.maturedOriginationIncome),
    maturedOwed,
    maturedPaid,
    maturedTermM: div(tot((r) => (r.maturedTermM ?? 0) * (r.maturedPrincipal ?? 0)), maturedPrincipal),
    nMatured: tot((r) => r.nMatured),
    nTotal: tot((r) => r.nTotal),
    maturedGbvPct: div(maturedPrincipal, principal),
  };
}

/** Newton-Raphson IRR; web_api/core.py's _irr is a 1:1 port of this. */
export function irr(cashflows: number[]): number | null {
  if (cashflows.length === 0) return null;
  let rate = 0.1;
  for (let iter = 0; iter < 200; iter++) {
    let f = 0;
    let fd = 0;
    for (let i = 0; i < cashflows.length; i++) {
      const denom = Math.pow(1 + rate, i);
      f += cashflows[i] / denom;
      fd -= (i * cashflows[i]) / Math.pow(1 + rate, i + 1);
    }
    if (Math.abs(f) < 1e-9) return rate;
    if (!isFinite(fd) || fd === 0) return null;
    rate = rate - f / fd;
    if (!isFinite(rate)) return null;
  }
  return null;
}

/** Every derived UE Model figure from the matured-loan aggregates and the
 * manual assumptions - ports app.py's _render_ue_model_ai_tab arithmetic one
 * for one (web_api/core.py's _ue_model_metrics mirrors it for the export). */
export function ueModelMetrics(m: UeAggregates, inputs: UeModelAssumptions) {
  const { upfrontCostPct, ongoingCostPct, financingCostPct, facilityFeePct, hedgeCostPct, lossChoice } = inputs;
  const lossInput = inputs.lossInputPct ?? (m.actualLossRate ?? 0) * 100;
  const lossRate =
    lossChoice === 'Actual' ? m.actualLossRate
    : lossChoice === 'Proxy' ? m.lossRateProxy
    : lossInput / 100;

  const principal = m.principal;
  const maturedOwed = m.maturedOwed;
  const maturedPrincipal = m.maturedPrincipal;

  const lossesDollar =
    lossRate != null && typeof maturedOwed === 'number' && Number.isFinite(maturedOwed)
      ? lossRate * maturedOwed
      : null;
  const lossesPctOfGbv =
    lossesDollar != null && principal != null && principal ? lossesDollar / principal : null;

  const termM = m.averageExpectedTerm != null ? m.averageExpectedTerm / 30.4375 : null;
  const impliedInterest =
    m.averageInterestPct != null && termM ? (m.averageInterestPct / termM) * 12 * 2 : null;
  const impliedMonthly = impliedInterest != null ? impliedInterest / 12 : null;

  const nMatured = m.nMatured;
  const maturedTermM = m.maturedTermM;
  const avgPrincipalMatured = nMatured ? (maturedPrincipal ?? 0) / nMatured : null;
  const avgFeeMatured = nMatured ? (m.maturedOriginationIncome ?? 0) / nMatured : null;
  const avgGbvMatured = nMatured && maturedOwed != null ? maturedOwed / nMatured : null;
  const nPeriods =
    typeof maturedTermM === 'number' && Number.isFinite(maturedTermM) && maturedTermM > 0
      ? Math.round(maturedTermM) + 3
      : null;

  let grossIrr: number | null = null;
  if (
    nPeriods != null &&
    avgPrincipalMatured != null &&
    Number.isFinite(avgPrincipalMatured) &&
    avgGbvMatured != null &&
    Number.isFinite(avgGbvMatured) &&
    lossRate != null &&
    maturedOwed != null
  ) {
    const cf0 = -avgPrincipalMatured + avgFeeMatured! - upfrontCostPct * avgPrincipalMatured;
    const monthlyCf =
      (avgGbvMatured / nPeriods) * (1 - lossRate) -
      (ongoingCostPct * avgPrincipalMatured) / nPeriods;
    const cashflows = [cf0, ...Array<number>(nPeriods).fill(monthlyCf)];
    const monthlyIrr = irr(cashflows);
    if (monthlyIrr != null) grossIrr = Math.pow(1 + monthlyIrr, 12) - 1;
  }

  const costOfFinancePct = financingCostPct + facilityFeePct + hedgeCostPct;
  const netIrr = grossIrr != null ? grossIrr - costOfFinancePct : null;

  const variableCostsPct = upfrontCostPct + ongoingCostPct;
  const costOfFinanceOverTerm =
    typeof maturedTermM === 'number' && Number.isFinite(maturedTermM)
      ? costOfFinancePct * (maturedTermM / 12)
      : null;

  const incomeNetLosses =
    typeof m.maturedRevenue === 'number' && typeof m.maturedOriginationIncome === 'number' && lossesDollar != null
      ? m.maturedRevenue + m.maturedOriginationIncome - lossesDollar
      : null;
  const incomeNetLossesMargin =
    incomeNetLosses != null && maturedPrincipal != null && maturedPrincipal
      ? incomeNetLosses / maturedPrincipal
      : null;
  const variableCostsDollar = maturedPrincipal != null ? variableCostsPct * maturedPrincipal : null;
  const productContribution =
    incomeNetLosses != null && variableCostsDollar != null ? incomeNetLosses - variableCostsDollar : null;
  const productMargin =
    productContribution != null && maturedPrincipal != null && maturedPrincipal
      ? productContribution / maturedPrincipal
      : null;

  return {
    lossInput,
    lossesPctOfGbv,
    termM,
    impliedInterest,
    impliedMonthly,
    grossIrr,
    netIrr,
    costOfFinancePct,
    variableCostsPct,
    costOfFinanceOverTerm,
    incomeNetLossesMargin,
    productMargin,
  };
}
