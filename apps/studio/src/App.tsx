import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Database, Files, FolderPlus, HelpCircle, MessageSquare, Play, Upload, TableProperties, Workflow, SquareTerminal } from 'lucide-react';
import { useContext, useEffect, useRef, useState } from 'react';
import { Access, atLeast, type Graph, type Review, type State, get, num, plural, post, upload, waiting } from './api';
import { Leave } from './Accounts';
import { Chat } from './Chat';
import { DataView } from './DataView';
import { OutputsView } from './OutputsView';
import { Palette } from './Palette';
import { Pipeline } from './Pipeline';
import { QueryView } from './QueryView';
import { ReviewView } from './ReviewView';
import { SourcesView } from './SourcesView';

type View = 'pipeline' | 'sources' | 'data' | 'outputs' | 'review' | 'query';
const VIEWS = [
  { id: 'pipeline', label: 'Pipeline', icon: Workflow },
  { id: 'sources', label: 'Sources', icon: Files },
  { id: 'data', label: 'Data', icon: Database },
  { id: 'outputs', label: 'Outputs', icon: TableProperties },
  { id: 'review', label: 'Review', icon: HelpCircle },
  { id: 'query', label: 'Query', icon: SquareTerminal },
] as const;

export function App({ title, onLeave }: { title?: string; onLeave?: () => void }) {
  const may = useContext(Access);
  const edits = atLeast(may.role, 'editor');
  const qc = useQueryClient();
  const [view, setView] = useState<View>('pipeline');
  const [table, setTable] = useState<string>();
  const [chat, setChat] = useState(() => window.innerWidth > 1100);
  const [notice, setNotice] = useState<string>();
  const [ask, setAsk] = useState<{ text: string }>();
  const [adding, setAdding] = useState(false);
  const state = useQuery({
    queryKey: ['state'], queryFn: () => get<State>('/api/state'),
    refetchInterval: (q) => (q.state.data?.job.running ? 700 : false),
  });
  const s = state.data;
  const built = Boolean(s?.summary);
  const graph = useQuery({ queryKey: ['graph', s?.built_at], queryFn: () => get<Graph>('/api/graph'), enabled: built });
  const reviews = useQuery({ queryKey: ['reviews', s?.built_at], queryFn: () => get<Review[]>('/api/reviews'), enabled: built });
  const open = reviews.data?.filter(waiting).length ?? 0;

  const wasRunning = useRef(false);
  useEffect(() => {
    if (wasRunning.current && s && !s.job.running) void qc.invalidateQueries();
    wasRunning.current = Boolean(s?.job.running);
  }, [s, qc]);

  const [palette, setPalette] = useState(false);
  useEffect(() => {
    const f = (e: KeyboardEvent) => { if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); setPalette((p) => !p); } };
    window.addEventListener('keydown', f);
    return () => window.removeEventListener('keydown', f);
  }, []);

  const build = async () => {
    await post('/api/build');
    await qc.invalidateQueries({ queryKey: ['state'] });
  };
  const added = async (work: Promise<Record<string, number>>) => {
    try {
      const r = await work;
      setAdding(false);
      setNotice(`${plural((r.new ?? 0) - (r.updated ?? 0), 'new file')} added, ${num((r.duplicate ?? 0) + (r.already_known ?? 0))} already here` +
        (r.updated ? `, ${num(r.updated)} updated` : '') +
        (r.failed ? `, ${num(r.failed)} could not be read` : ''));
      if (r.new || r.updated) await build();
      else await qc.invalidateQueries({ queryKey: ['state'] });
      return undefined;
    } catch (e) { return (e as Error).message; }
  };

  return (
    <div className="shell">
      <header className="top">
        {onLeave ? <Leave title={title!} onLeave={onLeave} /> : <strong className="brand">Peter</strong>}
        <nav aria-label="Views">
          {VIEWS.map(({ id, label, icon: Icon }) => (
            <button key={id} className="tab" aria-label={label} title={label} aria-current={view === id ? 'page' : undefined} onClick={() => setView(id)}>
              <Icon size={16} aria-hidden /><span>{label}</span>
              {id === 'review' && open > 0 && <span className="count" aria-label={`${open} open`}>{open}</span>}
            </button>
          ))}
        </nav>
        <span className="grow" />
        <span className="status" role="status">
          {s?.job.running ? <><span className="spin" aria-hidden />{s.job.step}</>
            : s?.summary ? `${num(s.summary.rows.loaded)} records from ${plural(s.summary.files.parsed ?? 0, 'file')}` : ''}
        </span>
        {edits && <button className="btn" aria-label="Add data" onClick={() => setAdding(true)}><FolderPlus size={16} aria-hidden /><span>Add data</span></button>}
        {edits && <button aria-label={s?.stale ? 'Apply changes' : 'Rebuild'} className={`btn ${s?.stale ? 'primary' : ''}`} disabled={!s || s.job.running} onClick={() => void build()}>
          <Play size={16} aria-hidden /><span>{s?.stale ? 'Apply changes' : 'Rebuild'}</span>
        </button>}
        <button className="btn icon" aria-pressed={chat} aria-label="Assistant" title="Assistant" onClick={() => setChat(!chat)}>
          <MessageSquare size={16} aria-hidden />
        </button>
      </header>
      {(notice || s?.job.error || state.error) && (
        <div className={`notice ${s?.job.error || state.error ? 'bad' : ''}`} role="alert">
          <span>{state.error ? 'The engine is not reachable. Start it with: peter serve' : s?.job.error ? `The build failed and the previous database is still in use. ${s.job.error}` : notice}</span>
          {notice && <button className="link" onClick={() => setNotice(undefined)}>Dismiss</button>}
        </div>
      )}
      <div className="body">
        <main>
          {view === 'sources' ? <SourcesView files={graph.data?.files ?? []} busy={Boolean(s?.job.running)} onAdd={() => setAdding(true)} onChanged={build} keep={s?.keep_builds} />
          : !built ? (
            state.isLoading ? <p className="empty">Loading…</p> : (
              <div className="empty">
                <h1>Add a folder of files</h1>
                <p>Files, folders, zips or web pages: CSV, Excel, JSON, XML, HTML, Word and PDF tables, and more. Originals are kept, and nothing leaves {may.shared ? 'this server' : 'this machine'} unless you use the assistant.</p>
                {edits && <button className="btn primary" onClick={() => setAdding(true)} disabled={s?.job.running}>Add data</button>}
              </div>)
          ) : graph.error ? <p className="empty">{graph.error.message}</p> : !graph.data ? <p className="empty">Loading…</p>
            : view === 'pipeline' ? <Pipeline graph={graph.data} reviews={reviews.data ?? []} onAsk={(q) => { setChat(true); setAsk({ text: q }); }} onOpen={(t) => { setTable(t); setView('data'); }} />
            : view === 'data' ? <DataView key={s?.built_at} version={s?.built_at ?? ''} tables={graph.data.tables} table={table} onTable={setTable} />
            : view === 'outputs' ? <OutputsView graph={graph.data} onOpen={(t) => { setTable(t); setView('data'); }} />
            : view === 'review' ? <ReviewView reviews={reviews.data ?? []} />
            : <QueryView tables={graph.data.tables} />}
        </main>
        {chat && <Chat agent={s?.agent} ask={ask} onClose={() => setChat(false)} />}
      </div>
      {palette && <Palette onClose={() => setPalette(false)} items={[
        ...VIEWS.map((v) => ({ label: `Go to ${v.label}`, run: () => setView(v.id) })),
        ...(edits ? [{ label: 'Add data', run: () => setAdding(true) }, { label: s?.stale ? 'Apply changes' : 'Rebuild', run: () => void build() }] : []),
        { label: chat ? 'Hide assistant' : 'Show assistant', run: () => setChat(!chat) },
        ...(graph.data?.tables ?? []).map((t) => ({ label: `Open ${t.name}`, hint: `${num(t.rows)} rows`, run: () => { setTable(t.name); setView('data'); } })),
      ]} />}
      {adding && <AddDialog onClose={() => setAdding(false)} onAdd={added} />}
    </div>
  );
}

const addWeb = (url: string, pages: number) => post<Record<string, number>>('/api/add/web', { url, pages });

function AddDialog({ onClose, onAdd }: { onClose: () => void; onAdd: (w: Promise<Record<string, number>>) => Promise<string | undefined> }) {
  const ref = useRef<HTMLDialogElement>(null);
  const folder = useRef<HTMLInputElement>(null);
  const { shared } = useContext(Access);
  const [path, setPath] = useState('');
  const [url, setUrl] = useState('');
  const [state, setState] = useState<{ busy?: boolean; error?: string }>({});
  const go = async (w: Promise<Record<string, number>>) => { setState({ busy: true }); const error = await onAdd(w); setState({ error }); };
  const [pages, setPages] = useState(1);
  useEffect(() => {
    ref.current?.showModal();
    folder.current?.setAttribute('webkitdirectory', '');
  }, []);
  const pick = (l: FileList | null) => l?.length && void go(upload([...l]));
  return (
    <dialog ref={ref} onClose={onClose} aria-labelledby="add-title">
      <h2 id="add-title">Add data</h2>
      {state.error && <p className="bad" role="alert">{state.error}</p>}
      {!shared && <><form onSubmit={(e) => { e.preventDefault(); if (path.trim()) void go(post('/api/add', { path: path.trim() })); }}>
        <label htmlFor="path">Folder or file on this computer</label>
        <div className="inline">
          <input id="path" value={path} onChange={(e) => setPath(e.target.value)} placeholder="/Users/you/Documents/exports" autoFocus />
          <button className="btn primary" disabled={!path.trim() || state.busy}>Add</button>
        </div>
      </form>
      <p className="muted">Best for large folders, because nothing is uploaded through the browser.</p></>}
      <form onSubmit={(e) => { e.preventDefault(); if (url.trim()) void go(addWeb(url.trim(), pages)); }}>
        <label htmlFor="url">Web page or file address</label>
        <div className="inline">
          <input id="url" type="url" value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://" />
          <input aria-label="Pages to follow" title="Pages to follow" type="number" min={1} max={500} value={pages} onChange={(e) => setPages(Math.max(1, Number(e.target.value) || 1))} style={{ width: 72, flex: 'none' }} />
          <button className="btn primary" disabled={!url.trim() || state.busy}>{state.busy ? 'Working…' : 'Get'}</button>
        </div>
      </form>
      <p className="muted">A copy is saved here, so results never change behind your back. The number is how many “next page” links to follow.</p>
      <div className="inline">
        <label className="btn"><Upload size={16} aria-hidden />Choose files<input type="file" multiple hidden onChange={(e) => pick(e.target.files)} /></label>
        <label className="btn"><FolderPlus size={16} aria-hidden />Choose folder<input ref={folder} type="file" multiple hidden onChange={(e) => pick(e.target.files)} /></label>
        <span className="grow" />
        <button className="btn" onClick={() => ref.current?.close()}>Cancel</button>
      </div>
    </dialog>
  );
}
