import { keepPreviousData, useQuery, useQueryClient } from '@tanstack/react-query';
import { useContext, useDeferredValue, useState } from 'react';
import { Access, atLeast, type Decision, type Option, type Review, get, num, plural, post, waiting as open } from './api';

const GROUPS: [string, string[] | 'now' | 'later' | 'undo', string?][] = [
  ['Needs your answer', 'now', 'Until these are answered, some values are missing or a file is held back.'],
  ['Can wait', 'later', 'The data is complete and usable either way. An answer makes it tidier.'],
  ['Settled on evidence', 'undo', 'Nothing to do. Undo any that are wrong.'],
  ['Files and layout', ['file', 'sheet_error', 'uncached_formulas', 'formula_errors', 'encoding', 'pdf_pages', 'no_header', 'mapping_conflict', 'type_conflict', 'beside_table', 'web_page', 'output', 'uneven_rows', 'copies']],
  ['Data quality', []],
];

const describe = (d: Decision) => {
  if (d.kind === 'extract') {
    const v = JSON.parse(d.value) as { match: string; name: string; fields?: Record<string, unknown>; path?: string };
    return `Read ${v.match} as “${v.name}” with ${v.fields ? Object.keys(v.fields).join(', ') : `the data at ${v.path}`}`;
  }
  return `${d.kind.replace(/_/g, ' ')}: ${d.key.split('|').pop()} → ${d.value}`;
};

export function ReviewView({ reviews }: { reviews: Review[] }) {
  const qc = useQueryClient();
  const may = useContext(Access);
  const answers = atLeast(may.role, 'reviewer');
  const people = useQuery({ queryKey: ['people', may.org], enabled: may.shared, queryFn: () => get<{ members: { email: string; name: string; role: 'viewer' }[] }>(`/api/orgs/${may.org}/people`) }).data?.members;
  const given = useQuery({ queryKey: ['assignments'], enabled: may.shared, queryFn: () => get<{ review: string; who: string }[]>('/api/assignments') }).data;
  const [mine, setMine] = useState(false);
  const whose = (id: string) => given?.find((g) => g.review === id)?.who ?? '';
  const [error, setError] = useState<string>();
  const decisions = useQuery({ queryKey: ['decisions'], queryFn: () => get<Decision[]>('/api/decisions') });
  const [all, setAll] = useState<Record<string, boolean>>({});
  const [chosen, setChosen] = useState<Record<string, string>>({});
  const act = async (work: Promise<unknown>) => {
    try { setError(undefined); await work; await qc.invalidateQueries({ queryKey: ['state'] }); await qc.invalidateQueries({ queryKey: ['decisions'] }); await qc.invalidateQueries({ queryKey: ['reviews'] }); await qc.invalidateQueries({ queryKey: ['assignments'] }); }
    catch (e) { setError((e as Error).message); }
  };
  const choose = (r: Review, o: Option) => act(post('/api/decisions', { kind: o.kind, key: o.key, value: o.value, note: `${r.title}: ${o.label}` })
    .then(() => setChosen((c) => ({ ...c, [r.id]: o.label }))));
  const placed = new Set(GROUPS.flatMap(([, k]) => (typeof k === 'string' ? [] : k)));
  const waiting = reviews.filter(open).length;
  const proposals = decisions.data?.filter((d) => d.status === 'proposed') ?? [];
  const active = decisions.data?.filter((d) => d.status === 'active') ?? [];
  return (
    <div className="review">
      {error && <p className="notice bad" role="alert">{error}</p>}
      {reviews.length > 0 && <section><p>{waiting ? `${plural(waiting, 'question')} for you. Everything else below is for information, and the data is usable now.` : 'No questions for you. What follows is for information.'}</p>
        {may.shared && <label className="check"><input type="checkbox" checked={mine} onChange={(e) => setMine(e.target.checked)} />Only what is assigned to me</label>}</section>}
      {proposals.length > 0 && <section><h2>Proposed by the assistant</h2>{proposals.map((d) => (
        <article key={d.id}><h3>{describe(d)}</h3><p>{d.note}</p>
          <div className="inline"><button className="btn primary" disabled={!answers} onClick={() => void act(post(`/api/decisions/${d.id}/approve`))}>Approve</button>
            <button className="btn" disabled={!answers} onClick={() => void act(post(`/api/decisions/${d.id}/reject`))}>Reject</button></div></article>))}</section>}
      {GROUPS.map(([title, kinds, about]) => {
        const items = reviews.filter((r) => (!mine || whose(r.id) === may.me) && (typeof kinds === 'string' ? r.options.length > 0 && (r.need || 'later') === kinds : r.options.length === 0 && (kinds.length ? kinds.includes(r.kind) : !placed.has(r.kind))));
        return items.length > 0 && <section key={title}><h2>{title} <small>{items.length}</small></h2>{about && <p className="muted">{about}</p>}{(all[title] ? items : items.slice(0, 50)).map((r) => (
          <article key={r.id}>
            <h3>{r.title}</h3><p>{r.why}</p>
            <Evidence value={r.evidence} />
            <p className="muted">{r.recommend}{r.affected > 0 ? ` Affects ${plural(r.affected, r.kind === 'missing_period' ? 'month' : r.kind === 'file' ? 'file' : r.kind === 'pdf_pages' ? 'page' : 'record')}.` : ''}</p>
            {r.options.length > 0 && <div className="inline">{r.options.map((o) => (
              <button key={o.label} className="btn" disabled={!answers} aria-pressed={chosen[r.id] === o.label} onClick={() => void choose(r, o)}>{o.label}</button>))}
              {(chosen[r.id] || r.decided) && <span className="muted">Saved. Takes effect when you apply changes.</span>}
              {people && answers && <><span className="grow" /><select aria-label={`Assign: ${r.title}`} value={whose(r.id)} onChange={(e) => void act(post('/api/assignments', { review: r.id, who: e.target.value }))}><option value="">Not assigned</option>{people.filter((p) => atLeast(p.role, 'reviewer')).map((p) => <option key={p.email} value={p.email}>{p.name}</option>)}</select></>}</div>}
          </article>))}
          {items.length > 50 && !all[title] && <button className="btn" onClick={() => setAll({ ...all, [title]: true })}>Show all {num(items.length)}</button>}</section>;
      })}
      <Matches act={act} answers={answers} />
      {active.length > 0 && <section><h2>Decisions in force</h2>{active.map((d) => (
        <article key={d.id} className="inline"><span>{d.note || `${d.kind} ${d.key} → ${d.value}`}<br /><small className="muted">{d.author}, {new Date(d.created_at).toLocaleString('en-GB')}</small></span>
          <span className="grow" /><button className="btn" disabled={!answers} onClick={() => void act(post(`/api/decisions/${d.id}/revoke`))}>Undo</button></article>))}</section>}
      {reviews.length === 0 && active.length === 0 && <p className="empty">Nothing needs your attention.</p>}
    </div>
  );
}

function Evidence({ value }: { value: unknown }) {
  if (Array.isArray(value) && value.length) return <p className="evidence">{value.slice(0, 12).map(String).join(' · ')}{value.length > 12 ? ` and ${num(value.length - 12)} more` : ''}</p>;
  if (value && typeof value === 'object') return <>{Object.entries(value).map(([k, v]) => <p className="evidence" key={k}>{Array.isArray(v) ? v.join(' · ') : String(v)}</p>)}</>;
  return null;
}

type Pair = { key: string; name_a: string; name_b: string; reason: string; records: number; outcome: string; decided: boolean | null };
const REASONS: Record<string, string> = { legal_form: 'Only Ltd, plc or similar differs', longer_name: 'One name extends the other', spelling: 'Almost the same spelling', one_word: 'A word like north or new differs' };

function Matches({ act, answers }: { act: (work: Promise<unknown>) => Promise<void>; answers: boolean }) {
  const qc = useQueryClient();
  const [outcome, setOutcome] = useState('possible');
  const [text, setText] = useState('');
  const [page, setPage] = useState(0);
  const search = useDeferredValue(text);
  const found = useQuery({ queryKey: ['matches', outcome, search, page], placeholderData: keepPreviousData,
    queryFn: () => get<{ total: number; outcomes: Record<string, number>; rows: Pair[] }>(`/api/org-candidates?${new URLSearchParams({ outcome, search, offset: String(page * 50) })}`) });
  const d = found.data;
  if (!d || !Object.keys(d.outcomes).length) return null;
  const answer = (r: Pair, value: boolean) => act(post('/api/decisions', { kind: 'org_match', key: r.key, value, note: `${r.name_a} and ${r.name_b}: ${value ? 'same' : 'different'}` })
    .then(() => qc.invalidateQueries({ queryKey: ['matches'] })));
  const names = [...new Set(['possible', ...Object.keys(d.outcomes)])];
  return (
    <section>
      <h2>Similar organisation names <small>{num(Object.values(d.outcomes).reduce((a, b) => a + b, 0))}</small></h2>
      <p className="muted">Possible matches are kept separate until something proves them. You can settle any pair here.</p>
      <div className="inline filters">
        <select aria-label="Outcome" value={outcome} onChange={(e) => { setOutcome(e.target.value); setPage(0); }}>
          {names.map((n) => <option key={n} value={n}>{n.charAt(0).toUpperCase() + n.slice(1)} ({num(d.outcomes[n] ?? 0)})</option>)}</select>
        <input aria-label="Search names" placeholder="Search names" value={text} onChange={(e) => { setText(e.target.value); setPage(0); }} />
      </div>
      {d.rows.map((r) => (
        <article key={r.key} className="pair">
          <span><b>{r.name_a}</b><br /><b>{r.name_b}</b><br /><small className="muted">{REASONS[r.reason] ?? r.reason}. {plural(r.records, 'record')}.</small></span>
          <span className="inline">{([['Same', true], ['Different', false]] as const).map(([l, v]) => (
            <button key={l} className="btn" disabled={!answers} aria-pressed={r.decided === v} aria-label={`${l}: ${r.name_a} and ${r.name_b}`} onClick={() => void answer(r, v)}>{l}</button>))}</span>
        </article>))}
      {d.total === 0 && <p className="muted">No pairs.</p>}
      {d.total > 50 && <div className="inline"><button className="btn" disabled={!page} onClick={() => setPage(page - 1)}>Previous</button>
        <span className="muted">{num(page * 50 + 1)} to {num(Math.min(d.total, (page + 1) * 50))} of {num(d.total)}</span>
        <button className="btn" disabled={(page + 1) * 50 >= d.total} onClick={() => setPage(page + 1)}>Next</button></div>}
    </section>
  );
}
