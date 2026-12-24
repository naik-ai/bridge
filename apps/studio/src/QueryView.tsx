import { useState } from 'react';
import { type Table, plural, post } from './api';

type Result = { columns: string[]; rows: unknown[][]; truncated: boolean };

export function QueryView({ tables }: { tables: Table[] }) {
  const biggest = [...tables].filter((t) => !t.derived).sort((a, b) => b.rows - a.rows)[0];
  const [sql, setSql] = useState(biggest ? `SELECT *\nFROM ${biggest.name}\nLIMIT 100` : 'SELECT 1');
  const [out, setOut] = useState<Result>();
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);
  const run = async () => {
    setBusy(true); setError(undefined);
    try { setOut(await post<Result>('/api/sql', { sql })); } catch (e) { setError((e as Error).message); } finally { setBusy(false); }
  };
  return (
    <div className="query">
      <label htmlFor="sql">SQL <span className="muted">read only, DuckDB syntax</span></label>
      <textarea id="sql" spellCheck={false} value={sql} onChange={(e) => setSql(e.target.value)} onKeyDown={(e) => { if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) void run(); }} />
      <div className="inline"><button className="btn primary" disabled={busy} onClick={() => void run()}>{busy ? 'Running…' : 'Run'}</button><span className="muted">Ctrl or ⌘ + Enter</span></div>
      {error && <pre className="notice bad" role="alert">{error}</pre>}
      {out && !error && <><p className="muted">{plural(out.rows.length, 'row')}{out.truncated ? ' shown, more available' : ''}</p>
        <div className="scroll"><table className="result"><thead><tr>{out.columns.map((c, i) => <th key={i}>{c}</th>)}</tr></thead>
          <tbody>{out.rows.map((r, i) => <tr key={i}>{r.map((v, j) => <td key={j}>{v == null ? <i>empty</i> : typeof v === 'object' ? JSON.stringify(v) : String(v)}</td>)}</tr>)}</tbody></table></div></>}
    </div>
  );
}
