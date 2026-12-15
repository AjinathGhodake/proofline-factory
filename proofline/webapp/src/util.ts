import { useCallback, useEffect, useRef, useState } from 'react';

export const fmt = (n: number) => Math.round(n || 0).toLocaleString('en-US');
export const compact = (n: number) =>
  n >= 1e6 ? (n / 1e6).toFixed(n >= 1e7 ? 1 : 2) + 'M' : n >= 1e4 ? (n / 1e3).toFixed(1) + 'k' : fmt(n);
export const clock = (ts: number) => new Date(ts * 1000).toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit' });
export const clockS = (ts: number) =>
  new Date(ts * 1000).toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit', second: '2-digit' });
export const short = (model: string) => String(model).split('/').slice(-1)[0];
export const clip = (s: string | undefined, n: number) => ((s || '').length > n ? (s || '').slice(0, n - 1) + '…' : s || '');

export function duration(sec: number): string {
  const s = Math.max(0, Math.round(sec)), h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  return (h ? h + ':' + String(m).padStart(2, '0') : String(m)) + ':' + String(r).padStart(2, '0');
}
export function ago(sec: number | null | undefined): string {
  if (sec == null) return '–';
  const s = Math.round(sec);
  if (s < 60) return s + ' s ago';
  if (s < 3600) return Math.floor(s / 60) + ' min ago';
  return Math.floor(s / 3600) + ' h ' + Math.floor((s % 3600) / 60) + ' min ago';
}
export function twelve(hm?: string | null) {
  const m = /^(\d{1,2}):(\d\d)$/.exec(hm || '');
  if (!m) return '–';
  const h = +m[1];
  return `${h % 12 || 12}:${m[2]} ${h < 12 ? 'AM' : 'PM'}`;
}

// Kept in this browser only, per UI port, as before. The scoreboard token is never stored.
const KEY = 'proofline-ui:' + location.port + ':';
export const store = {
  get<T>(k: string, d: T): T { try { const v = localStorage.getItem(KEY + k); return v == null ? d : JSON.parse(v); } catch { return d; } },
  set(k: string, v: unknown) { try { localStorage.setItem(KEY + k, JSON.stringify(v)); } catch { /* private mode */ } },
  del(k: string) { try { localStorage.removeItem(KEY + k); } catch { /* private mode */ } },
};

export function useStored<T>(key: string, initial: T): [T, (v: T) => void] {
  const [v, setV] = useState<T>(() => store.get(key, initial));
  const set = useCallback((nv: T) => { setV(nv); store.set(key, nv); }, [key]);
  return [v, set];
}

/** Calls fn every `ms` while the tab is visible (and `on`), and once straight away. */
export function useInterval(fn: () => void, ms: number, on = true) {
  const ref = useRef(fn);
  ref.current = fn;
  useEffect(() => {
    if (!on) return;
    ref.current();
    const id = setInterval(() => { if (!document.hidden) ref.current(); }, ms);
    return () => clearInterval(id);
  }, [ms, on]);
}

/** A button that must be pressed twice within a few seconds. Returns [armed, press]. */
export function useTwoStep(timeoutMs = 5000): [boolean, (act: () => void) => void, () => void] {
  const [armed, setArmed] = useState(false);
  const t = useRef<number>();
  const reset = useCallback(() => { setArmed(false); clearTimeout(t.current); }, []);
  const press = useCallback((act: () => void) => {
    if (!armed) { setArmed(true); clearTimeout(t.current); t.current = window.setTimeout(() => setArmed(false), timeoutMs); return; }
    reset();
    act();
  }, [armed, reset, timeoutMs]);
  useEffect(() => () => clearTimeout(t.current), []);
  return [armed, press, reset];
}
