import { useMemo, useState } from 'react';
import {
  Area,
  Bar,
  BarChart,
  CartesianGrid,
  ComposedChart,
  Legend,
  Line,
  LineChart,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { Alert, Button, Card, Input, Metric, Select, Table, Tabs, type TableColumn } from '../components/ui';
import {
  runRentalCohortAnalysis,
  type RentalCohortInputs,
  type RentalCohortResponse,
} from '../api/engine';
import { useAppStore } from '../state/AppStore';
import { SnapshotTable } from './LtvTabs';

/** Rental & Subscription, Aggregate cohort / monthly data: the General
 * Inputs screen and the results tabs (engine:
 * rental_and_subscription/rental_cohort/engine.py). Mapping uses the standard
 * ColumnMappingScreen with RENTAL_COHORT_FIELDS. */

const MOB_COLUMNS = [0, 1, 2, 3, 6, 9, 12, 18, 24, 30, 36, 42, 48, 60];
const MARGIN = { top: 8, right: 24, bottom: 8, left: 0 };
const TICK = { fontSize: 11, fill: '#666' };

const num = (v: unknown, dp = 0) =>
  typeof v === 'number' && Number.isFinite(v)
    ? v.toLocaleString('en-GB', { maximumFractionDigits: dp, minimumFractionDigits: dp })
    : '—';
const pct = (v: unknown, dp = 0) => (typeof v === 'number' && Number.isFinite(v) ? `${(v * 100).toFixed(dp)}%` : '—');
const short = (v: number) =>
  Math.abs(v) >= 1e9 ? `${(v / 1e9).toFixed(1)}bn` : Math.abs(v) >= 1e6 ? `${(v / 1e6).toFixed(1)}m` : Math.abs(v) >= 1e3 ? `${(v / 1e3).toFixed(0)}k` : v.toFixed(0);

function useCohort() {
  const { state } = useAppStore();
  return { r: state.rentalCohortResponse, inputs: state.rentalCohortInputs };
}

export function RentalCohortInputsScreen({ onNext }: { onNext: () => void }) {
  const { state, dispatch } = useAppStore();
  const inputs = state.rentalCohortInputs;
  const set = (patch: Partial<RentalCohortInputs>) => dispatch({ type: 'setRentalCohortInputs', inputs: patch });
  const setNum = (k: keyof RentalCohortInputs) => (e: React.ChangeEvent<HTMLInputElement>) =>
    set({ [k]: Number(e.target.value) || 0 });

  const run = async () => {
    if (!state.file) return;
    dispatch({ type: 'analysisStart' });
    try {
      const mapping = Object.fromEntries(
        state.mappings.filter((m) => m.sourceColumn).map((m) => [m.fieldKey, m.sourceColumn as string]),
      );
      const payload = await runRentalCohortAnalysis({
        ingest: { ingestId: state.file.ingestId, mapping, derivedColumns: state.derivedColumns },
        inputs,
      });
      dispatch({ type: 'rentalCohortDone', payload });
      onNext();
    } catch (e) {
      dispatch({ type: 'analysisFail', error: e instanceof Error ? e.message : 'Analysis failed.' });
    }
  };

  return (
    <div>
      <Alert tone="info">
        Average pricing used by the aggregate cohort analysis. All amounts are in the file&apos;s currency.
      </Alert>

      <h2 className="sd-h2">Asset</h2>
      <Card>
        <div className="sd-grid sd-grid--2">
          <label className="sd-field">
            <span>Avg asset cost</span>
            <Input type="number" min={0} value={inputs.assetCost || ''} onChange={setNum('assetCost')} />
            <span className="sd-muted">Needed for payback and profit.</span>
          </label>
          <label className="sd-field">
            <span>Avg useful life (months)</span>
            <Input type="number" min={0} value={inputs.usefulLifeMonths || ''} onChange={setNum('usefulLifeMonths')} />
            <span className="sd-muted">Collections are projected up to this month.</span>
          </label>
        </div>
      </Card>

      <h2 className="sd-h2">Pricing</h2>
      <Card>
        <div className="sd-grid sd-grid--2">
          <label className="sd-field">
            <span>Avg charge</span>
            <div className="sd-actions" style={{ gap: 8 }}>
              <Input type="number" min={0} value={inputs.charge || ''} onChange={setNum('charge')} />
              <Select
                aria-label="Charge period"
                value={inputs.chargePeriod}
                onChange={(e) => set({ chargePeriod: e.target.value as RentalCohortInputs['chargePeriod'] })}
              >
                <option value="day">per day</option>
                <option value="week">per week</option>
                <option value="month">per month</option>
              </Select>
            </div>
            <span className="sd-muted">Optional. Gives an approximate collection rate.</span>
          </label>
          <label className="sd-field">
            <span>Avg deposit</span>
            <Input type="number" min={0} value={inputs.deposit || ''} onChange={setNum('deposit')} />
          </label>
          <label className="sd-field">
            <span>Does amount collected include the deposit?</span>
            <Select
              aria-label="Collections include deposit"
              value={inputs.collectionsIncludeDeposit ? 'yes' : 'no'}
              onChange={(e) => set({ collectionsIncludeDeposit: e.target.value === 'yes' })}
            >
              <option value="yes">Yes</option>
              <option value="no">No — add the deposit upfront</option>
            </Select>
          </label>
        </div>
      </Card>

      <h2 className="sd-h2">Costs</h2>
      <Card>
        <div className="sd-grid sd-grid--2">
          <label className="sd-field">
            <span>Operating cost per active asset (per month)</span>
            <Input
              type="number"
              min={0}
              value={inputs.opexPerActiveAsset || ''}
              onChange={setNum('opexPerActiveAsset')}
            />
            <span className="sd-muted">Fixed running costs, e.g. maintenance, staff, stations, insurance.</span>
          </label>
          <label className="sd-field">
            <span>Variable costs (% of collections)</span>
            <Input
              type="number"
              min={0}
              max={100}
              value={inputs.variableCostPct || ''}
              onChange={setNum('variableCostPct')}
            />
            <span className="sd-muted">Costs that scale with revenue, e.g. energy, VAT, commissions.</span>
          </label>
        </div>
        <span className="sd-muted">Optional. Profit per asset = collections − costs − asset cost. Financing cost not included.</span>
      </Card>

      <div className="sd-actions" style={{ marginTop: 16 }}>
        <Button onClick={() => void run()} loading={state.analysisRunning}>
          {state.analysisRunning ? 'Running analysis…' : 'Run analysis →'}
        </Button>
      </div>
      {state.analysisError ? <Alert tone="error">{state.analysisError}</Alert> : null}
    </div>
  );
}

export function CohortSummaryTab() {
  const { r, inputs } = useCohort();
  if (!r) return null;
  const s = r.summary;
  const p = s.snapshot;
  const life = s.lifetime;
  const first = r.monthly[0]?.report_month ?? '—';
  const rows: Array<{ label: string; value: string; help?: string }> = [
    { label: 'Date Range', value: `${first} to ${s.latestMonth}`, help: 'First to latest report month in the data.' },
    { label: 'Cohorts', value: num(s.cohorts), help: 'Number of cohort months in the data.' },
    {
      label: 'Assets Originated',
      value: num(p.originated),
      help: "Sum of cohort sizes: assets originated if mapped, otherwise each cohort's active assets in its first month.",
    },
    {
      label: 'Active Share of Originated',
      value: pct(p.activeShare, 1),
      help: 'Active assets in the latest month ÷ assets originated.',
    },
    {
      label: 'Collected in Latest Month',
      value: num(p.latestCollected),
      help: 'Amount collected across all cohorts in the latest report month.',
    },
    {
      label: 'Collected per Active Asset',
      value: `${num(p.collectedPerActive)} (3m avg ${num(p.collectedPerActive3m)})`,
      help: 'Latest month collected ÷ active assets; in brackets the mean of the last three monthly values.',
    },
    {
      label: 'Avg Monthly Attrition (12m)',
      value: pct(p.attrition12m, 1),
      help: 'Mean over the last 12 months of (last month active + new assets − active now) ÷ last month active.',
    },
    ...(p.writtenOffShare != null
      ? [
          {
            label: 'Written Off to Date',
            value: pct(p.writtenOffShare, 1),
            help: 'Written-off assets summed over all months ÷ assets originated.',
          },
        ]
      : []),
    ...(s.hasCosts
      ? [
          {
            label: 'Net Payback',
            value: s.netPayback ? `Month ${s.netPayback.mob}${s.netPayback.projected ? ' (projected)' : ''}` : 'Not reached',
            help: 'First month on book where collections net of costs cover the asset cost.',
          },
        ]
      : []),
  ];
  return (
    <>
      {r.warnings.map((w) => (
        <Alert key={w} tone="warning">
          {w}
        </Alert>
      ))}
      <div className="sd-grid sd-grid--metrics">
        <Metric label="Data as of" value={s.latestMonth} hint="Latest report month in the data." />
        <Metric
          label="Active Assets"
          value={num(s.activeAssets)}
          hint="Active assets summed across all cohorts in the latest report month."
        />
        <Metric
          label="Total Collected"
          value={short(s.totalCollected)}
          hint="Amount collected summed across all cohorts and report months in the data."
        />
        <Metric
          label="Payback"
          value={s.payback ? `Month ${s.payback.mob}` : inputs.assetCost ? 'Not reached' : '—'}
          hint={
            inputs.assetCost
              ? `First month on book where cumulative collected per originated asset reaches the avg asset cost${s.payback?.projected ? ' (projected past the data at the recent run-rate)' : ''}. Revenue only.`
              : 'Needs an avg asset cost in General Inputs.'
          }
        />
        <Metric
          label="Profit per Asset"
          value={life && inputs.assetCost ? num(life.cumProfitPerAsset) : '—'}
          hint={
            inputs.assetCost && life
              ? `At ${life.mob} months${life.projected ? ' (projected)' : ''}: collections less ${s.hasCosts ? 'costs and ' : ''}asset cost per originated asset.${s.hasCosts ? '' : ' No costs entered, so revenue less asset cost only.'}`
              : 'Needs avg asset cost and useful life in General Inputs.'
          }
        />
      </div>
      <div className="sd-grid sd-grid--2">
        <div>
          <h2 className="sd-h2">Portfolio Snapshot</h2>
          <SnapshotTable rows={rows} tips />
        </div>
        <CollectedAssetsChart rows={r.monthly} />
      </div>
    </>
  );
}

function CollectedAssetsChart({ rows }: { rows: RentalCohortResponse['monthly'] }) {
  return (
    <div className="sd-card">
      <h2 className="sd-h2">Collected and Assets by Month</h2>
      <ResponsiveContainer width="100%" height={340}>
        <ComposedChart data={rows} margin={MARGIN}>
          <CartesianGrid stroke="#e7ecee" vertical={false} />
          <XAxis dataKey="report_month" tick={TICK} />
          <YAxis yAxisId="left" tick={TICK} tickFormatter={short} />
          <YAxis yAxisId="right" orientation="right" tick={TICK} tickFormatter={short} />
          <Tooltip formatter={(v) => (typeof v === 'number' ? num(v) : v)} />
          <Bar yAxisId="left" dataKey="active_assets" fill="#B8BEC6" name="Active assets" />
          <Line
            yAxisId="right"
            dataKey="amount_collected"
            stroke="#E8632A"
            strokeWidth={2.5}
            dot={{ r: 3 }}
            name="Collected in month"
            connectNulls
          />
        </ComposedChart>
      </ResponsiveContainer>
      <ul
        className="sd-muted"
        style={{ margin: '12px 0 0', paddingLeft: 16, display: 'flex', flexDirection: 'column', gap: 4 }}
      >
        <li>
          <span style={{ display: 'inline-block', width: 10, height: 10, background: '#B8BEC6', marginRight: 6 }} />
          <strong>Active assets</strong> (bars, left axis): summed across all cohorts at each report month.
        </li>
        <li>
          <span
            style={{
              display: 'inline-block',
              width: 12,
              height: 3,
              background: '#E8632A',
              marginRight: 6,
              verticalAlign: 'middle',
            }}
          />
          <strong>Collected in month</strong> (line, right axis): amount collected across all cohorts in that month.
        </li>
      </ul>
    </div>
  );
}

export function CohortViewsTab() {
  const { r } = useCohort();
  if (!r) return null;
  const rows = r.monthly;
  const has = (k: string) => rows.some((m) => m[k] != null);
  return (
    <div>
      <div className="sd-card" style={{ marginTop: 16 }}>
        <h2 className="sd-h2">What these views are</h2>
        <p className="sd-muted" style={{ margin: 0 }}>
          Monthly series summed across all cohorts by report month. Attrition is assets active last month (plus
          this month&apos;s new ones) that are no longer active, over last month&apos;s active; it goes negative when
          assets come back. Write-off rate is assets written off in the month over last month&apos;s active.
          Collection rate is collected over active assets × the avg monthly charge from General Inputs, an
          approximation, not contract-level amounts due.
        </p>
      </div>
      <div className="sd-grid sd-grid--2" style={{ marginTop: 16 }}>
        <div className="sd-card">
          <h2 className="sd-h2">Active Assets</h2>
          <ResponsiveContainer width="100%" height={300}>
            <ComposedChart data={rows} margin={MARGIN}>
              <CartesianGrid stroke="#e7ecee" vertical={false} />
              <XAxis dataKey="report_month" tick={TICK} />
              <YAxis tick={TICK} tickFormatter={short} width={70} />
              <Tooltip formatter={(v) => (typeof v === 'number' ? num(v) : v)} />
              <Legend wrapperStyle={{ fontSize: 11, paddingTop: 16 }} />
              <Bar dataKey="new_assets" fill="#B8BEC6" name="New assets in month" />
              <Area
                dataKey="active_assets"
                stroke="#155b54"
                fill="#155b54"
                fillOpacity={0.25}
                strokeWidth={2}
                name="Active assets"
              />
            </ComposedChart>
          </ResponsiveContainer>
        </div>
        <div className="sd-card">
          <h2 className="sd-h2">Collections</h2>
          <ResponsiveContainer width="100%" height={300}>
            <ComposedChart data={rows} margin={MARGIN}>
              <CartesianGrid stroke="#e7ecee" vertical={false} />
              <XAxis dataKey="report_month" tick={TICK} />
              <YAxis yAxisId="left" tick={TICK} tickFormatter={short} width={70} />
              <YAxis yAxisId="right" orientation="right" tick={TICK} tickFormatter={short} />
              <Tooltip formatter={(v) => (typeof v === 'number' ? num(v) : v)} />
              <Legend wrapperStyle={{ fontSize: 11, paddingTop: 16 }} />
              <Bar yAxisId="left" dataKey="amount_collected" fill="#B8BEC6" name="Collected" />
              <Line
                yAxisId="right"
                dataKey="collected_per_active_asset"
                stroke="#E8632A"
                strokeWidth={2.5}
                dot={{ r: 3 }}
                connectNulls
                name="Per active asset"
              />
            </ComposedChart>
          </ResponsiveContainer>
        </div>
        <RateChart title="Monthly Asset Attrition Rate" rows={rows} k="attrition_rate" color="#E8632A" />
        {has('write_off_rate') ? (
          <RateChart title="Monthly Write-off Rate" rows={rows} k="write_off_rate" color="#d62728" />
        ) : has('collection_rate') ? (
          <RateChart title="Monthly Collection Rate (approx.)" rows={rows} k="collection_rate" color="#155b54" />
        ) : (
          <div className="sd-card">
            <h2 className="sd-h2">Monthly Write-off Rate</h2>
            <Alert tone="info">
              Map a written-off assets column for the write-off rate, or enter an avg charge in General Inputs for
              the collection rate.
            </Alert>
          </div>
        )}
        {has('write_off_rate') && has('collection_rate') ? (
          <RateChart title="Monthly Collection Rate (approx.)" rows={rows} k="collection_rate" color="#155b54" />
        ) : null}
      </div>
      <MonthlyTab r={r} />
    </div>
  );
}

function RateChart({
  title,
  rows,
  k,
  color,
}: {
  title: string;
  rows: RentalCohortResponse['monthly'];
  k: string;
  color: string;
}) {
  const vals = rows.map((m) => m[k]).filter((v): v is number => typeof v === 'number' && Number.isFinite(v));
  const avg = vals.length ? vals.reduce((a, b) => a + b, 0) / vals.length : null;
  return (
    <div className="sd-card">
      <h2 className="sd-h2">{title}</h2>
      <ResponsiveContainer width="100%" height={300}>
        <LineChart data={rows} margin={MARGIN}>
          <CartesianGrid stroke="#e7ecee" vertical={false} />
          <XAxis dataKey="report_month" tick={TICK} />
          <YAxis tick={TICK} tickFormatter={(v: number) => `${(v * 100).toFixed(0)}%`} />
          <Tooltip formatter={(v) => (typeof v === 'number' ? pct(v, 2) : v)} />
          <Line dataKey={k} stroke={color} strokeWidth={2.5} dot={{ r: 3 }} connectNulls name={title} />
          {avg !== null && (
            <ReferenceLine
              y={avg}
              stroke="#6B7280"
              strokeDasharray="4 4"
              label={{ value: `Avg ${pct(avg, 1)}`, position: 'insideTopLeft', fill: '#6B7280', fontSize: 11 }}
            />
          )}
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

export function CohortChecksTab() {
  const { r } = useCohort();
  const [sub, setSub] = useState('input');
  if (!r) return null;
  type Row = RentalCohortResponse['cohorts'][number];
  const keys = [
    'cohort_month',
    'report_month',
    'mob',
    'cohort_size',
    'active_assets',
    'amount_collected',
    'written_off_assets',
    'active_customers',
  ].filter((k) => r.cohorts.some((c) => c[k] != null));
  const cols: TableColumn<Row>[] = keys.map((k) => ({
    key: k,
    header: k,
    mono: true,
    align: k.endsWith('_month') ? 'left' : 'right',
    render: (c: Row) => (typeof c[k] === 'number' ? num(c[k]) : String(c[k] ?? '')),
  }));
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
      <Tabs
        items={[
          { id: 'input', label: 'Data Input' },
          { id: 'checks', label: 'Checks' },
        ]}
        value={sub}
        onChange={setSub}
      />
      {sub === 'input' && (
        <Card>
          <p className="sd-muted" style={{ marginTop: 0 }}>
            {r.cohorts.length} rows used, one per cohort × report month.
          </p>
          <Table columns={cols} rows={r.cohorts} />
        </Card>
      )}
      {sub === 'checks' &&
        (r.warnings.length ? (
          r.warnings.map((w) => (
            <Alert key={w} tone="warning">
              {w}
            </Alert>
          ))
        ) : (
          <Alert tone="success">No data issues found.</Alert>
        ))}
    </div>
  );
}

export function CohortCohortsTab() {
  const { r } = useCohort();
  return r ? <CohortsTab r={r} /> : null;
}

export function CohortUeTab() {
  const { r, inputs } = useCohort();
  return r ? <UeTab r={r} inputs={inputs} /> : null;
}

function MonthlyTab({ r }: { r: RentalCohortResponse }) {
  type Row = RentalCohortResponse['monthly'][number];
  const has = (k: string) => r.monthly.some((m) => m[k] != null);
  const cols: TableColumn<Row>[] = [
    { key: 'report_month', header: 'Month' },
    { key: 'active_assets', header: 'Active assets', align: 'right', render: (m) => num(m.active_assets) },
    { key: 'new_assets', header: 'New assets', align: 'right', render: (m) => num(m.new_assets) },
    ...(has('written_off_assets')
      ? [{ key: 'wo', header: 'Written off', align: 'right' as const, render: (m: Row) => num(m.written_off_assets) }]
      : []),
    ...(has('active_customers')
      ? [{ key: 'cust', header: 'Active customers', align: 'right' as const, render: (m: Row) => num(m.active_customers) }]
      : []),
    { key: 'amount_collected', header: 'Collected', align: 'right', render: (m) => num(m.amount_collected) },
    {
      key: 'cpa',
      header: 'Per active asset',
      align: 'right',
      render: (m) => num(m.collected_per_active_asset),
    },
    ...(has('collection_rate')
      ? [
          {
            key: 'cr',
            header: 'Collection rate (approx.)',
            align: 'right' as const,
            render: (m: Row) => pct(m.collection_rate),
          },
        ]
      : []),
  ];
  return (
    <>
      {has('collection_rate') ? (
        <p className="sd-muted">
          Collection rate = collected ÷ (active assets × avg monthly charge). An approximation from averages, not
          contract-level amounts due.
        </p>
      ) : null}
      <Card style={{ marginTop: 16 }}>
        <h2 className="sd-h2">Monthly series</h2>
        <Table columns={cols} rows={[...r.monthly].reverse()} />
      </Card>
    </>
  );
}

const MEASURES: Record<string, { label: string; title: string; fmt: (v: unknown) => string }> = {
  pct_active: { label: '% still active', title: "Share of each cohort's assets still active, by months since origination", fmt: (v) => pct(v) },
  cum_pct_written_off: { label: '% written off (cumulative)', title: "Share of each cohort's assets written off to date, by months since origination", fmt: (v) => pct(v, 1) },
  cum_collected_per_asset: { label: 'Collected per asset (cumulative)', title: "Total collected per asset to date, by cohort and months since origination", fmt: (v) => num(v) },
  collected_per_asset: { label: 'Collected per asset, in month', title: "Collected per originated asset in each month, by cohort and months since origination", fmt: (v) => num(v) },
  collected_per_active_asset: { label: 'Collected per active asset, in month', title: "Collected per asset still active in each month, by cohort and months since origination", fmt: (v) => num(v) },
  cum_collected_to_cost: { label: '% of asset cost recovered', title: "Share of asset cost recovered to date, by cohort and months since origination", fmt: (v) => pct(v) },
};

function CohortsTab({ r }: { r: RentalCohortResponse }) {
  const available = Object.keys(MEASURES).filter((k) => r.cohorts.some((c) => c[k] != null));
  const [measure, setMeasure] = useState(available[0]);
  const [sub, setSub] = useState('overview');
  const m = MEASURES[measure];
  const { rows, mobs } = useMemo(() => {
    const byCohort = new Map<string, Record<string, unknown>>();
    for (const c of r.cohorts) {
      const key = String(c.cohort_month);
      const row = byCohort.get(key) ?? { cohort: key, size: c.cohort_size };
      row[`m${c.mob}`] = c[measure];
      byCohort.set(key, row);
    }
    const maxMob = Math.max(...r.cohorts.map((c) => Number(c.mob)));
    return { rows: [...byCohort.values()], mobs: MOB_COLUMNS.filter((x) => x <= maxMob) };
  }, [r.cohorts, measure]);
  type Row = Record<string, unknown>;
  const cols: TableColumn<Row>[] = [
    { key: 'cohort', header: 'Cohort', render: (x) => String(x.cohort) },
    { key: 'size', header: 'Assets', align: 'right', render: (x) => num(x.size) },
    ...mobs.map((mob) => ({
      key: `m${mob}`,
      header: `M${mob}`,
      align: 'right' as const,
      render: (x: Row) => m.fmt(x[`m${mob}`]),
    })),
  ];
  const picker = (
    <Select aria-label="Measure" value={measure} onChange={(e) => setMeasure(e.target.value)}>
      {available.map((k) => (
        <option key={k} value={k}>
          {MEASURES[k].label}
        </option>
      ))}
    </Select>
  );
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12, marginTop: 16 }}>
      <Tabs
        items={[
          { id: 'overview', label: 'Overview' },
          { id: 'cohorts', label: 'Cohorts' },
        ]}
        value={sub}
        onChange={setSub}
      />
      {sub === 'overview' && <CohortOverview r={r} />}
      {sub === 'cohorts' && (
        <Card>
          <div className="sd-actions" style={{ justifyContent: 'space-between', marginBottom: 12 }}>
            <h2 className="sd-h2" style={{ margin: 0 }}>
              {m.title}
            </h2>
            {picker}
          </div>
          <Table columns={cols} rows={rows} />
        </Card>
      )}
    </div>
  );
}

/** General cohort charts: origination by cohort, the size-weighted survival
 * curve, and each cohort's % active and collections at a fixed month on book
 * (only cohorts that have reached it), to compare cohort quality over time. */
function CohortOverview({ r }: { r: RentalCohortResponse }) {
  const AT = 6;
  const byCohort = useMemo(() => {
    const out = new Map<string, { cohort: string; size: number; active?: number; collected?: number }>();
    for (const c of r.cohorts) {
      const k = String(c.cohort_month);
      const row = out.get(k) ?? { cohort: k, size: Number(c.cohort_size) };
      if (Number(c.mob) === AT) {
        row.active = c.pct_active as number;
        row.collected = c.cum_collected_per_asset as number;
      }
      out.set(k, row);
    }
    return [...out.values()];
  }, [r.cohorts]);
  const reached = byCohort.filter((c) => c.active != null);
  const avg = (k: 'active' | 'collected') =>
    reached.length ? reached.reduce((t, c) => t + (c[k] ?? 0), 0) / reached.length : null;
  const refs = (k: 'active' | 'collected', fmt: (v: unknown) => string) => {
    const a = avg(k);
    return (
      <>
        {a != null && (
          <ReferenceLine
            y={a}
            stroke="#6B7280"
            strokeDasharray="6 6"
            label={{ value: `Avg: ${fmt(a)}`, position: 'insideTopLeft', fill: '#6B7280', fontSize: 11 }}
          />
        )}
      </>
    );
  };
  const pctTick = (v: number) => `${(v * 100).toFixed(0)}%`;
  return (
    <div className="sd-grid sd-grid--2">
      <div className="sd-card">
        <h2 className="sd-h2">Assets Originated in Each Cohort Month</h2>
        <ResponsiveContainer width="100%" height={300}>
          <BarChart data={byCohort} margin={MARGIN}>
            <CartesianGrid stroke="#e7ecee" vertical={false} />
            <XAxis dataKey="cohort" tick={TICK} />
            <YAxis tick={TICK} tickFormatter={short} />
            <Tooltip formatter={(v) => num(v)} />
            <Bar dataKey="size" fill="#B8BEC6" name="Assets originated" />
          </BarChart>
        </ResponsiveContainer>
        <p className="sd-muted" style={{ margin: '12px 0 0' }}>
          How many assets each monthly cohort started with: shows whether origination is growing or slowing.
        </p>
      </div>
      <div className="sd-card">
        <h2 className="sd-h2">Share of Assets Still Active {AT} Months After Origination</h2>
        <ResponsiveContainer width="100%" height={300}>
          <BarChart data={reached} margin={MARGIN}>
            <CartesianGrid stroke="#e7ecee" vertical={false} />
            <XAxis dataKey="cohort" tick={TICK} />
            <YAxis tick={TICK} tickFormatter={pctTick} />
            <Tooltip formatter={(v) => pct(v, 1)} />
            <Bar dataKey="active" fill="#B8BEC6" name={`% active at month ${AT}`} />
            {refs('active', (v) => pct(v, 1))}
          </BarChart>
        </ResponsiveContainer>
        <p className="sd-muted" style={{ margin: '12px 0 0' }}>
          Compares asset retention across cohorts at the same age; grey dashed line is the average.
        </p>
      </div>
      <div className="sd-card">
        <h2 className="sd-h2">Total Collected per Asset, Months 0–{AT} After Origination</h2>
        <ResponsiveContainer width="100%" height={300}>
          <BarChart data={reached} margin={MARGIN}>
            <CartesianGrid stroke="#e7ecee" vertical={false} />
            <XAxis dataKey="cohort" tick={TICK} />
            <YAxis tick={TICK} tickFormatter={short} />
            <Tooltip formatter={(v) => num(v)} />
            <Bar dataKey="collected" fill="#B8BEC6" name={`Collected per asset, months 0-${AT}`} />
            {refs('collected', num)}
          </BarChart>
        </ResponsiveContainer>
        <p className="sd-muted" style={{ margin: '12px 0 0' }}>
          Compares early collections per asset across cohorts at the same age; grey dashed line is the average.
        </p>
      </div>
    </div>
  );
}

function UeTab({ r, inputs }: { r: RentalCohortResponse; inputs: RentalCohortInputs }) {
  const [sub, setSub] = useState('overview');
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12, marginTop: 16 }}>
      <Tabs
        items={[
          { id: 'overview', label: 'Overview' },
          { id: 'curve', label: 'Repayment Curve' },
          { id: 'model', label: 'UE Model' },
        ]}
        value={sub}
        onChange={setSub}
      />
      {!inputs.assetCost ? (
        <Alert tone="info">Enter an avg asset cost in General Inputs to see unit economics.</Alert>
      ) : sub === 'overview' ? (
        <UeOverview r={r} cost={inputs.assetCost} />
      ) : sub === 'curve' ? (
        <UeCurve r={r} cost={inputs.assetCost} />
      ) : (
        <UeModel r={r} inputs={inputs} />
      )}
    </div>
  );
}

type CohortBar = { cohort: string; v: number };

function CohortBarChart({
  title,
  rows,
  fmt,
  note,
}: {
  title: string;
  rows: CohortBar[];
  fmt: (v: unknown) => string;
  note: string;
}) {
  const avg = rows.length ? rows.reduce((t, x) => t + x.v, 0) / rows.length : null;
  return (
    <div className="sd-card">
      <h2 className="sd-h2">{title}</h2>
      {rows.length ? (
        <ResponsiveContainer width="100%" height={300}>
          <BarChart data={rows} margin={MARGIN}>
            <CartesianGrid stroke="#e7ecee" vertical={false} />
            <XAxis dataKey="cohort" tick={TICK} />
            <YAxis tick={TICK} tickFormatter={(v: number) => fmt(v)} />
            <Tooltip formatter={(v) => fmt(v)} />
            <Bar dataKey="v" fill="#B8BEC6" name={title} />
            {avg != null && (
              <ReferenceLine
                y={avg}
                stroke="#6B7280"
                strokeDasharray="6 6"
                label={{ value: `Avg: ${fmt(avg)}`, position: 'insideTopLeft', fill: '#6B7280', fontSize: 11 }}
              />
            )}
          </BarChart>
        </ResponsiveContainer>
      ) : (
        <Alert tone="info">No cohort has reached this point yet.</Alert>
      )}
      <p className="sd-muted" style={{ margin: '12px 0 0' }}>
        {note}
      </p>
    </div>
  );
}

function UeOverview({ r, cost }: { r: RentalCohortResponse; cost: number }) {
  const s = r.summary;
  const groups = useMemo(() => {
    const by = new Map<string, RentalCohortResponse['cohorts']>();
    for (const c of r.cohorts) {
      const k = String(c.cohort_month);
      by.set(k, [...(by.get(k) ?? []), c]);
    }
    return [...by.entries()];
  }, [r.cohorts]);
  const payback: CohortBar[] = [];
  const at12: CohortBar[] = [];
  const perActive: CohortBar[] = [];
  for (const [cohort, rows] of groups) {
    const hit = rows.find((c) => Number(c.cum_collected_per_asset) >= cost);
    if (hit) payback.push({ cohort, v: Number(hit.mob) });
    const m12 = rows.find((c) => Number(c.mob) === 12);
    if (m12) at12.push({ cohort, v: Number(m12.cum_collected_per_asset) / cost });
    const vals = rows.map((c) => c.collected_per_active_asset).filter((v): v is number => typeof v === 'number');
    if (vals.length) perActive.push({ cohort, v: vals.reduce((t, v) => t + v, 0) / vals.length });
  }
  const months = (v: unknown) => (typeof v === 'number' ? `${v.toFixed(0)} m` : '—');
  return (
    <>
      <div className="sd-grid sd-grid--metrics">
        <Metric
          label="Cost Paid Back per Month"
          value={pct(s.runRatePerAsset / cost, 2)}
          hint="Collected per originated asset per month over the last observed months, as % of avg asset cost; the rate used to project past the data."
        />
        <Metric
          label="Monthly Earnings per Working Asset"
          value={num(s.snapshot.collectedPerActive3m)}
          hint="Average of the last three months of collected ÷ active assets."
        />
      </div>
      <div className="sd-grid sd-grid--2">
        <CohortBarChart
          title="Months to Pay Back, by Cohort"
          rows={payback}
          fmt={months}
          note="Months until a cohort's collections per asset covered the asset cost; only cohorts that have paid back."
        />
        <CohortBarChart
          title="Cost Paid Back After 12 Months, by Cohort"
          rows={at12}
          fmt={(v) => pct(v)}
          note="Cumulative collected per asset by month 12 ÷ asset cost; only cohorts that have reached month 12."
        />
        <CohortBarChart
          title="Monthly Earnings per Working Asset, by Cohort"
          rows={perActive}
          fmt={num}
          note="Each cohort's average monthly collections per asset still active: what a working asset brings in."
        />
      </div>
    </>
  );
}

function UeCurve({ r, cost }: { r: RentalCohortResponse; cost: number }) {
  const s = r.summary;
  const data = r.curve.map((c) => {
    const cum = Number(c.cum_collected_per_asset) / cost;
    return {
      mob: c.mob,
      actual: c.projected ? null : cum,
      projected: c.projected || c.mob === s.lastObservedMob ? cum : null,
      monthly: c.projected ? null : Number(c.collected_per_asset) / cost,
    };
  });
  const observed = s.runRatePerAsset / cost;
  const xAxis = (
    <XAxis
      dataKey="mob"
      tick={TICK}
      label={{ value: 'Months on Books', position: 'insideBottom', offset: -5, fontSize: 11 }}
    />
  );
  type Row = RentalCohortResponse['curve'][number];
  const cols: TableColumn<Row>[] = [
    { key: 'mob', header: 'Month', render: (c) => `${String(c.mob)}${c.projected ? ' (projected)' : ''}` },
    { key: 'cohorts', header: 'Cohorts', align: 'right', render: (c) => num(c.cohorts) },
    { key: 'assets', header: 'Assets', align: 'right', render: (c) => num(c.assets) },
    { key: 'pa', header: '% active', align: 'right', render: (c) => pct(c.pct_active) },
    { key: 'cpa', header: 'Collected per asset', align: 'right', render: (c) => num(c.collected_per_asset) },
    {
      key: 'cum',
      header: '% of cost collected',
      align: 'right',
      render: (c) => pct(Number(c.cum_collected_per_asset) / cost, 1),
    },
  ];
  return (
    <>
      <div className="sd-grid sd-grid--2">
        <div className="sd-card">
          <h2 className="sd-h2">Cost Paid Back Over Time</h2>
          <ResponsiveContainer width="100%" height={300}>
            <LineChart data={data} margin={MARGIN}>
              <CartesianGrid stroke="#e7ecee" vertical={false} />
              {xAxis}
              <YAxis tick={TICK} tickFormatter={(v: number) => pct(v)} />
              <Tooltip formatter={(v) => pct(v, 1)} labelFormatter={(l) => `Month ${String(l)}`} />
              <Legend wrapperStyle={{ fontSize: 11, paddingTop: 16 }} />
              <Line dataKey="actual" name="Actual" stroke="#155b54" strokeWidth={2.5} dot={false} />
              <Line
                dataKey="projected"
                name="Projected"
                stroke="#155b54"
                strokeWidth={2}
                strokeDasharray="4 4"
                dot={false}
              />
              <ReferenceLine
                y={1}
                stroke="#6B7280"
                strokeDasharray="6 6"
                label={{ value: 'Asset cost', position: 'insideTopLeft', fill: '#6B7280', fontSize: 11 }}
              />
              {s.payback && (
                <ReferenceLine
                  x={s.payback.mob}
                  stroke="#d62728"
                  strokeDasharray="6 6"
                  label={{ value: `Payback M${s.payback.mob}`, position: 'insideTopRight', fill: '#d62728', fontSize: 11 }}
                />
              )}
            </LineChart>
          </ResponsiveContainer>
          <p className="sd-muted" style={{ margin: '12px 0 0' }}>
            Cumulative collected per originated asset as % of asset cost; dashed after month {s.lastObservedMob} is
            projected at the run-rate.
          </p>
        </div>
        <div className="sd-card">
          <h2 className="sd-h2">Monthly Earnings Over an Asset's Life</h2>
          <ResponsiveContainer width="100%" height={300}>
            <LineChart data={data.filter((d) => d.monthly != null)} margin={MARGIN}>
              <CartesianGrid stroke="#e7ecee" vertical={false} />
              {xAxis}
              <YAxis tick={TICK} tickFormatter={(v: number) => pct(v, 1)} />
              <Tooltip formatter={(v) => pct(v, 2)} labelFormatter={(l) => `Month ${String(l)}`} />
              <Line dataKey="monthly" name="Collected in month" stroke="#E8632A" strokeWidth={2.5} dot={false} />
              <ReferenceLine
                y={observed}
                stroke="#6B7280"
                strokeDasharray="6 6"
                label={{ value: `Observed: ${pct(observed, 2)}`, position: 'insideTopRight', fill: '#6B7280', fontSize: 11 }}
              />
            </LineChart>
          </ResponsiveContainer>
          <p className="sd-muted" style={{ margin: '12px 0 0' }}>
            Collected per originated asset in each month as % of asset cost; the observed line is the run-rate used
            for the projection.
          </p>
        </div>
      </div>
      <Card>
        <Table columns={cols} rows={r.curve} />
      </Card>
    </>
  );
}

function UeModel({ r, inputs }: { r: RentalCohortResponse; inputs: RentalCohortInputs }) {
  const s = r.summary;
  const life = s.lifetime;
  const irr = (x: { monthly: number; annual: number } | null) =>
    x ? `${pct(x.annual, 1)} a year (${pct(x.monthly, 2)} a month)` : 'n/a';
  const pb = (x: { mob: number; projected: boolean } | null) =>
    x ? `month ${x.mob}${x.projected ? ' (projected)' : ''}` : 'not reached';
  const rows: Array<{ label: string; value: string; help?: string }> = [
    { label: 'Avg Asset Cost', value: num(inputs.assetCost), help: 'From General Inputs; paid out at month 0.' },
    { label: 'Useful Life', value: `${inputs.usefulLifeMonths} months`, help: 'Cash flows run to this month.' },
    { label: 'Deposit', value: num(s.upfrontPerAsset), help: 'Received at month 0 when not already in collections.' },
    {
      label: 'Monthly Run-rate',
      value: num(s.runRatePerAsset),
      help: `Collected per asset per month after month ${s.lastObservedMob}, the average of the last observed months.`,
    },
    {
      label: 'Payback (revenue)',
      value: pb(s.payback),
      help: 'First month cumulative collections per asset cover the asset cost.',
    },
    ...(s.hasCosts
      ? [
          {
            label: 'Payback (after costs)',
            value: pb(s.netPayback),
            help: 'First month cumulative collections net of costs cover the asset cost.',
          },
        ]
      : []),
    {
      label: 'Profit per Asset',
      value: life ? num(life.cumProfitPerAsset) : 'n/a',
      help: `At the end of the useful life: collections${s.hasCosts ? ' less costs' : ''} less asset cost.`,
    },
    {
      label: 'IRR (before costs)',
      value: irr(s.irr.gross),
      help: 'Rate at which asset cost out at month 0 equals collections in over the useful life.',
    },
    ...(s.hasCosts
      ? [
          {
            label: 'IRR (after costs)',
            value: irr(s.irr.net),
            help: 'As above with collections net of variable and operating costs. Cost of finance not deducted.',
          },
        ]
      : []),
  ];
  const flows = r.curve.filter((c) => Number(c.mob) <= inputs.usefulLifeMonths);
  type Row = RentalCohortResponse['curve'][number];
  const cols: TableColumn<Row>[] = [
    { key: 'mob', header: 'Month', render: (c) => `${String(c.mob)}${c.projected ? ' (projected)' : ''}` },
    { key: 'in', header: 'Collected', align: 'right', render: (c) => num(c.collected_per_asset) },
    ...(s.hasCosts
      ? [
          {
            key: 'costs',
            header: 'Costs',
            align: 'right' as const,
            render: (c: Row) => num(Number(c.collected_per_asset) - Number(c.net_per_asset)),
          },
          { key: 'net', header: 'Net', align: 'right' as const, render: (c: Row) => num(c.net_per_asset) },
        ]
      : []),
    {
      key: 'cum',
      header: 'Cumulative after asset cost',
      align: 'right',
      render: (c) => num(c.cum_profit_per_asset),
    },
  ];
  return (
    <>
      <div className="sd-grid sd-grid--2">
        <div>
          <h2 className="sd-h2">Unit Economics per Asset</h2>
          <SnapshotTable rows={rows} tips />
        </div>
        <Card>
          <h2 className="sd-h2">Cash Flow per Asset, by Month</h2>
          <Table columns={cols} rows={flows} />
          <p className="sd-muted" style={{ margin: '12px 0 0' }}>
            Per originated asset, all cohorts weighted by size; month 0 includes the deposit, cumulative starts at
            minus the asset cost.
          </p>
        </Card>
      </div>
    </>
  );
}
