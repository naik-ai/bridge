import { createContext } from 'react';

export const ROLES = ['viewer', 'reviewer', 'editor', 'admin', 'owner'] as const;
export type Role = (typeof ROLES)[number];
export const atLeast = (have: Role, need: Role) => ROLES.indexOf(have) >= ROLES.indexOf(need);
/** What the person here may do. On one's own computer, everything. */
export const Access = createContext<{ shared: boolean; role: Role; org: string; exports: Role; me: string }>({ shared: false, role: 'owner', org: '', exports: 'viewer', me: '' });

/** On a shared engine every request about data goes to one workspace. */
let base = '';
export const setBase = (b: string) => { base = b; };
export const url = (u: string) => (/^\/api\/(account|orgs|workspaces)\b/.test(u) ? u : base + u);

export type Column = { name: string; type: string };
export type Table = { name: string; rows: number; derived: boolean; output: boolean; columns: Column[] };
export type Mapping = { source_column: string; target_column: string; how: string; source_type: string; format: string };
export type Layout = {
  layout: string; dataset: string; kind: string; files: number; records: number; loaded: number; held: number;
  example: string; sheet: string; folders: string[]; columns: Mapping[];
};
export type Relationship = {
  from_table: string; from_column: string; to_table: string; to_column: string;
  inclusion: number; orphans: number; kind: string; evidence: string;
};
export type FileRow = { id: number; path: string; status: string; reason: string | null; size: number };
export type Graph = {
  layouts: Layout[]; tables: Table[]; relationships: Relationship[]; files: FileRow[];
  outputs: { name: string; col: string; source_table: string; source_column: string | null }[];
  rejected: { reason: string; rows: number }[];
};
export type Option = { label: string; kind: string; key: string; value: unknown };
export type Review = {
  id: string; kind: string; title: string; why: string; recommend: string; affected: number;
  evidence: unknown; options: Option[]; decided: boolean; need?: '' | 'now' | 'later' | 'undo';
};
export type Decision = {
  id: number; kind: string; key: string; value: string; status: string; author: string; note: string | null; created_at: string;
};
export type State = {
  workspace: string; keep_builds: number; pending: number; stale: boolean; built_at: string | null;
  job: { running: boolean; step: string; error: string | null };
  summary: null | {
    files: Record<string, number>; layouts: number; reviews: number; cell_issues: number;
    rows: { records?: number; loaded?: number; held?: number };
  };
  agent: { available: boolean; reason: string; name: string; local: boolean };
};
export type Row = Record<string, string | number | boolean | null>;
export type Page = { total: number; offset: number; rows: Row[] };
export type Filter = { column: string; op: string; value: string };
export type Trace = {
  file: string; sheet: string; row: number; page: number | null; picture: boolean; context: string; comments: { cell: string; text: string }[];
  values: { column: string; value: unknown; source_column: string; source_value: string | null; cell: string | null; how: string; format: string; invalid: boolean; sure: number | null }[];
};

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url(path), init);
  if (res.status === 401 && base) window.location.reload();
  if (!res.ok) {
    const body = (await res.json().catch(() => null)) as { detail?: unknown } | null;
    throw new Error(typeof body?.detail === 'string' ? body.detail : `Request failed (${res.status})`);
  }
  return res.json() as Promise<T>;
}

export const get = <T,>(path: string) => request<T>(path);
export const post = <T,>(path: string, body?: unknown) =>
  request<T>(path, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body ?? {}) });

export function upload(files: File[]) {
  const form = new FormData();
  for (const f of files) form.append('files', f, f.webkitRelativePath || f.name);
  return request<Record<string, number>>('/api/upload', { method: 'POST', body: form });
}

export const num = (n: number | undefined | null) => (n ?? 0).toLocaleString('en-GB');
export const plural = (n: number, one: string, many = `${one}s`) => `${num(n)} ${n === 1 ? one : many}`;

export type Place = {
  name: string; kind: string; spec: Record<string, string>; synced_at: string | null;
  report: null | { new: number; updated: number; unchanged: number; duplicate: number; already_known: number; failed: number; problems: { item: string; reason: string }[]; gone: string[] };
};
export type Changes = null | {
  since: string; files: { file: string; before: number | null; after: number | null }[]; questions: { new: string[]; gone: string[] };
  tables: {
    table: string; before: number; after: number; state: 'new' | 'gone' | 'changed'; added?: number; removed?: number; edited?: number; read_differently?: number;
    columns_added?: string[]; columns_gone?: string[]; types?: { column: string; before: string; after: string }[]; key?: string;
    examples?: { id: string; file: string; key: string; changes: { column: string; before: string | null; after: string | null }[] }[];
  }[];
};
/** Questions still open. One that was settled on evidence can be undone, so it is not waiting for anyone. */
export const waiting = (r: Review) => r.options.length > 0 && !r.decided && r.need !== 'undo';

export type Suggestion = {
  columns: string[];
  tables: { table: string; rows: number; columns: string[]; matches: Record<string, { column: string; how: string }> }[];
};
export type SavedQuery = { name: string; sql: string };
