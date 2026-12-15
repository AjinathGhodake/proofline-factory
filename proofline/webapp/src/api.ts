// Types for what proofline/ui.py returns, and the two ways the page talks to it.
// Every request carries X-Proofline: 1; the server refuses actions without it (see ui.py do_POST).

export type RunState = 'running' | 'stalled' | 'stopping' | 'stopped' | 'idle' | 'done';
export type WorkerStatus = 'working' | 'waiting' | 'blocked' | 'idle';

export interface Worker { id: string; name: string; station: string; status: WorkerStatus; doing: string; tokens: number; calls: number }
export interface Task {
  id: string; title: string; status: string; attempts: number; req_ids: string[];
  kind?: string; files?: string[]; new_files?: string[]; test_file?: string; steps?: string[]; deps?: string[];
  started_at?: number; finished_at?: number; notes?: string[];
}
export interface Model {
  model: string; calls: number; failed: number; in_tokens: number; out_tokens: number;
  avg_latency: number; tok_per_s: number; state: string; until: number | null;
}
export interface Call {
  ts?: number; worker?: string; tag: string; model: string; in: number; out: number; latency?: number;
  tok_s?: number; result: string; attempt?: number; error?: string; transcript?: string;
}
export interface FeedItem { ts?: number; kind: string; text: string }
export interface Live { tag: string; model: string; est_tokens: number; started: number; tail?: string; ts?: number }
export interface Human { questions: number; interventions: number; pending: boolean; question?: string[] }
// A message a person sent: how the router read it, what was done (empty while it waits for the task to end), any reply.
export interface Message { key: string; text: string; read_as: string; kind: string; outcome: string; reply: string; at?: number | null }
export interface Reply { ts?: number; text: string }
export interface Setup {
  gh_repo?: string | null; hard_stop?: string | null; floor_url?: string | null; brief_chars: number; brief: string;
  brief_path?: string | null; repo_path: string; cloned: boolean; floor_token_set: boolean;
}
export interface Control {
  running: boolean; since: number | null; log: string[]; stopping: boolean; reported_done_at: number | null; setup: Setup;
}
export interface Snapshot {
  now: number; phase: string; run_state?: RunState; hard_stop: number | null; seconds_left: number | null; started_at?: number;
  totals: { calls: number; ok: number; failed: number; cached: number; in_tokens: number; out_tokens: number; live_tokens: number; tok_per_s: number; avg_latency: number };
  models: Model[]; tasks: Task[]; tests: { passed: number; failed: number } | null; last_green: string | null;
  crs: { id: string; status: string; source: string; green: boolean }[];
  messages: Message[]; replies: Reply[];
  human: Human; restarts: number; heartbeat_age: number | null; live: Live | null; workers: Worker[];
  calls: Call[]; feed: FeedItem[]; control: Control | null;
}
export interface TaskDetail {
  id: string; code_kind: 'commit' | 'working tree' | 'none'; code: string; test_file: string; test_source: string;
  test_run: { when: string; command: string; summary?: string; items: { name: string; ok: boolean }[]; failures: { name: string; error: string }[] } | null;
  tests_overall: { baseline: number | null; now: number | null } | null;
}
export interface Requirements { version: string | null; text: string; sections: { id: string; text: string }[]; brief: string; versions: string[] }
export interface Transcript { model: string; tag: string; messages: { role: string; content: string }[]; reply: string }
export interface LogText { name: string; label: string; text: string; missing: boolean; truncated: boolean }

const H = { 'X-Proofline': '1' };

export class ApiError extends Error {
  constructor(message: string, public status: number, public body: Record<string, unknown> = {}) { super(message); }
}

export async function get<T>(path: string): Promise<T> {
  const r = await fetch(path, { headers: H, cache: 'no-store' });
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw new ApiError((body as { error?: string }).error || `HTTP ${r.status}`, r.status, body);
  return body as T;
}

export async function post<T = Record<string, unknown>>(path: string, body: object = {}): Promise<T> {
  const r = await fetch(path, { method: 'POST', headers: { ...H, 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new ApiError((j as { error?: string }).error || `HTTP ${r.status}`, r.status, j);
  return j as T;
}

// Where the server is older than the run_state field, work it out the same way ui.apply_run_state does.
export function runStateOf(s: Snapshot): RunState {
  if (s.run_state) return s.run_state;
  const c = s.control, hb = s.heartbeat_age;
  if (c?.stopping) return 'stopping';
  const alive = c ? c.running : s.phase !== 'idle' && s.phase !== 'done' && hb != null && hb < 120;
  if (alive) return hb != null && hb > 180 ? 'stalled' : 'running';
  return s.phase === 'idle' || s.phase === 'done' ? (s.phase as RunState) : 'stopped';
}

export const FAILED = ['blocked', 'failed', 'reverted'];
export const REJECTED = [...FAILED, 'stale', 'skipped'];
export const SHIPPED = ['passed', 'already-satisfied'];
