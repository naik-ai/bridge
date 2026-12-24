import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useState } from 'react';
import { type Decision, type Option, type Review, get, num, plural, post } from './api';

const GROUPS: [string, string[]][] = [
  ['Needs a decision', ['date_order', 'overlap', 'group', 'same_kind', 'equivalent', 'org_match']],
  ['Files and layout', ['file', 'sheet_error', 'uncached_formulas', 'encoding', 'pdf_pages', 'no_header', 'mapping_conflict', 'type_conflict', 'beside_table', 'web_page', 'output']],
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
  const [error, setError] = useState<string>();
  const decisions = useQuery({ queryKey: ['decisions'], queryFn: () => get<Decision[]>('/api/decisions') });
  const [all, setAll] = useState<Record<string, boolean>>({});
  const [chosen, setChosen] = useState<Record<string, string>>({});
  const act = async (work: Promise<unknown>) => {
    try { setError(undefined); await work; await qc.invalidateQueries({ queryKey: ['state'] }); await qc.invalidateQueries({ queryKey: ['decisions'] }); await qc.invalidateQueries({ queryKey: ['reviews'] }); }
    catch (e) { setError((e as Error).message); }
  };
  const choose = (r: Review, o: Option) => act(post('/api/decisions', { kind: o.kind, key: o.key, value: o.value, note: `${r.title}: ${o.label}` })
    .then(() => setChosen((c) => ({ ...c, [r.id]: o.label }))));
  const placed = new Set(GROUPS.flatMap(([, k]) => k));
  const proposals = decisions.data?.filter((d) => d.status === 'proposed') ?? [];
  const active = decisions.data?.filter((d) => d.status === 'active') ?? [];
  return (
    <div className="review">
      {error && <p className="notice bad" role="alert">{error}</p>}
      {proposals.length > 0 && <section><h2>Proposed by the assistant</h2>{proposals.map((d) => (
        <article key={d.id}><h3>{describe(d)}</h3><p>{d.note}</p>
          <div className="inline"><button className="btn primary" onClick={() => void act(post(`/api/decisions/${d.id}/approve`))}>Approve</button>
            <button className="btn" onClick={() => void act(post(`/api/decisions/${d.id}/reject`))}>Reject</button></div></article>))}</section>}
      {GROUPS.map(([title, kinds]) => {
        const items = reviews.filter((r) => (kinds.length ? kinds.includes(r.kind) : !placed.has(r.kind)));
        return items.length > 0 && <section key={title}><h2>{title} <small>{items.length}</small></h2>{(all[title] ? items : items.slice(0, 50)).map((r) => (
          <article key={r.id}>
            <h3>{r.title}</h3><p>{r.why}</p>
            <Evidence value={r.evidence} />
            <p className="muted">{r.recommend}{r.affected > 0 ? ` Affects ${plural(r.affected, r.kind === 'missing_period' ? 'month' : r.kind === 'file' ? 'file' : r.kind === 'pdf_pages' ? 'page' : 'record')}.` : ''}</p>
            {r.options.length > 0 && <div className="inline">{r.options.map((o) => (
              <button key={o.label} className="btn" aria-pressed={chosen[r.id] === o.label} onClick={() => void choose(r, o)}>{o.label}</button>))}
              {(chosen[r.id] || r.decided) && <span className="muted">Saved. Takes effect when you apply changes.</span>}</div>}
          </article>))}
          {items.length > 50 && !all[title] && <button className="btn" onClick={() => setAll({ ...all, [title]: true })}>Show all {num(items.length)}</button>}</section>;
      })}
      {active.length > 0 && <section><h2>Decisions in force</h2>{active.map((d) => (
        <article key={d.id} className="inline"><span>{d.note || `${d.kind} ${d.key} → ${d.value}`}<br /><small className="muted">{d.author}, {new Date(d.created_at).toLocaleString('en-GB')}</small></span>
          <span className="grow" /><button className="btn" onClick={() => void act(post(`/api/decisions/${d.id}/revoke`))}>Undo</button></article>))}</section>}
      {reviews.length === 0 && active.length === 0 && <p className="empty">Nothing needs your attention.</p>}
    </div>
  );
}

function Evidence({ value }: { value: unknown }) {
  if (Array.isArray(value) && value.length) return <p className="evidence">{value.slice(0, 12).map(String).join(' · ')}{value.length > 12 ? ` and ${num(value.length - 12)} more` : ''}</p>;
  if (value && typeof value === 'object') return <>{Object.entries(value).map(([k, v]) => <p className="evidence" key={k}>{Array.isArray(v) ? v.join(' · ') : String(v)}</p>)}</>;
  return null;
}
