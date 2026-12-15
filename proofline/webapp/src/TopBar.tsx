import { useEffect, useRef, useState } from 'react';
import { RunState, runStateOf, SHIPPED, Snapshot } from './api';
import { useControls } from './controls';
import { Conn } from './state';
import { Btn, Dot, Tone } from './ui';
import { ago, clock, compact, duration } from './util';

const RUN: Record<RunState, { label: string; tone: Tone; hint: string }> = {
  running: { label: 'Running', tone: 'ok', hint: 'run.sh is alive and the heartbeat is fresh' },
  stalled: { label: 'Stalled', tone: 'warn', hint: 'run.sh is alive but has not sent a heartbeat for over 3 minutes' },
  stopping: { label: 'Stopping…', tone: 'warn', hint: 'waiting for the run’s processes to exit' },
  stopped: { label: 'Stopped', tone: 'mute', hint: 'no run.sh is running for this config' },
  idle: { label: 'No run yet', tone: 'mute', hint: 'set the job up and start the factory' },
  done: { label: 'Done', tone: 'ok', hint: 'the run finished and wrote its report' },
};

export function TopBar({ snap, conn, lastOk }: { snap: Snapshot | null; conn: Conn; lastOk: number }) {
  const ctl = useControls(snap);
  const [menu, setMenu] = useState(false);
  const menuRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!menu) return;
    const off = (e: MouseEvent) => { if (!menuRef.current?.contains(e.target as Node)) setMenu(false); };
    const esc = (e: KeyboardEvent) => { if (e.key === 'Escape') setMenu(false); };
    document.addEventListener('mousedown', off); document.addEventListener('keydown', esc);
    return () => { document.removeEventListener('mousedown', off); document.removeEventListener('keydown', esc); };
  }, [menu]);

  const state = snap ? runStateOf(snap) : null;
  const rs = state ? RUN[state] : null;
  const t = snap?.totals;
  const shipped = snap ? snap.tasks.filter(x => SHIPPED.includes(x.status)).length : 0;
  const left = snap?.seconds_left;
  const freezeTone: Tone = left == null ? 'mute' : left <= 0 ? 'bad' : left < 900 ? 'warn' : 'info';
  const hb = snap?.heartbeat_age;
  const active = state === 'running' || state === 'stalled';

  return (
    <header className="topbar">
      <div className="topbar-row">
        <div className="brand">
          <svg viewBox="0 0 32 32" width="26" height="26" aria-hidden><rect width="32" height="32" rx="7" fill="var(--steel)" /><path d="M8 22h16M8 16h10M8 10h16" stroke="var(--accent)" strokeWidth="3" strokeLinecap="round" /></svg>
          <span>Proofline</span>
        </div>

        {rs && (
          <div className={`runstate t-${rs.tone}`} title={rs.hint} role="status" aria-live="polite">
            <Dot tone={rs.tone} pulse={state === 'running'} />
            <b>{rs.label}</b>
            {snap && snap.phase !== 'idle' && <span className="muted">· {state === 'running' || state === 'stalled' ? 'phase' : 'last phase'} {snap.phase}</span>}
          </div>
        )}

        {snap?.control && (
          <div className="repo muted" title="GitHub repository the stories come from">{snap.control.setup.gh_repo || 'no repo set'}</div>
        )}

        <div className="spacer" />

        {snap && (
          <div className={`freeze t-${freezeTone}`} title={snap.hard_stop ? `Code freeze at ${clock(snap.hard_stop)}` : 'No freeze time set'}>
            <span className="freeze-l">{left == null ? 'Freeze' : left <= 0 ? 'Frozen' : 'Freeze in'}</span>
            <span className="freeze-v num">{left == null ? '–' : left <= 0 ? clock(snap.hard_stop!) : duration(left)}</span>
          </div>
        )}

        {ctl.hasControl && (
          <div className="actions">
            {active || state === 'stopping'
              ? <Btn variant="danger" onClick={ctl.stop} disabled={ctl.stopping} busy={ctl.pending === '/api/stop'} title="Stop every process of this run">■ Stop</Btn>
              : <Btn variant="primary" onClick={ctl.start} busy={ctl.pending === '/api/start'} title="Start, carrying on from where the run stopped">▶ {snap?.control?.since || state === 'stopped' ? 'Resume' : 'Start'}</Btn>}
            {ctl.failed.length > 0 && (
              <Btn onClick={() => ctl.retry()} disabled={ctl.stopping} busy={ctl.pending === '/api/retry'} title={`Retry ${ctl.failed.join(', ')}`}>⟲ Retry {ctl.failed.length}</Btn>
            )}
            <div className="menu" ref={menuRef}>
              <button className="icon-btn" aria-haspopup="menu" aria-expanded={menu} aria-label="More actions" onClick={() => setMenu(!menu)}>⋯</button>
              {menu && (
                <div className="menu-pop" role="menu">
                  <button role="menuitem" disabled={active || ctl.stopping} onClick={() => { setMenu(false); ctl.startFresh(); }}>Start fresh…<small>move the old run aside</small></button>
                  <button role="menuitem" disabled={ctl.stopping} onClick={() => { setMenu(false); ctl.restart(); }}>Restart fresh…<small>stop, then start from the spec</small></button>
                  <button role="menuitem" disabled={!ctl.failed.length || ctl.stopping} onClick={() => { setMenu(false); ctl.retry(); }}>Retry failed tasks…<small>{ctl.failed.length ? ctl.failed.join(', ') : 'none failed'}</small></button>
                </div>
              )}
            </div>
          </div>
        )}
      </div>

      {snap && t && (
        <div className="kpis">
          <Kpi label="Tasks shipped" value={`${shipped}/${snap.tasks.length}`} bar={snap.tasks.length ? shipped / snap.tasks.length : 0} />
          <Kpi label="Tests" value={snap.tests ? <><span className="ok-text">{snap.tests.passed}</span><span className="muted"> / </span><span className={snap.tests.failed ? 'bad-text' : 'muted'}>{snap.tests.failed}</span></> : '–'} sub={snap.tests ? 'passing / failing' : 'no run yet'} />
          <Kpi label="Tokens" value={compact(t.in_tokens + t.out_tokens + t.live_tokens)} sub={`${compact(t.in_tokens)} in · ${compact(t.out_tokens)} out`} />
          <Kpi label="Model calls" value={String(t.calls)} sub={`${t.failed} failed · ${t.cached} cached`} />
          <Kpi label="Speed" value={t.tok_per_s ? String(t.tok_per_s) : '–'} sub="tokens / s" />
          <Kpi label="Stories" value={String(snap.crs.length)} sub={`${snap.crs.filter(c => c.green).length} shipped`} />
          <Kpi label="Heartbeat" value={hb == null ? '–' : ago(hb)} tone={active && hb != null && hb > 180 ? 'warn' : undefined} sub={`restarts ${snap.restarts}`} />
        </div>
      )}

      {conn === 'lost' && (
        <div className="banner t-bad" role="alert">
          <b>UI server not reachable.</b> Showing data from {lastOk ? ago((Date.now() - lastOk) / 1000) : 'never'}; retrying. Is <code>proofline ui</code> still running?
        </div>
      )}
    </header>
  );
}

function Kpi({ label, value, sub, bar, tone }: { label: string; value: React.ReactNode; sub?: string; bar?: number; tone?: Tone }) {
  return (
    <div className={`kpi${tone ? ' t-' + tone : ''}`}>
      <div className="kpi-l">{label}</div>
      <div className="kpi-v num">{value}</div>
      {sub && <div className="kpi-s">{sub}</div>}
      {bar != null && <div className="kpi-bar"><i style={{ width: `${Math.round(bar * 100)}%` }} /></div>}
    </div>
  );
}
