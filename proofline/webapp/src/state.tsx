import { createContext, ReactNode, useCallback, useContext, useEffect, useRef, useState } from 'react';
import { ApiError, post, runStateOf, Snapshot } from './api';

// Same rule as ui.apply_run_state, for a server started before that fix: a stopped run shows nobody at work.
// Messages and replies are missing from a server older than message routing.
function normalize(s: Snapshot): Snapshot {
  s = { ...s, messages: s.messages || [], replies: s.replies || [] };
  if (s.run_state) return s;
  const st = runStateOf(s);
  if (st === 'stopped' || st === 'idle' || st === 'done')
    s.workers = s.workers.map(w => (w.status === 'idle' ? w : { ...w, status: 'idle', doing: st === 'stopped' ? 'factory stopped' : '' }));
  return { ...s, run_state: st };
}

// ---------- the live snapshot: polled every second, slower when the server is down ----------
export type Conn = 'connecting' | 'live' | 'lost';
interface SnapCtx { snap: Snapshot | null; conn: Conn; lastOk: number; refresh: () => void }
const Ctx = createContext<SnapCtx>({ snap: null, conn: 'connecting', lastOk: 0, refresh: () => {} });

export function SnapshotProvider({ children }: { children: ReactNode }) {
  const [snap, setSnap] = useState<Snapshot | null>(null);
  const [conn, setConn] = useState<Conn>('connecting');
  const [lastOk, setLastOk] = useState(0);
  const fails = useRef(0), timer = useRef<number>(), busy = useRef(false);

  const poll = useCallback(async () => {
    clearTimeout(timer.current);
    if (busy.current) return;
    busy.current = true;
    try {
      const r = await fetch('/api/snapshot', { cache: 'no-store' });
      if (!r.ok) throw new Error(String(r.status));
      setSnap(normalize(await r.json()));
      setConn('live');
      setLastOk(Date.now());
      fails.current = 0;
    } catch {
      fails.current += 1;
      if (fails.current >= 2) setConn('lost');
    } finally {
      busy.current = false;
      const wait = document.hidden ? 5000 : fails.current ? Math.min(10000, 1000 * 2 ** Math.min(fails.current, 3)) : 1000;
      timer.current = window.setTimeout(poll, wait);
    }
  }, []);

  useEffect(() => {
    poll();
    const vis = () => { if (!document.hidden) poll(); };
    document.addEventListener('visibilitychange', vis);
    return () => { clearTimeout(timer.current); document.removeEventListener('visibilitychange', vis); };
  }, [poll]);

  return <Ctx.Provider value={{ snap, conn, lastOk, refresh: poll }}>{children}</Ctx.Provider>;
}
export const useSnapshot = () => useContext(Ctx);

// ---------- toasts: the result of every action, in one place ----------
export interface Toast { id: number; kind: 'ok' | 'err' | 'info'; text: string }
interface ToastCtx { toasts: Toast[]; push: (kind: Toast['kind'], text: string) => void; dismiss: (id: number) => void }
const TCtx = createContext<ToastCtx>({ toasts: [], push: () => {}, dismiss: () => {} });

export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, set] = useState<Toast[]>([]);
  const dismiss = useCallback((id: number) => set(t => t.filter(x => x.id !== id)), []);
  const push = useCallback((kind: Toast['kind'], text: string) => {
    const id = Date.now() + Math.random();
    set(t => [...t.slice(-3), { id, kind, text }]);
    window.setTimeout(() => dismiss(id), kind === 'err' ? 9000 : 4500);
  }, [dismiss]);
  return <TCtx.Provider value={{ toasts, push, dismiss }}>{children}</TCtx.Provider>;
}
export const useToasts = () => useContext(TCtx);

/** Runs a POST action, shows the outcome as a toast and refreshes the snapshot. */
export function useAction() {
  const { push } = useToasts();
  const { refresh } = useSnapshot();
  const [pending, setPending] = useState<string | null>(null);
  const run = useCallback(async (path: string, body: object = {}, okText?: string): Promise<{ ok: boolean; res?: Record<string, unknown>; err?: ApiError }> => {
    setPending(path);
    try {
      const res = await post(path, body);
      const out = typeof res.output === 'string' ? res.output.trim().slice(-200) : '';
      push('ok', okText || (typeof res.note === 'string' ? res.note : '') || (out ? 'Done: ' + out : 'Done'));
      return { ok: true, res };
    } catch (e) {
      const err = e instanceof ApiError ? e : new ApiError(e instanceof Error ? e.message : 'server not reachable', 0);
      if (!err.body.needs_confirm) push('err', err.message);
      return { ok: false, err };
    } finally {
      setPending(null);
      setTimeout(refresh, 300);
    }
  }, [push, refresh]);
  return { run, pending };
}
