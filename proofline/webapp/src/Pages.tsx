import { useEffect, useRef, useState } from 'react';
import { get, LogText, Requirements, Snapshot } from './api';
import { useControls } from './controls';
import { useAction } from './state';
import { Badge, Btn, Drawer, Empty, Panel } from './ui';
import { clock, clockS, compact, fmt, short, store, twelve, useInterval, useStored } from './util';

// ---------- Models ----------
export function Models({ snap }: { snap: Snapshot }) {
  const maxTok = Math.max(1, ...snap.models.map(m => m.in_tokens + m.out_tokens));
  return (
    <Panel title="Models" actions={<span className="muted small">in fallback order</span>}>
      {!snap.models.length ? <Empty>No models configured.</Empty> : (
        <div className="table-wrap">
          <table className="tbl">
            <thead><tr><th>Model</th><th>State</th><th className="r">Calls</th><th className="r">Failed</th><th>Tokens</th><th className="r">Avg latency</th><th className="r">Speed</th></tr></thead>
            <tbody>
              {snap.models.map(m => {
                const tok = m.in_tokens + m.out_tokens;
                return (
                  <tr key={m.model}>
                    <td title={m.model}><b>{short(m.model)}</b></td>
                    <td><Badge status={m.state}>{m.state.replace('_', ' ')}{m.until ? ' till ' + clock(m.until) : ''}</Badge></td>
                    <td className="num r">{m.calls}</td>
                    <td className={`num r${m.failed ? ' bad-text' : ''}`}>{m.failed}</td>
                    <td className="bar-cell"><div className="mini-bar"><i style={{ width: `${(tok / maxTok) * 100}%` }} /></div><span className="num">{compact(tok)}</span></td>
                    <td className="num r">{m.avg_latency ? m.avg_latency + ' s' : '–'}</td>
                    <td className="num r">{m.tok_per_s ? m.tok_per_s + ' tok/s' : '–'}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </Panel>
  );
}

// ---------- Requirements ----------
export function RequirementsPage({ reqs, snap, openReq }: { reqs: Requirements | null; snap: Snapshot; openReq: (id: string) => void }) {
  if (!reqs) return <Panel title="Requirements"><p className="muted">Loading…</p></Panel>;
  return (
    <Panel title="Requirements" actions={<span className="muted small">{reqs.version ? `version ${reqs.version} · ${reqs.sections.length} requirements` : 'not written yet: the Spec Writer creates it first'}</span>}>
      {reqs.brief && <details className="brief"><summary>Problem statement as given</summary><pre className="prose">{reqs.brief}</pre></details>}
      {reqs.sections.length ? (
        <div className="reqs">
          {reqs.sections.map(s => {
            const cover = snap.tasks.filter(t => (t.req_ids || []).includes(s.id));
            const done = cover.filter(t => t.status === 'passed' || t.status === 'already-satisfied').length;
            return (
              <button key={s.id} className="req" onClick={() => openReq(s.id)}>
                <span className="req-id">{s.id}</span>
                <span className="req-t">{s.text}</span>
                <span className="req-c muted small num">{cover.length ? `${done}/${cover.length} tasks shipped` : 'no task yet'}</span>
              </button>
            );
          })}
        </div>
      ) : reqs.text ? <pre className="prose">{reqs.text}</pre> : <Empty>No requirements yet.</Empty>}
    </Panel>
  );
}

export function ReqDrawer({ id, reqs, snap, onClose, openTask }: { id: string | null; reqs: Requirements | null; snap: Snapshot; onClose: () => void; openTask: (id: string) => void }) {
  if (!id) return null;
  const r = reqs?.sections.find(s => s.id === id);
  const cover = snap.tasks.filter(t => (t.req_ids || []).includes(id));
  return (
    <Drawer open onClose={onClose} title={id} meta={!r && <span className="muted">not in the current requirements</span>}>
      <pre className="prose">{r ? r.text : 'The latest requirements version does not contain this id.'}</pre>
      <h4>{cover.length ? `Covered by ${cover.length} task${cover.length > 1 ? 's' : ''}` : 'No task covers it yet'}</h4>
      <div className="wo-list">
        {cover.map(t => (
          <button key={t.id} className={`wo s-${t.status}`} onClick={() => openTask(t.id)}>
            <span className="tid num">{t.id}</span><span className="wo-t">{t.title}</span><span className="wo-m"><Badge status={t.status} /></span>
          </button>
        ))}
      </div>
    </Drawer>
  );
}

// ---------- Logs ----------
export function Logs() {
  const [names, setNames] = useState<{ name: string; label: string }[]>([]);
  const [name, setName] = useStored('log-name', 'console');
  const [follow, setFollow] = useStored('log-follow', true);
  const [log, setLog] = useState<LogText | null>(null);
  const [err, setErr] = useState('');
  const [at, setAt] = useState(0);
  const [q, setQ] = useState('');
  const box = useRef<HTMLPreElement>(null);
  const busy = useRef(false);

  useEffect(() => { get<{ names: { name: string; label: string }[] }>('/api/logs').then(d => setNames(d.names || [])).catch(e => setErr(e.message)); }, []);
  const load = async () => {
    if (busy.current || !name) return;
    busy.current = true;
    try { setLog(await get<LogText>('/api/logs?name=' + encodeURIComponent(name))); setErr(''); setAt(Date.now() / 1000); }
    catch (e) { setErr(e instanceof Error ? e.message : 'server not reachable'); }
    finally { busy.current = false; }
  };
  useInterval(load, 3000);
  useEffect(() => { setLog(null); load(); /* eslint-disable-next-line */ }, [name]);
  useEffect(() => { const b = box.current; if (b && follow) b.scrollTop = b.scrollHeight; }, [log, follow]);

  const lines = (log?.text || '').split('\n');
  const shown = q.trim() ? lines.filter(l => l.toLowerCase().includes(q.trim().toLowerCase())) : lines;

  return (
    <Panel title="Logs" actions={<span className="muted small">{err ? <span className="bad-text">{err}</span> : at ? 'updated ' + clockS(at) : ''}</span>}>
      <div className="toolbar">
        <select value={name} onChange={e => { setName(e.target.value); setFollow(true); }} aria-label="Which log">
          {names.map(n => <option key={n.name} value={n.name}>{n.label}</option>)}
        </select>
        <input type="search" placeholder="Filter lines" value={q} onChange={e => setQ(e.target.value)} aria-label="Filter lines" />
        <label className="chk"><input type="checkbox" checked={follow} onChange={e => setFollow(e.target.checked)} /> Follow the end</label>
        <Btn small onClick={load}>Refresh</Btn>
      </div>
      <pre ref={box} className="logbox" tabIndex={0}
        onScroll={e => { const b = e.currentTarget; const atEnd = b.scrollTop + b.clientHeight >= b.scrollHeight - 30; if (!atEnd && follow) setFollow(false); }}>
        {log?.missing ? 'Nothing written yet.' : (log?.truncated ? '[… earlier lines cut, showing the last 200 KB …]\n' : '') + shown.join('\n')}
      </pre>
    </Panel>
  );
}

// ---------- Messages people sent: how each was read, what was done, any reply ----------
function Messages({ snap }: { snap: Snapshot }) {
  if (!snap.messages.length) return null;
  return (
    <ul className="msg-list" aria-label="Messages sent">
      {snap.messages.map(m => (
        <li key={m.key}>
          <div className="msg-t">{m.text}</div>
          <div className="msg-r">
            {m.at ? <span className="muted">{clock(m.at)} · </span> : null}
            <b>{m.read_as || 'Reading it…'}</b>
          </div>
          <div className="msg-r muted">{m.outcome ? 'Done: ' + m.outcome : m.read_as ? 'Waiting: applied when the current task ends' : ''}</div>
          {m.reply && <div className="msg-r reply-t">{m.reply}</div>}
        </li>
      ))}
    </ul>
  );
}

// ---------- Setup ----------
const FIELDS = ['f-brief', 'f-repo', 'f-stop', 'f-floor'] as const;

export function SetupPage({ snap }: { snap: Snapshot }) {
  const c = snap.control;
  const { run, pending } = useAction();
  const ctl = useControls(snap);
  const su = c?.setup;
  const init = useRef(false);
  const [f, setF] = useState<Record<string, string>>({ 'f-brief': '', 'f-repo': '', 'f-stop': '', 'f-floor': '' });
  const [token, setToken] = useState('');
  const [story, setStory] = useState(() => store.get('draft:f-story', ''));
  const [dirty, setDirty] = useState(false);

  useEffect(() => {  // fill once from the server, then restore any unsaved drafts; never overwrite typing
    if (init.current || !su) return;
    init.current = true;
    const base: Record<string, string> = {
      'f-brief': su.brief || '', 'f-repo': su.gh_repo || '', 'f-floor': su.floor_url || '',
      'f-stop': /^\d{1,2}:\d\d$/.test(su.hard_stop || '') ? (su.hard_stop as string).padStart(5, '0') : '',
    };
    let unsaved = false;
    for (const k of FIELDS) { const v = store.get<string | null>('draft:' + k, null); if (v != null && v !== base[k]) { base[k] = v; unsaved = true; } }
    setF(base); setDirty(unsaved);
  }, [su]);

  if (!c || !su) return <Panel title="Setup"><Empty>This view is read-only: start the UI with a config file to set the job up here.</Empty></Panel>;

  const set = (k: string, v: string) => { setF(p => ({ ...p, [k]: v })); store.set('draft:' + k, v); setDirty(true); };
  const save = async () => {
    const r = await run('/api/setup', { brief: f['f-brief'], gh_repo: f['f-repo'].trim(), hard_stop: f['f-stop'], floor_url: f['f-floor'].trim(), floor_token: token }, 'Setup saved');
    if (r.ok) { FIELDS.forEach(k => store.del('draft:' + k)); setToken(''); setDirty(false); }
  };
  const clone = async () => { if ((await run('/api/setup', { gh_repo: f['f-repo'].trim() }, 'Repo saved')).ok) run('/api/clone', {}); };
  const addStory = async () => { if ((await run('/api/story', { text: story }, 'Sent: the factory reads it in a few seconds')).ok) { setStory(''); store.del('draft:f-story'); } };
  const steps = [
    { done: su.brief_chars > 0, label: 'Problem statement', sub: su.brief_chars ? `${fmt(su.brief_chars)} characters saved` : 'not saved yet' },
    { done: !!su.gh_repo, label: 'Repository', sub: su.gh_repo || 'not set' },
    { done: su.cloned, label: 'Cloned', sub: su.cloned ? su.repo_path : 'not cloned yet' },
    { done: !!su.hard_stop, label: 'Code freeze', sub: twelve(su.hard_stop) },
  ];

  return (
    <div className="grid-setup">
      <Panel title="The job" className="span2" actions={dirty && <span className="warn-text small">Unsaved changes</span>}>
        <ol className="checklist">{steps.map(s => <li key={s.label} className={s.done ? 'done' : ''}><span className="ck" aria-hidden>{s.done ? '✓' : ''}</span><b>{s.label}</b><span className="muted small">{s.sub}</span></li>)}</ol>
        <label htmlFor="f-brief">Problem statement <span className="muted">paste it exactly as given</span></label>
        <textarea id="f-brief" rows={10} value={f['f-brief']} onChange={e => set('f-brief', e.target.value)} placeholder="Paste the problem statement here" />
        <div className="form-row">
          <div><label htmlFor="f-repo">Repository (owner/name)</label><input id="f-repo" value={f['f-repo']} onChange={e => set('f-repo', e.target.value)} placeholder="org/repo" autoComplete="off" spellCheck={false} /></div>
          <div><label htmlFor="f-stop">Code freeze time</label><input id="f-stop" type="time" value={f['f-stop']} onChange={e => set('f-stop', e.target.value)} disabled={c.running} title={c.running ? 'Fixed once the run has started; stop the run to change it' : ''} /></div>
        </div>
        <div className="form-row">
          <div><label htmlFor="f-floor">Scoreboard URL <span className="muted">optional</span></label><input id="f-floor" value={f['f-floor']} onChange={e => set('f-floor', e.target.value)} placeholder="http://SERVER:8787/v1/events" autoComplete="off" spellCheck={false} /></div>
          <div><label htmlFor="f-token">Scoreboard team token <span className="muted">{su.floor_token_set ? '(saved ✓)' : '(not saved)'}</span></label><input id="f-token" type="password" value={token} onChange={e => setToken(e.target.value)} placeholder="ft_… (saved to a private file, never shown again)" autoComplete="off" /></div>
        </div>
        <div className="form-actions">
          <Btn variant="primary" onClick={save} busy={pending === '/api/setup'}>Save setup</Btn>
          <Btn onClick={clone} disabled={su.cloned} busy={pending === '/api/clone'}>{su.cloned ? 'Cloned ✓' : 'Clone repo'}</Btn>
          <span className="spacer" />
          {!c.running && <Btn onClick={ctl.startFresh} disabled={c.stopping}>Start fresh…</Btn>}
          {!c.running && <Btn variant="primary" onClick={ctl.start} disabled={c.stopping} busy={ctl.pending === '/api/start'}>▶ Start factory</Btn>}
        </div>
      </Panel>

      <Panel title="Tell the factory something" actions={<span className="muted small">a new story, a change, an instruction about a task, or a question</span>}>
        <textarea rows={4} value={story} onChange={e => { setStory(e.target.value); store.set('draft:f-story', e.target.value); }} placeholder="As a … I want … so that …  ·  T03: break it into smaller steps  ·  what is R2 for?" aria-label="Message" />
        <div className="form-actions">
          <Btn onClick={addStory} disabled={!c.running || !story.trim()} busy={pending === '/api/story'} title={c.running ? '' : 'Start the factory first'}>Send</Btn>
          {!c.running && <span className="muted small">Start the factory first: a message sent before the start is not picked up.</span>}
        </div>
        <Messages snap={snap} />
      </Panel>

      <Panel title="Run output" actions={<span className="muted small">{c.running ? `running${c.since ? ' since ' + clock(c.since) : ''}` : 'last lines of run.sh'}</span>}>
        <pre className="logbox short">{c.log.length ? c.log.join('\n') : 'No run started from here yet.'}</pre>
      </Panel>
    </div>
  );
}
