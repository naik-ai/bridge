import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useState } from 'react';
import { type SavedQuery, type Table, get, plural, post } from './api';
import { Chart, chartable } from './Chart';

type Result = { columns: string[]; rows: unknown[][]; truncated: boolean };

export function QueryView({ tables }: { tables: Table[] }) {
  const biggest = [...tables].filter((t) => !t.derived).sort((a, b) => b.rows - a.rows)[0];
  const [sql, setSql] = useState(biggest ? `SELECT *\nFROM ${biggest.name}\nLIMIT 100` : 'SELECT 1');
  const [out, setOut] = useState<Result>();
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);
  const qc = useQueryClient();
  const saved = useQuery({ queryKey: ['queries'], queryFn: () => get<SavedQuery[]>('/api/queries') });
  const [name, setName] = useState('');
  const [runs, setRuns] = useState(0);
  const store = async (work: Promise<unknown>) => { try { setError(undefined); await work; await qc.invalidateQueries({ queryKey: ['queries'] }); } catch (e) { setError((e as Error).message); } };
  const exists = saved.data?.some((q) => q.name === name.trim());
  const run = async () => {
    setBusy(true); setError(undefined);
    try { setOut(await post<Result>('/api/sql', { sql })); setRuns((n) => n + 1); } catch (e) { setError((e as Error).message); } finally { setBusy(false); }
  };
  return (
    <div className="query">
      <label htmlFor="sql">SQL <span className="muted">read only, DuckDB syntax</span></label>
      <textarea id="sql" spellCheck={false} value={sql} onChange={(e) => setSql(e.target.value)} onKeyDown={(e) => { if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) void run(); }} />
      <div className="inline"><button className="btn primary" disabled={busy} onClick={() => void run()}>{busy ? 'Running…' : 'Run'}</button><span className="muted">Ctrl or ⌘ + Enter</span><span className="grow" />
        {Boolean(saved.data?.length) && <select aria-label="Open a saved query" value="" onChange={(e) => { const q = saved.data!.find((x) => x.name === e.target.value)!; setSql(q.sql); setName(q.name); }}>
          <option value="" disabled>Saved queries</option>{saved.data!.map((q) => <option key={q.name}>{q.name}</option>)}</select>}
        <input aria-label="Query name" placeholder="Name to save as" value={name} onChange={(e) => setName(e.target.value)} />
        <button className="btn" disabled={!name.trim()} onClick={() => void store(post('/api/queries', { name, sql }))}>{exists ? 'Replace' : 'Save'}</button>
        {exists && <button className="btn" onClick={() => void store(post('/api/queries/delete', { name: name.trim(), sql: '' })).then(() => setName(''))}>Delete</button>}</div>
      {error && <pre className="notice bad" role="alert">{error}</pre>}
      {out && !error && <><p className="muted">{plural(out.rows.length, 'row')}{out.truncated ? ' shown, more available' : ''}</p>
        {chartable(out) && <Chart key={runs} {...out} />}
        <div className="scroll"><table className="result"><thead><tr>{out.columns.map((c, i) => <th key={i}>{c}</th>)}</tr></thead>
          <tbody>{out.rows.map((r, i) => <tr key={i}>{r.map((v, j) => <td key={j}>{v == null ? <i>empty</i> : typeof v === 'object' ? JSON.stringify(v) : String(v)}</td>)}</tr>)}</tbody></table></div></>}
    </div>
  );
}
