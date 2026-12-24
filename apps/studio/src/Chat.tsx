import { useQueryClient } from '@tanstack/react-query';
import { ArrowUp, X } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { type State, url } from './api';

type Msg = { role: 'user' | 'assistant'; content: string; steps?: string[]; error?: string };
const DOING: Record<string, string> = {
  overview: 'Looked over the workspace', layouts: 'Checked file layouts', run_sql: 'Queried the data',
  open_questions: 'Read open questions', trace_row: 'Traced a source row', propose_decision: 'Proposed a change',
  match_columns: 'Matched your columns', saved_pages: 'Listed saved pages', add_web_page: 'Fetched a web page',
  read_page: 'Read a web page', try_recipe: 'Tested an extraction',
};
const IDEAS = ['Read a web page and turn it into a table', 'What is in these files?', 'Which open questions matter most, and what do you suggest?', 'Which suppliers were paid the most?'];

export function Chat({ agent, ask, onClose }: { agent?: State['agent']; ask?: { text: string }; onClose: () => void }) {
  const qc = useQueryClient();
  const [msgs, setMsgs] = useState<Msg[]>([]);
  const [text, setText] = useState('');
  const [busy, setBusy] = useState(false);
  useEffect(() => { if (ask) setText(ask.text); }, [ask]);
  const end = useRef<HTMLDivElement>(null);
  useEffect(() => { end.current?.scrollIntoView({ block: 'end' }); }, [msgs]);

  const send = async (content: string) => {
    if (!content.trim() || busy) return;
    const history: Msg[] = [...msgs, { role: 'user', content }];
    setMsgs([...history, { role: 'assistant', content: '', steps: [] }]);
    setText(''); setBusy(true);
    const patch = (f: (m: Msg) => Msg) => setMsgs((all) => [...all.slice(0, -1), f(all[all.length - 1]!)]);
    try {
      const res = await fetch(url('/api/chat'), {
        method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ messages: history.filter((m) => m.content).map(({ role, content: c }) => ({ role, content: c })) }),
      });
      if (!res.ok || !res.body) throw new Error(`Request failed (${res.status})`);
      const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
      let buf = '';
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += value;
        const lines = buf.split('\n');
        buf = lines.pop()!;
        for (const l of lines.filter(Boolean)) {
          const e = JSON.parse(l) as { type: string; text?: string; name?: string };
          if (e.type === 'text') patch((m) => ({ ...m, content: m.content ? `${m.content}\n\n${e.text}` : e.text! }));
          if (e.type === 'tool') patch((m) => ({ ...m, steps: [...(m.steps ?? []), DOING[e.name!] ?? e.name!] }));
          if (e.type === 'error') patch((m) => ({ ...m, error: e.text }));
        }
      }
    } catch (e) { patch((m) => ({ ...m, error: (e as Error).message })); }
    setBusy(false);
    void qc.invalidateQueries({ queryKey: ['decisions'] });
  };

  return (
    <aside className="chat" aria-label="Assistant">
      <div className="inline head"><h2>Assistant</h2><span className="grow" /><button className="btn icon" aria-label="Close assistant" onClick={onClose}><X size={16} /></button></div>
      <div className="msgs" aria-live="polite">
        {agent && !agent.available ? (
          <div><p><b>The assistant needs a Claude sign-in.</b></p>
            <p className="muted">Set ANTHROPIC_API_KEY, or run <code>ant auth login</code>, on the computer running the engine and restart it.</p>
            <p className="muted">To use a model on your own computer instead, set PETER_AI_URL and PETER_AI_MODEL. Everything else works without an assistant.</p></div>
        ) : msgs.length === 0 && (
          <div><p>Ask about your data, or say what you want the final tables to look like.</p>
            <p className="muted">{agent?.local ? `${agent.name} runs on this computer, so nothing it reads leaves it.` : `Column names, samples and query results it reads are sent to ${agent?.name ?? 'Claude'}.`} Changes are only ever proposed for you to approve.</p>
            {IDEAS.map((i) => <button key={i} className="idea" onClick={() => void send(i)}>{i}</button>)}</div>)}
        {msgs.map((m, i) => (
          <div key={i} className={`msg ${m.role}`}>
            {m.steps?.map((s, j) => <small key={j}>{s}</small>)}
            {m.content && <p>{m.content}</p>}
            {m.error && <p className="warn">{m.error}</p>}
            {busy && i === msgs.length - 1 && <span className="spin" aria-label="Working" />}
          </div>))}
        <div ref={end} />
      </div>
      <form onSubmit={(e) => { e.preventDefault(); void send(text); }}>
        <textarea aria-label="Message" rows={2} value={text} disabled={!agent?.available} placeholder="Ask or instruct" onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); void send(text); } }} />
        <button className="btn primary icon" aria-label="Send" disabled={busy || !text.trim() || !agent?.available}><ArrowUp size={16} /></button>
      </form>
    </aside>
  );
}
