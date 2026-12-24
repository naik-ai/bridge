import { useEffect, useRef, useState } from 'react';

type Item = { label: string; hint?: string; run: () => void };

export function Palette({ items, onClose }: { items: Item[]; onClose: () => void }) {
  const ref = useRef<HTMLDialogElement>(null);
  const [text, setText] = useState('');
  const [at, setAt] = useState(0);
  useEffect(() => ref.current?.showModal(), []);
  const shown = items.filter((i) => i.label.toLowerCase().includes(text.toLowerCase()));
  const go = (i?: Item) => { if (i) { onClose(); i.run(); } };
  useEffect(() => { ref.current?.querySelector('[aria-selected=true]')?.scrollIntoView({ block: 'nearest' }); }, [at]);
  return (
    <dialog ref={ref} className="palette" onClose={onClose} aria-label="Commands">
      <input autoFocus role="combobox" aria-expanded aria-controls="cmds" aria-activedescendant={`cmd-${at}`} aria-label="Search commands" placeholder="Search commands and tables" value={text}
        onChange={(e) => { setText(e.target.value); setAt(0); }}
        onKeyDown={(e) => {
          if (e.key === 'ArrowDown') { e.preventDefault(); setAt(Math.min(at + 1, shown.length - 1)); }
          if (e.key === 'ArrowUp') { e.preventDefault(); setAt(Math.max(at - 1, 0)); }
          if (e.key === 'Enter') { e.preventDefault(); go(shown[at]); }
        }} />
      <ul id="cmds" role="listbox" aria-label="Commands">
        {shown.map((i, n) => <li key={i.label} id={`cmd-${n}`} role="option" aria-selected={n === at} onMouseMove={() => setAt(n)} onClick={() => go(i)}><span>{i.label}</span><small>{i.hint}</small></li>)}
        {shown.length === 0 && <li className="muted">Nothing matches</li>}
      </ul>
    </dialog>
  );
}
