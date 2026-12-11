import { Fragment, useState, type HTMLAttributes, type ReactNode } from 'react';

export interface TableColumn<T> {
  key: string;
  header: ReactNode;
  render?: (row: T) => ReactNode;
  align?: 'left' | 'right';
  mono?: boolean;
  /** Makes the header clickable to sort by this value (blanks last). */
  sortValue?: (row: T) => number | string | null | undefined;
}

interface TableProps<T> extends HTMLAttributes<HTMLDivElement> {
  columns: TableColumn<T>[];
  rows: T[];
  /** Optional detail for a row; when given, rows get a toggle that shows it underneath. */
  expand?: (row: T) => ReactNode | null;
  /** Rows kept under the body (e.g. a total), never sorted. */
  footer?: T[];
}

export function Table<T>({ columns, rows: unsorted, expand, footer }: TableProps<T>) {
  const [open, setOpen] = useState<Set<number>>(new Set());
  const [sort, setSort] = useState<{ key: string; dir: 1 | -1 } | null>(null);
  const sortCol = sort ? columns.find((c) => c.key === sort.key && c.sortValue) : undefined;
  const rows = sortCol
    ? [...unsorted].sort((a, b) => {
        const x = sortCol.sortValue!(a);
        const y = sortCol.sortValue!(b);
        if (x == null || x === '') return y == null || y === '' ? 0 : 1;
        if (y == null || y === '') return -1;
        return (x < y ? -1 : x > y ? 1 : 0) * sort!.dir;
      })
    : unsorted;
  // Click: ascending, then descending, then back to the original order.
  const cycle = (key: string) =>
    setSort((s) => (s?.key !== key ? { key, dir: 1 } : s.dir === 1 ? { key, dir: -1 } : null));
  const toggle = (i: number) =>
    setOpen((prev) => {
      const next = new Set(prev);
      if (next.has(i)) next.delete(i);
      else next.add(i);
      return next;
    });
  const span = columns.length + (expand ? 1 : 0);
  return (
    <div className="sd-table">
      <table>
        <thead>
          <tr>
            {expand && <th style={{ width: 28 }} />}
            {columns.map((col) => (
              <th
                key={col.key}
                style={{ textAlign: col.align ?? 'left' }}
                aria-sort={sort?.key === col.key ? (sort.dir === 1 ? 'ascending' : 'descending') : undefined}
              >
                {col.sortValue ? (
                  <button
                    type="button"
                    onClick={() => cycle(col.key)}
                    style={{ background: 'none', border: 0, padding: 0, font: 'inherit', color: 'inherit', cursor: 'pointer' }}
                  >
                    {col.header}
                    {sort?.key === col.key ? (sort.dir === 1 ? ' ▲' : ' ▼') : ''}
                  </button>
                ) : (
                  col.header
                )}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, rIdx) => {
            const isOpen = open.has(rIdx);
            return (
              <Fragment key={rIdx}>
                <tr>
                  {expand && (
                    <td>
                      <button
                        type="button"
                        aria-expanded={isOpen}
                        aria-label={isOpen ? 'Hide details' : 'Show details'}
                        onClick={() => toggle(rIdx)}
                        style={{ background: 'none', border: 0, cursor: 'pointer', padding: 0, fontSize: 12 }}
                      >
                        {isOpen ? '▾' : '▸'}
                      </button>
                    </td>
                  )}
                  {columns.map((col) => (
                    <td key={col.key} style={{ textAlign: col.align ?? 'left' }}>
                      {col.render ? (
                        col.render(row)
                      ) : (
                        <span className={col.mono ? 'sd-mono' : undefined}>{String((row as Record<string, unknown>)[col.key] ?? '')}</span>
                      )}
                    </td>
                  ))}
                </tr>
                {expand && isOpen && (
                  <tr>
                    <td colSpan={span} style={{ background: 'var(--sd-surface-2, #f6f8f9)', padding: 12 }}>
                      {expand(row)}
                    </td>
                  </tr>
                )}
              </Fragment>
            );
          })}
        </tbody>
        {footer && footer.length > 0 && (
          <tfoot>
            {footer.map((row, i) => (
              <tr key={i}>
                {expand && <td />}
                {columns.map((col) => (
                  <td key={col.key} style={{ textAlign: col.align ?? 'left', fontWeight: 600 }}>
                    {col.render ? col.render(row) : String((row as Record<string, unknown>)[col.key] ?? '')}
                  </td>
                ))}
              </tr>
            ))}
          </tfoot>
        )}
      </table>
    </div>
  );
}
