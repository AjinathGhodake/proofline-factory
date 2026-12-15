import { useEffect, useMemo, useState } from 'react';
import { Call, FeedItem, get, Snapshot, Transcript } from './api';
import { Badge, Drawer, Empty, Panel, Seg } from './ui';
import { clock, clockS, fmt, short, store, useStored } from './util';

const BAD = /failed|rejected|reverted|breaker|error|rate_limited|blocked/;
const GOOD = /green|passed|push|done/;
const toneOfKind = (k: string) => (BAD.test(k) ? 'bad' : GOOD.test(k) ? 'good' : '');

export function FeedList({ items }: { items: FeedItem[] }) {
  if (!items.length) return <Empty>Nothing has happened yet.</Empty>;
  return (
    <ol className="feed">
      {items.map((f, i) => (
        <li key={`${f.ts}-${i}`} className={toneOfKind(f.kind)}>
          <time className="num">{f.ts ? clock(f.ts) : ''}</time>
          <span>{f.text}</span>
        </li>
      ))}
    </ol>
  );
}

type View = 'feed' | 'calls';
type Sev = 'all' | 'problems' | 'progress';

export function Activity({ snap }: { snap: Snapshot }) {
  const [view, setView] = useStored<View>('activity-view', 'feed');
  const [sev, setSev] = useState<Sev>('all');
  const [q, setQ] = useState('');
  const [who, setWho] = useState('');
  const [tr, setTr] = useState<string | null>(() => store.get('transcript', null));
  const names = useMemo(() => Object.fromEntries(snap.workers.map(w => [w.id, w.name])), [snap.workers]);
  const needle = q.trim().toLowerCase();

  const feed = useMemo(() => snap.feed.filter(f =>
    (sev === 'all' || (sev === 'problems' ? BAD.test(f.kind) : GOOD.test(f.kind))) &&
    (!needle || f.text.toLowerCase().includes(needle) || f.kind.toLowerCase().includes(needle)) &&
    (!who || f.text.toLowerCase().includes((names[who] || who).toLowerCase()))), [snap.feed, sev, needle, who, names]);

  const calls = useMemo(() => snap.calls.filter(c =>
    (sev === 'all' || (sev === 'problems' ? c.result === 'failed' : c.result !== 'failed')) &&
    (!who || c.worker === who) &&
    (!needle || `${c.tag} ${c.model} ${c.error || ''}`.toLowerCase().includes(needle))), [snap.calls, sev, who, needle]);

  const openTr = (name: string) => { setTr(name); store.set('transcript', name); };
  const closeTr = () => { setTr(null); store.del('transcript'); };

  return (
    <>
      <Panel title="Activity" actions={<Seg label="View" value={view} onChange={setView} options={[{ value: 'feed', label: `Floor log (${snap.feed.length})` }, { value: 'calls', label: `AI calls (${snap.calls.length})` }]} />}>
        <div className="toolbar">
          <input type="search" placeholder={view === 'feed' ? 'Search the log, e.g. T28' : 'Search tag, model or error'} value={q} onChange={e => setQ(e.target.value)} aria-label="Search" />
          <select value={who} onChange={e => setWho(e.target.value)} aria-label="Worker">
            <option value="">Everyone</option>
            {snap.workers.map(w => <option key={w.id} value={w.id}>{w.name}</option>)}
          </select>
          <Seg label="Show" value={sev} onChange={setSev} options={[{ value: 'all', label: 'All' }, { value: 'problems', label: 'Problems' }, { value: 'progress', label: view === 'feed' ? 'Progress' : 'OK' }]} />
        </div>
        {view === 'feed' ? <FeedList items={feed} /> : <CallTable calls={calls} names={names} selected={tr} onOpen={openTr} />}
      </Panel>
      <TranscriptDrawer name={tr} onClose={closeTr} />
    </>
  );
}

function CallTable({ calls, names, selected, onOpen }: { calls: Call[]; names: Record<string, string>; selected: string | null; onOpen: (n: string) => void }) {
  if (!calls.length) return <Empty>No model calls match.</Empty>;
  return (
    <div className="table-wrap">
      <table className="tbl">
        <thead><tr><th>Time</th><th>Who</th><th>Model</th><th className="r">In / out</th><th className="r">Took</th><th className="r">tok/s</th><th>Result</th></tr></thead>
        <tbody>
          {calls.map((c, i) => (
            <tr key={`${c.ts}-${c.tag}-${i}`} className={`${c.transcript ? 'click' : ''}${c.transcript && c.transcript === selected ? ' sel' : ''}`}
                tabIndex={c.transcript ? 0 : undefined} onClick={() => c.transcript && onOpen(c.transcript)}
                onKeyDown={e => { if (e.key === 'Enter' && c.transcript) onOpen(c.transcript); }} title={c.transcript ? 'Show prompt and reply' : undefined}>
              <td className="num nowrap">{c.ts ? clockS(c.ts) : ''}</td>
              <td><b>{names[c.worker || ''] || c.worker}</b> <span className="muted">· {c.tag}</span></td>
              <td className="nowrap">{short(c.model)}</td>
              <td className="num r nowrap">{fmt(c.in)} / {fmt(c.out)}</td>
              <td className="num r">{c.latency ? c.latency.toFixed(1) + ' s' : '–'}</td>
              <td className="num r">{c.tok_s || '–'}</td>
              <td>{c.result === 'failed'
                ? <Badge status="failed">failed{c.error ? ': ' + c.error.slice(0, 48) : ''}</Badge>
                : <Badge status={c.result === 'cached' ? 'cached' : 'ok'}>{c.result}{(c.attempt || 1) > 1 ? ` (try ${c.attempt})` : ''}</Badge>}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function TranscriptDrawer({ name, onClose }: { name: string | null; onClose: () => void }) {
  const [d, setD] = useState<Transcript | null>(null);
  const [err, setErr] = useState('');
  useEffect(() => {
    if (!name) return;
    setD(null); setErr('');
    get<Transcript>('/api/transcript?name=' + encodeURIComponent(name)).then(setD).catch(e => setErr(e.message));
  }, [name]);
  const label = (r: string) => (r === 'system' ? 'System prompt' : r === 'user' ? 'Prompt' : r);
  return (
    <Drawer open={!!name} onClose={onClose} wide title={d ? d.tag : 'Model call'} meta={<span className="muted">{d ? short(d.model) + ' · ' : ''}{name}</span>}>
      {err && <p className="bad-text">{err}</p>}
      {!d && !err && <p className="muted">Loading…</p>}
      {d && (
        <div className="tr-parts">
          {d.messages.map((m, i) => (
            <details key={i}><summary>{label(m.role)} <span className="muted">· {fmt(m.content.length)} characters</span></summary><pre className="code">{m.content}</pre></details>
          ))}
          <details open><summary>Reply <span className="muted">· {fmt(d.reply.length)} characters</span></summary><pre className="code">{d.reply}</pre></details>
        </div>
      )}
    </Drawer>
  );
}
