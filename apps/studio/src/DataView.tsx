import { useQuery } from '@tanstack/react-query';
import { ArrowDown, ArrowUp, Database, Download, X } from 'lucide-react';
import { useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { type Filter, type Page, type Row, type Table, type Trace, get, num, post, url, Access, atLeast } from './api';

const ROW = 30, BLOCK = 200;
const numeric = (t: string) => /INT|DECIMAL|DOUBLE/.test(t);

export function DataView({ version, tables, table, onTable }: { version: string; tables: Table[]; table?: string; onTable: (t: string) => void }) {
  const [pg, setPg] = useState(false);
  const [find, setFind] = useState('');
  const may = useContext(Access);
  const current = tables.find((t) => t.name === table) ?? [...tables].filter((t) => !t.derived).sort((a, b) => b.rows - a.rows)[0] ?? tables[0];
  if (!current) return <p className="empty">No tables were found in these files. Check Review for reasons.</p>;
  return (
    <div className="split">
      <aside className="list" aria-label="Tables">
        {tables.length > 20 && <input type="search" aria-label="Find a table" placeholder={`Find in ${num(tables.length)} tables`} value={find} onChange={(e) => setFind(e.target.value)} />}
        <div className="names">
          {tables.filter((t) => t.name.includes(find.trim().toLowerCase().replace(/[\s-]+/g, '_'))).map((t) => (
            <button key={t.name} title={t.name} aria-current={t === current ? 'true' : undefined} onClick={() => onTable(t.name)}>
              <span>{t.name}</span><small>{num(t.rows)}</small>
            </button>))}
        </div>
        {atLeast(may.role, may.exports) && <h3>Export</h3>}
        {atLeast(may.role, may.exports) && [['csv', 'CSV files'], ['xlsx', 'Excel workbook'], ['parquet', 'Parquet files'], ['duckdb', 'DuckDB file'], ['json', 'JSON files'], ['sql', 'SQL script']].map(([f, l]) => (
          <a key={f} href={url(`/api/export/${f}`)} download><Download size={14} aria-hidden /><span>{l}</span></a>))}
        {atLeast(may.role, 'admin') && <button className="row" onClick={() => setPg(true)}><Database size={14} aria-hidden /><span>PostgreSQL</span></button>}
        {pg && <PostgresDialog onClose={() => setPg(false)} />}
      </aside>
      <GridView key={current.name} version={version} table={current} />
    </div>
  );
}

function GridView({ version, table }: { version: string; table: Table }) {
  const [sort, setSort] = useState<{ column: string; desc: boolean }>();
  const [column, setColumn] = useState(table.columns.find((c) => c.type === 'VARCHAR')?.name ?? table.columns[0]?.name ?? '');
  const [term, setTerm] = useState('');
  const [filter, setFilter] = useState<Filter[]>([]);
  const [picked, setPicked] = useState<Row>();
  useEffect(() => {
    const t = setTimeout(() => setFilter(term ? [{ column, op: 'contains', value: term }] : []), 250);
    return () => clearTimeout(t);
  }, [term, column]);
  return (
    <>
      <section className="gridwrap">
        <div className="toolbar">
          <label htmlFor="fc" className="sr">Column to search</label>
          <select id="fc" value={column} onChange={(e) => setColumn(e.target.value)}>{table.columns.map((c) => <option key={c.name}>{c.name}</option>)}</select>
          <input aria-label={`Search ${column}`} placeholder={`Search ${column}`} value={term} onChange={(e) => setTerm(e.target.value)} />
        </div>
        <Grid version={version} table={table} sort={sort} filters={filter} selected={picked?._id as string}
          onSort={(c) => setSort((s) => (s?.column !== c ? { column: c, desc: false } : s.desc ? undefined : { column: c, desc: true }))} onPick={setPicked} />
      </section>
      {picked?._id != null && <TracePanel version={version} table={table.name} id={String(picked._id)} onClose={() => setPicked(undefined)} />}
    </>
  );
}

/** Draws only visible rows. Scroll position is a row number, so millions of rows work without huge DOM heights. */
function Grid({ version, table, sort, filters, selected, onSort, onPick }: {
  version: string; table: Table; sort?: { column: string; desc: boolean }; filters: Filter[]; selected?: string; onSort: (c: string) => void; onPick: (r: Row) => void;
}) {
  const box = useRef<HTMLDivElement>(null);
  const [first, setFirst] = useState(0);
  const [height, setHeight] = useState(600);
  const [cursor, setCursor] = useState(0);
  const visible = Math.max(1, Math.floor((height - 34) / ROW));
  const block = Math.floor(first / BLOCK);
  const query = JSON.stringify([sort, filters]);
  const load = (b: number) => ({
    queryKey: ['rows', version, table.name, query, b], staleTime: Infinity, gcTime: 60_000,
    queryFn: () => post<Page>(`/api/tables/${encodeURIComponent(table.name)}`, { offset: b * BLOCK, limit: BLOCK, sort: sort?.column, desc: sort?.desc ?? false, filters }),
  });
  const a = useQuery(load(block)), b = useQuery(load(block + 1));
  const known = useRef(table.rows);
  if (a.data) known.current = a.data.total;
  const total = known.current;
  const max = Math.max(0, total - visible);
  const go = useCallback((n: number) => setFirst(Math.round(Math.min(max, Math.max(0, n)))), [max]);
  useEffect(() => { setFirst(0); setCursor(0); }, [query]);
  useEffect(() => {
    const el = box.current!;
    const ro = new ResizeObserver(() => setHeight(el.clientHeight));
    ro.observe(el);
    let rest = 0;
    const wheel = (e: WheelEvent) => {
      if (Math.abs(e.deltaX) > Math.abs(e.deltaY) || e.shiftKey) return;
      e.preventDefault();
      rest += e.deltaY / ROW;
      const step = Math.trunc(rest);
      rest -= step;
      if (step) setFirst((f) => Math.min(max, Math.max(0, f + step)));
    };
    el.addEventListener('wheel', wheel, { passive: false });
    return () => { ro.disconnect(); el.removeEventListener('wheel', wheel); };
  }, [max]);
  const at = (i: number) => (Math.floor(i / BLOCK) === block ? a.data : b.data)?.rows[i % BLOCK];
  const rows = useMemo(() => Array.from({ length: Math.min(visible, Math.max(0, total - first)) }, (_, i) => first + i), [visible, total, first]);
  const move = (n: number) => {
    const c = Math.min(total - 1, Math.max(0, n));
    setCursor(c);
    if (c < first) go(c); else if (c >= first + visible) go(c - visible + 1);
  };
  const keys: Record<string, () => void> = {
    ArrowDown: () => move(cursor + 1), ArrowUp: () => move(cursor - 1), PageDown: () => move(cursor + visible), PageUp: () => move(cursor - visible),
    Home: () => move(0), End: () => move(total - 1), Enter: () => { const r = at(cursor); if (r) onPick(r); },
  };
  const error = a.error ?? b.error;
  return (
    <>
      <div className="gridrow">
        <div className="grid" ref={box} tabIndex={0} role="grid" aria-rowcount={total} aria-label={table.name}
          onKeyDown={(e) => { if (e.target === e.currentTarget && keys[e.key]) { e.preventDefault(); keys[e.key]!(); } }}>
          <table>
            <thead><tr>{table.columns.map((c) => (
              <th key={c.name} className={numeric(c.type) ? 'n' : ''} aria-sort={sort?.column === c.name ? (sort.desc ? 'descending' : 'ascending') : 'none'}>
                <button onClick={() => onSort(c.name)}>{c.name}{sort?.column === c.name && (sort.desc ? <ArrowDown size={12} /> : <ArrowUp size={12} />)}</button></th>))}</tr></thead>
            <tbody>{rows.map((i) => {
              const r = at(i);
              return (
                <tr key={i} aria-rowindex={i + 1} aria-selected={r?._id != null && r._id === selected} className={i === cursor ? 'cur' : ''} onClick={() => { setCursor(i); if (r) onPick(r); }}>
                  {table.columns.map((c) => <td key={c.name} className={numeric(c.type) ? 'n' : ''}>{!r ? '' : r[c.name] == null ? <i>empty</i> : show(r[c.name]!, c.type)}</td>)}
                </tr>);
            })}</tbody>
          </table>
          {error ? <p className="empty">{error.message}</p> : total === 0 && <p className="empty">No rows match.</p>}
        </div>
        <Scrollbar first={first} visible={visible} total={total} onGo={go} />
      </div>
      <p className="foot">{total ? `${num(first + 1)} to ${num(Math.min(total, first + visible))} of ${num(total)}` : '0 rows'}{a.isFetching ? ' · loading' : ''}</p>
    </>
  );
}

function show(v: string | number | boolean, type: string) {
  if (type.startsWith('DECIMAL')) return Number(v).toLocaleString('en-GB', { minimumFractionDigits: 2, maximumFractionDigits: 4 });
  return String(v);
}

function Scrollbar({ first, visible, total, onGo }: { first: number; visible: number; total: number; onGo: (n: number) => void }) {
  const track = useRef<HTMLDivElement>(null);
  if (total <= visible) return null;
  const size = Math.max(6, (visible / total) * 100);
  const top = (first / (total - visible)) * (100 - size);
  const to = (y: number) => {
    const b = track.current!.getBoundingClientRect();
    onGo((((y - b.top) / b.height) * 100 - size / 2) / (100 - size) * (total - visible));
  };
  return (
    <div className="track" ref={track} aria-hidden onPointerDown={(e) => { e.currentTarget.setPointerCapture(e.pointerId); to(e.clientY); }}
      onPointerMove={(e) => { if (e.buttons) to(e.clientY); }}><div style={{ height: `${size}%`, top: `${top}%` }} /></div>
  );
}

function TracePanel({ version, table, id, onClose }: { version: string; table: string; id: string; onClose: () => void }) {
  const t = useQuery({ queryKey: ['trace', version, table, id], queryFn: () => get<Trace>(`/api/trace/${encodeURIComponent(table)}/${id}`) });
  return (
    <aside className="detail" aria-label="Where this row came from">
      <div className="inline"><h2>Where this came from</h2><span className="grow" /><button className="btn icon" aria-label="Close" onClick={onClose}><X size={16} /></button></div>
      {t.error && <p>{t.error.message}</p>}
      {t.data && <>
        <p className="path">{t.data.file}</p>
        <p className="muted">{[t.data.sheet && (t.data.page ? t.data.sheet : `Sheet ${t.data.sheet}`), t.data.page && `Page ${t.data.page}`, `Row ${num(t.data.row)}`].filter(Boolean).join(' · ')}</p>
        {t.data.picture && <PagePicture src={url(`/api/evidence/${encodeURIComponent(table)}/${id}`)} label={`Page ${t.data.page} of ${t.data.file}, with row ${t.data.row} marked`} />}
        <table className="mini"><thead><tr><th>Column</th><th>In the file</th><th>In the database</th></tr></thead>
          <tbody>{t.data.values.map((v) => (
            <tr key={v.column}><td>{v.column}<small>{v.source_column}{v.cell ? ` (${v.cell})` : ''}</small></td><td>{v.source_value ?? <i>empty</i>}</td>
              <td>{v.sure != null && <span className="warn">read with {Math.round(v.sure * 100)}% certainty </span>}{v.invalid ? <span className="warn">did not convert</span> : v.value == null ? <i>empty</i> : String(v.value)}</td></tr>))}</tbody></table>
        {t.data.comments.map((c) => <p key={c.cell}><b>Comment on {c.cell}</b><br />{c.text}</p>)}
      </>}
    </aside>
  );
}

function PagePicture({ src, label }: { src: string; label: string }) {
  const ref = useRef<HTMLDialogElement>(null);
  const [failed, setFailed] = useState(false);
  if (failed) return <p className="bad" role="alert">The page picture could not be made.</p>;
  return (
    <>
      <button className="page" aria-label={`Enlarge: ${label}`} onClick={() => ref.current?.showModal()}><img src={src} alt={label} onError={() => setFailed(true)} /></button>
      <dialog ref={ref} className="wide" aria-label={label}>
        <div className="inline"><h2>{label}</h2><span className="grow" /><button className="btn icon" aria-label="Close picture" onClick={() => ref.current?.close()}><X size={16} /></button></div>
        <img src={src} alt="" />
      </dialog>
    </>
  );
}

function PostgresDialog({ onClose }: { onClose: () => void }) {
  const ref = useRef<HTMLDialogElement>(null);
  const [dsn, setDsn] = useState('');
  const [schema, setSchema] = useState('peter');
  const [state, setState] = useState<{ busy?: boolean; error?: string; done?: Record<string, number> }>({});
  useEffect(() => ref.current?.showModal(), []);
  const run = async () => {
    setState({ busy: true });
    try { setState({ done: await post<Record<string, number>>('/api/export/postgres', { dsn, schema_name: schema }) }); }
    catch (e) { setState({ error: (e as Error).message }); }
  };
  return (
    <dialog ref={ref} onClose={onClose} aria-labelledby="pg-title">
      <h2 id="pg-title">Send to PostgreSQL</h2>
      <p className="muted">Creates a new schema with tables, keys and links. It never changes a schema that already has tables.</p>
      <form onSubmit={(e) => { e.preventDefault(); void run(); }}>
        <label htmlFor="dsn">Connection string</label>
        <input id="dsn" type="password" autoComplete="off" value={dsn} onChange={(e) => setDsn(e.target.value)} placeholder="postgresql://user:password@host/database" />
        <label htmlFor="schema">New schema</label>
        <input id="schema" value={schema} onChange={(e) => setSchema(e.target.value)} />
        <p className="muted">Used once and not saved.</p>
        {state.error && <p className="bad" role="alert">{state.error}</p>}
        {state.done && <p role="status">Created {num(Object.keys(state.done).length)} tables with {num(Object.values(state.done).reduce((a, b) => a + b, 0))} rows.</p>}
        <div className="inline"><span className="grow" /><button type="button" className="btn" onClick={() => ref.current?.close()}>Close</button>
          <button className="btn primary" disabled={!dsn || !schema || state.busy}>{state.busy ? 'Sending…' : 'Send'}</button></div>
      </form>
    </dialog>
  );
}
