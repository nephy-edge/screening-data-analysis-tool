import { useState, type ReactNode } from 'react';
import { Alert, Button, Input, Metric, Select, Table, type TableColumn } from '../components/ui';
import type { UeModelAssumptions, UeSegmentInputs } from '../api/engine';
import { sumAggregates, ueModelMetrics, type UeAggregates } from '../lib/ueModel';
import { useAppStore } from '../state/AppStore';

type Costs = UeSegmentInputs['countries'][string];
const COST_KEYS: Array<[keyof Costs, string]> = [
  ['upfrontCostPct', 'Upfront (% matured GBV)'],
  ['ongoingCostPct', 'Ongoing (% matured GBV)'],
  ['financingCostPct', 'Financing (% p.a.)'],
  ['facilityFeePct', 'Facility fee (% p.a.)'],
  ['hedgeCostPct', 'Hedge (% p.a.)'],
];

// `+ 0` turns -0 into 0, so a float-noise -1e-16 loss shows 0.00%, not -0.00%.
const fmtPct = (v: number | null | undefined, dp = 1) =>
  v == null || !Number.isFinite(v) ? 'n/a' : `${(Number((v * 100).toFixed(dp)) + 0).toFixed(dp)}%`;
// Same green / red as the UE Model's IRR cards.
const irrColor = (v: number | null) => (v == null ? undefined : v < 0 ? '#d62728' : '#2ca02c');

interface Row {
  seg: UeAggregates & { country: string; product: string; principalOutstanding?: number | null };
  small: boolean;
  lossPct: number | null;
  outstanding: number | null;
  gross: number | null;
  net: number | null;
}

/** UE > By Country & Product: the UE Model run for every Country x Product
 * group, each with its own country's cost inputs (same maths: lib/ueModel). */
export function UeBySegmentTab({
  onOpenUeModel,
  renderChart,
}: {
  onOpenUeModel: () => void;
  /** The Cohorts tab's chart picker, plotting `rows` against `xCol`. */
  renderChart: (rows: Array<Record<string, unknown>>) => ReactNode;
}) {
  const { state, dispatch, analyse } = useAppStore();
  const [countryShown, setCountryShown] = useState('');
  const response = state.analysisResponse;
  const segments = response?.ueBySegment ?? [];
  const d = response?.ueModel?.costDefaults ?? { upfront_cost_pct: 1, ongoing_cost_pct: 2, financing_cost_pct: 13, facility_fee_pct: 2, hedge_cost_pct: 3 };
  const defaults: Costs = {
    upfrontCostPct: d.upfront_cost_pct / 100,
    ongoingCostPct: d.ongoing_cost_pct / 100,
    financingCostPct: d.financing_cost_pct / 100,
    facilityFeePct: d.facility_fee_pct / 100,
    hedgeCostPct: d.hedge_cost_pct / 100,
  };
  const countries = [...new Set(segments.map((s) => s.country))];
  const saved = state.ueSegmentInputs;
  const inputs: UeSegmentInputs = {
    countries: Object.fromEntries(countries.map((c) => [c, saved?.countries[c] ?? defaults])),
    lossChoice: saved?.lossChoice ?? 'Actual',
    lossInputPct: saved?.lossInputPct ?? null,
    minMatured: saved?.minMatured ?? 50,
  };
  const set = (patch: Partial<UeSegmentInputs>) => dispatch({ type: 'setUeSegmentInputs', inputs: { ...inputs, ...patch } });
  const setCost = (country: string, key: keyof Costs, v: number) =>
    set({ countries: { ...inputs.countries, [country]: { ...inputs.countries[country], [key]: v } } });

  if (!response) return <Alert tone="info">Run analysis to see the UE by country and product.</Alert>;
  if (segments.length === 0) {
    const clear = () => {
      dispatch({ type: 'setSegmentFilter', filter: {} });
      void analyse(state.dedupeActive, undefined, {});
    };
    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
        <Alert tone="info">
          Only one country and product is selected, so there is nothing to split. Its IRR is on the UE Model sub-tab;
          widen the filter to compare countries or products here.
        </Alert>
        <div className="sd-actions">
          <Button onClick={onOpenUeModel}>Open UE Model</Button>
          <Button variant="secondary" onClick={clear}>Clear filter</Button>
        </div>
      </div>
    );
  }

  const toRow = (seg: Row['seg'], costs: Costs): Row => {
    const m = ueModelMetrics(seg, {
      ...costs,
      lossChoice: inputs.lossChoice,
      lossInputPct: inputs.lossInputPct,
    } as UeModelAssumptions);
    const small = seg.nMatured < inputs.minMatured;
    return {
      seg,
      small,
      lossPct: m.lossesPctOfGbv,
      outstanding: seg.principalOutstanding ?? null,
      gross: small ? null : m.grossIrr,
      net: small ? null : m.netIrr,
    };
  };
  const rows = segments.map((seg) => toRow(seg, inputs.countries[seg.country]));
  // The country picker filters the table, the cards above it and the chart.
  const shown = countryShown && countries.includes(countryShown) ? rows.filter((r) => r.seg.country === countryShown) : rows;
  const products = shown;
  const ranked = products.filter((r) => r.net != null).sort((a, b) => b.net! - a.net!);
  const best = ranked[0];
  const worst = ranked[ranked.length - 1];
  const label = (r?: Row) => (r ? `${r.seg.country} · ${r.seg.product}` : '');

  const inputCols: TableColumn<string>[] = [
    { key: 'country', header: 'Country', render: (c) => <strong>{c}</strong> },
    ...COST_KEYS.map(([key, header]) => ({
      key,
      header,
      render: (c: string) => (
        <Input
          type="number"
          min={0}
          step={0.1}
          aria-label={`${c} ${header}`}
          value={inputs.countries[c][key] * 100}
          onChange={(e) => setCost(c, key, Math.max(0, Number(e.target.value) || 0) / 100)}
        />
      ),
    })),
    {
      key: 'cof',
      header: 'Cost of Finance (% p.a.)',
      align: 'right',
      render: (c) => {
        const k = inputs.countries[c];
        return <span className="sd-mono">{fmtPct(k.financingCostPct + k.facilityFeePct + k.hedgeCostPct)}</span>;
      },
    },
  ];

  const dim = (r: Row, node: ReactNode) => <span className={r.small ? 'sd-muted' : undefined}>{node}</span>;
  const irrCell = (r: Row, v: number | null) =>
    r.small ? <span className="sd-muted">—</span> : <span className="sd-mono" style={{ color: irrColor(v) }}>{fmtPct(v)}</span>;
  const resultCols: TableColumn<Row>[] = [
    { key: 'country', header: 'Country', render: (r) => dim(r, r.seg.country), sortValue: (r) => r.seg.country },
    {
      key: 'product',
      header: 'Product',
      render: (r) =>
        dim(r, <>{r.seg.product}{r.small && r.seg.country !== 'Total' ? ' · too few matured loans' : ''}</>),
      sortValue: (r) => r.seg.product,
    },
    { key: 'loans', header: 'Loans', align: 'right', render: (r) => dim(r, r.seg.nTotal.toLocaleString()), sortValue: (r) => r.seg.nTotal },
    { key: 'matured', header: 'Matured', align: 'right', render: (r) => dim(r, r.seg.nMatured.toLocaleString()), sortValue: (r) => r.seg.nMatured },
    { key: 'loss', header: 'Loss %', align: 'right', render: (r) => dim(r, fmtPct(r.lossPct, 2)), sortValue: (r) => r.lossPct },
    { key: 'outstanding', header: 'Principal outstanding', align: 'right', render: (r) => dim(r, <span className="sd-mono">{r.outstanding == null ? 'n/a' : Math.round(r.outstanding).toLocaleString()}</span>), sortValue: (r) => r.outstanding },
    { key: 'gross', header: 'Gross IRR', align: 'right', render: (r) => irrCell(r, r.gross), sortValue: (r) => r.gross },
    { key: 'net', header: 'Net IRR', align: 'right', render: (r) => irrCell(r, r.net), sortValue: (r) => r.net },
  ];

  // One Total for the rows shown: their loans added up, each cost weighted
  // by the rows' matured principal (the base it is charged on) - as the
  // export's 'UE - Total' tab does.
  const weight = shown.reduce((a, r) => a + (r.seg.maturedPrincipal ?? 0), 0);
  const totalCosts = Object.fromEntries(
    COST_KEYS.map(([k]) => [
      k,
      weight ? shown.reduce((a, r) => a + inputs.countries[r.seg.country][k] * (r.seg.maturedPrincipal ?? 0), 0) / weight : 0,
    ]),
  ) as Costs;
  const totalSegs = segments.filter((g) => shown.some((r) => r.seg === g));
  const total = toRow(
    {
      ...sumAggregates(totalSegs),
      principalOutstanding: totalSegs.reduce((a, g) => a + (g.principalOutstanding ?? 0), 0),
      country: 'Total',
      product: countryShown ? `All ${countryShown} products` : 'All products',
    },
    totalCosts,
  );

  // Chart rows: one point per product. Groups below the minimum have no IRR,
  // so they drop out of the IRR metrics.
  const chartRows = shown
    .map((r) => ({
      Country: r.seg.country,
      // Country-prefixed unless one country is picked: product names repeat
      // across countries, and the chart sums points that share an X value.
      Product: countryShown ? r.seg.product : `${r.seg.country} · ${r.seg.product}`,
      Loans: r.seg.nTotal,
      'Matured loans': r.seg.nMatured,
      'Loss %': r.lossPct,
      'Principal outstanding': r.outstanding,
      'Gross IRR': r.gross,
      'Net IRR': r.net,
    }));

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div className="sd-card">
        <h2 className="sd-h2" style={{ marginTop: 0 }}>UE by Country &amp; Product</h2>
        <span className="sd-muted" style={{ display: 'inline-block', background: '#f5d90a', color: '#16312E', padding: '2px 8px', borderRadius: 4, fontSize: '.8rem', fontWeight: 600 }}>
          Manual inputs (not in a loan tape)
        </span>
        <p className="sd-muted" style={{ marginTop: 8 }}>
          The UE Model run separately for every country and product. Each country&apos;s products use that
          country&apos;s costs: cost % against matured-loan GBV, financing % per annum; 0 if not applicable.
        </p>
        <div style={{ marginTop: 12 }}>
          <Table columns={inputCols} rows={countries} />
        </div>
        <div className="sd-actions" style={{ marginTop: 12, alignItems: 'flex-end' }}>
          <Button
            variant="secondary"
            onClick={() => set({ countries: Object.fromEntries(countries.map((c) => [c, inputs.countries[countries[0]]])) })}
          >
            Copy {countries[0]} to all countries
          </Button>
          <label className="sd-field">
            <span className="sd-muted">Loss rate used</span>
            <Select value={inputs.lossChoice} onChange={(e) => set({ lossChoice: e.target.value as UeSegmentInputs['lossChoice'] })}>
              <option value="Actual">Actual Loss Rate</option>
              <option value="Proxy">Proxy Loss Rate (1-PvD)</option>
              <option value="Input">Input</option>
            </Select>
          </label>
          {inputs.lossChoice === 'Input' && (
            <label className="sd-field">
              <span className="sd-muted">Loss rate (%)</span>
              <Input type="number" min={0} step={0.1} value={inputs.lossInputPct ?? 0} onChange={(e) => set({ lossInputPct: Math.max(0, Number(e.target.value) || 0) })} />
            </label>
          )}
          <label className="sd-field">
            <span className="sd-muted">Min matured loans per group</span>
            <Input type="number" min={0} step={1} value={inputs.minMatured} onChange={(e) => set({ minMatured: Math.max(0, Math.round(Number(e.target.value) || 0)) })} />
          </label>
        </div>
      </div>

      <div className="sd-grid sd-grid--metrics">
        <Metric label="Groups" value={products.length.toLocaleString()} hint="Country x product combinations shown (follows the country picker)." />
        <Metric label="Above minimum" value={products.filter((r) => !r.small).length.toLocaleString()} hint="Groups with at least the minimum matured loans; the rest show — for IRR." />
        <Metric label="Best net IRR" value={fmtPct(best?.net ?? null)} hint={label(best)} />
        <Metric label="Worst net IRR" value={fmtPct(worst?.net ?? null)} hint={label(worst)} />
      </div>

      <div className="sd-card">
        <div className="sd-actions" style={{ justifyContent: 'space-between' }}>
          <h2 className="sd-h2" style={{ margin: 0 }}>Results</h2>
          <label className="sd-field">
            <span className="sd-muted">Country</span>
            <Select aria-label="Country shown" value={countryShown} onChange={(e) => setCountryShown(e.target.value)}>
              <option value="">All countries</option>
              {countries.map((c) => (
                <option key={c} value={c}>{c}</option>
              ))}
            </Select>
          </label>
        </div>
        <p className="sd-muted" style={{ marginTop: 12 }}>
          Click a column header to sort (again to reverse, a third time to restore the order). The country picker
          filters this table and the chart below. The Total row adds up the rows shown, with each cost weighted by
          matured principal, and stays at the bottom when sorting. Export (Excel) adds these as formula tabs: UE Inputs by Country,
          UE by Country-Product and one UE tab per country.
        </p>
        <div style={{ marginTop: 12 }}>
          <Table columns={resultCols} rows={shown} footer={[total]} />
        </div>
        <ul className="sd-muted" style={{ marginTop: 12, marginBottom: 0, paddingLeft: 16 }}>
          <li><strong>0.00% loss:</strong> no matured loan in the group defaulted. On this tape a completed loan always shows paid = owed, so losses come only from matured loans that were not paid in full.</li>
          <li><strong>n/a:</strong> the group has no matured loans yet, so there is no loss rate to work out. Its principal outstanding is still shown.</li>
          <li><strong>—:</strong> fewer matured loans than the minimum ({inputs.minMatured}), so the IRR is hidden as too unreliable. Lower the minimum to see it.</li>
        </ul>
      </div>

      {chartRows.length > 0 && renderChart(chartRows)}
    </div>
  );
}
