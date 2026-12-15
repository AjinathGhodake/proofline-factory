import { useEffect, useRef, useState } from 'react';
import { FAILED, REJECTED, runStateOf, SHIPPED, Snapshot, Worker } from './api';
import { useControls } from './controls';
import { FactoryFloor } from './FactoryFloor';
import { FeedList } from './Activity';
import { useAction } from './state';
import { Badge, Btn, Dot, Panel, toneOf } from './ui';
import { ago, clip, clock, fmt, short, store, useStored } from './util';

// The order work moves through the factory; the support crew runs beside it.
const LINE = ['spec', 'planner', 'test_writer', 'coder', 'inspector', 'browser'];
const SUPPORT = ['dispatcher', 'supervisor', 'reporter'];

export function Overview({ snap, openTask, go }: { snap: Snapshot; openTask: (id: string) => void; go: (tab: string) => void }) {
  const [floorOpen, setFloorOpen] = useStored('floor-open', true);
  return (
    <div className="grid-ov">
      <Attention snap={snap} openTask={openTask} go={go} />
      <Panel title="Pipeline" className="span2" actions={<span className="muted small">work moves left to right</span>}>
        <Pipeline workers={snap.workers} />
      </Panel>
      <Panel title="Factory floor" className="span2 floor-panel"
        actions={<Btn small variant="ghost" onClick={() => setFloorOpen(!floorOpen)}>{floorOpen ? 'Hide' : 'Show'}</Btn>}>
        {floorOpen && <FactoryFloor workers={snap.workers} tasks={snap.tasks} onOpen={openTask} />}
      </Panel>
      <NowThinking snap={snap} />
      <Panel title="Latest on the floor" actions={<Btn small variant="ghost" onClick={() => go('activity')}>All activity →</Btn>}>
        <FeedList items={snap.feed.slice(0, 12)} />
      </Panel>
    </div>
  );
}

function Attention({ snap, openTask, go }: { snap: Snapshot; openTask: (id: string) => void; go: (tab: string) => void }) {
  const ctl = useControls(snap);
  const state = runStateOf(snap);
  const failed = snap.tasks.filter(t => FAILED.includes(t.status));
  const left = snap.tasks.filter(t => !SHIPPED.includes(t.status) && !REJECTED.includes(t.status)).length;
  const held = snap.models.filter(m => ['rate_limited', 'breaker', 'key_rejected'].includes(m.state));
  const items: JSX.Element[] = [];
  const [repliesSeen, setRepliesSeen] = useStored('replies-seen', 0);

  if (snap.human.pending) items.push(<Question key="q" snap={snap} />);
  if (snap.replies.some(r => (r.ts || 0) > repliesSeen)) items.push(<Replies key="replies" snap={snap} seen={repliesSeen} onSeen={setRepliesSeen} />);
  if (state === 'stalled') items.push(
    <div key="stall" className="att t-warn">
      <Dot tone="warn" pulse />
      <div className="att-b"><b>The run looks stuck.</b> run.sh is alive but its last heartbeat was {ago(snap.heartbeat_age)}. The Supervisor restarts a stuck run; if it doesn't, check the console log.</div>
      <div className="att-a"><Btn small onClick={() => go('logs')}>Open console log</Btn><Btn small variant="danger" onClick={ctl.stop}>Stop</Btn></div>
    </div>);
  if (state === 'stopped' && left > 0 && (snap.seconds_left ?? 1) > 0) items.push(
    <div key="stopped" className="att t-info">
      <Dot tone="info" />
      <div className="att-b"><b>The factory is stopped</b> with {left} task{left > 1 ? 's' : ''} still to do{snap.phase !== 'idle' ? ` (it stopped in the ${snap.phase} phase)` : ''}.</div>
      <div className="att-a"><Btn small variant="primary" onClick={ctl.start} busy={ctl.pending === '/api/start'}>▶ Resume</Btn></div>
    </div>);
  if (snap.seconds_left != null && snap.seconds_left > 0 && snap.seconds_left < 900 && (state === 'running' || state === 'stalled')) items.push(
    <div key="freeze" className="att t-warn"><Dot tone="warn" /><div className="att-b"><b>Code freeze in {Math.ceil(snap.seconds_left / 60)} min</b> at {clock(snap.hard_stop!)}. {left} task{left === 1 ? '' : 's'} not shipped yet.</div></div>);
  if (failed.length) items.push(
    <div key="failed" className="att t-bad col">
      <div className="att-row">
        <Dot tone="bad" />
        <div className="att-b"><b>{failed.length} task{failed.length > 1 ? 's' : ''} failed</b> after all their tries.</div>
        <div className="att-a"><Btn small onClick={() => ctl.retry()} disabled={ctl.stopping} busy={ctl.pending === '/api/retry'}>⟲ Retry all</Btn></div>
      </div>
      <ul className="att-list">
        {failed.map(t => (
          <li key={t.id}>
            <button className="att-task" onClick={() => openTask(t.id)}>
              <span className="tid num">{t.id}</span>
              <span className="att-tt">{t.title}</span>
              <span className="att-why">{clip(lastNote(t.notes), 160) || 'no note saved'}</span>
            </button>
            <Btn small variant="ghost" onClick={() => ctl.retry(t.id)} disabled={ctl.stopping}>Retry</Btn>
          </li>
        ))}
      </ul>
    </div>);
  if (held.length) items.push(
    <div key="held" className="att t-warn">
      <Dot tone="warn" />
      <div className="att-b"><b>{held.length} model{held.length > 1 ? 's' : ''} on hold:</b> {held.map(m => `${short(m.model)} (${m.state.replace('_', ' ')}${m.until ? ' till ' + clock(m.until) : ''})`).join(', ')}.</div>
      <div className="att-a"><Btn small variant="ghost" onClick={() => go('models')}>Models →</Btn></div>
    </div>);

  return (
    <Panel title={<>Needs attention {items.length > 0 && <span className="count">{items.length}</span>}</>} className="span2 attention">
      {items.length ? <div className="att-stack">{items}</div> : <div className="allclear"><Dot tone="ok" /> All clear. Nothing is waiting on you.</div>}
    </Panel>
  );
}

function lastNote(notes?: string[]) {
  const n = (notes || []).slice(-1)[0] || '';
  return n.replace(/^PREVIOUS ATTEMPT FAILED:?\s*/i, '').replace(/\s+/g, ' ').trim();
}

function Question({ snap }: { snap: Snapshot }) {
  const { run, pending } = useAction();
  const [text, setText] = useState(() => store.get('draft:ask-a', ''));
  useEffect(() => { store.set('draft:ask-a', text); }, [text]);
  const send = async () => {
    const r = await run('/api/answer', { text }, 'Answer sent to the factory');
    if (r.ok) { setText(''); store.del('draft:ask-a'); }
  };
  return (
    <div className="att t-accent col question">
      <div className="att-row"><Dot tone="warn" pulse /><div className="att-b"><b>The factory has a question for you.</b> It carries on with its own assumptions if nobody answers in time.</div></div>
      <ul className="q-list">{(snap.human.question || []).map((q, i) => <li key={i}>{q}</li>)}</ul>
      <textarea value={text} onChange={e => setText(e.target.value)} placeholder="Your answer (logged as a human intervention)" rows={3}
        onKeyDown={e => { if ((e.metaKey || e.ctrlKey) && e.key === 'Enter' && text.trim()) send(); }} aria-label="Your answer" />
      <div className="att-row end"><span className="muted small">⌘↵ to send</span><Btn variant="primary" small onClick={send} disabled={!text.trim()} busy={pending === '/api/answer'}>Send answer</Btn></div>
    </div>
  );
}

// Replies to messages people sent (answers to questions, commands it could not apply), until someone has read them.
function Replies({ snap, seen, onSeen }: { snap: Snapshot; seen: number; onSeen: (ts: number) => void }) {
  const fresh = snap.replies.filter(r => (r.ts || 0) > seen);
  return (
    <div className="att t-info col replies">
      <div className="att-row">
        <Dot tone="info" />
        <div className="att-b"><b>The factory replied to {fresh.length === 1 ? 'a message' : `${fresh.length} messages`}.</b></div>
        <div className="att-a"><Btn small variant="ghost" onClick={() => onSeen(Math.max(...fresh.map(r => r.ts || 0)))}>Mark as read</Btn></div>
      </div>
      <ul className="q-list">{fresh.map((r, i) => <li key={i}>{r.ts ? <span className="muted small">{clock(r.ts)} · </span> : null}<span className="reply-t">{r.text}</span></li>)}</ul>
    </div>
  );
}

function Pipeline({ workers }: { workers: Worker[] }) {
  const by = Object.fromEntries(workers.map(w => [w.id, w]));
  const card = (w?: Worker) => w && (
    <div key={w.id} className={`crew s-${w.status}`}>
      <div className="crew-h"><Dot tone={w.status === 'idle' ? 'mute' : toneOf(w.status === 'working' ? 'ok' : w.status)} pulse={w.status === 'working'} /><b>{w.name}</b><Badge status={w.status} /></div>
      <div className="crew-st muted">{w.station}</div>
      <div className="crew-d">{w.doing || (w.status === 'idle' ? 'standing by' : '')}</div>
      <div className="crew-m num muted">{fmt(w.tokens)} tok · {w.calls} calls</div>
    </div>
  );
  return (
    <>
      <div className="line">{LINE.map(id => card(by[id]))}</div>
      <div className="support"><span className="muted small">Support</span>{SUPPORT.map(id => card(by[id]))}</div>
    </>
  );
}

function NowThinking({ snap }: { snap: Snapshot }) {
  const live = snap.live;
  const ref = useRef<HTMLPreElement>(null);
  useEffect(() => { if (ref.current) ref.current.scrollTop = ref.current.scrollHeight; }, [live?.tail]);
  return (
    <Panel title="Now thinking" className={live ? 'thinking on' : 'thinking'}>
      {live ? (
        <>
          <div className="think-h"><Dot tone="ok" pulse /><b>{live.tag}</b><span className="muted">{short(live.model)} · {Math.max(0, Math.round(snap.now - live.started))} s · {fmt(live.est_tokens)} tokens</span></div>
          <pre ref={ref} className="think-t">{live.tail || '…'}</pre>
        </>
      ) : <div className="empty small">Nobody is waiting on a model right now.</div>}
    </Panel>
  );
}
