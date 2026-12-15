import { Fragment, useCallback, useEffect, useState } from 'react';
import { Activity } from './Activity';
import { FAILED, get, Requirements, runStateOf } from './api';
import { Overview } from './Overview';
import { Logs, Models, ReqDrawer, RequirementsPage, SetupPage } from './Pages';
import { useSnapshot, useToasts } from './state';
import { TopBar } from './TopBar';
import { duration, useInterval } from './util';
import { TaskDrawer, WorkOrders } from './WorkOrders';

const TABS = [
  { id: 'overview', label: 'Overview' },
  { id: 'work', label: 'Work orders' },
  { id: 'activity', label: 'Activity' },
  { id: 'models', label: 'Models' },
  { id: 'reqs', label: 'Requirements' },
  { id: 'logs', label: 'Logs' },
  { id: 'setup', label: 'Setup' },
] as const;
type Tab = (typeof TABS)[number]['id'];
const tabFromHash = (): Tab => { const h = location.hash.slice(1); return (TABS.find(t => t.id === h)?.id || 'overview') as Tab; };

export function App() {
  const { snap, conn, lastOk } = useSnapshot();
  const { toasts, dismiss } = useToasts();
  const [tab, setTab] = useState<Tab>(tabFromHash);
  const [taskId, setTaskId] = useState<string | null>(null);
  const [reqId, setReqId] = useState<string | null>(null);
  const [reqs, setReqs] = useState<Requirements | null>(null);
  const [help, setHelp] = useState(false);

  const go = useCallback((t: string) => { location.hash = t; }, []);
  useEffect(() => { const f = () => setTab(tabFromHash()); window.addEventListener('hashchange', f); return () => window.removeEventListener('hashchange', f); }, []);
  useInterval(() => { get<Requirements>('/api/requirements').then(setReqs).catch(() => {}); }, 15000);

  const openTask = useCallback((id: string) => { setReqId(null); setTaskId(id); }, []);
  const openReq = useCallback((id: string) => { setTaskId(null); setReqId(id); }, []);

  // keyboard: 1–7 switch tabs, ? shows shortcuts. Never while typing.
  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      const el = e.target as HTMLElement;
      if (e.metaKey || e.ctrlKey || e.altKey || /INPUT|TEXTAREA|SELECT/.test(el.tagName) || el.isContentEditable || document.querySelector('dialog[open]')) return;
      const n = Number(e.key);
      if (n >= 1 && n <= TABS.length) { go(TABS[n - 1].id); e.preventDefault(); }
      else if (e.key === '?') setHelp(h => !h);
    };
    document.addEventListener('keydown', key);
    return () => document.removeEventListener('keydown', key);
  }, [go]);

  // the browser tab tells you the state at a glance
  useEffect(() => {
    if (!snap) { document.title = 'Proofline factory floor'; return; }
    const st = runStateOf(snap), failed = snap.tasks.filter(t => FAILED.includes(t.status)).length;
    const mark = snap.human.pending ? '❓ ' : st === 'stalled' ? '⚠ ' : failed ? '✗ ' : st === 'running' ? '● ' : '';
    const left = snap.seconds_left != null && snap.seconds_left > 0 && (st === 'running' || st === 'stalled') ? ` · ${duration(snap.seconds_left)}` : '';
    document.title = `${mark}Proofline · ${st}${left}`;
  }, [snap]);

  const failed = snap ? snap.tasks.filter(t => FAILED.includes(t.status)).length : 0;
  const badge = (id: Tab) => {
    if (!snap) return null;
    if (id === 'overview' && (snap.human.pending || failed)) return <span className="tab-dot" aria-label="needs attention" />;
    if (id === 'work' && failed) return <span className="tab-n t-bad">{failed}</span>;
    return null;
  };

  return (
    <div className="app">
      <TopBar snap={snap} conn={conn} lastOk={lastOk} />
      <nav className="tabs" aria-label="Sections">
        {TABS.map((t, i) => (
          <a key={t.id} href={'#' + t.id} className={tab === t.id ? 'on' : ''} aria-current={tab === t.id ? 'page' : undefined} title={`${t.label} (${i + 1})`}>
            {t.label}{badge(t.id)}
          </a>
        ))}
        <span className="spacer" />
        <button className="icon-btn" onClick={() => setHelp(true)} aria-label="Keyboard shortcuts" title="Keyboard shortcuts (?)">?</button>
      </nav>

      <main className="content">
        {!snap ? (
          <div className="boot">{conn === 'lost' ? <>Can’t reach the Proofline UI server. Is <code>proofline ui</code> running?</> : 'Connecting to the factory…'}</div>
        ) : (
          <>
            {tab === 'overview' && <Overview snap={snap} openTask={openTask} go={go} />}
            {tab === 'work' && <WorkOrders snap={snap} reqs={reqs} openTask={openTask} openReq={openReq} />}
            {tab === 'activity' && <Activity snap={snap} />}
            {tab === 'models' && <Models snap={snap} />}
            {tab === 'reqs' && <RequirementsPage reqs={reqs} snap={snap} openReq={openReq} />}
            {tab === 'logs' && <Logs />}
            {tab === 'setup' && <SetupPage snap={snap} />}
            <TaskDrawer id={taskId} snap={snap} onClose={() => setTaskId(null)} openReq={openReq} />
            <ReqDrawer id={reqId} reqs={reqs} snap={snap} onClose={() => setReqId(null)} openTask={openTask} />
          </>
        )}
      </main>

      <div className="toasts" aria-live="polite">
        {toasts.map(t => <div key={t.id} className={`toast t-${t.kind}`} role={t.kind === 'err' ? 'alert' : 'status'}><span>{t.text}</span><button onClick={() => dismiss(t.id)} aria-label="Dismiss">✕</button></div>)}
      </div>

      {help && (
        <div className="drawer-wrap center" onMouseDown={e => { if (e.target === e.currentTarget) setHelp(false); }} onKeyDown={e => { if (e.key === 'Escape') setHelp(false); }}>
          <div className="help" role="dialog" aria-label="Keyboard shortcuts" tabIndex={-1} ref={el => el?.focus()}>
            <h3>Keyboard shortcuts</h3>
            <dl>{TABS.map((t, i) => <Fragment key={t.id}><dt><kbd>{i + 1}</kbd></dt><dd>{t.label}</dd></Fragment>)}<dt><kbd>Esc</kbd></dt><dd>Close a panel</dd><dt><kbd>⌘ ↵</kbd></dt><dd>Send an answer</dd><dt><kbd>?</kbd></dt><dd>This help</dd></dl>
          </div>
        </div>
      )}
    </div>
  );
}
