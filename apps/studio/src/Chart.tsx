import { useEffect, useRef, useState } from 'react';

type Props = { columns: string[]; rows: unknown[][] };
const isNum = (v: unknown) => v == null || (typeof v === 'number') || (typeof v === 'string' && v !== '' && !Number.isNaN(Number(v)));
const isDate = (v: unknown) => typeof v === 'string' && /^\d{4}-\d\d(-\d\d)?/.test(v);
const short = (n: number) => Intl.NumberFormat('en-GB', { notation: Math.abs(n) >= 10000 ? 'compact' : 'standard', maximumFractionDigits: Math.abs(n) >= 10000 ? 1 : 2 }).format(n);
const full = (n: number) => n.toLocaleString('en-GB', { maximumFractionDigits: 4 });

export function chartable({ columns, rows }: Props) {
  const filled = (i: number) => rows.some((r) => r[i] != null);
  const measures = columns.map((_, i) => i).filter((i) => filled(i) && rows.every((r) => isNum(r[i])));
  const labels = columns.map((_, i) => i).filter((i) => !measures.includes(i));
  return rows.length > 1 && measures.length > 0 && labels.length > 0 ? { measures, labels } : null;
}

/** One measure against one label. Dates draw a line; anything else draws ranked bars in the order the query returned. */
export function Chart(p: Props) {
  const can = chartable(p)!;
  const [x, setX] = useState(can.labels[0]!);
  const [y, setY] = useState(can.measures[0]!);
  const time = p.rows.every((r) => r[x] == null || isDate(r[x]));
  const points = p.rows.filter((r) => r[y] != null && (r[x] != null || !time)).map((r) => ({ label: r[x] == null ? 'empty' : String(r[x]), value: Number(r[y]) }));
  const repeated = new Set(points.map((q) => q.label)).size < points.length;
  const pick = (label: string, value: number, from: number[], set: (n: number) => void) => (
    <label>{label} <select value={value} onChange={(e) => set(Number(e.target.value))}>{from.map((i) => <option key={i} value={i}>{p.columns[i]}</option>)}</select></label>);
  return (
    <figure className="chart">
      <div className="inline">{pick('Show', y, can.measures, setY)}{pick('by', x, can.labels, setX)}</div>
      {repeated ? <p className="muted">{p.columns[x]} repeats, so there is no single value to draw for each. Group by it in the query.</p>
        : time ? <Line points={[...points].sort((a, b) => a.label.localeCompare(b.label))} name={p.columns[y]!} /> : <Bars points={points} name={p.columns[y]!} />}
    </figure>
  );
}

type Pt = { label: string; value: number };

function Bars({ points, name }: { points: Pt[]; name: string }) {
  const lo = Math.min(0, ...points.map((q) => q.value)), hi = Math.max(0, ...points.map((q) => q.value));
  const span = hi - lo || 1;
  return (
    <div className="bars" role="img" aria-label={`${name} for ${points.length} values. The table below has every number.`}>
      {points.map((q, i) => (
        <div key={i} title={`${q.label}: ${full(q.value)}`}><span className="lab">{q.label}</span>
          <span className="plot"><span className="bar" style={{ marginLeft: `${((Math.min(0, q.value) - lo) / span) * 100}%`, width: `${(Math.abs(q.value) / span) * 100}%`, borderRadius: q.value < 0 ? '4px 0 0 4px' : '0 4px 4px 0' }} /></span>
          <span className="val">{short(q.value)}</span></div>))}
    </div>
  );
}

function Line({ points, name }: { points: Pt[]; name: string }) {
  const box = useRef<HTMLDivElement>(null);
  const [w, setW] = useState(700);
  const [at, setAt] = useState<number>();
  useEffect(() => { const ro = new ResizeObserver(([e]) => setW(e!.contentRect.width)); ro.observe(box.current!); return () => ro.disconnect(); }, []);
  const H = 240, L = 56, R = 16, T = 12, B = 26;
  const stamp = points.map((q) => Date.parse(q.label.length === 7 ? `${q.label}-01` : q.label.replace(' ', 'T')));
  const lo = Math.min(0, ...points.map((q) => q.value)), hi = Math.max(0, ...points.map((q) => q.value));
  const raw = (hi - lo || 1) / 4, mag = 10 ** Math.floor(Math.log10(raw)), step = [1, 2, 5, 10].map((k) => k * mag).find((k) => k >= raw)!;
  const y0 = Math.floor(lo / step) * step, y1 = Math.max(Math.ceil(hi / step) * step, y0 + step);
  const ticks = Array.from({ length: Math.round((y1 - y0) / step) + 1 }, (_, i) => y0 + i * step);
  const [t0, t1] = [stamp[0] ?? 0, stamp[stamp.length - 1] ?? 1];
  const X = (i: number) => L + ((stamp[i]! - t0) / (t1 - t0 || 1)) * (w - L - R);
  const Y = (v: number) => T + (1 - (v - y0) / (y1 - y0)) * (H - T - B);
  const move = (px: number) => setAt(points.reduce((b, _, i) => (Math.abs(X(i) - px) < Math.abs(X(b) - px) ? i : b), 0));
  const cur = at == null ? undefined : points[at];
  return (
    <div ref={box} className="line" tabIndex={0} role="img" aria-label={`${name} over time, ${points.length} points. The table below has every number.`}
      onPointerMove={(e) => move(e.clientX - e.currentTarget.getBoundingClientRect().left)} onPointerLeave={() => setAt(undefined)}
      onKeyDown={(e) => { const d = { ArrowRight: 1, ArrowLeft: -1 }[e.key]; if (d) { e.preventDefault(); setAt(Math.min(points.length - 1, Math.max(0, (at ?? (d > 0 ? -1 : points.length)) + d))); } }}>
      <svg width={w} height={H} aria-hidden>
        {ticks.map((v) => <g key={v}><line x1={L} x2={w - R} y1={Y(v)} y2={Y(v)} className={v === 0 ? 'base' : 'rule'} /><text x={L - 8} y={Y(v) + 4} textAnchor="end">{short(v)}</text></g>)}
        <text x={L} y={H - 6}>{points[0]?.label.slice(0, 10)}</text><text x={w - R} y={H - 6} textAnchor="end">{points[points.length - 1]?.label.slice(0, 10)}</text>
        <polyline points={points.map((q, i) => `${X(i)},${Y(q.value)}`).join(' ')} />
        {cur && <><line className="cross" x1={X(at!)} x2={X(at!)} y1={T} y2={H - B} /><circle cx={X(at!)} cy={Y(cur.value)} r={5} /></>}
      </svg>
      {cur && <div className="tip" role="status" style={X(at!) > w / 2 ? { right: w - X(at!) + 10 } : { left: X(at!) + 10 }}><b>{full(cur.value)}</b><span>{cur.label}</span></div>}
    </div>
  );
}
