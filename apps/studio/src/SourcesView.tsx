import { useQuery, useQueryClient } from '@tanstack/react-query';
import { FolderPlus, Plus, RefreshCw, Trash2 } from 'lucide-react';
import { useContext, useDeferredValue, useEffect, useMemo, useRef, useState } from 'react';
import { Access, atLeast, type Changes, type FileRow, type Place, get, num, plural, post } from './api';

type Field = { id: string; label: string; hint?: string; optional?: boolean };
const KINDS: Record<string, { label: string; fields: Field[]; secret?: string }> = {
  folder: { label: 'Folder', fields: [{ id: 'path', label: 'Folder', hint: '/Users/you/Documents/exports' }, { id: 'pattern', label: 'Only files named like', hint: '*.csv', optional: true }] },
  database: { label: 'Database', secret: 'Password', fields: [{ id: 'url', label: 'Address, without the password', hint: 'postgresql://reader@host:5432/sales' }, { id: 'tables', label: 'Only these tables', hint: 'orders, customers', optional: true }] },
  objects: { label: 'Object storage (S3)', secret: 'Access key and secret, as key:secret', fields: [{ id: 'bucket', label: 'Bucket' }, { id: 'prefix', label: 'Folder in the bucket', optional: true }, { id: 'region', label: 'Region', optional: true }, { id: 'endpoint', label: 'Address, if not Amazon', hint: 'https://', optional: true }] },
  google_drive: { label: 'Google Drive', secret: 'Access token', fields: [{ id: 'folder', label: 'Folder link', hint: 'https://drive.google.com/drive/folders/…' }] },
  microsoft: { label: 'OneDrive or SharePoint', secret: 'Access token', fields: [{ id: 'folder', label: 'Folder', hint: 'Finance/Reports', optional: true }, { id: 'drive', label: 'Drive, if not your own', hint: 'sites/{id}/drive', optional: true }] },
  mail: { label: 'Mailbox', secret: 'Password', fields: [{ id: 'host', label: 'Mail server (IMAP)' }, { id: 'user', label: 'User' }, { id: 'folder', label: 'Mail folder', hint: 'INBOX', optional: true }] },
};
const STATUS: Record<string, string> = { parsed: 'Read', duplicate: 'Same as another file', replaced: 'Older version', archive: 'Opened', pending: 'Waiting', register: 'Company register', needs_extraction: 'Not read yet', failed: 'Could not be read', unsupported: 'Not a data file', deleted: 'Deleted' };
const say = (s: string) => STATUS[s] ?? s.charAt(0).toUpperCase() + s.slice(1).replace(/_/g, ' ');
const size = (n: number) => (n < 1024 ? `${n} B` : n < 1048576 ? `${Math.round(n / 1024)} KB` : `${(n / 1048576).toFixed(1)} MB`);

export function SourcesView({ files, busy, onAdd, onChanged, keep }: { files: FileRow[]; busy: boolean; onAdd: () => void; onChanged: () => Promise<void>; keep?: number }) {
  const { role } = useContext(Access);
  const edits = atLeast(role, 'editor'), admin = atLeast(role, 'admin');
  const qc = useQueryClient();
  const places = useQuery({ queryKey: ['places'], queryFn: () => get<Place[]>('/api/places') });
  const [making, setMaking] = useState(false);
  const [reading, setReading] = useState<string>();
  const [asking, setAsking] = useState<Place>();
  const [error, setError] = useState<string>();
  const read = async (p: Place, secret = '') => {
    setAsking(undefined); setError(undefined); setReading(p.name);
    try {
      const r = await post<{ new: number; updated: number }>('/api/places/sync', { name: p.name, secret });
      if (r.new || r.updated) await onChanged();
    } catch (e) { setError((e as Error).message); }
    setReading(undefined);
    await qc.invalidateQueries({ queryKey: ['places'] });
  };
  const forget = async (p: Place) => {
    try { await post('/api/places/forget', { name: p.name }); } catch (e) { setError((e as Error).message); }
    await qc.invalidateQueries({ queryKey: ['places'] });
  };
  return (
    <div className="review">
      {(error || places.error) && <p className="notice bad" role="alert">{error ?? places.error?.message}</p>}
      <section className="wide">
        <div className="inline"><h2>Read again and again</h2><span className="grow" />{admin && <button className="btn" onClick={() => setMaking(true)}><Plus size={16} aria-hidden />Connect a source</button>}</div>
        <p className="muted">A folder, database, bucket, drive or mailbox. Each read copies only what is new or changed, and older versions are kept.</p>
        {places.data?.map((p) => (
          <article key={p.name}>
            <div className="inline"><h3>{p.name}</h3><span className="muted">{KINDS[p.kind]?.label ?? p.kind}: {p.spec.path ?? p.spec.url ?? p.spec.bucket ?? p.spec.host ?? p.spec.folder ?? 'your drive'}</span><span className="grow" />
              {edits && <button className="btn" disabled={Boolean(reading) || busy} onClick={() => (KINDS[p.kind]?.secret ? setAsking(p) : void read(p))}>
                {reading === p.name ? <span className="spin" aria-hidden /> : <RefreshCw size={16} aria-hidden />}{reading === p.name ? 'Reading…' : 'Read now'}</button>}
              {admin && <button className="btn" title="What was already copied stays" onClick={() => void forget(p)}>Disconnect</button>}</div>
            <LastRead p={p} />
          </article>))}
      </section>
      <Since />
      <FileList files={files} busy={busy} onAdd={onAdd} onChanged={onChanged} />
      {admin && keep !== undefined && <Keep keep={keep} />}
      {making && <Connect onClose={() => setMaking(false)} onDone={() => { setMaking(false); void qc.invalidateQueries({ queryKey: ['places'] }); }} />}
      {asking && <Secret place={asking} onClose={() => setAsking(undefined)} onGo={(s) => void read(asking, s)} />}
    </div>
  );
}

function LastRead({ p }: { p: Place }) {
  const r = p.report;
  if (!r || !p.synced_at) return <p className="muted">Not read yet.</p>;
  const same = r.unchanged + r.already_known;
  const parts = [r.new > r.updated && `${num(r.new - r.updated)} new`, r.updated && `${num(r.updated)} updated`, r.duplicate && `${num(r.duplicate)} the same as another file`, same && `${num(same)} unchanged`].filter(Boolean);
  return <>
    <p className="muted">Read {new Date(p.synced_at).toLocaleString('en-GB')}: {parts.join(', ') || 'nothing found'}.</p>
    {r.gone.length > 0 && <p className="evidence">{plural(r.gone.length, 'item')} no longer there, and the last copy is still used: {r.gone.join(' · ')}</p>}
    {r.problems.map((x) => <p key={x.item} className="evidence"><span className="bad">Not copied</span> {x.item}: {x.reason}</p>)}
  </>;
}

function Since() {
  const c = useQuery({ queryKey: ['changes'], queryFn: () => get<Changes>('/api/changes') }).data;
  if (!c) return null;
  const { files, tables, questions } = c;
  const fileWord = (f: { before: number | null; after: number | null }) => (f.before == null ? `new, ${plural(f.after ?? 0, 'record')}` : f.after == null ? `gone, had ${plural(f.before, 'record')}` : `${num(f.before)} → ${num(f.after)} records`);
  return (
    <section className="wide">
      <h2>What changed in the last build <small>since {new Date(c.since).toLocaleString('en-GB')}</small></h2>
      {!tables.length && !files.length && <p className="muted">Nothing. Every record is the same.</p>}
      {tables.map((t) => {
        const said = t.state === 'new' ? [`new table, ${plural(t.after, 'record')}`] : t.state === 'gone' ? [`no longer made, had ${plural(t.before, 'record')}`] : [
          `${num(t.before)} → ${num(t.after)} records`, t.added && `${num(t.added)} added`, t.edited && `${num(t.edited)} edited`, t.removed && `${num(t.removed)} removed`,
          t.read_differently && `${num(t.read_differently)} read differently from the same files`,
          t.columns_added?.length && `new columns: ${t.columns_added.join(', ')}`, t.columns_gone?.length && `columns gone: ${t.columns_gone.join(', ')}`,
          ...(t.types ?? []).map((x) => `${x.column} is now ${x.after.toLowerCase()}, was ${x.before.toLowerCase()}`)].filter(Boolean);
        return (
          <article key={t.table}><h3>{t.table}</h3><p>{said.join(' · ')}</p>
            {t.examples && t.examples.length > 0 && <details><summary>{t.edited! > t.examples.length ? `First ${num(t.examples.length)} of ${num(t.edited)} edited records` : plural(t.edited!, 'edited record')}, matched by {t.key}</summary>
              <table className="mini"><thead><tr><th>{t.key}</th><th>Column</th><th>Before</th><th>Now</th></tr></thead>
                <tbody>{t.examples.flatMap((e) => e.changes.map((x) => <tr key={e.id + x.column}><td title={e.file}>{e.key}</td><td>{x.column}</td><td>{x.before ?? <i>empty</i>}</td><td>{x.after ?? <i>empty</i>}</td></tr>))}</tbody></table></details>}
          </article>);
      })}
      {files.length > 0 && <details><summary>{plural(files.length, 'file')} with different records</summary>
        <table className="mini files"><tbody>{files.map((f) => <tr key={f.file}><td>{f.file}</td><td>{fileWord(f)}</td></tr>)}</tbody></table></details>}
      {questions.new.length > 0 && <p className="muted">New in Review: {questions.new.join(' · ')}</p>}
      {questions.gone.length > 0 && <p className="muted">No longer asked: {questions.gone.join(' · ')}</p>}
    </section>
  );
}

const PAGE = 100;
function FileList({ files, busy, onAdd, onChanged }: { files: FileRow[]; busy: boolean; onAdd: () => void; onChanged: () => Promise<void> }) {
  const { role } = useContext(Access);
  const [going, setGoing] = useState<FileRow>();
  const [text, setText] = useState('');
  const [status, setStatus] = useState('');
  const [page, setPage] = useState(0);
  const term = useDeferredValue(text.toLowerCase());
  const counts = useMemo(() => {
    const m = new Map<string, number>();
    for (const f of files) m.set(f.status, (m.get(f.status) ?? 0) + 1);
    return [...m].sort((a, b) => b[1] - a[1]);
  }, [files]);
  const found = useMemo(() => files.filter((f) => (!status || f.status === status) && f.path.toLowerCase().includes(term)), [files, status, term]);
  return (
    <section className="wide">
      <div className="inline"><h2>Files <small>{num(files.length)}</small></h2><span className="grow" />{atLeast(role, 'editor') && <button className="btn" onClick={onAdd}><FolderPlus size={16} aria-hidden />Add data</button>}</div>
      {files.length > 0 && <div className="inline filters">
        <select aria-label="Status" value={status} onChange={(e) => { setStatus(e.target.value); setPage(0); }}><option value="">Every status</option>{counts.map(([s, n]) => <option key={s} value={s}>{say(s)} ({num(n)})</option>)}</select>
        <input aria-label="Search files" placeholder="Search files" value={text} onChange={(e) => { setText(e.target.value); setPage(0); }} /></div>}
      {found.length > 0 ? <table className="mini files"><thead><tr><th>File</th><th>Status</th><th className="n">Size</th>{atLeast(role, 'admin') && <th><span className="sr">Delete</span></th>}</tr></thead>
        <tbody>{found.slice(page * PAGE, (page + 1) * PAGE).map((f) => <tr key={f.id}><td>{f.path.replace('!', ' › ')}</td><td>{say(f.status)}{f.reason && <small>{f.reason}</small>}</td><td className="n">{size(f.size)}</td>{atLeast(role, 'admin') && <td>{f.status !== 'deleted' && !f.path.includes('!') && <button className="btn icon" disabled={busy} aria-label={`Delete ${f.path}`} title="Delete for good" onClick={() => setGoing(f)}><Trash2 size={14} aria-hidden /></button>}</td>}</tr>)}</tbody></table>
        : <p className="muted">{files.length ? 'No files match.' : 'No files yet.'}</p>}
      {found.length > PAGE && <div className="inline"><button className="btn" disabled={!page} onClick={() => setPage(page - 1)}>Previous</button>
        <span className="muted">{num(page * PAGE + 1)} to {num(Math.min(found.length, (page + 1) * PAGE))} of {num(found.length)}</span>
        <button className="btn" disabled={(page + 1) * PAGE >= found.length} onClick={() => setPage(page + 1)}>Next</button></div>}
      {going && <Delete file={going} onClose={() => setGoing(undefined)} onDone={() => { setGoing(undefined); void onChanged(); }} />}
    </section>
  );
}

function Delete({ file, onClose, onDone }: { file: FileRow; onClose: () => void; onDone: () => void }) {
  const ref = useModal();
  const [error, setError] = useState<string>();
  return (
    <dialog ref={ref} onClose={onClose} aria-labelledby="del-title"><h2 id="del-title">Delete this file for good?</h2>
      <p className="path">{file.path}</p>
      <p>The stored copy and every record that came from it are removed, the database is rebuilt, and earlier databases and exports are deleted. This cannot be undone. The original on your computer is not touched.</p>
      {error && <p className="bad" role="alert">{error}</p>}
      <div className="inline"><span className="grow" /><button className="btn" autoFocus onClick={() => ref.current?.close()}>Keep it</button>
        <button className="btn primary" onClick={() => void post('/api/files/delete', { id: file.id }).then(onDone, (e: Error) => setError(e.message))}>Delete for good</button></div></dialog>
  );
}

function Keep({ keep }: { keep: number }) {
  const qc = useQueryClient();
  const [n, setN] = useState(String(keep));
  const [said, setSaid] = useState('');
  const save = () => post('/api/settings', { name: 'keep_builds', value: Number(n) }).then(() => { setSaid('Saved. Takes effect after the next build.'); return qc.invalidateQueries({ queryKey: ['state'] }); }, (e: Error) => setSaid(e.message));
  return (
    <section className="wide"><h2>What is kept</h2><p className="muted">Original files are kept until you delete them. Older databases take the most room.</p>
      <form className="inline" onSubmit={(e) => { e.preventDefault(); void save(); }}><label htmlFor="keep">Databases to keep</label><input id="keep" type="number" min={1} max={10000} value={n} onChange={(e) => setN(e.target.value)} style={{ width: 80 }} />
        <button className="btn" disabled={n === String(keep)}>Save</button><span className="muted" role="status">{said}</span></form></section>
  );
}

function useModal() {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => { ref.current?.showModal(); }, []);
  return ref;
}

function Connect({ onClose, onDone }: { onClose: () => void; onDone: () => void }) {
  const ref = useModal();
  const { shared } = useContext(Access);
  const [kind, setKind] = useState(shared ? 'database' : 'folder');
  const [name, setName] = useState('');
  const [spec, setSpec] = useState<Record<string, string>>({});
  const [error, setError] = useState<string>();
  const k = KINDS[kind]!;
  const save = async () => {
    try {
      await post('/api/places', { name, kind, spec: Object.fromEntries(k.fields.map((f) => [f.id, spec[f.id] ?? ''])) });
      onDone();
    } catch (e) { setError((e as Error).message); }
  };
  return (
    <dialog ref={ref} onClose={onClose} aria-labelledby="connect-title">
      <h2 id="connect-title">Connect a source</h2>
      {error && <p className="bad" role="alert">{error}</p>}
      <form onSubmit={(e) => { e.preventDefault(); void save(); }}>
        <label htmlFor="pk">Kind</label>
        <select id="pk" value={kind} onChange={(e) => { setKind(e.target.value); setError(undefined); }}>{Object.entries(KINDS).filter(([id]) => !shared || id !== 'folder').map(([id, x]) => <option key={id} value={id}>{x.label}</option>)}</select>
        <label htmlFor="pn">Name</label><input id="pn" value={name} required onChange={(e) => setName(e.target.value)} />
        {k.fields.map((f) => [<label key={`l${f.id}`} htmlFor={`p-${f.id}`}>{f.label}{f.optional ? ' (optional)' : ''}</label>,
          <input key={f.id} id={`p-${f.id}`} required={!f.optional} placeholder={f.hint} value={spec[f.id] ?? ''} onChange={(e) => setSpec({ ...spec, [f.id]: e.target.value })} />])}
        {k.secret && <p className="muted">You will be asked for the {k.secret.toLowerCase()} each time it is read. It is not saved.</p>}
        <div className="inline"><span className="grow" /><button type="button" className="btn" onClick={() => ref.current?.close()}>Cancel</button><button className="btn primary">Save</button></div>
      </form>
    </dialog>
  );
}

function Secret({ place, onClose, onGo }: { place: Place; onClose: () => void; onGo: (s: string) => void }) {
  const ref = useModal();
  const [s, setS] = useState('');
  return (
    <dialog ref={ref} onClose={onClose} aria-labelledby="secret-title">
      <h2 id="secret-title">Read {place.name}</h2>
      <form onSubmit={(e) => { e.preventDefault(); onGo(s); }}>
        <label htmlFor="ps">{KINDS[place.kind]?.secret}</label>
        <input id="ps" type="password" autoComplete="off" autoFocus value={s} onChange={(e) => setS(e.target.value)} />
        <p className="muted">Used for this read and not saved. Leave it empty if it is set on this computer.</p>
        <div className="inline"><span className="grow" /><button type="button" className="btn" onClick={() => ref.current?.close()}>Cancel</button><button className="btn primary">Read now</button></div>
      </form>
    </dialog>
  );
}
