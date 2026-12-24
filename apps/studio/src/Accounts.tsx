import { useQuery, useQueryClient } from '@tanstack/react-query';
import { ArrowLeft, LogOut, Plus } from 'lucide-react';
import { type FormEvent, type ReactNode, useEffect, useState } from 'react';
import { Access, ROLES, type Role, atLeast, get, plural, post, setBase } from './api';
import { App } from './App';

type Space = { id: string; name: string; open: number; role: Role };
type Org = { id: string; name: string; role: Role; export_role: Role; workspaces: Space[] };
type Account = { shared: boolean; me: null | { id: string; email: string; name: string }; orgs: Org[] };
type People = {
  members: { id: string; email: string; name: string; role: Role }[];
  invites: { email: string; role: Role; expires: number }[]; grants: { workspace: string; user: string; role: Role }[];
};
type Event = { at: string; who: string; what: string; detail: string; workspace: string | null };

const cap = (s: string) => s.charAt(0).toUpperCase() + s.slice(1);
const MAY: Record<Role, string> = {
  viewer: 'Looks at data and runs queries', reviewer: 'Also answers questions and uses the assistant', editor: 'Also adds data and rebuilds',
  admin: 'Also manages people, sources and deletion', owner: 'Everything, including other admins',
};
const at = (key: string) => new URLSearchParams(window.location.hash.slice(1)).get(key) ?? '';
const go = (hash: string) => { window.location.hash = hash; };

/** On one person's computer this is just the app. On a shared engine it asks who is there and which workspace to open. */
export function Root() {
  const [, turn] = useState(0);
  useEffect(() => { const f = () => turn((n) => n + 1); window.addEventListener('hashchange', f); return () => window.removeEventListener('hashchange', f); }, []);
  const account = useQuery({ queryKey: ['account'], queryFn: () => get<Account>('/api/account') });
  const a = account.data;
  if (account.error) return <App />; // which says that the engine cannot be reached
  if (!a) return <p className="empty">Loading…</p>;
  if (!a.shared) return <App />;
  if (at('join')) return <Join token={at('join')} />;
  if (!a.me) return <SignIn />;
  const org = a.orgs.find((o) => o.workspaces.some((w) => w.id === at('w')));
  const space = org?.workspaces.find((w) => w.id === at('w'));
  if (!org || !space) return <Home account={a} />;
  setBase(`/w/${space.id}`);
  return (
    <Access.Provider value={{ shared: true, role: space.role, org: org.id, exports: org.export_role, me: a.me.email }}>
      <App key={space.id} title={space.name} onLeave={() => go('')} />
    </Access.Provider>
  );
}

function useAct() {
  const qc = useQueryClient();
  const [error, setError] = useState<string>();
  const act = async (work: () => Promise<unknown>, done?: () => void) => {
    try { setError(undefined); await work(); done?.(); await qc.invalidateQueries({ predicate: (q) => q.queryKey[0] !== 'invitation' }); } catch (e) { setError((e as Error).message); }
  };
  return { error, act };
}

function Card({ title, error, children, onSubmit }: { title: string; error?: string; children: ReactNode; onSubmit: () => void }) {
  return (
    <main className="card"><form onSubmit={(e: FormEvent) => { e.preventDefault(); onSubmit(); }}>
      <strong className="brand">Peter</strong><h1>{title}</h1>{error && <p className="bad" role="alert">{error}</p>}{children}</form></main>
  );
}

function SignIn() {
  const { error, act } = useAct();
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  return (
    <Card title="Sign in" error={error} onSubmit={() => void act(() => post('/api/account/sign-in', { email, password }))}>
      <label htmlFor="email">Email address</label><input id="email" type="email" autoComplete="username" required autoFocus value={email} onChange={(e) => setEmail(e.target.value)} />
      <label htmlFor="pw">Password</label><input id="pw" type="password" autoComplete="current-password" required value={password} onChange={(e) => setPassword(e.target.value)} />
      <button className="btn primary">Sign in</button>
      <p className="muted">New here? Ask an admin of your organisation for an invitation link.</p>
    </Card>
  );
}

function Join({ token }: { token: string }) {
  const { error, act } = useAct();
  const [name, setName] = useState('');
  const [password, setPassword] = useState('');
  const i = useQuery({ queryKey: ['invitation', token], retry: false, queryFn: () => post<{ organisation: string; email: string; role: Role; known: boolean }>('/api/account/invitation', { token }) });
  if (i.error) return <Card title="This invitation cannot be used" error={i.error.message} onSubmit={() => go('')}><button className="btn">Go to sign in</button></Card>;
  if (!i.data) return <p className="empty">Loading…</p>;
  const d = i.data;
  return (
    <Card title={`Join ${d.organisation}`} error={error} onSubmit={() => void act(() => post('/api/account/join', { token, name, password }), () => go(''))}>
      <p className="muted">You are joining as {d.email}, with the role {d.role}. {MAY[d.role]}.</p>
      {!d.known && <><label htmlFor="name">Your name</label><input id="name" autoComplete="name" required autoFocus value={name} onChange={(e) => setName(e.target.value)} /></>}
      <label htmlFor="pw">{d.known ? 'Your password' : 'Choose a password'}</label>
      <input id="pw" type="password" autoComplete={d.known ? 'current-password' : 'new-password'} required minLength={d.known ? undefined : 12} value={password} onChange={(e) => setPassword(e.target.value)} />
      {!d.known && <p className="muted">At least 12 characters.</p>}
      <button className="btn primary">Join</button>
    </Card>
  );
}

function Home({ account }: { account: Account }) {
  const { error, act } = useAct();
  const [picked, setPicked] = useState('');
  const org = account.orgs.find((o) => o.id === picked) ?? account.orgs[0];
  const me = account.me!;
  return (
    <div className="shell">
      <header className="top"><strong className="brand">Peter</strong>
        {account.orgs.length > 1 && <select aria-label="Organisation" value={org?.id} onChange={(e) => setPicked(e.target.value)}>{account.orgs.map((o) => <option key={o.id} value={o.id}>{o.name}</option>)}</select>}
        <span className="grow" /><span className="muted who">{me.name}</span>
        <button className="btn" aria-label="Sign out" onClick={() => void act(() => post('/api/account/sign-out'))}><LogOut size={16} aria-hidden /><span>Sign out</span></button></header>
      <div className="review">
        {error && <p className="notice bad" role="alert">{error}</p>}
        {org ? <OrgPage key={org.id} org={org} me={me.id} act={act} /> : <p className="empty">You are not in an organisation. Ask an admin to invite you again.</p>}
        <Password act={act} />
      </div>
    </div>
  );
}

type Act = ReturnType<typeof useAct>['act'];

function OrgPage({ org, me, act }: { org: Org; me: string; act: Act }) {
  const [name, setName] = useState('');
  const [open, setOpen] = useState(true);
  const admin = atLeast(org.role, 'admin');
  const people = useQuery({ queryKey: ['people', org.id], queryFn: () => get<People>(`/api/orgs/${org.id}/people`) }).data;
  return <>
    <section className="wide"><h2>Workspaces in {org.name}</h2>
      <p className="muted">Each workspace has its own files, database and decisions. Nothing learned in one is used in another.</p>
      {org.workspaces.map((w) => <SpaceRow key={w.id} w={w} admin={admin} people={people} act={act} />)}
      {!org.workspaces.length && <p className="muted">None yet that you can open.</p>}
      {atLeast(org.role, 'editor') && <form className="inline" onSubmit={(e) => { e.preventDefault(); void act(() => post(`/api/orgs/${org.id}/workspaces`, { name, open }), () => setName('')); }}>
        <input aria-label="New workspace name" placeholder="New workspace" required value={name} onChange={(e) => setName(e.target.value)} />
        <label className="check"><input type="checkbox" checked={open} onChange={(e) => setOpen(e.target.checked)} />Open to everyone in {org.name}</label>
        <button className="btn primary"><Plus size={16} aria-hidden />Create</button></form>}
    </section>
    {people && <Members org={org} me={me} people={people} act={act} />}
    {admin && <History org={org.id} />}
  </>;
}

function SpaceRow({ w, admin, people, act }: { w: Space; admin: boolean; people?: People; act: Act }) {
  const [typed, setTyped] = useState('');
  const [who, setWho] = useState('');
  const [role, setRole] = useState<Role>('viewer');
  const set = (body: object) => act(() => post(`/api/workspaces/${w.id}`, body));
  const inside = people?.grants.filter((g) => g.workspace === w.id) ?? [];
  const person = (id: string) => people?.members.find((m) => m.id === id)?.name ?? 'Someone who left';
  return (
    <article><div className="inline"><h3>{w.name}</h3><span className="muted">{w.open ? 'Open to the organisation' : 'Only for people let in'}, you are {/^[aeiou]/.test(w.role) ? 'an' : 'a'} {w.role}</span><span className="grow" />
      <button className="btn primary" aria-label={`Open ${w.name}`} onClick={() => go(`w=${w.id}`)}>Open</button></div>
      {admin && <details><summary>Access and deletion</summary><div className="define">
        <label className="check"><input type="checkbox" checked={Boolean(w.open)} onChange={(e) => void set({ open: e.target.checked })} />Open to everyone in the organisation, with their usual role</label>
        {inside.map((g) => <div className="inline" key={g.user}><span>{person(g.user)} is {/^[aeiou]/.test(g.role) ? 'an' : 'a'} {g.role} here</span><button className="link" onClick={() => void set({ user: g.user })}>Remove</button></div>)}
        <div className="inline"><select aria-label="Person" value={who} onChange={(e) => setWho(e.target.value)}><option value="">Choose a person</option>{people?.members.filter((m) => !atLeast(m.role, 'admin')).map((m) => <option key={m.id} value={m.id}>{m.name}</option>)}</select>
          <select aria-label="Role in this workspace" value={role} onChange={(e) => setRole(e.target.value as Role)}>{ROLES.slice(0, 3).map((r) => <option key={r} value={r}>{cap(r)}</option>)}</select>
          <button className="btn" disabled={!who} onClick={() => void set({ user: who, role })}>Set role here</button></div>
        <div className="inline"><input aria-label={`Type ${w.name} to delete it`} placeholder={`Type ${w.name} to delete it`} value={typed} onChange={(e) => setTyped(e.target.value)} />
          <button className="btn" disabled={typed !== w.name} onClick={() => void act(() => post(`/api/workspaces/${w.id}/delete`, { name: typed }))}>Delete with all its files</button></div>
      </div></details>}
    </article>
  );
}

function Members({ org, me, people, act }: { org: Org; me: string; people: People; act: Act }) {
  const [email, setEmail] = useState('');
  const [role, setRole] = useState<Role>('viewer');
  const [link, setLink] = useState<{ email: string; url: string }>();
  const admin = atLeast(org.role, 'admin');
  const mine = ROLES.filter((r) => atLeast(org.role, r));
  const invite = () => act(async () => {
    const r = await post<{ token: string }>(`/api/orgs/${org.id}/invites`, { email, role });
    setLink({ email, url: `${window.location.origin}/#join=${r.token}` }); setEmail('');
  });
  return (
    <section className="wide"><h2>People <small>{people.members.length}</small></h2>
      <table className="mini people"><thead><tr><th>Name</th><th>Email</th><th>Role</th>{admin && <th><span className="sr">Remove</span></th>}</tr></thead><tbody>
        {people.members.map((m) => <tr key={m.id}><td>{m.name}{m.id === me && ' (you)'}</td><td>{m.email}</td>
          <td>{admin && atLeast(org.role, m.role) ? <select aria-label={`Role of ${m.name}`} value={m.role} onChange={(e) => void act(() => post(`/api/orgs/${org.id}/members`, { user: m.id, role: e.target.value }))}>{mine.map((r) => <option key={r} value={r}>{cap(r)}</option>)}</select> : cap(m.role)}</td>
          {admin && <td>{atLeast(org.role, m.role) && <button className="link" aria-label={`Remove ${m.name}`} onClick={() => void act(() => post(`/api/orgs/${org.id}/members`, { user: m.id, role: null }))}>Remove</button>}</td>}</tr>)}
        {people.invites.map((i) => <tr key={i.email}><td><i>Invited</i></td><td>{i.email}</td><td>{cap(i.role)}</td><td><button className="link" aria-label={`Withdraw the invitation for ${i.email}`} onClick={() => void act(() => post(`/api/orgs/${org.id}/invites/withdraw`, { email: i.email }))}>Withdraw</button></td></tr>)}
      </tbody></table>
      {admin && <><form className="inline" onSubmit={(e) => { e.preventDefault(); void invite(); }}>
        <input type="email" aria-label="Email address to invite" placeholder="name@company.com" required value={email} onChange={(e) => setEmail(e.target.value)} />
        <select aria-label="Role for the invitation" value={role} onChange={(e) => setRole(e.target.value as Role)}>{mine.map((r) => <option key={r} value={r}>{cap(r)}</option>)}</select>
        <button className="btn primary">Create invitation</button></form>
        <p className="muted">{cap(role)}: {MAY[role].toLowerCase()}.</p>
        {link && <p className="evidence">Send this link to {link.email}. It works once, for 7 days, and is not shown again.<br /><code>{link.url}</code></p>}
        <div className="inline"><label htmlFor="exp">Who may export data</label><select id="exp" value={org.export_role} onChange={(e) => void act(() => post(`/api/orgs/${org.id}/exports`, { role: e.target.value }))}>{ROLES.map((r) => <option key={r} value={r}>{cap(r)}{r === 'owner' ? '' : ' and above'}</option>)}</select></div></>}
    </section>
  );
}

function History({ org }: { org: string }) {
  const [page, setPage] = useState(0);
  const h = useQuery({ queryKey: ['history', org, page], queryFn: () => get<Event[]>(`/api/orgs/${org}/history?offset=${page * 100}`) }).data;
  const more = (d: string) => Object.entries(JSON.parse(d) as Record<string, unknown>).filter(([, v]) => v !== null).map(([k, v]) => `${k} ${v}`).join(', ');
  return (
    <section className="wide"><details><summary>History of who did what</summary>
      {h && <table className="mini"><thead><tr><th>When</th><th>Who</th><th>What</th><th>Workspace</th></tr></thead><tbody>
        {h.map((e, i) => <tr key={i}><td>{new Date(e.at).toLocaleString('en-GB')}</td><td>{e.who}</td><td>{e.what}{e.detail !== '{}' && <small className="muted"> {more(e.detail)}</small>}</td><td>{e.workspace}</td></tr>)}</tbody></table>}
      <div className="inline"><button className="btn" disabled={!page} onClick={() => setPage(page - 1)}>Newer</button><button className="btn" disabled={(h?.length ?? 0) < 100} onClick={() => setPage(page + 1)}>Older</button><span className="muted">{plural(h?.length ?? 0, 'entry', 'entries')} shown</span></div>
    </details></section>
  );
}

function Password({ act }: { act: Act }) {
  const [old, setOld] = useState('');
  const [fresh, setFresh] = useState('');
  const [done, setDone] = useState(false);
  return (
    <section className="wide"><details><summary>Change your password</summary>
      <form className="inline" onSubmit={(e) => { e.preventDefault(); setDone(false); void act(() => post('/api/account/password', { old, new: fresh }), () => { setOld(''); setFresh(''); setDone(true); }); }}>
        <input type="password" aria-label="Current password" placeholder="Current password" autoComplete="current-password" required value={old} onChange={(e) => setOld(e.target.value)} />
        <input type="password" aria-label="New password" placeholder="New, 12 characters or more" autoComplete="new-password" minLength={12} required value={fresh} onChange={(e) => setFresh(e.target.value)} />
        <button className="btn">Change</button>{done && <span className="muted">Changed. Your other devices are signed out.</span>}</form></details></section>
  );
}

export const Leave = ({ title, onLeave }: { title: string; onLeave: () => void }) => (
  <button className="btn" title="All workspaces" aria-label="All workspaces" onClick={onLeave}><ArrowLeft size={16} aria-hidden /><span>{title}</span></button>);
