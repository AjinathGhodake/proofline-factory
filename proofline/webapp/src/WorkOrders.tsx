import { useEffect, useMemo, useState } from 'react';
import { FAILED, get, REJECTED, Requirements, SHIPPED, Snapshot, Task, TaskDetail } from './api';
import { useControls } from './controls';
import { Badge, Btn, Drawer, Empty, Panel, Seg } from './ui';
import { clockS, fmt, useInterval, useStored } from './util';

const GROUPS: { key: string; label: string; test: (t: Task) => boolean }[] = [
  { key: 'failed', label: 'Failed', test: t => FAILED.includes(t.status) },
  { key: 'running', label: 'On the line', test: t => t.status === 'running' || t.status === 'applying' },
  { key: 'pending', label: 'Waiting', test: t => !SHIPPED.includes(t.status) && !REJECTED.includes(t.status) && t.status !== 'running' && t.status !== 'applying' },
  { key: 'shipped', label: 'Shipped', test: t => SHIPPED.includes(t.status) },
  { key: 'stale', label: 'Replaced by a newer story', test: t => t.status === 'stale' },
  { key: 'skipped', label: 'Skipped', test: t => t.status === 'skipped' },
];

type GroupBy = 'status' | 'req';

export function WorkOrders({ snap, reqs, openTask, openReq }: { snap: Snapshot; reqs: Requirements | null; openTask: (id: string) => void; openReq: (id: string) => void }) {
  const [by, setBy] = useStored<GroupBy>('wo-group', 'status');
  const [q, setQ] = useState('');
  const needle = q.trim().toLowerCase();
  const tasks = snap.tasks.filter(t => !needle || `${t.id} ${t.title} ${(t.req_ids || []).join(' ')}`.toLowerCase().includes(needle));

  const groups = useMemo(() => {
    if (by === 'status') return GROUPS.map(g => ({ key: g.key, label: g.label, tasks: tasks.filter(g.test) })).filter(g => g.tasks.length);
    const ids = [...new Set(tasks.flatMap(t => t.req_ids || []))].sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));
    const out = ids.map(r => ({ key: r, label: r, tasks: tasks.filter(t => (t.req_ids || []).includes(r)) }));
    const none = tasks.filter(t => !(t.req_ids || []).length);
    return none.length ? [...out, { key: '-', label: 'No requirement', tasks: none }] : out;
  }, [tasks, by]);
  const reqTitle = (r: string) => (reqs?.sections.find(s => s.id === r)?.text.split('\n')[0] || '').slice(0, 110);

  return (
    <Panel title={`Work orders (${snap.tasks.length})`} actions={
      <div className="toolbar tight">
        <input type="search" placeholder="Find a task or requirement" value={q} onChange={e => setQ(e.target.value)} aria-label="Find a task" />
        <Seg label="Group by" value={by} onChange={setBy} options={[{ value: 'status', label: 'Status' }, { value: 'req', label: 'Requirement' }]} />
      </div>}>
      {!snap.tasks.length && <Empty>No work orders yet: the Planner writes them after the spec.</Empty>}
      {groups.map(g => (
        <div key={g.key} className={`wo-group g-${g.key}`}>
          <h3 className="wo-h">
            {by === 'req' && g.key !== '-' ? <button className="link" onClick={() => openReq(g.key)}>{g.label}</button> : g.label}
            <span className="count">{g.tasks.length}</span>
            {by === 'req' && g.key !== '-' && <span className="muted small wo-rt">{reqTitle(g.key)}</span>}
          </h3>
          <div className="wo-list">
            {g.tasks.map(t => (
              <button key={t.id} className={`wo s-${t.status}`} onClick={() => openTask(t.id)}>
                <span className="tid num">{t.id}</span>
                <span className="wo-t">{t.title}</span>
                <span className="wo-m">
                  {(t.attempts || 0) > 0 && <span className="muted small num" title="tries">{t.attempts}×</span>}
                  <Badge status={t.status} />
                </span>
              </button>
            ))}
          </div>
        </div>
      ))}
    </Panel>
  );
}

export function TaskDrawer({ id, snap, onClose, openReq }: { id: string | null; snap: Snapshot; onClose: () => void; openReq: (r: string) => void }) {
  const ctl = useControls(snap);
  const t = snap.tasks.find(x => x.id === id);
  const [d, setD] = useState<TaskDetail | null>(null);
  const [err, setErr] = useState('');
  useEffect(() => { setD(null); setErr(''); }, [id]);
  useInterval(() => {
    if (!id) return;
    get<TaskDetail>('/api/task?id=' + encodeURIComponent(id)).then(x => { setD(x); setErr(''); }).catch(e => setErr(e.message));
  }, 5000, !!id);

  if (!id) return null;
  const canRetry = !!t && FAILED.includes(t.status);
  const took = t?.started_at && t?.finished_at ? ` (${Math.round(((t.finished_at - t.started_at) / 60) * 10) / 10} min)` : '';
  const list = (a?: string[]) => (a && a.length ? <ul>{a.map((x, i) => <li key={i}><code>{x}</code></li>)}</ul> : '–');

  return (
    <Drawer open onClose={onClose} wide title={t ? <><span className="num tid-lg">{t.id}</span> {t.title}</> : id}
      meta={t && <><Badge status={t.status} />{t.kind && <span className="muted">{t.kind}</span>}<span className="muted">{t.attempts || 0} tries</span></>}
      actions={canRetry && <Btn small onClick={() => ctl.retry(t!.id)} disabled={ctl.stopping} busy={ctl.pending === '/api/retry'}>⟲ Retry this task</Btn>}>
      {!t && <p className="muted">This task is no longer in the run.</p>}
      {t && (
        <>
          {(t.notes || []).length > 0 && (
            <section className={`notes${REJECTED.includes(t.status) ? ' bad' : ''}`}>
              <h4>{REJECTED.includes(t.status) ? 'Why it was rejected' : 'Notes'}</h4>
              {[...(t.notes || [])].reverse().map((n, i) => <pre key={i} className="note">{n}</pre>)}
            </section>
          )}
          <dl className="facts">
            <dt>Requirements</dt><dd>{(t.req_ids || []).length ? t.req_ids.map(r => <button key={r} className="link" onClick={() => openReq(r)}>{r}</button>) : '–'}</dd>
            <dt>Depends on</dt><dd>{(t.deps || []).join(', ') || 'nothing'}</dd>
            <dt>Started</dt><dd>{t.started_at ? clockS(t.started_at) : 'not yet'}</dd>
            <dt>Finished</dt><dd>{t.finished_at ? clockS(t.finished_at) + took : '–'}</dd>
            <dt>Test</dt><dd>{t.test_file ? <code>{t.test_file}</code> : '–'}</dd>
            <dt>Files to change</dt><dd>{list(t.files)}</dd>
            <dt>New files</dt><dd>{list(t.new_files)}</dd>
            <dt>Steps</dt><dd>{t.steps && t.steps.length ? <ol>{t.steps.map((s, i) => <li key={i}>{s}</li>)}</ol> : '–'}</dd>
          </dl>

          <h4>Tests</h4>
          {err && <p className="bad-text">{err}</p>}
          {!d && !err && <p className="muted">Loading code and tests…</p>}
          {d && (
            <>
              {d.tests_overall && <p className="muted small">Whole suite: {d.tests_overall.baseline ?? '–'} passing before the run · {d.tests_overall.now != null ? `${d.tests_overall.now} at the last green checkpoint` : 'no green checkpoint yet'}</p>}
              {d.test_run ? (
                <>
                  <p>Last run {d.test_run.when}: <b>{d.test_run.summary || 'no summary line'}</b></p>
                  {d.test_run.items.length > 0 && <ul className="tests">{d.test_run.items.map((i, k) => <li key={k} className={i.ok ? 'ok' : 'bad'}>{i.ok ? '✓' : '×'} {i.name}</li>)}</ul>}
                  {d.test_run.failures.length > 0 && (
                    <div className="fails">
                      <div className="muted small">Why they failed</div>
                      {d.test_run.failures.map((f, k) => <div key={k} className="fail"><b>× {f.name}</b><pre>{f.error}</pre></div>)}
                    </div>
                  )}
                </>
              ) : <p className="muted">{d.test_file ? 'This test has not been run yet.' : 'No test file for this task.'}</p>}
              {d.test_source && <details><summary>Test file <code>{d.test_file}</code></summary><pre className="code">{d.test_source}</pre></details>}
              <h4>{d.code_kind === 'commit' ? 'Code: the commit' : d.code_kind === 'working tree' ? 'Code: work in progress (not committed)' : 'Code'}</h4>
              {d.code ? <details open><summary>{fmt(d.code.length)} characters</summary><pre className="code diff">{d.code.split('\n').map((ln, i) => <span key={i} className={ln.startsWith('+') && !ln.startsWith('+++') ? 'add' : ln.startsWith('-') && !ln.startsWith('---') ? 'del' : ln.startsWith('@@') ? 'hunk' : ''}>{ln + '\n'}</span>)}</pre></details>
                : <p className="muted">No code for this task: it has no commit (not started, or its change was discarded).</p>}
            </>
          )}
        </>
      )}
    </Drawer>
  );
}
