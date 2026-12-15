import { useCallback } from 'react';
import { FAILED, Snapshot } from './api';
import { useConfirm } from './confirm';
import { useAction } from './state';
import { clock } from './util';

/** The factory's actions, each with the confirmation it needs. Same rules as the server's (ui.py Control). */
export function useControls(snap: Snapshot | null) {
  const { run, pending } = useAction();
  const confirm = useConfirm();
  const c = snap?.control;
  const doneAt = c?.reported_done_at || null;
  const failed = (snap?.tasks || []).filter(t => FAILED.includes(t.status)).map(t => t.id);

  const scoreboardNote = doneAt ? (
    <p className="warn-text">This run already reported <b>done at {clock(doneAt)}</b> to the scoreboard. Retrying clears that finish time and rank.</p>
  ) : null;

  const start = useCallback(() => run('/api/start', { fresh: false }, 'Factory started'), [run]);

  const startFresh = useCallback(async () => {
    const r = await confirm({
      title: 'Start a fresh run?', danger: true, confirm: 'Start fresh',
      body: <p>The current run directory is moved aside and the factory starts from the spec again. Nothing is deleted.</p>,
    });
    if (r.ok) run('/api/start', { fresh: true }, 'Fresh run started');
  }, [confirm, run]);

  const stop = useCallback(async () => {
    const r = await confirm({
      title: 'Stop the factory?', danger: true, confirm: 'Stop factory',
      body: <p>Every process of this run gets a stop signal (forced after 20 s). Passed work stays on main; you can carry on with <b>Retry failed</b> or <b>Start</b>.</p>,
    });
    if (r.ok) run('/api/stop', {}, 'Stopping the factory…');
  }, [confirm, run]);

  const restart = useCallback(async () => {
    const r = await confirm({
      title: 'Restart fresh?', danger: true, confirm: 'Restart fresh',
      body: <p>Stops this run, moves its run directory aside and starts again from the spec.</p>,
    });
    if (r.ok) run('/api/restart', {}, 'Restarting fresh…');
  }, [confirm, run]);

  const retry = useCallback(async (task?: string) => {
    const ids = task ? [task] : failed;
    if (!ids.length) return;
    const r = await confirm({
      title: task ? `Retry ${task}?` : `Retry ${ids.length} failed task${ids.length > 1 ? 's' : ''}?`,
      confirm: 'Retry and carry on',
      body: (
        <>
          <p>{task ? task : ids.join(', ')} get{ids.length === 1 ? 's' : ''} a new set of tries with a note on what went wrong last time. Passed work stays on main and the run carries on from where it stopped (never fresh).</p>
          {scoreboardNote}
        </>
      ),
      check: doneAt ? 'Yes, clear our finish time on the scoreboard' : undefined,
    });
    if (!r.ok) return;
    const body: Record<string, unknown> = task ? { task } : {};
    if (doneAt) body.clear_finish = true;
    const out = await run('/api/retry', body);
    if (!out.ok && out.err?.body.needs_confirm) {  // the run reported done since this page last looked
      const again = await confirm({
        title: 'This run already reported done', confirm: 'Clear finish time and retry', danger: true,
        body: <p>{out.err.message}.</p>,
      });
      if (again.ok) run('/api/retry', { ...body, clear_finish: true });
    }
  }, [confirm, run, failed, doneAt, scoreboardNote]);

  return { start, startFresh, stop, restart, retry, pending, failed, running: !!c?.running, stopping: !!c?.stopping, hasControl: !!c };
}
