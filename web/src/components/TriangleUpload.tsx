import { useState } from 'react';
import { convertCohortTriangles, ingestFile, type IngestResponse } from '../api/engine';
import { Alert, Button } from './ui';

/** Cohort triangles upload (Rental, Aggregate cohort / monthly): one file per
 * measure, each a cohort column + M0, M1, ... columns. The server converts
 * them to one long cohort x report month file (rental_cohort/triangles.py). */
const MEASURES = [
  { key: 'active_assets', label: 'Active assets', required: true },
  { key: 'amount_collected', label: 'Amount collected', required: true },
  { key: 'written_off_assets', label: 'Written-off assets', required: false },
  { key: 'active_customers', label: 'Active customers', required: false },
];

export function TriangleUpload({ onLoaded }: { onLoaded: (parsed: IngestResponse) => void }) {
  const [files, setFiles] = useState<Record<string, IngestResponse>>({});
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notes, setNotes] = useState<string[]>([]);

  const pick = async (key: string, file: File | undefined) => {
    if (!file) return;
    setBusy(key);
    setError(null);
    try {
      const parsed = await ingestFile(file);
      setFiles((prev) => ({ ...prev, [key]: parsed }));
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not read that file.');
    } finally {
      setBusy(null);
    }
  };

  const convert = async () => {
    setBusy('convert');
    setError(null);
    try {
      const out = await convertCohortTriangles(
        Object.fromEntries(Object.entries(files).map(([k, f]) => [k, f.ingestId])),
      );
      setNotes(out.notes);
      onLoaded(out);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not convert the triangles.');
    } finally {
      setBusy(null);
    }
  };

  const ready = MEASURES.every((m) => !m.required || files[m.key]);
  return (
    <div className="sd-card">
      <p className="sd-muted" style={{ marginTop: 0 }}>
        One file per measure: a cohort column (e.g. 2024-01), optionally a cohort-size column, and month columns M0,
        M1, M2… where Mk is k months after the cohort month.
      </p>
      <div className="sd-grid sd-grid--2">
        {MEASURES.map((m) => (
          <label className="sd-field" key={m.key}>
            <span>
              {m.label}
              {m.required ? ' *' : ' (optional)'}
            </span>
            <input
              type="file"
              accept=".xlsx,.xls,.csv"
              disabled={busy !== null}
              onChange={(e) => void pick(m.key, e.target.files?.[0])}
            />
            <span className="sd-muted">
              {busy === m.key ? 'Reading…' : files[m.key] ? `${files[m.key].name} · ${files[m.key].rowCount} cohorts` : ''}
            </span>
          </label>
        ))}
      </div>
      {error ? <Alert tone="error">{error}</Alert> : null}
      {notes.length ? <Alert tone="info">{notes.join(' ')}</Alert> : null}
      <div className="sd-actions" style={{ marginTop: 12 }}>
        <Button disabled={!ready || busy !== null} onClick={() => void convert()}>
          {busy === 'convert' ? 'Converting…' : 'Convert and load'}
        </Button>
      </div>
    </div>
  );
}
