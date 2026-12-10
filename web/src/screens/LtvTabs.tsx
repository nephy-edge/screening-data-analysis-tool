import { useEffect, useRef, useState } from 'react';
import { useAppStore } from '../state/AppStore';
import { Alert, Button, HelpTip, Input, Select, Table, type TableColumn } from '../components/ui';
import {
  computeLtvCalculator,
  type LtvCalcResult,
  type LtvCalculatorResponse,
  type LtvCountryInputs,
} from '../api/engine';
import type { RentalLtvInputs } from '../state/types';
import { CURRENCY_NAMES } from '../data/currencies';
import {
  CartesianGrid,
  Line,
  Legend,
  LineChart,
  ReferenceDot,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';

function num(v: unknown): number | null {
  if (v === null || v === undefined) return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

/** app.py's html_tables.fmt(value, "{:.1%}") - percent, one decimal, n/a. */
export const fmtPct = (v: unknown): string => {
  const n = num(v);
  return n === null ? 'n/a' : `${(n * 100).toFixed(1)}%`;
};
const fmt = (v: unknown, digits = 0): string => {
  const n = num(v);
  return n === null ? 'n/a' : n.toFixed(digits);
};

/** True when a "YYYY-MM..." cohort falls inside the LTV cohort range (either
 * end open when null/absent). "YYYY-MM" strings compare correctly as text. */
export function inLtvCohortRange(cohort: string, range?: { from: string | null; to: string | null }) {
  const month = cohort.slice(0, 7);
  return (!range?.from || month >= range.from) && (!range?.to || month <= range.to);
}

/** Rows for the "Loss per Cohort" chart - mirrors AnalysisSession's toChartRows,
 * limited to the LTV cohort range so the chart shows what the 95th %ile uses. */
function lossChartRows(
  records: Array<Record<string, unknown>> | undefined,
  range?: { from: string | null; to: string | null },
) {
  return (records ?? [])
    .map((r) => ({
      cohort: String(r['Cohort'] ?? '').slice(0, 7),
      lossRate: num(r['Loss Rate']),
    }))
    .filter((r) => inLtvCohortRange(r.cohort, range));
}

/** A small Metric | Value table with a muted help line under each label -
 * mirrors app.py's _render_snapshot_table (rows of label, value, tooltip). */
export function SnapshotTable({
  rows,
  tips = false,
}: {
  rows: Array<{ label: string; value: string; help?: string }>;
  /** Show help as a hover "?" tooltip instead of a muted line under the label. */
  tips?: boolean;
}) {
  const cols: TableColumn<{ label: string; value: string; help?: string }>[] = [
    {
      key: 'label',
      header: 'Metric',
      render: (r) =>
        tips ? (
          <span>
            {r.label}
            {r.help ? <HelpTip text={r.help} /> : null}
          </span>
        ) : (
          <span>
            {r.label}
            {r.help ? <div className="sd-muted">{r.help}</div> : null}
          </span>
        ),
    },
    { key: 'value', header: 'Value', align: 'right' },
  ];
  return <Table columns={cols} rows={rows} />;
}

export function FxChart({ response, country }: { response: LtvCalculatorResponse; country: string }) {
  const fx = response.fxCountryData;
  if (!fx) return null;
  return (
    <FxCurveChart
      country={country}
      tenors={fx.tenors}
      values={fx.values}
      selected={response.result?.historical_fx_deval ?? null}
      tenor={response.greenTermBucket}
    />
  );
}

/** 99th %ile historical FX devaluation by tenor, with the selected tenor marked. */
export function FxCurveChart({
  country,
  tenors,
  values,
  selected,
  tenor,
}: {
  country: string;
  tenors: number[];
  values: number[];
  selected: number | null;
  tenor: number | null;
}) {
  const data = tenors.map((t, i) => ({ tenor: t, deval: values[i] }));
  return (
    <div className="sd-card">
      <h2 className="sd-h2">{`99th %ile Historical FX Devaluation - ${country}`}</h2>
      <ResponsiveContainer width="100%" height={300}>
        <LineChart data={data} margin={{ top: 8, right: 24, bottom: 8, left: 0 }}>
          <CartesianGrid stroke="#e7ecee" vertical={false} />
          <XAxis
            dataKey="tenor"
            type="category"
            tick={{ fontSize: 11, fill: '#666' }}
            label={{ value: 'Tenor (months)', position: 'insideBottom', offset: -5, fontSize: 11 }}
          />
          <YAxis
            tickFormatter={(v: number) => `${(v * 100).toFixed(0)}%`}
            domain={['auto', 'auto']}
            tick={{ fontSize: 11, fill: '#666' }}
            label={{ value: '99th %ile FX Devaluation', angle: -90, position: 'insideLeft', fontSize: 11 }}
          />
          <Tooltip formatter={(v) => (typeof v === 'number' ? `${(v * 100).toFixed(2)}%` : v)} />
          <Line dataKey="deval" name="Historical FX Devaluation" stroke="#1f77b4" strokeWidth={2} dot={{ r: 3 }} />
          {selected !== null && tenor !== null ? (
            <ReferenceLine
              y={selected}
              stroke="#d62728"
              strokeDasharray="4 4"
              label={{ value: `Selected tenor (${tenor != null ? Number(tenor.toFixed(1)) : tenor}m): ${(selected * 100).toFixed(2)}%`, position: 'insideTopRight', fill: '#d62728', fontSize: 11 }}
            />
          ) : null}
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

const COUNTRY_COLOURS = ['#1f77b4', '#E8632A', '#2ca02c', '#9467bd', '#8c564b', '#e377c2', '#17becf', '#bcbd22'];

/** Blended mode: each country's 99th %ile FX curve, a dot at the tenor that
 * country actually uses, and the principal-weighted blend dashed. */
function FxOverlayChart({ rows, blended }: { rows: CountryRow[]; blended: LtvCalculatorResponse }) {
  const priced = rows.filter((r) => r.response?.ok && r.response.fxCountryData && r.result);
  const tenors = blended.fxCountryData?.tenors ?? priced[0]?.response?.fxCountryData?.tenors;
  if (!tenors || !priced.length) return null;
  const data = tenors.map((t, i) => ({
    tenor: t,
    blend: blended.fxCountryData?.values[i],
    ...Object.fromEntries(priced.map((r) => [r.country, r.response!.fxCountryData!.values[i]])),
  }));
  const pct = (v: number) => `${(v * 100).toFixed(2)}%`;
  const blendedDeval = blended.result?.historical_fx_deval;
  return (
    <div className="sd-card">
      <h2 className="sd-h2">99th %ile Historical FX Devaluation - by country</h2>
      <ResponsiveContainer width="100%" height={320}>
        <LineChart data={data} margin={{ top: 8, right: 24, bottom: 8, left: 0 }}>
          <CartesianGrid stroke="#e7ecee" vertical={false} />
          <XAxis
            dataKey="tenor"
            type="category"
            tick={{ fontSize: 11, fill: '#666' }}
            label={{ value: 'Tenor (months)', position: 'insideBottom', offset: -5, fontSize: 11 }}
          />
          <YAxis
            tickFormatter={(v: number) => `${(v * 100).toFixed(0)}%`}
            domain={['auto', 'auto']}
            tick={{ fontSize: 11, fill: '#666' }}
            label={{ value: '99th %ile FX Devaluation', angle: -90, position: 'insideLeft', fontSize: 11 }}
          />
          <Tooltip formatter={(v) => (typeof v === 'number' ? pct(v) : v)} />
          <Legend wrapperStyle={{ fontSize: 11, paddingTop: 16 }} />
          {priced.map((r, i) => (
            <Line
              key={r.country}
              dataKey={r.country}
              name={`${r.country} (${(r.weight * 100).toFixed(0)}%)`}
              stroke={COUNTRY_COLOURS[i % COUNTRY_COLOURS.length]}
              strokeWidth={1.5}
              dot={false}
            />
          ))}
          {blended.fxCountryData ? (
            <Line dataKey="blend" name="Blended (weighted)" stroke="#16312E" strokeWidth={2.5} strokeDasharray="6 4" dot={false} />
          ) : null}
          {priced.map((r, i) =>
            r.response!.greenTermBucket != null && r.result!.historical_fx_deval != null ? (
              <ReferenceDot
                key={`dot-${r.country}`}
                x={r.response!.greenTermBucket}
                y={r.result!.historical_fx_deval}
                r={5}
                fill={COUNTRY_COLOURS[i % COUNTRY_COLOURS.length]}
                stroke="#fff"
              />
            ) : null,
          )}
          {blendedDeval != null ? (
            <ReferenceLine
              y={blendedDeval}
              stroke="#d62728"
              strokeDasharray="4 4"
              label={{ value: `Blended: ${pct(blendedDeval)}`, position: 'insideTopRight', fill: '#d62728', fontSize: 11 }}
            />
          ) : null}
        </LineChart>
      </ResponsiveContainer>
      <p className="sd-muted" style={{ marginTop: 12 }}>
        Each line is one country&apos;s currency; the dot marks the tenor that country&apos;s loans use and the
        devaluation it feeds into the LTV. The red line is the weighted average of those dots (weights in the
        legend = share of principal outstanding); the dashed line is the weighted average curve.
      </p>
    </div>
  );
}

function LossPerCohortChart({
  response,
  chartRecords,
  range,
}: {
  response: LtvCalculatorResponse;
  chartRecords?: Array<Record<string, unknown>>;
  range?: { from: string | null; to: string | null };
}) {
  return <LossLineChart rows={lossChartRows(chartRecords, range)} green={response.greenLoss} />;
}

/** Loss rate per cohort with the 95th %ile marked. */
export function LossLineChart({
  rows,
  green,
}: {
  rows: Array<{ cohort: string; lossRate: number | null }>;
  green: number | null;
}) {
  if (rows.length === 0) return null;
  return (
    <div className="sd-card">
      <h2 className="sd-h2">Loss per Cohort</h2>
      <ResponsiveContainer width="100%" height={300}>
        <LineChart data={rows} margin={{ top: 8, right: 24, bottom: 8, left: 0 }}>
          <CartesianGrid stroke="#e7ecee" vertical={false} />
          <XAxis
            dataKey="cohort"
            tick={{ fontSize: 11, fill: '#666' }}
            label={{ value: 'Cohort', position: 'insideBottom', offset: -5, fontSize: 11 }}
          />
          <YAxis
            tickFormatter={(v: number) => `${(v * 100).toFixed(0)}%`}
            tick={{ fontSize: 11, fill: '#666' }}
            label={{ value: 'Loss Rate', angle: -90, position: 'insideLeft', fontSize: 11 }}
          />
          <Tooltip formatter={(v) => (typeof v === 'number' ? `${(v * 100).toFixed(2)}%` : v)} />
          <Line dataKey="lossRate" name="Loss Rate" stroke="#1f77b4" strokeWidth={2} dot={{ r: 3 }} />
          {green !== null ? (
            <ReferenceLine
              y={green}
              stroke="#d62728"
              strokeDasharray="4 4"
              label={{ value: `95th %ile: ${(green * 100).toFixed(2)}%`, position: 'insideTopRight', fill: '#d62728', fontSize: 11 }}
            />
          ) : null}
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

/** Lending "LTV Analysis" tab - a faithful port of app.py's tabs[3]
 * "LTV Calculator": interactive inputs -> the Receivables waterfall via the
 * shared template_analysis.ltv_calculator engine -> the suggested-LTV matrix,
 * FX backup table + chart, and credit-stress backup table + Loss per Cohort
 * chart. Green inputs (avg interest, term, 95th %ile loss) come from the
 * already-computed analysis. */
export function LendingLtvTab() {
  const { state, dispatch } = useAppStore();
  const ue = state.analysisResponse?.ue as Record<string, unknown> | undefined;
  const ltv = state.analysisResponse?.ltv as Record<string, unknown> | undefined;
  // ltvInterest / ltvLoss = the interest and 95th %ile loss limited to the
  // General Inputs LTV cohort range. A key that is present but null means the
  // range held no data (n/a, not the whole book); only sessions saved before
  // these keys existed fall back to the whole-book figures.
  const resp = state.analysisResponse;
  const range = resp?.ltvCohortRange;
  const rangeNote =
    range && (range.from || range.to)
      ? ` - cohorts ${range.from || 'first'} to ${range.to || 'latest'} only (General Inputs)`
      : '';
  // Multi-country book: the detail section uses the picked country's own
  // interest / loss / term (same figures as its row in the by-country table),
  // not the whole filtered book's.
  const byCountry = resp?.ltvByCountry ?? [];
  const pickedRow =
    byCountry.length > 1 && state.ltvInputs.country !== BLENDED
      ? byCountry.find((c) => c.ltvCountry === state.ltvInputs.country)
      : undefined;
  const greenInterest = pickedRow
    ? pickedRow.interest
    : resp && resp.ltvInterest !== undefined
      ? num(resp.ltvInterest)
      : ue
        ? num(ue['Average Interest %'])
        : null;
  const greenTermDays = pickedRow ? pickedRow.termDays : ltv ? num(ltv['Average Term']) : null;
  // In the store, not useState: leaving the tab unmounts it, which used to
  // reset every dropdown to its default.
  const { dataSource, country, macroFx, segmentation, hedgeRate, rolledHedge, includeUnfinished } = state.ltvInputs;
  // The checkbox swaps in the loss counted over every loan in each cohort,
  // finished or not; off, it's the template's matured-only (T+3) loss.
  const allLoansAvailable = resp?.ltvLossAllLoans !== undefined;
  const useAllLoans = includeUnfinished && allLoansAvailable;
  const greenLoss = pickedRow
    ? useAllLoans
      ? pickedRow.lossAllLoans
      : pickedRow.loss
    : useAllLoans
      ? num(resp!.ltvLossAllLoans)
    : resp && resp.ltvLoss !== undefined
      ? num(resp.ltvLoss)
      : ltv
        ? num(ltv['95th Percentile Losses'])
        : null;
  const lossBasisNote = useAllLoans ? ', counting every loan in each cohort (finished or not)' : ', matured loans only';
  const set = (inputs: Partial<typeof state.ltvInputs>) => dispatch({ type: 'setLtvInputs', inputs });
  const setDataSource = (dataSource: string) => set({ dataSource });
  const setCountry = (country: string) => set({ country });
  const setMacroFx = (macroFx: string) => set({ macroFx });
  const setSegmentation = (segmentation: string) => set({ segmentation });
  const setHedgeRate = (hedgeRate: string) => set({ hedgeRate });
  const setRolledHedge = (rolledHedge: string) => set({ rolledHedge });
  const setIncludeUnfinished = (includeUnfinished: boolean) => set({ includeUnfinished });
  const [response, setResponse] = useState<LtvCalculatorResponse | null>(null);
  const [blendedResponse, setBlendedResponse] = useState<LtvCalculatorResponse | null>(null);
  const [countryRows, setCountryRows] = useState<CountryRow[]>([]);
  const [error, setError] = useState<string | null>(null);

  // The FX country follows the mapped Country field: the only country, or
  // "Blended" when there are several. Re-picked whenever the filtered set of
  // countries changes; a manual pick sticks until then.
  const multiCountry = byCountry.length > 1;
  const countrySet = byCountry.map((c) => c.country).join('|');
  const biggest = [...byCountry].filter((c) => c.ltvCountry).sort((a, b) => b.weight - a.weight)[0]?.ltvCountry;
  const pickedFor = useRef<string | null>(null);
  useEffect(() => {
    const target = multiCountry ? BLENDED : biggest;
    if (!target || pickedFor.current === countrySet) return;
    pickedFor.current = countrySet;
    if (target !== country) setCountry(target);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [countrySet, biggest]);
  const isBlended = multiCountry && country === BLENDED;
  // The single calculator run still supplies the dropdown options; in blended
  // view it runs for the biggest country and its figures aren't shown.
  const calcCountry = country === BLENDED ? (biggest ?? 'Ghana') : country;

  useEffect(() => {
    let cancelled = false;
    computeLtvCalculator({
      dataSource,
      country: calcCountry,
      macroFxRisk: macroFx,
      segmentation,
      hedgeRate: parseFloat(hedgeRate) || 0,
      rolledHedge,
      averageInterest: greenInterest,
      termDays: greenTermDays,
      lossRate: greenLoss,
    })
      .then((r) => {
        if (!cancelled) setResponse(r);
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : 'Could not run the LTV calculator.');
      });
    return () => {
      cancelled = true;
    };
  }, [dataSource, calcCountry, macroFx, segmentation, hedgeRate, rolledHedge, greenInterest, greenTermDays, greenLoss]);

  const options = response?.options;
  // What the back-up tables and charts show: the blend, or one country.
  const shown = isBlended ? blendedResponse : response;
  const result = shown?.ok ? shown.result : null;
  const shownName = isBlended ? 'Blended' : country;

  // Default the country from the portfolio currency (e.g. "Kenyan Shilling" ->
  // Kenya), once per currency so a manual pick afterwards sticks. The
  // currency is the one typed in on the mapping screen (a Currency column
  // can hold several, so it isn't guessed from).
  const currencySrc = state.mappings.find((m) => m.fieldKey === 'Currency')?.sourceColumn ?? '';
  const currency = currencySrc.startsWith('typed:') ? currencySrc.slice(6).trim().toUpperCase() : '';
  const guessedFor = useRef<string | null>(null);
  useEffect(() => {
    if (!options || byCountry.length > 0 || guessedFor.current === currency) return;
    guessedFor.current = currency;
    const name = (CURRENCY_NAMES[currency] ?? '').toLowerCase();
    const guess = options.countries.find((c) => name.startsWith(c.toLowerCase().slice(0, -1)));
    // Only replace the untouched default, so a saved run keeps its country.
    if (guess && country === 'Ghana' && guess !== country) setCountry(guess);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [options, currency]);

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
      <h2 className="sd-h2">LTV Calculator</h2>
      {multiCountry ? (
        <Alert tone="info">
          {isBlended ? (
            <>
              <strong>
                All figures on this tab are blended across {byCountry.length} countries (
                {byCountry.map((c) => c.country).join(', ')}).
              </strong>{' '}
              Each country is run through the calculator with its own FX history, interest, 95th %ile loss and
              term (the other inputs are shared), then every figure - the Outputs, the back-up tables and the
              charts - is weighted by each country&apos;s share of principal outstanding. Blended back-up rows are
              each weighted separately, so they won&apos;t always follow from one another the way a single
              country&apos;s do. Pick a country in &quot;Country shown&quot; to see its own back-up.
            </>
          ) : (
            <>
              <strong>
                The Outputs table is blended across {byCountry.length} countries; the back-up below is for{' '}
                {country} only.
              </strong>{' '}
              Pick &quot;Blended (all countries)&quot; in &quot;Country shown&quot; to see blended back-up figures.
            </>
          )}
        </Alert>
      ) : null}

      <p className="sd-h2" style={{ fontSize: '0.95rem', fontWeight: 700 }}>
        Inputs
      </p>
      {options ? (
        <div
          style={{
            display: 'grid',
            gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))',
            gap: 12,
          }}
        >
          <div className="sd-field">
            <span>Data Input Source</span>
            <Select aria-label="Data Input Source" value={dataSource} onChange={(e) => setDataSource(e.target.value)}>
              {options.dataInputSources.map((o) => (
                <option key={o} value={o}>
                  {o}
                </option>
              ))}
            </Select>
          </div>
          <div className="sd-field">
            <span>{multiCountry ? 'Country shown' : 'Alt Lender Country'}</span>
            <Select aria-label="Alt Lender Country" value={country} onChange={(e) => setCountry(e.target.value)}>
              {multiCountry ? <option value={BLENDED}>Blended (all countries)</option> : null}
              {[...options.countries].sort((a, b) => a.localeCompare(b)).map((o) => (
                <option key={o} value={o}>
                  {o}
                </option>
              ))}
            </Select>
          </div>
          <div className="sd-field">
            <span>Macro FX Risk Rating</span>
            <Select aria-label="Macro FX Risk Rating" value={macroFx} onChange={(e) => setMacroFx(e.target.value)}>
              {options.fxRiskRatings.map((o) => (
                <option key={o} value={o}>
                  {o}
                </option>
              ))}
            </Select>
          </div>
          <div className="sd-field">
            <span>Segmentation</span>
            <Select aria-label="Segmentation" value={segmentation} onChange={(e) => setSegmentation(e.target.value)}>
              {options.segmentations.map((o) => (
                <option key={o} value={o}>
                  {o}
                </option>
              ))}
            </Select>
          </div>
          <div className="sd-field">
            <span>
              Hedge Rate <HelpTip text="0 if unhedged, otherwise how far out of the money the hedge is, as a decimal (e.g. 0.05 = 5%)." />
            </span>
            <Input
              type="number"
              min={0}
              max={1}
              step={0.01}
              value={hedgeRate}
              onChange={(e) => setHedgeRate(e.target.value)}
            />
          </div>
          <div className="sd-field">
            <span>Rolled hedge?</span>
            <Select aria-label="Rolled hedge?" value={rolledHedge} onChange={(e) => setRolledHedge(e.target.value)}>
              {options.hedgeTypes.map((o) => (
                <option key={o} value={o}>
                  {o}
                </option>
              ))}
            </Select>
          </div>
          <div className="sd-field">
            <span>Loss rate basis</span>
            <label style={{ display: 'inline-flex', gap: 6, alignItems: 'center', cursor: 'pointer' }}>
              <input
                type="checkbox"
                checked={!!includeUnfinished}
                disabled={!allLoansAvailable}
                onChange={(e) => setIncludeUnfinished(e.target.checked)}
              />
              Include unfinished loans
            </label>
            <span className="sd-muted">
              {allLoansAvailable
                ? 'Include cohorts without the minimum number of loans matured. Recent cohorts might show higher losses if selected.'
                : 'Re-run the analysis to enable this option.'}
            </span>
          </div>
        </div>
      ) : null}

      {error ? <Alert tone="error">{error}</Alert> : null}

      {shown
        ? shown.lossRateFallbackNotes.map((note, i) => <Alert key={`fb${i}`} tone="info">{note}</Alert>)
        : null}
      {shown && !shown.ok ? <Alert tone="warning">{shown.warning}</Alert> : null}
      {result
        ? result.notes.map((note, i) => <Alert key={`rn${i}`} tone="info">{note}</Alert>)
        : null}

      {multiCountry ? (
        <>
          <h3 className="sd-h2" style={{ fontSize: '1rem' }}>Outputs - Suggested LTV (blended across countries)</h3>
          <LtvByCountry
            countries={byCountry}
            shared={{ dataSource, macroFxRisk: macroFx, segmentation, hedgeRate: parseFloat(hedgeRate) || 0, rolledHedge }}
            useAllLoans={useAllLoans}
            onBlended={(b, r) => {
              setBlendedResponse(b);
              setCountryRows(r);
            }}
          />
        </>
      ) : null}

      {shown && result ? (
        <>
          {/* Multi-country: the blended table above is the output; this
              single-country table would only repeat one row of its breakdown. */}
          {multiCountry ? null : (
            <>
              <hr style={{ border: 'none', borderTop: '1px solid var(--sd-border, #e7ecee)' }} />
              <h3 className="sd-h2" style={{ fontSize: '1rem' }}>Outputs - Suggested LTV</h3>
              <LtvMatrix result={result} />
              <p className="sd-muted">
                FX High is the stressed, headline scenario. Advance on Principal = Advance on GBV grossed up by
                (1 + weighted avg. gross interest). Both Advance on GBV and Advance on Principal limits must be
                complied with (source: Receivables sheet, cell C44).
              </p>
            </>
          )}

          <hr style={{ border: 'none', borderTop: '1px solid var(--sd-border, #e7ecee)' }} />
          <h3 className="sd-h2" style={{ fontSize: '1rem' }}>Back-Up{multiCountry ? ` (${shownName})` : ''}</h3>

          <h3 className="sd-h2" style={{ fontSize: '1rem', marginTop: 4 }}>FX Backup</h3>
          <SnapshotTable
            rows={[
              {
                label: 'Term',
                value:
                  shown.greenTermBucket != null ? `${Number(shown.greenTermBucket.toFixed(1))} months` : 'n/a',
                help: isBlended
                  ? "Each country's term is snapped to its nearest tenor bucket first; this is the weighted average of those buckets, so it can differ from the blended term in days."
                  : "Weighted average receivable term, snapped to the nearest tenor bucket the workbook's dropdown allows.",
              },
              { label: 'Historical Devaluation', value: fmtPct(result.historical_fx_deval), help: '99th-percentile historical FX devaluation for the selected country and tenor.' },
              { label: 'Utilized Historical FX Deval', value: fmtPct(result.utilized_fx_deval), help: 'Historical FX devaluation actually used - the 6-month figure when the tenor is 6 months or less.' },
              { label: 'Stress FX Devaluation', value: fmtPct(result.stress_fx_deval), help: `Max(historical, utilized) FX devaluation, stressed by the FX stress factor (${result.stress_fx_factor}x).` },
              { label: 'Base FX Deval', value: fmtPct(result.base_fx_deval), help: 'Stress FX devaluation, capped at the hedge rate when the deal is hedged.' },
              { label: 'FX Slippage Stress', value: fmtPct(result.fx_slippage), help: 'FX basis-risk slippage for the selected country.' },
              { label: 'Selected FX Deval (High)', value: fmtPct(result.selected_fx_deval_high), help: 'Base FX deval + slippage + high-end roll risk.' },
              { label: 'Selected FX Deval (Low)', value: fmtPct(result.selected_fx_deval_low), help: 'Base FX deval + slippage + low-end roll risk.' },
            ]}
          />
          {isBlended && blendedResponse ? (
            <FxOverlayChart rows={countryRows} blended={blendedResponse} />
          ) : (
            <FxChart response={shown} country={shownName} />
          )}

          <h3 className="sd-h2" style={{ fontSize: '1rem', marginTop: 12 }}>Credit Stress Backup</h3>
          <SnapshotTable
            rows={[
              { label: 'Product Interest Rate', value: fmtPct(shown.greenInterest), help: `Weighted average gross interest rate, pulled from this analysis${rangeNote}.` },
              {
                label: '95th %ile Loss',
                value: fmtPct(shown.greenLoss),
                help: `95th percentile loss rate, pulled from this analysis${rangeNote}${lossBasisNote} - or, when that's n/a, the Min Sector Loss Rate used as a fallback (see the note above).`,
              },
              { label: 'Stress Loss', value: fmtPct(result.stress_loss_rate), help: `Loss rate multiplied by the credit stress factor (${Number(result.credit_stress_factor).toFixed(1)}x).` },
              { label: 'Min Sector Loss Rate', value: fmtPct(result.minimum_stress_loss), help: 'Sector-minimum stress loss floor for the selected segmentation and data source.' },
              { label: 'Selected Stress Loss', value: fmtPct(result.selected_stress_loss), help: 'Max(stress loss rate, minimum stress loss floor).' },
            ]}
          />
          <LossPerCohortChart
            response={shown}
            chartRecords={useAllLoans ? resp?.cohortLossesAllLoans : state.analysisResponse?.chart}
            range={range}
          />
        </>
      ) : null}
    </div>
  );
}

type CountryRow = LtvCountryInputs & { result: LtvCalcResult | null; response: LtvCalculatorResponse | null };

/** Value of the LTV tab's country dropdown meaning "blend all countries". */
const BLENDED = '__blended__';

/** One calculator response averaging every country's, weighted by its share
 * of principal outstanding (renormalised over countries with a result). Each
 * numeric figure is weighted on its own; the FX curve is averaged per tenor
 * when every country shares the same tenors. */
function blendResponses(rows: CountryRow[]): LtvCalculatorResponse | null {
  const priced = rows.filter((r) => r.response?.ok && r.result);
  const total = priced.reduce((sum, r) => sum + r.weight, 0);
  if (!priced.length || total <= 0) return null;
  const avg = (pick: (r: CountryRow) => unknown) => {
    const vals = priced.map((r) => pick(r));
    if (vals.some((v) => typeof v !== 'number')) return pick(priced[0]);
    return priced.reduce((sum, r, i) => sum + (vals[i] as number) * r.weight, 0) / total;
  };
  const first = priced[0].response!;
  const result = Object.fromEntries(
    Object.keys(first.result!).map((k) => [k, avg((r) => (r.result as unknown as Record<string, unknown>)[k])]),
  ) as unknown as LtvCalcResult;
  result.notes = [];
  const tenors = first.fxCountryData?.tenors;
  const sameTenors = priced.every((r) => JSON.stringify(r.response!.fxCountryData?.tenors) === JSON.stringify(tenors));
  return {
    ...first,
    ok: true,
    warning: null,
    lossRateFallbackNotes: [],
    greenInterest: avg((r) => r.response!.greenInterest) as number | null,
    greenLoss: avg((r) => r.response!.greenLoss) as number | null,
    greenTermBucket: avg((r) => r.response!.greenTermBucket) as number | null,
    result,
    fxCountryData:
      tenors && sameTenors
        ? { tenors, values: tenors.map((_, i) => avg((r) => r.response!.fxCountryData!.values[i]) as number) }
        : null,
  };
}

/** Multi-country book: one LTV Calculator run per country (its own FX
 * history, interest, loss and term; the other inputs shared), plus a blend
 * weighted by each country's share of principal outstanding. */
function LtvByCountry({
  countries,
  shared,
  useAllLoans,
  onBlended,
}: {
  countries: LtvCountryInputs[];
  shared: { dataSource: string; macroFxRisk: string; segmentation: string; hedgeRate: number; rolledHedge: string };
  useAllLoans: boolean;
  onBlended: (blended: LtvCalculatorResponse | null, rows: CountryRow[]) => void;
}) {
  const [rows, setRows] = useState<CountryRow[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const key = JSON.stringify([countries, shared, useAllLoans]);
  useEffect(() => {
    let live = true;
    Promise.all(
      countries.map((c) =>
        c.ltvCountry
          ? computeLtvCalculator({
              ...shared,
              country: c.ltvCountry,
              averageInterest: c.interest,
              termDays: c.termDays,
              lossRate: useAllLoans ? c.lossAllLoans : c.loss,
            }).then((r) => ({ ...c, result: r.ok ? r.result : null, response: r }))
          : Promise.resolve({ ...c, result: null, response: null }),
      ),
    )
      .then((r) => {
        if (live) {
          setRows(r);
          setError(null);
          onBlended(blendResponses(r), r);
        }
      })
      .catch((err) => {
        if (live) setError(err instanceof Error ? err.message : 'Could not run the per-country LTV.');
      });
    return () => {
      live = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);

  if (error) return <Alert tone="error">{error}</Alert>;
  if (!rows) return <p className="sd-muted">Calculating each country…</p>;

  const priced = rows.filter((r) => r.result);
  const total = priced.reduce((sum, r) => sum + r.weight, 0);
  const blend = (pick: (r: CountryRow) => number | null | undefined) =>
    total > 0 ? priced.reduce((sum, r) => sum + (pick(r) ?? 0) * r.weight, 0) / total : null;
  const missing = rows.filter((r) => !r.result).map((r) => r.country);
  const fallback = rows.filter((r) => r.fallback).map((r) => r.country);

  type Line = {
    country: string;
    weight: number | null;
    interest: number | null | undefined;
    loss: number | null | undefined;
    term: number | null | undefined;
    fx: number | null | undefined;
    gbv: number | null | undefined;
    principal: number | null | undefined;
    noFx: number | null | undefined;
    tenor: number | null | undefined;
    blend?: boolean;
  };
  const lines: Line[] = rows.map((r) => ({
    country: r.ltvCountry && r.ltvCountry !== r.country ? `${r.country} (${r.ltvCountry})` : r.country,
    weight: r.weight,
    interest: r.interest,
    loss: useAllLoans ? r.lossAllLoans : r.loss,
    term: r.termDays,
    fx: r.result?.selected_fx_deval_high,
    gbv: r.result?.ltgbv_high,
    principal: r.result?.ltv_high,
    noFx: r.result?.ltv_no_fx,
    tenor: r.response?.greenTermBucket,
  }));
  lines.push({
    country: 'Blended (weighted by principal outstanding)',
    weight: total,
    interest: blend((r) => r.interest),
    loss: blend((r) => (useAllLoans ? r.lossAllLoans : r.loss)),
    term: blend((r) => r.termDays),
    fx: blend((r) => r.result?.selected_fx_deval_high),
    gbv: blend((r) => r.result?.ltgbv_high),
    principal: blend((r) => r.result?.ltv_high),
    noFx: blend((r) => r.result?.ltv_no_fx),
    tenor: blend((r) => r.response?.greenTermBucket),
    blend: true,
  });
  const bold = (l: Line, text: string) => (l.blend ? <strong>{text}</strong> : text);
  const cols: TableColumn<Line>[] = [
    { key: 'country', header: 'Country', render: (l) => bold(l, l.country) },
    { key: 'weight', header: 'Weight', render: (l) => bold(l, fmtPct(l.weight)) },
    { key: 'interest', header: 'Interest', render: (l) => bold(l, fmtPct(l.interest)) },
    { key: 'loss', header: '95th %ile loss', render: (l) => bold(l, fmtPct(l.loss)) },
    { key: 'term', header: 'Term (days)', render: (l) => bold(l, l.term != null ? l.term.toFixed(0) : 'n/a') },
    { key: 'tenor', header: 'Tenor bucket (months)', render: (l) => bold(l, l.tenor != null ? l.tenor.toFixed(1) : 'n/a') },
    { key: 'fx', header: 'FX deval (High)', render: (l) => bold(l, l.fx != null ? fmtPct(l.fx) : 'no FX data') },
    { key: 'gbv', header: 'Advance on GBV - FX High', render: (l) => bold(l, fmtPct(l.gbv)) },
    { key: 'principal', header: 'Advance on Principal - FX High', render: (l) => bold(l, fmtPct(l.principal)) },
    { key: 'noFx', header: 'Advance on Principal - No FX', render: (l) => bold(l, fmtPct(l.noFx)) },
  ];
  // The blended result in the same FX High / No FX / FX Low layout as the
  // single-country Outputs table; LtvMatrix only reads these six fields.
  const blended = {
    ltv_high: blend((r) => r.result?.ltv_high),
    ltgbv_high: blend((r) => r.result?.ltgbv_high),
    ltv_no_fx: blend((r) => r.result?.ltv_no_fx),
    ltgbv_no_fx: blend((r) => r.result?.ltgbv_no_fx),
    ltv_low: blend((r) => r.result?.ltv_low),
    ltgbv_low: blend((r) => r.result?.ltgbv_low),
  } as unknown as LtvCalcResult;
  return (
    <>
      <LtvMatrix result={blended} />
      <details>
        <summary style={{ cursor: 'pointer', fontWeight: 600, margin: '8px 0' }}>
          Show the calculation by country
        </summary>
        <Table columns={cols} rows={lines} />
      </details>
      {missing.length ? (
        <Alert tone="warning">
          No FX history in the calculator for {missing.join(', ')} - left out of the blend.
        </Alert>
      ) : null}
      {fallback.length ? (
        <Alert tone="info">
          Too little matured data for {fallback.join(', ')} - the whole book&apos;s interest, loss and term
          are used for them.
        </Alert>
      ) : null}
    </>
  );
}

export function LtvMatrix({ result }: { result: NonNullable<LtvCalculatorResponse['result']> }) {
  const cols: TableColumn<{ label: string; principal: string; gbv: string; big?: boolean }>[] = [
    { key: 'label', header: '', render: (r) => (r.big ? <strong>{r.label}</strong> : r.label) },
    { key: 'principal', header: 'Advance on Principal', align: 'right', render: (r) => (r.big ? <strong>{r.principal}</strong> : r.principal) },
    { key: 'gbv', header: 'Advance on GBV', align: 'right', render: (r) => (r.big ? <strong>{r.gbv}</strong> : r.gbv) },
  ];
  // big_row=0 (FX High) is the stressed headline scenario - Streamlit's
  // _render_matrix_table emphasises it.
  const rows = [
    { label: 'FX High', principal: fmtPct(result.ltv_high), gbv: fmtPct(result.ltgbv_high), big: true },
    { label: 'No FX', principal: fmtPct(result.ltv_no_fx), gbv: fmtPct(result.ltgbv_no_fx) },
    { label: 'FX Low', principal: fmtPct(result.ltv_low), gbv: fmtPct(result.ltgbv_low) },
  ];
  return <Table columns={cols} rows={rows} />;
}

/** Rental "LTV Analysis" tab - mirrors app.py's tabs[5]: two columns of
 * Asset / Cash Flow (MRR) metrics plus the Asset-value LTV waterfall. */
export function RentalLtvTab() {
  const { state, dispatch, analyse } = useAppStore();
  const ltv = (state.rentalResponse?.ltv ?? {}) as Record<string, unknown>;
  const churn = (state.rentalResponse?.churn ?? {}) as Record<string, unknown>;
  const override = state.generalInputs.rentalLossOverride;
  // Percent text; '' = use the 95th %ile cohort loss.
  const [lossPct, setLossPct] = useState(override != null ? String(override * 100) : '');
  const opts = state.rentalResponse?.ltvOptions;
  const ri: RentalLtvInputs = {
    assetType: null,
    fxDevalPct: null,
    fxCountry: null,
    fxRiskRating: 'Orange',
    fxHedgeRate: 0,
    fxHedgeType: 'Roll',
    proposedLtv: null,
    fxDiscountPct: null,
    fxTenorBasis: 'guide_24m',
    mrrOverCostOverride: null,
    mrrMultiplierOverride: null,
    ...state.generalInputs.rentalLtv,
  };
  const setRi = (patch: Partial<RentalLtvInputs>) =>
    dispatch({ type: 'setGeneralInputs', inputs: { rentalLtv: { ...ri, ...patch } } });
  // Percent text per field; '' = null (hedge rate: 0).
  const [pct, setPct] = useState<Record<string, string>>(() => ({
    fxDevalPct: ri.fxDevalPct != null ? String(ri.fxDevalPct * 100) : '',
    fxHedgeRate: ri.fxHedgeRate ? String(ri.fxHedgeRate * 100) : '',
    proposedLtv: ri.proposedLtv != null ? String(ri.proposedLtv * 100) : '',
    fxDiscountPct: ri.fxDiscountPct != null ? String(ri.fxDiscountPct * 100) : '',
    mrrOverCostOverride: ri.mrrOverCostOverride != null ? String(ri.mrrOverCostOverride * 100) : '',
  }));
  const [multText, setMultText] = useState(
    ri.mrrMultiplierOverride != null ? String(ri.mrrMultiplierOverride) : '',
  );
  type PctKey = 'fxDevalPct' | 'fxHedgeRate' | 'proposedLtv' | 'fxDiscountPct' | 'mrrOverCostOverride';
  // Keep the Overrides section open while any override is set, so it is never hidden.
  const hasOverride =
    lossPct !== '' ||
    multText !== '' ||
    (state.generalInputs.rentalDepreciationBasis ?? 'first_lease') !== 'first_lease' ||
    (ri.fxTenorBasis ?? 'guide_24m') !== 'guide_24m' ||
    (['fxDevalPct', 'fxDiscountPct', 'mrrOverCostOverride', 'proposedLtv'] as const).some((k) => pct[k] !== '');
  const pctField = (key: PctKey, label: string, placeholder: string) => (
    <div className="sd-field">
      <span>{label}</span>
      <Input
        type="number"
        min={0}
        step={0.1}
        placeholder={placeholder}
        value={pct[key]}
        onChange={(e) => {
          setPct({ ...pct, [key]: e.target.value });
          const n = e.target.value === '' ? null : Number(e.target.value) / 100;
          setRi({ [key]: key === 'fxHedgeRate' ? (n ?? 0) : n });
        }}
      />
    </div>
  );
  const select = (
    key: 'assetType' | 'fxCountry' | 'fxRiskRating' | 'fxHedgeType',
    label: string,
    values: string[],
    blank?: string,
  ) => (
    <div className="sd-field">
      <span>{label}</span>
      <Select aria-label={label} value={ri[key] ?? ''} onChange={(e) => setRi({ [key]: e.target.value || null })}>
        {blank != null && <option value="">{blank}</option>}
        {values.map((o) => (
          <option key={o} value={o}>
            {o}
          </option>
        ))}
      </Select>
    </div>
  );

  const pct2 = (v: unknown) => (num(v) === null ? 'n/a' : `${(num(v)! * 100).toFixed(2)}%`);
  const money = (v: unknown) =>
    num(v) === null ? 'n/a' : `$${num(v)!.toLocaleString(undefined, { maximumFractionDigits: 0 })}`;
  const hr = <hr style={{ border: 'none', borderTop: '1px solid var(--sd-border, #e7ecee)' }} />;
  const h3 = (text: string) => <h3 className="sd-h2" style={{ fontSize: '1rem' }}>{text}</h3>;

  // The Guide's asset-value LTV, step by step - the rental counterpart of the
  // Lending Suggested LTV matrix.
  type FxSteps = {
    tenor_bucket: number;
    historical: number;
    utilized: number;
    stress_factor: number;
    stressed: number;
    base: number;
    slippage: number;
    roll_risk_high: number;
    roll_risk_low: number;
    selected_high: number;
    selected_low: number;
    discount: number;
    adjusted_high: number;
    adjusted_low: number;
    curve_tenors: number[];
    curve_values: number[];
  };
  const fx = (ltv['fx_steps'] as FxSteps | null | undefined) ?? null;
  const stepCols: TableColumn<{ step: string; value: string; how: string; big?: boolean }>[] = [
    { key: 'step', header: 'Step', render: (r) => (r.big ? <strong>{r.step}</strong> : r.step) },
    { key: 'how', header: 'How', render: (r) => <span className="sd-muted">{r.how}</span> },
    { key: 'value', header: 'Value', align: 'right', render: (r) => (r.big ? <strong>{r.value}</strong> : r.value) },
  ];
  const steps = [
    { step: 'Stressed asset loss', value: fmtPct(ltv['stressed_asset_loss']), how: `(Asset loss used (${fmtPct(ltv['loss_used'])}, ${String(ltv['loss_source'] ?? 'n/a')}) + loss adjustment) x 1.7.` },
    { step: 'Sector minimum loss', value: fmtPct(ltv['sector_min_loss']), how: 'By asset type: 20% productive / 25% non-productive vehicles, 15% property, solar or not set.' },
    { step: 'Expected resale value', value: fmtPct(ltv['expected_resale_value']), how: '1 - max(sector minimum, stressed loss).' },
    { step: 'FX build-up', value: pct2(ltv['fx_build_up']), how: `Country 99th %ile x 1.2 (hedge cap) + slippage + roll risk (${pct2(ltv['roll_risk'])}), over the ${fmt(ltv['fx_tenor_bucket'], 0)}m tenor bucket (${ltv['fx_tenor_basis'] === 'useful_life' ? 'full useful life' : 'useful life capped at 24m'}).` },
    { step: 'FX discount', value: pct2(ltv['fx_discount']), how: `${String(ltv['fx_discount_source'] ?? 'n/a')}: Green/Orange 50%, Red 25% (LTV Calculator v3), max 50%.` },
    { step: 'FX devaluation', value: pct2(ltv['fx_deval_used']), how: 'Entered FX deval, or the build-up, x (1 - FX discount).' },
    { step: 'Resale value after FX', value: fmtPct(ltv['expected_resale_value_after_fx']), how: 'Expected resale value / (1 + FX devaluation).' },
    { step: 'Subscription support', value: pct2(ltv['subscription_support']), how: `min(MRR multiplier (${fmt(ltv['mrr_multiplier'], 2)}, ${String(ltv['mrr_multiplier_source'] ?? 'churn 3y')}), cap for the asset type) x subscription margin (${pct2(ltv['subscription_margin'])}, ${String(ltv['subscription_margin_source'] ?? 'tape')}); 0 with under 12 months of history.` },
    { step: 'Asset LTV', value: fmtPct(ltv['ltv_asset_value']), how: 'Resale value after FX x (1 + subscription support). No cap, as in the LTV Calculator.', big: true },
    { step: 'Proposed LTV', value: fmtPct(ltv['ltv_proposed']), how: 'Analyst-set LTV when entered, else the Asset LTV.', big: true },
  ];

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
      <h2 className="sd-h2">LTV Calculator</h2>

      <p className="sd-h2" style={{ fontSize: '0.95rem', fontWeight: 700 }}>
        Inputs
      </p>
      <p className="sd-muted" style={{ margin: 0 }}>
        * Recommended for any real deal - left blank they can overstate the LTV. Everything else has a sensible default.
      </p>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))', gap: 12, alignItems: 'end' }}>
        {opts && select('assetType', 'Asset type *', opts.assetTypes, 'Not set (15% min, 6x MRR)')}
        {opts && select('fxCountry', 'FX country *', [...opts.countries].sort((a, b) => a.localeCompare(b)), 'None (no FX)')}
        {opts && select('fxRiskRating', 'Macro FX risk rating *', opts.fxRiskRatings)}
        {pctField('fxHedgeRate', 'Hedge rate (%)', 'Blank = unhedged')}
        {opts && select('fxHedgeType', 'Hedge type', opts.hedgeTypes)}
        <div className="sd-field">
          <span>Useful life (years)</span>
          <Input
            type="number"
            min={0.5}
            step={0.5}
            value={state.generalInputs.rentalUsefulLifeYears ?? 3}
            onChange={(e) =>
              dispatch({ type: 'setGeneralInputs', inputs: { rentalUsefulLifeYears: Number(e.target.value) || 3 } })
            }
          />
        </div>
      </div>
      <details className="sd-card" open={hasOverride || undefined}>
        <summary style={{ cursor: 'pointer', fontWeight: 600 }}>Overrides (optional) - leave blank to use the figures calculated from the tape</summary>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))', gap: 12, alignItems: 'end', marginTop: 12 }}>
          <div className="sd-field">
            <span>Asset loss used (%)</span>
            <Input
              type="number"
              min={0}
              max={100}
              step={0.1}
              placeholder={`Blank = 95th %ile (${fmtPct(ltv['loss_pctile_95'])})`}
              value={lossPct}
              onChange={(e) => {
                setLossPct(e.target.value);
                const n = e.target.value === '' ? null : Number(e.target.value) / 100;
                dispatch({ type: 'setGeneralInputs', inputs: { rentalLossOverride: n } });
              }}
            />
          </div>
          {pctField('fxDevalPct', 'FX devaluation (%)', 'Blank = from country')}
          {pctField('fxDiscountPct', 'FX discount (%, max 50)', 'Blank = by risk rating')}
          {pctField('mrrOverCostOverride', 'MRR / asset cost (%)', 'Blank = from tape')}
          <div className="sd-field">
            <span>MRR multiplier (x)</span>
            <Input
              type="number"
              min={0}
              step={0.1}
              placeholder={`Blank = churn 3y (${fmt(churn['multiplier_3y'], 2)})`}
              value={multText}
              onChange={(e) => {
                setMultText(e.target.value);
                setRi({ mrrMultiplierOverride: e.target.value === '' ? null : Number(e.target.value) });
              }}
            />
          </div>
          {pctField('proposedLtv', 'Proposed LTV (%)', 'Blank = calculated')}
          <div className="sd-field">
            <span>Depreciation life</span>
            <Select
              aria-label="Depreciation life"
              value={state.generalInputs.rentalDepreciationBasis ?? 'first_lease'}
              onChange={(e) =>
                dispatch({
                  type: 'setGeneralInputs',
                  inputs: { rentalDepreciationBasis: e.target.value as 'first_lease' | 'useful_life' },
                })
              }
            >
              <option value="first_lease">First lease term (template)</option>
              <option value="useful_life">Useful life setting</option>
            </Select>
          </div>
          <div className="sd-field">
            <span>FX tenor</span>
            <Select
              aria-label="FX tenor"
              value={ri.fxTenorBasis ?? 'guide_24m'}
              onChange={(e) => setRi({ fxTenorBasis: e.target.value as 'guide_24m' | 'useful_life' })}
            >
              <option value="guide_24m">Useful life, max 24m (Guide)</option>
              <option value="useful_life">Full useful life (LTV Calculator)</option>
            </Select>
          </div>
        </div>
      </details>
      <div className="sd-actions">
        <Button variant="secondary" onClick={() => void analyse(state.dedupeActive)}>
          Apply
        </Button>
      </div>

      {ltv['has_12m_history'] === false ? (
        <Alert tone="info">
          Under 12 months of history: the sector minimum loss is used (unless a loss is entered) and the MRR
          multiplier is 0.
        </Alert>
      ) : null}
      {num(ltv['loss_pctile_95']) === null && ltv['loss_source'] !== 'analyst' ? (
        <Alert tone="info">
          No cohort has enough defaults for a 95th %ile loss, so the sector minimum loss is used. Enter an asset loss
          above to override.
        </Alert>
      ) : null}
      {typeof ltv['roll_risk_note'] === 'string' ? <Alert tone="info">{ltv['roll_risk_note']}</Alert> : null}

      {hr}
      {h3('Outputs - Suggested LTV')}
      <RentalLtvMatrix
        rows={(ltv['ltv_matrix'] as RentalMatrixRow[] | undefined) ?? []}
        resale={num(ltv['expected_resale_value'])}
        support={num(ltv['subscription_support'])}
      />
      <p className="sd-muted">
        Proposed LTV:{' '}
        <strong>{fmtPct(ltv['ltv_proposed'])}</strong>
        {num(state.generalInputs.rentalLtv?.proposedLtv) !== null ? ' (analyst-set)' : ' (calculated)'}.
      </p>

      {hr}
      {h3('Back-Up')}
      <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          {h3('FX Backup')}
          {fx ? (
            <>
              <SnapshotTable
                tips
                rows={[
                  { label: 'Term', value: `${fx.tenor_bucket} months`, help: `FX tenor bucket - ${ltv['fx_tenor_basis'] === 'useful_life' ? 'full useful life' : 'useful life capped at 24 months (Guide)'}, snapped to the nearest bucket.` },
                  { label: 'Historical Devaluation', value: fmtPct(fx.historical), help: '99th-percentile historical FX devaluation for the selected country and tenor.' },
                  { label: 'Utilized Historical FX Deval', value: fmtPct(fx.utilized), help: 'Higher of the tenor figure and the 6-month figure.' },
                  { label: 'Stress FX Devaluation', value: fmtPct(fx.stressed), help: `Utilized FX devaluation x the FX stress factor (${fx.stress_factor}x).` },
                  { label: 'Base FX Deval', value: fmtPct(fx.base), help: 'Stress FX devaluation, capped at the hedge rate when the deal is hedged.' },
                  { label: 'FX Slippage Stress', value: fmtPct(fx.slippage), help: 'FX basis-risk slippage for the selected country.' },
                  { label: 'Selected FX Deval (High)', value: fmtPct(fx.selected_high), help: `Base + slippage + high-end roll risk (${pct2(fx.roll_risk_high)}).` },
                  { label: 'Selected FX Deval (Low)', value: fmtPct(fx.selected_low), help: `Base + slippage + low-end roll risk (${pct2(fx.roll_risk_low)}).` },
                  { label: 'FX deval discount', value: fmtPct(fx.discount), help: `${String(ltv['fx_discount_source'] ?? '')}: Green/Orange 50%, Red 25% (LTV Calculator v3), max 50%.` },
                  { label: 'Adjusted FX Deval (High / Low)', value: `${pct2(fx.adjusted_high)} / ${pct2(fx.adjusted_low)}`, help: 'Selected FX deval x (1 - discount) - used in the Suggested LTV.' },
                ]}
              />
              <FxCurveChart
                country={String(ri.fxCountry ?? '')}
                tenors={fx.curve_tenors}
                values={fx.curve_values}
                selected={fx.historical}
                tenor={fx.tenor_bucket}
              />
            </>
          ) : (
            <p className="sd-muted">
              {num(ri.fxDevalPct) !== null
                ? `FX devaluation entered: ${pct2(ri.fxDevalPct)}, x (1 - discount ${pct2(ltv['fx_discount'])}) = ${pct2(ltv['fx_deval_used'])}.`
                : 'No FX country selected - no FX component.'}
            </p>
          )}
        </div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          {h3('Credit Stress Backup')}
          <SnapshotTable
                tips
            rows={[
              { label: '95th %ile Loss', value: fmtPct(ltv['loss_pctile_95']), help: '95th percentile cohort value-loss (cohorts with 10+ defaults; recovered with no amount counted at 85% of value).' },
              { label: 'Asset loss used', value: fmtPct(ltv['loss_used']), help: `${String(ltv['loss_source'] ?? 'n/a')} - the analyst-entered loss when given, else the 95th %ile.` },
              { label: 'Stress Loss', value: fmtPct(ltv['stressed_asset_loss']), help: '(Asset loss used + loss adjustment) x the credit stress factor (1.7x).' },
              { label: 'Min Sector Loss Rate', value: fmtPct(ltv['sector_min_loss']), help: 'By asset type: 20% productive / 25% non-productive vehicles, 15% property, solar or not set.' },
              { label: 'Selected Stress Loss', value: fmtPct(1 - (num(ltv['expected_resale_value']) ?? NaN)), help: 'Max(stress loss, minimum sector loss).' },
              { label: 'Defaulted contracts > 3m', value: fmt(ltv['n_defaulted_gt_3m'], 0), help: 'Contracts closed at least 3 months before the extraction date.' },
              { label: 'Defaulted last 12m', value: fmt(ltv['n_defaulted_last_12m'], 0), help: 'Contracts that defaulted in the last 12 months.' },
              { label: '% recovered', value: fmtPct(ltv['pct_recovered']), help: 'Defaulted contracts whose asset was recovered.' },
              { label: 'Recovery Rate (12m)', value: fmtPct(ltv['pct_recovered_last_12m']), help: 'Recovered over the last 12 months, on the same defaulted contracts.' },
              { label: 'Average Useful Life (m)', value: fmt(ltv['avg_useful_life_m'], 1), help: 'Cost-weighted asset life used for depreciation, in months.' },
            ]}
          />
          <LossLineChart
            rows={((ltv['cohort_loss_rows'] as Array<{ cohort: string; loss: number }> | undefined) ?? []).map((r) => ({
              cohort: r.cohort,
              lossRate: r.loss,
            }))}
            green={num(ltv['loss_pctile_95'])}
          />
        </div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          {h3('Subscription (MRR) Backup')}
          <SnapshotTable
                tips
            rows={[
              { label: 'MRR', value: money(ltv['mrr']), help: 'Monthly expected payment on open contracts.' },
              { label: 'MRR (active <= DSLP30)', value: money(ltv['mrr_dslp30']), help: 'MRR from open contracts paid within the last 30 days.' },
              { label: 'MRR / average cost', value: pct2(ltv['mrr_over_avg_cost']), help: 'MRR relative to average asset cost.' },
              { label: 'Subscription margin', value: pct2(ltv['subscription_margin']), help: `${String(ltv['subscription_margin_source'] ?? 'tape')} - analyst MRR / cost when entered, else avg MRR / asset cost over the last 12 month-ends x collection rate.` },
              { label: 'Average monthly churn', value: fmtPct(churn['avg_churn']), help: 'Contracts ending / contracts active, averaged over the months used.' },
              { label: '95th %ile churn', value: fmtPct(churn['pctile_95']), help: '95th percentile of monthly churn over the months used.' },
              { label: 'Stressed churn (x1.7)', value: fmtPct(churn['stress_churn']), help: '95th %ile churn x 1.7, capped at 100%.' },
              { label: 'Months used', value: fmt(churn['n_months_used'], 0), help: 'Months in the last 12 above the minimum per cohort (General Inputs); all qualifying months when none are.' },
              { label: 'MRR multiplier (3y)', value: fmt(churn['multiplier_3y'], 2), help: 'Months of MRR expected over 3 years at the stressed churn.' },
              { label: 'MRR multiplier used', value: fmt(ltv['mrr_multiplier_used'], 2), help: `${String(ltv['mrr_multiplier_source'] ?? 'churn 3y')}, capped for the asset type (6x or 36x); 0 with under 12 months of history.` },
              { label: 'Subscription support', value: pct2(ltv['subscription_support']), help: 'MRR multiplier used x subscription margin.' },
            ]}
          />
        </div>
      </div>

      <details>
        <summary className="sd-muted" style={{ cursor: 'pointer' }}>
          How it's calculated (step by step)
        </summary>
        <Table columns={stepCols} rows={steps} />
      </details>
    </div>
  );
}

type RentalMatrixRow = {
  scenario: string;
  fx_deval: number;
  advance_asset_value: number;
  ltv_with_cash_flows: number;
};

/** Rental counterpart of LtvMatrix: FX High / No FX / FX Low x advance on asset
 * value and LTV with future cash flows (LTV Calculator v3 Assets rows 40-47). */
export function RentalLtvMatrix({
  rows,
  resale,
  support,
}: {
  rows: RentalMatrixRow[];
  resale: number | null;
  support: number | null;
}) {
  const p2 = (v: number | null) => (v === null ? 'n/a' : `${(v * 100).toFixed(2)}%`);
  type R = { label: string; help: string; fx: string; advance: string; ltv: string; big?: boolean };
  const INTRO: Record<string, string> = {
    'FX High': 'The main case, with the biggest likely currency fall.',
    'No FX': 'What it would be if the currency did not fall at all.',
    'FX Low': 'A milder currency fall (same as FX High when the hedge runs to term).',
  };
  const calc = (r: RentalMatrixRow) => {
    const fxPart =
      r.fx_deval > 0
        ? ` A ${p2(r.fx_deval)} currency fall brings that down to ${fmtPct(r.advance_asset_value)}.`
        : '';
    return (
      `${INTRO[r.scenario] ?? ''} After expected losses the asset is worth ${fmtPct(resale)} of its value.` +
      fxPart +
      ` Counting the rental income still to come (+${p2(support)}) gives ${fmtPct(r.ltv_with_cash_flows)}.`
    );
  };
  const strong = (r: R, v: string) => (r.big ? <strong>{v}</strong> : v);
  const cols: TableColumn<R>[] = [
    {
      key: 'label',
      header: '',
      render: (r) => (
        <span>
          {strong(r, r.label)}
          <HelpTip text={r.help} />
        </span>
      ),
    },
    {
      key: 'fx',
      header: <>FX deval<HelpTip text="How much we assume the local currency could fall against the dollar in this case." /></>,
      align: 'right',
      render: (r) => strong(r, r.fx),
    },
    {
      key: 'advance',
      header: <>Advance on asset value<HelpTip text="How much we would lend against the asset alone, after expected losses and the currency fall." /></>,
      align: 'right',
      render: (r) => strong(r, r.advance),
    },
    {
      key: 'ltv',
      header: <>LTV with future cash flows<HelpTip text="The advance plus credit for the rental income still expected to come in." /></>,
      align: 'right',
      render: (r) => strong(r, r.ltv),
    },
  ];
  const data: R[] = rows.map((r) => ({
    label: r.scenario,
    help: calc(r),
    fx: num(r.fx_deval) === null ? 'n/a' : `${(r.fx_deval * 100).toFixed(2)}%`,
    advance: fmtPct(r.advance_asset_value),
    ltv: fmtPct(r.ltv_with_cash_flows),
    big: r.scenario === 'FX High',
  }));
  return <Table columns={cols} rows={data} />;
}
