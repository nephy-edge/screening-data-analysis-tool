import { Fragment, useState, type HTMLAttributes, type ReactNode } from 'react';

export interface TableColumn<T> {
  key: string;
  header: ReactNode;
  render?: (row: T) => ReactNode;
  align?: 'left' | 'right';
  mono?: boolean;
}

interface TableProps<T> extends HTMLAttributes<HTMLDivElement> {
  columns: TableColumn<T>[];
  rows: T[];
  /** Optional detail for a row; when given, rows get a toggle that shows it underneath. */
  expand?: (row: T) => ReactNode | null;
}

export function Table<T>({ columns, rows, expand }: TableProps<T>) {
  const [open, setOpen] = useState<Set<number>>(new Set());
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
              <th key={col.key} style={{ textAlign: col.align ?? 'left' }}>
                {col.header}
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
      </table>
    </div>
  );
}
