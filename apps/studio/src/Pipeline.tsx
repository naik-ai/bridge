import dagre from '@dagrejs/dagre';
import { Background, Controls, type Edge, Handle, MarkerType, type Node, type NodeProps, Position, ReactFlow } from '@xyflow/react';
import '@xyflow/react/dist/style.css';
import { X } from 'lucide-react';
import { useDeferredValue, useMemo, useState } from 'react';
import { type Graph, type Layout, type Review, type Table, num, plural, waiting } from './api';

type Kind = 'source' | 'layout' | 'table' | 'output';
type Data = { kind: Kind; title: string; lines: string[]; warn?: string; ref?: string };
type Step = Node<Data, 'step'>;
const W = 220, H = 84;
const LABEL: Record<Kind, string> = { source: 'Source', layout: 'Layout', table: 'Table', output: 'Your output' };

function StepNode({ data, selected }: NodeProps<Step>) {
  return (
    <div className={`step is-${data.kind} ${selected ? 'sel' : ''}`}>
      <Handle type="target" position={Position.Left} />
      <small>{LABEL[data.kind]}</small>
      <b title={data.title}>{data.title}</b>
      {data.lines.map((l) => <span key={l}>{l}</span>)}
      {data.warn && <span className="warn">{data.warn}</span>}
      <Handle type="source" position={Position.Right} />
    </div>
  );
}
const nodeTypes = { step: StepNode };

function describe(graph: Graph): { nodes: Step[]; edges: Edge[] } {
  const nodes: Step[] = [], edges: Edge[] = [];
  const g = new dagre.graphlib.Graph().setGraph({ rankdir: 'LR', nodesep: 18, ranksep: 70 }).setDefaultEdgeLabel(() => ({}));
  const add = (id: string, data: Data) => {
    nodes.push({ id, type: 'step', data, position: { x: 0, y: 0 }, ariaLabel: `${LABEL[data.kind]} ${data.title}, ${data.lines.join(', ')}` });
    g.setNode(id, { width: W, height: H });
  };
  const link = (source: string, target: string, extra: Partial<Edge> = {}) => {
    edges.push({ id: `${source}>${target}>${extra.label ?? ''}`, source, target, markerEnd: { type: MarkerType.ArrowClosed }, ...extra });
    g.setEdge(source, target);
  };
  const folders = [...new Set(graph.layouts.flatMap((l) => l.folders))];
  for (const f of folders) {
    const inside = graph.files.filter((x) => x.path.split('!')[0]!.replace(/\/[^/]*$/, '') === f && x.status !== 'archive');
    const bad = inside.filter((x) => !['parsed', 'duplicate', 'register'].includes(x.status)).length;
    add(`s:${f}`, { kind: 'source', title: f.split('/').slice(-2).join('/'), ref: f, lines: [plural(inside.length, 'file')], warn: bad ? `${bad} not loaded` : undefined });
  }
  for (const l of graph.layouts) {
    add(`l:${l.layout}`, {
      kind: 'layout', ref: l.layout, title: [l.example.split(/[/!]/).pop(), l.sheet].filter(Boolean).join(' › '),
      lines: [`${plural(l.files, 'table')} · ${num(l.loaded)} of ${num(l.records)} rows`], warn: l.held ? `${num(l.held)} rows held back` : undefined,
    });
    for (const f of l.folders) link(`s:${f}`, `l:${l.layout}`);
    link(`l:${l.layout}`, `t:${l.dataset}`);
  }
  const linked = new Set(graph.relationships.map((r) => r.to_table));
  for (const t of graph.tables) {
    if (t.output || (t.derived && !linked.has(t.name))) continue;
    add(`t:${t.name}`, { kind: 'table', title: t.name, ref: t.name, lines: [`${num(t.rows)} rows · ${plural(t.columns.length, 'column')}`] });
  }
  // Sources and layouts keep fixed columns; tables step right along their links so arrows read left to right.
  dagre.layout(g);
  const depth = new Map(graph.tables.map((t) => [t.name, 0]));
  for (let pass = 0; pass < graph.tables.length; pass++) {
    for (const r of graph.relationships) {
      if (r.from_table !== r.to_table) depth.set(r.to_table, Math.min(4, Math.max(depth.get(r.to_table)!, depth.get(r.from_table)! + 1)));
    }
  }
  const order = nodes.filter((n) => n.data.kind === 'table').sort((x, y) => g.node(x.id).y - g.node(y.id).y);
  const span = Math.max(0, ...nodes.map((n) => g.node(n.id).y));
  const step = Math.max(H + 24, span / Math.max(1, order.length));
  for (const n of nodes) {
    const column = n.data.kind === 'source' ? 0 : n.data.kind === 'layout' ? 1 : 2 + depth.get(n.data.ref!)!;
    n.position = { x: column * (W + 90), y: n.data.kind === 'table' ? order.indexOf(n) * step : g.node(n.id).y - H / 2 };
  }
  for (const r of graph.relationships) {
    link(`t:${r.from_table}`, `t:${r.to_table}`, { label: r.from_column.replace(/^_/, ''), style: { strokeDasharray: r.kind === 'inferred' ? '5 4' : r.kind === 'shared' ? '2 4' : undefined } });
  }
  const made = [...new Set(graph.outputs.map((o) => o.name))];
  const right = Math.max(1, ...graph.tables.filter((t) => !t.output).map((t) => 2 + depth.get(t.name)!)) + 1;
  let floor = -Infinity;
  made.forEach((name) => {
    const t = graph.tables.find((x) => x.name === name)!;
    add(`o:${name}`, { kind: 'output', title: name, ref: name, lines: [`${num(t.rows)} rows · ${plural(t.columns.length, 'column')}`] });
    const from = [...new Set(graph.outputs.filter((o) => o.name === name).map((o) => o.source_table))];
    // Half a step off the table rows, so the line passes between tables rather than behind them.
    const y = Math.max(...from.map((f) => nodes.find((n) => n.id === `t:${f}`)!.position.y)) + step / 2;
    nodes[nodes.length - 1]!.position = { x: right * (W + 90), y: Math.max(y, floor) };
    floor = nodes[nodes.length - 1]!.position.y + H + 24;
    for (const f of from) link(`t:${f}`, `o:${name}`);
  });
  return { nodes, edges };
}

const MANY = 24, FEW = 12;

/** Hundreds of tables cannot be read on one chart. The largest are drawn first, and a search draws what it finds with
    the tables linked to it. */
function part(graph: Graph, find: string, all: boolean): { graph: Graph; found: number; total: number } {
  const own = graph.tables.filter((t) => !t.output && !t.derived);
  const total = own.length, word = find.trim().toLowerCase();
  if (all || (total <= MANY && !word)) return { graph, found: total, total };
  const said = new Map<string, string>();
  for (const l of graph.layouts) said.set(l.dataset, `${said.get(l.dataset) ?? l.dataset} ${l.example} ${l.sheet ?? ''} ${l.folders.join(' ')}`.toLowerCase());
  const hits = own.filter((t) => !word || (said.get(t.name) ?? t.name.toLowerCase()).includes(word)).sort((a, b) => b.rows - a.rows);
  const keep = new Set(hits.slice(0, FEW).map((t) => t.name));
  const near = new Set(keep);
  for (const r of graph.relationships) {
    if (keep.has(r.from_table)) near.add(r.to_table);
    if (word && keep.has(r.to_table) && near.size < MANY) near.add(r.from_table);
  }
  const outputs = graph.outputs.filter((o) => near.has(o.source_table));
  for (const o of outputs) near.add(o.name);
  return {
    found: hits.length, total,
    graph: {
      ...graph, outputs, tables: graph.tables.filter((t) => near.has(t.name)), layouts: graph.layouts.filter((l) => near.has(l.dataset)),
      relationships: graph.relationships.filter((r) => near.has(r.from_table) && near.has(r.to_table)),
    },
  };
}

export function Pipeline({ graph, reviews, onAsk, onOpen }: { graph: Graph; reviews: Review[]; onAsk: (q: string) => void; onOpen: (t: string) => void }) {
  const [find, setFind] = useState('');
  const [all, setAll] = useState(false);
  const wanted = useDeferredValue(find);
  const view = useMemo(() => part(graph, wanted, all), [graph, wanted, all]);
  const { nodes, edges } = useMemo(() => describe(view.graph), [view]);
  const drawn = Math.min(view.found, FEW);
  const [pick, setPick] = useState<Data>();
  const lost = graph.files.filter((f) => !['parsed', 'duplicate', 'archive', 'replaced', 'register'].includes(f.status));
  const why = [...lost.reduce((m, f) => m.set(f.reason ?? f.status, [...(m.get(f.reason ?? f.status) ?? []), f]), new Map<string, typeof lost>())].sort((a, b) => b[1].length - a[1].length);
  return (
    <div className="split">
      <div className="canvas">
        {view.total > MANY && (
          <div className="finder">
            <input type="search" aria-label="Find a table, file or folder" placeholder="Find a table, file or folder" value={find} onChange={(e) => { setFind(e.target.value); setAll(false); setPick(undefined); }} />
            <span role="status">{all ? `All ${num(view.total)} tables` : wanted.trim() ? `${num(drawn)} of ${num(view.found)} found, with the tables linked to them` : `The ${drawn} largest of ${num(view.total)} tables`}</span>
            <button className="btn" onClick={() => { setAll(!all); setFind(''); }}>{all ? 'Show the largest' : 'Show all'}</button>
          </div>
        )}
        {!nodes.length && <p className="empty">Nothing is called “{wanted}”.</p>}
        <ReactFlow defaultNodes={nodes} defaultEdges={edges} key={JSON.stringify(nodes.map((n) => [n.id, n.data.lines]))} nodeTypes={nodeTypes} fitView
          fitViewOptions={{ maxZoom: 1, padding: 0.08 }} minZoom={0.1} nodesConnectable={false} deleteKeyCode={null}
          onNodeClick={(_, n) => setPick(n.data)} onPaneClick={() => setPick(undefined)}
          onSelectionChange={({ nodes: s }) => s[0] && setPick(s[0].data as Data)} colorMode="system">
          <Background gap={20} /><Controls showInteractive={false} />
        </ReactFlow>
        <p className="legend">Solid links are certain. Dashed links were inferred from matching values.</p>
      </div>
      {pick && (
        <aside className="detail" aria-label="Details">
          <div className="inline"><h2>{pick.title}</h2><span className="grow" />
            <button className="btn icon" aria-label="Close details" onClick={() => setPick(undefined)}><X size={16} /></button></div>
          {pick.kind === 'layout' && <LayoutDetail l={graph.layouts.find((l) => l.layout === pick.ref)!} />}
          {(pick.kind === 'table' || pick.kind === 'output') && <TableDetail t={graph.tables.find((t) => t.name === pick.ref)!} graph={graph} onOpen={onOpen} />}
          {pick.kind === 'source' && <SourceDetail folder={pick.ref!} graph={graph} />}
        </aside>
      )}
      {!pick && lost.length > 0 && (
        <aside className="detail narrow"><h2>Not loaded</h2>
          {why.map(([reason, files]) => (
            <details key={reason} open={why.length < 4 && files.length < 6}>
              <summary><b>{plural(files.length, 'file')}</b> {reason}</summary>
              <ul className="plain">{files.map((f) => <li key={f.id}><span>{f.path}</span>{f.status === 'needs_extraction' && f.path.includes('.htm') && <button className="btn" onClick={() => onAsk(`Read the page ${f.path} and turn its main records into a table.`)}>Ask the assistant to read it</button>}</li>)}</ul>
            </details>
          ))}
          <h2>Set aside</h2>
          <ul className="plain">{graph.rejected.map((r) => <li key={r.reason}><span>{plural(r.rows, 'row')}: {SET_ASIDE[r.reason] ?? r.reason.replace(/_/g, ' ')}</span></li>)}</ul>
          <p className="muted">{plural(reviews.filter(waiting).length, 'question')} and {plural(reviews.filter((r) => r.options.length === 0).length, 'note')} in Review.</p>
        </aside>
      )}
    </div>
  );
}

const SET_ASIDE: Record<string, string> = { page_edge: 'printed at the edge of every page', deleted: 'marked as deleted in the file', total: 'totals, not records', header: 'headings', repeated_header: 'headings repeated', outside_table: 'titles and notes outside a table', beside_table: 'cells beside a table', note: 'notes inside a table' };
const HOW: Record<string, string> = { vocabulary: 'Known name', header: 'Kept as is', decision: 'Your decision' };
function LayoutDetail({ l }: { l: Layout }) {
  return <>
    <p className="muted">{plural(l.files, 'table')} with these headings, for example {l.example}</p>
    <table className="mini"><thead><tr><th>In the files</th><th>In {l.dataset}</th><th>Why</th></tr></thead>
      <tbody>{l.columns.map((c) => <tr key={c.source_column}><td>{c.source_column}</td><td>{c.target_column}</td><td>{HOW[c.how] ?? c.how}{c.format === 'ambiguous' ? ', unclear dates' : ''}</td></tr>)}</tbody></table>
  </>;
}
function TableDetail({ t, graph, onOpen }: { t: Table; graph: Graph; onOpen: (t: string) => void }) {
  const rel = graph.relationships.filter((r) => r.from_table === t.name || r.to_table === t.name);
  return <>
    <button className="btn primary" onClick={() => onOpen(t.name)}>Open {num(t.rows)} rows</button>
    <table className="mini"><thead><tr><th>Column</th><th>Type</th></tr></thead>
      <tbody>{t.columns.map((c) => <tr key={c.name}><td>{c.name}</td><td>{c.type.toLowerCase()}</td></tr>)}</tbody></table>
    {rel.length > 0 && <><h3>Links</h3><ul className="plain">{rel.map((r) => (
      <li key={r.from_table + r.from_column + r.to_table}><b>{r.from_table}.{r.from_column} {r.kind === 'shared' ? '↔' : '→'} {r.to_table}</b>
        <span>{r.kind === 'inferred' ? 'Inferred: ' : r.kind === 'shared' ? 'Shared codes: ' : ''}{r.evidence}{r.orphans ? `. ${plural(r.orphans, 'row')} without a match` : ''}</span></li>))}</ul></>}
  </>;
}
function SourceDetail({ folder, graph }: { folder: string; graph: Graph }) {
  const files = graph.files.filter((x) => x.path.split('!')[0]!.replace(/\/[^/]*$/, '') === folder);
  return <ul className="plain">{files.map((f) => <li key={f.id}><b>{f.path.slice(folder.length + 1)}</b><span>{f.status}{f.reason ? `: ${f.reason}` : ''}</span></li>)}</ul>;
}
