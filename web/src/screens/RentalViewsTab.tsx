/** Rental "Views" tab: the monthly monitoring charts from the Tableau
 * "Asset Subscription Metrics Summary" dashboard that a snapshot tape can
 * reproduce. The series come from rental_analysis.monthly_views via
 * RentalResponse.views; nothing is computed here beyond averages for the
 * reference lines. */
import { useAppStore } from '../state/AppStore';
import { useState } from 'react';
import { Alert, Metric, Select, Table, type TableColumn } from '../components/ui';
import type { RentalPanelRow, RentalViews, RentalViewsMonth, RentalViewsRecovery } from '../api/engine';
import {
  ResponsiveContainer,
  ComposedChart,
  LineChart,
  Bar,
  Area,
  Line,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
  Legend,
  ReferenceLine,
} from 'recharts';

const pct = (n: number | null | undefined, digits = 1) =>
  n === null || n === undefined || Number.isNaN(n) ? '—' : `${(n * 100).toFixed(digits)}%`;
const fnum = (n: number | null | undefined, digits = 0) =>
  n === null || n === undefined || Number.isNaN(n)
    ? '—'
    : n.toLocaleString(undefined, { maximumFractionDigits: digits });
const month = (iso: string) => iso.slice(0, 7);
const mean = (xs: Array<number | null>) => {
  const v = xs.filter((x): x is number => x !== null && !Number.isNaN(x));
  return v.length ? v.reduce((a, b) => a + b, 0) / v.length : null;
};

const TICK = { fontSize: 11, fill: '#666' };
const MARGIN = { top: 8, right: 24, bottom: 8, left: 0 };

export function RentalViewsTab() {
  const { state } = useAppStore();
  const views = state.rentalResponse?.views;
  if (!views) {
    return <Alert tone="info">Run the analysis to load the monthly views (older results have none; run again).</Alert>;
  }
  if (views.months.length === 0) {
    return <Alert tone="info">No contracts with a start date, so there are no months to show.</Alert>;
  }
  return (
    <div>
      <ScopeNote views={views} />
      <div className="chart-grid">
        <AssetValueChart rows={views.months} />
        <UtilisationChart rows={views.months} />
        <ChurnChart rows={views.months} />
        <RecoveryChart rows={views.recovery} />
      </div>
      <div className="chart-grid">
        <FeaturesCard views={views} />
        <Dslp30Card views={views} />
      </div>
      <MonthsTable rows={views.months} />
      {views.panel?.length ? <CohortPanel rows={views.panel} /> : null}
    </div>
  );
}

const PANEL_METRICS = [
  ['active_assets', 'Active assets'],
  ['active_contracts', 'Active contracts'],
  ['ended_contracts', 'Contracts ended'],
  ['written_off_assets', 'Written-off assets'],
  ['active_customers', 'Active customers'],
  ['amount_collected', 'Amount collected'],
] as const;
type PanelMetric = (typeof PANEL_METRICS)[number][0];
type CohortRow = { cohort: string } & Record<string, number | null | string>;

/** Cohort x report-month triangle of the common panel every input format maps to. */
function CohortPanel({ rows }: { rows: RentalPanelRow[] }) {
  const [metric, setMetric] = useState<PanelMetric>('active_assets');
  const months = [...new Set(rows.map((r) => month(r.report_month)))].sort();
  const byCohort = new Map<string, CohortRow>();
  for (const r of rows) {
    const c = month(r.cohort_month);
    const row = byCohort.get(c) ?? { cohort: c };
    row[month(r.report_month)] = r[metric];
    byCohort.set(c, row);
  }
  const data = [...byCohort.values()].sort((a, b) => a.cohort.localeCompare(b.cohort));
  const cols: TableColumn<CohortRow>[] = [
    { key: 'cohort', header: 'Cohort', render: (r) => r.cohort },
    ...months.map((m) => ({
      key: m,
      header: m,
      align: 'right' as const,
      mono: true,
      render: (r: CohortRow) => fnum(r[m] as number | null | undefined),
    })),
  ];
  const blank = rows.every((r) => r[metric] === null);
  return (
    <div className="sd-card" style={{ marginTop: 16 }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 16 }}>
        <h2 className="sd-h2">Cohort × month panel</h2>
        <Select aria-label="Panel metric" value={metric} onChange={(e) => setMetric(e.target.value as PanelMetric)}>
          {PANEL_METRICS.map(([k, label]) => (
            <option key={k} value={k}>
              {label}
            </option>
          ))}
        </Select>
      </div>
      <p className="sd-muted" style={{ margin: '0 0 12px' }}>
        The common shape every input format maps to. Rows are start-month cohorts, columns are report months.
      </p>
      {blank ? (
        <Alert tone="info">
          {metric === 'amount_collected'
            ? 'A per-contract snapshot has no cash by month, so collections per month are not available.'
            : 'The tape has no customer id column, so active customers are not available.'}
        </Alert>
      ) : (
        <Table columns={cols} rows={data} />
      )}
    </div>
  );
}

function ScopeNote({ views }: { views: RentalViews }) {
  return (
    <div className="sd-card" style={{ marginTop: 16 }}>
      <h2 className="sd-h2">What these views are</h2>
      <p className="sd-muted" style={{ margin: 0 }}>
        The monthly series the Asset Subscription monitoring dashboard shows, rebuilt from this snapshot tape
        using contract dates and the straight-line asset depreciation from General Inputs. Asset value is the
        depreciated value at each month-end. An asset is active while it still carries value and has not been
        sold or insurance-settled; it is utilised when any contract on it was live on any day of the month.
        Churn is contracts that defaulted in the month over contracts active at the prior month-end. Recovery is
        by default month: an asset re-leased or with a recovery date counts as recovered.
      </p>
      <p className="sd-muted" style={{ margin: '12px 0 0' }}>
        Not reproducible from a snapshot (needs a payments-per-month file): {views.unavailable.join('; ')}.
      </p>
    </div>
  );
}

function AssetValueChart({ rows }: { rows: RentalViewsMonth[] }) {
  const data = rows.map((r) => ({
    month: month(r.report_month),
    value: r.total_current_asset_value_full,
    added: r.new_asset_value_full,
  }));
  return (
    <div className="sd-card">
      <h2 className="sd-h2">Current Asset Value</h2>
      <ResponsiveContainer width="100%" height={300}>
        <ComposedChart data={data} margin={MARGIN}>
          <CartesianGrid stroke="#e7ecee" vertical={false} />
          <XAxis dataKey="month" tick={TICK} />
          <YAxis tick={TICK} tickFormatter={(v: number) => fnum(v)} width={70} />
          <Tooltip formatter={(v) => (typeof v === 'number' ? fnum(v) : v)} />
          <Legend wrapperStyle={{ fontSize: 11, paddingTop: 16 }} />
          <Bar dataKey="added" fill="#B8BEC6" name="New asset value in month" />
          <Area dataKey="value" stroke="#155b54" fill="#155b54" fillOpacity={0.25} strokeWidth={2} name="Depreciated asset value" />
        </ComposedChart>
      </ResponsiveContainer>
    </div>
  );
}

function RateChart({
  title,
  data,
  color,
  name,
}: {
  title: string;
  data: Array<{ month: string; value: number | null }>;
  color: string;
  name: string;
}) {
  const avg = mean(data.map((d) => d.value));
  return (
    <div className="sd-card">
      <h2 className="sd-h2">{title}</h2>
      <ResponsiveContainer width="100%" height={300}>
        <LineChart data={data} margin={MARGIN}>
          <CartesianGrid stroke="#e7ecee" vertical={false} />
          <XAxis dataKey="month" tick={TICK} />
          <YAxis tick={TICK} tickFormatter={(v: number) => `${(v * 100).toFixed(0)}%`} />
          <Tooltip formatter={(v) => (typeof v === 'number' ? pct(v, 2) : v)} />
          <Line dataKey="value" stroke={color} strokeWidth={2.5} dot={{ r: 3 }} connectNulls name={name} />
          {avg !== null && (
            <ReferenceLine
              y={avg}
              stroke="#6B7280"
              strokeDasharray="4 4"
              label={{ value: `Avg ${pct(avg)}`, position: 'insideTopLeft', fill: '#6B7280', fontSize: 11 }}
            />
          )}
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

function UtilisationChart({ rows }: { rows: RentalViewsMonth[] }) {
  return (
    <RateChart
      title="Monthly Asset Utilisation Rate"
      data={rows.map((r) => ({ month: month(r.report_month), value: r.asset_utilization_rate_full }))}
      color="#155b54"
      name="Assets on contract / active assets"
    />
  );
}

function ChurnChart({ rows }: { rows: RentalViewsMonth[] }) {
  return (
    <RateChart
      title="Monthly Churn Rate"
      data={rows.map((r) => ({ month: month(r.report_month), value: r.churn_rate_full }))}
      color="#E8632A"
      name="Defaults / contracts active prior month"
    />
  );
}

function RecoveryChart({ rows }: { rows: RentalViewsRecovery[] }) {
  if (rows.length === 0) {
    return (
      <div className="sd-card">
        <h2 className="sd-h2">Recovery Rate by Default Month</h2>
        <Alert tone="info">No defaulted contracts in the tape.</Alert>
      </div>
    );
  }
  const data = rows.map((r) => ({
    month: month(r.report_month),
    cutoff: r.recovery_rate_3m_full,
    ever: r.recovery_rate_ever_full,
  }));
  const avg = mean(data.map((d) => d.ever));
  return (
    <div className="sd-card">
      <h2 className="sd-h2">Recovery Rate (3mo cutoff and all-time)</h2>
      <ResponsiveContainer width="100%" height={300}>
        <LineChart data={data} margin={MARGIN}>
          <CartesianGrid stroke="#e7ecee" vertical={false} />
          <XAxis dataKey="month" tick={TICK} />
          <YAxis tick={TICK} tickFormatter={(v: number) => `${(v * 100).toFixed(0)}%`} />
          <Tooltip formatter={(v) => (typeof v === 'number' ? pct(v, 2) : v)} />
          <Legend wrapperStyle={{ fontSize: 11, paddingTop: 16 }} />
          <Line dataKey="cutoff" stroke="#1f77b4" strokeWidth={2.5} dot={{ r: 3 }} connectNulls name="Recovered within 3 months" />
          <Line dataKey="ever" stroke="#155b54" strokeWidth={2} strokeDasharray="6 3" dot={{ r: 3 }} connectNulls name="Recovered to date" />
          {avg !== null && (
            <ReferenceLine
              y={avg}
              stroke="#6B7280"
              strokeDasharray="4 4"
              label={{ value: `Avg ${pct(avg)}`, position: 'insideTopLeft', fill: '#6B7280', fontSize: 11 }}
            />
          )}
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

function FeaturesCard({ views }: { views: RentalViews }) {
  const f = views.features;
  return (
    <div className="sd-card">
      <h2 className="sd-h2">Product Features (contracts started in the last 6 months)</h2>
      {f.n_contracts === 0 ? (
        <Alert tone="info">No contracts started in the last 6 months before the extraction date.</Alert>
      ) : (
        <div className="sd-grid sd-grid--metrics">
          <Metric label="Contracts" value={fnum(f.n_contracts)} />
          <Metric label="New assets" value={fnum(f.n_new_assets)} />
          <Metric label="Down payment %" value={pct(f.downpayment_pct)} hint="Avg down payment over avg asset cost" />
          <Metric label="Avg. down payment" value={fnum(f.avg_downpayment)} />
          <Metric label="Avg. asset cost" value={fnum(f.avg_asset_cost)} hint="First lease of assets new in the window" />
          <Metric label="Avg. contract value" value={fnum(f.avg_contract_value)} />
          <Metric label="Avg. monthly payment" value={fnum(f.avg_monthly_payment)} />
        </div>
      )}
    </div>
  );
}

function Dslp30Card({ views }: { views: RentalViews }) {
  const d = views.dslp30;
  return (
    <div className="sd-card">
      <h2 className="sd-h2">% Asset Value DSLP30+ (at extraction)</h2>
      {!d.available ? (
        <Alert tone="info">
          Needs a last payment date on open contracts. Map one in the column mapping to see the share of active
          asset value with no payment in the last 30 days.
        </Alert>
      ) : (
        <div className="sd-grid sd-grid--metrics">
          <Metric label="DSLP30+ share" value={pct(d.pct)} hint="Active asset value with no payment in 30+ days" />
          <Metric label="DSLP30+ value" value={fnum(d.value)} />
          <Metric label="Active asset value" value={fnum(d.total)} />
          {d.n_assets_unknown ? (
            <Metric label="Assets with unknown DSLP" value={fnum(d.n_assets_unknown)} hint="Counted in the total, not in DSLP30+" />
          ) : null}
        </div>
      )}
    </div>
  );
}

function MonthsTable({ rows }: { rows: RentalViewsMonth[] }) {
  const cols: TableColumn<RentalViewsMonth>[] = [
    { key: 'report_month', header: 'Month', render: (r) => month(r.report_month) },
    { key: 'new_asset_count_full', header: 'New assets', align: 'right', mono: true, render: (r) => fnum(r.new_asset_count_full) },
    { key: 'monthly_asset_base_full', header: 'Asset base', align: 'right', mono: true, render: (r) => fnum(r.monthly_asset_base_full) },
    { key: 'total_active_assets_full', header: 'Active assets', align: 'right', mono: true, render: (r) => fnum(r.total_active_assets_full) },
    { key: 'assets_on_active_contract_full', header: 'On contract', align: 'right', mono: true, render: (r) => fnum(r.assets_on_active_contract_full) },
    { key: 'active_contracts_sc', header: 'Active contracts', align: 'right', mono: true, render: (r) => fnum(r.active_contracts_sc) },
    { key: 'asset_utilization_rate_full', header: 'Utilisation', align: 'right', mono: true, render: (r) => pct(r.asset_utilization_rate_full) },
    { key: 'total_current_asset_value_full', header: 'Asset value', align: 'right', mono: true, render: (r) => fnum(r.total_current_asset_value_full) },
    { key: 'contracts_active_month_prior_full', header: 'Active prior month', align: 'right', mono: true, render: (r) => fnum(r.contracts_active_month_prior_full) },
    { key: 'contracts_defaulted_in_month_full', header: 'Defaulted', align: 'right', mono: true, render: (r) => fnum(r.contracts_defaulted_in_month_full) },
    { key: 'churn_rate_full', header: 'Churn', align: 'right', mono: true, render: (r) => pct(r.churn_rate_full, 2) },
  ];
  return (
    <div className="sd-card" style={{ marginTop: 16 }}>
      <h2 className="sd-h2">Monthly series</h2>
      <Table columns={cols} rows={rows} />
    </div>
  );
}
