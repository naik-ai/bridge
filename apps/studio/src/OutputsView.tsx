import { useQueryClient } from '@tanstack/react-query';
import { useState } from 'react';
import { type Decision, type Graph, type Suggestion, get, plural, post } from './api';

type Spec = { columns: string[]; sources: Record<string, Record<string, string>> };
type Draft = { name: string; found: Suggestion; use: Record<string, boolean>; pick: Record<string, Record<string, string>>; how: Record<string, Record<string, string>> };

const split = (s: string) => s.split(/[\n\t,;]+/).map((c) => c.trim()).filter(Boolean);

/** The user says what the final table should look like; the engine fills in where each column comes from. */
export function OutputsView({ graph, onOpen }: { graph: Graph; onOpen: (t: string) => void }) {
  const qc = useQueryClient();
  const [name, setName] = useState('');
  const [wanted, setWanted] = useState('');
  const [draft, setDraft] = useState<Draft>();
  const [note, setNote] = useState<{ text: string; bad?: boolean }>();
  const made = [...new Set(graph.outputs.map((o) => o.name))];

  const attempt = async (work: () => Promise<void>) => { try { setNote(undefined); await work(); } catch (e) { setNote({ text: (e as Error).message, bad: true }); } };
  const match = (columns: string[], as: string, spec?: Spec) => attempt(async () => {
    const found = await post<Suggestion>('/api/outputs/suggest', { columns });
    const best = found.tables[0] ? Object.keys(found.tables[0].matches).length : 0;
    const use: Draft['use'] = {}, pick: Draft['pick'] = {}, how: Draft['how'] = {};
    for (const t of found.tables) {
      const n = Object.keys(t.matches).length;
      use[t.table] = spec ? t.table in spec.sources : n > 0 && n >= best * 0.6;
      pick[t.table] = spec?.sources[t.table] ?? Object.fromEntries(Object.entries(t.matches).map(([k, v]) => [k, v.column]));
      how[t.table] = spec?.sources[t.table] ? {} : Object.fromEntries(Object.entries(t.matches).map(([k, v]) => [k, v.how]));
    }
    setDraft({ name: as, found, use, pick, how });
  });
  const save = () => attempt(async () => {
    const d = draft!;
    const sources = Object.fromEntries(Object.entries(d.pick).filter(([t]) => d.use[t]).map(([t, m]) => [t, Object.fromEntries(Object.entries(m).filter(([, v]) => v))]));
    await post('/api/decisions', { kind: 'output', key: d.name, value: { columns: d.found.columns, sources }, note: `Output ${d.name}` });
    setDraft(undefined); setName(''); setWanted('');
    setNote({ text: `Saved ${d.name}. Apply changes to create it.` });
    await qc.invalidateQueries({ queryKey: ['state'] });
    await qc.invalidateQueries({ queryKey: ['decisions'] });
  });
  const stored = async (n: string) => (await get<Decision[]>('/api/decisions')).find((d) => d.kind === 'output' && d.key === n && d.status === 'active');
  const edit = (n: string) => attempt(async () => {
    const d = await stored(n);
    if (!d) throw new Error(`${n} is no longer defined. Apply changes to refresh.`);
    const spec = JSON.parse(d.value) as Spec;
    await match(spec.columns, n, spec);
  });
  const remove = (n: string) => attempt(async () => {
    const d = await stored(n);
    if (d) await post(`/api/decisions/${d.id}/revoke`);
    setNote({ text: `${n} will be removed when you apply changes. You can define it again at any time.` });
    await qc.invalidateQueries({ queryKey: ['state'] });
  });

  const chosen = draft?.found.tables.filter((t) => draft.use[t.table]) ?? [];
  const empty = draft?.found.columns.filter((c) => !chosen.some((t) => draft.pick[t.table]?.[c])) ?? [];
  return (
    <div className="review">
      {note && <p className={`notice ${note.bad ? 'bad' : ''}`} role={note.bad ? 'alert' : 'status'}>{note.text}</p>}
      {!draft && <>
        <section>
          <h2>Describe the table you want</h2>
          <form className="define" onSubmit={(e) => { e.preventDefault(); void match(split(wanted), name.trim()); }}>
            <label htmlFor="oname">Name</label>
            <input id="oname" value={name} onChange={(e) => setName(e.target.value)} placeholder="monthly_payments" />
            <label htmlFor="ocols">Columns, in order</label>
            <textarea id="ocols" rows={5} value={wanted} onChange={(e) => setWanted(e.target.value)} placeholder={'Vendor, Paid on, Total\nor paste the header row from a spreadsheet'} />
            <div className="inline"><button className="btn primary" disabled={!name.trim() || !split(wanted).length}>Find matching data</button></div>
          </form>
        </section>
        {made.length > 0 && <section><h2>Your outputs</h2>{made.map((n) => {
          const t = graph.tables.find((x) => x.name === n)!;
          return <article key={n} className="inline"><span><b>{n}</b><br /><small className="muted">{plural(t.rows, 'row')}, {plural(t.columns.length, 'column')}</small></span><span className="grow" />
            <button className="btn" onClick={() => onOpen(n)}>Open</button><button className="btn" onClick={() => void edit(n)}>Edit</button><button className="btn" onClick={() => void remove(n)}>Remove</button></article>;
        })}</section>}
      </>}
      {draft && <section className="wide">
        <h2>{draft.name}</h2>
        <p className="muted">Choose which tables feed it. Their rows are stacked together.</p>
        <div className="inline">{draft.found.tables.map((t) => (
          <label key={t.table} className="check"><input type="checkbox" checked={draft.use[t.table] ?? false} onChange={(e) => setDraft({ ...draft, use: { ...draft.use, [t.table]: e.target.checked } })} />{t.table} <small className="muted">{plural(t.rows, 'row')}</small></label>))}</div>
        {chosen.length > 0 && <div className="scroll fit"><table className="result"><thead><tr><th>Your column</th>{chosen.map((t) => <th key={t.table}>From {t.table}</th>)}</tr></thead>
          <tbody>{draft.found.columns.map((c) => <tr key={c}><td><b>{c}</b></td>{chosen.map((t) => (
            <td key={t.table}><select aria-label={`${c} from ${t.table}`} value={draft.pick[t.table]?.[c] ?? ''}
              onChange={(e) => setDraft({ ...draft, pick: { ...draft.pick, [t.table]: { ...draft.pick[t.table], [c]: e.target.value } }, how: { ...draft.how, [t.table]: { ...draft.how[t.table], [c]: '' } } })}>
              <option value="">leave empty</option>{t.columns.map((x) => <option key={x}>{x}</option>)}</select>
              {draft.how[t.table]?.[c] === 'guess' && <span className="warn"> check this guess</span>}</td>))}</tr>)}</tbody></table></div>}
        {empty.length > 0 && chosen.length > 0 && <p className="warn">Nothing supplies {empty.join(', ')}. These will be empty.</p>}
        <div className="inline"><button className="btn primary" disabled={!chosen.length} onClick={() => void save()}>Save output</button><button className="btn" onClick={() => setDraft(undefined)}>Cancel</button></div>
      </section>}
    </div>
  );
}
