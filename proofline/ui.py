"""`proofline ui`: a live, read-only view of the factory floor.

Everything comes from files in the run directory (state.json, heartbeat.json, events.jsonl, llm_calls.jsonl,
live.json). Nothing here writes to the run or talks to a model, so the UI cannot slow or break a run.
"""
from __future__ import annotations

import json
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .util import read_json

LIVE_STALE_S = 30
WORKERS = [  # id, name, station
    ("spec", "Spec Writer", "brief → requirements"),
    ("planner", "Planner", "requirements → tasks"),
    ("test_writer", "Test Writer", "writes the failing test"),
    ("coder", "Coder", "edits until it passes"),
    ("inspector", "Inspector", "tests, lint, gates"),
    ("browser", "Browser Tester", "clicks through the app"),
    ("dispatcher", "Dispatcher", "new stories from issues"),
    ("supervisor", "Supervisor", "deadline, stalls, restarts"),
    ("reporter", "Reporter", "report and scoreboard"),
]
MODEL_HOLD = {"llm.rate_limited": "rate_limited", "llm.breaker_open": "breaker", "llm.key_rejected": "key_rejected"}


def worker_for_tag(tag: str) -> str:
    t = (tag or "").lower()
    if "-test" in t:
        return "test_writer"
    if "-edit" in t or "repair" in t:
        return "coder"
    if t.startswith("spec") or "requirement" in t:
        return "spec"
    if t.startswith("plan"):
        return "planner"
    if t.startswith("cr"):
        return "dispatcher"
    if t.startswith("probe"):
        return "supervisor"
    return "coder" if t[:1] == "t" and t[1:2].isdigit() else "planner"


def _feed_text(kind: str, d: dict) -> str:
    task, model = d.get("task", ""), d.get("model", "")
    texts = {
        "task.start": f"Test Writer picks up {task}: {d.get('title', '')}",
        "task.attempt_failed": f"Inspector rejects {task} attempt {d.get('attempt', '')}: {d.get('reason', '')}",
        "task.test_written": f"Test Writer: failing test ready for {task}",
        "task.localized": f"Coder found the files for {task}",
        "task.loop_guard": f"Supervisor cut a repetition loop on {task}",
        "llm.rate_limited": f"{model} is rate-limited, skipped for {int(d.get('cool_s') or 0)} s",
        "llm.breaker_open": f"{model} keeps failing, breaker open",
        "llm.key_rejected": f"{model} rejected the key, skipped for an hour",
        "llm.waiting_for_models": f"All models cooling down, waiting {d.get('seconds', '')} s",
        "llm.invalid_output": f"Model output did not parse ({d.get('tag', '')}), asking again",
        "cr.noticed": f"Dispatcher: new story {d.get('cr', '')} from {d.get('source', '')}",
        "cr.applied": f"Planner re-planned for {d.get('cr', '')}",
        "cr.green": f"Story {d.get('cr', '')} shipped green",
        "checkpoint.green": f"Checkpoint {d.get('tag', '')} green and tagged",
        "checkpoint.reverted": "Checkpoint regressed: rolled back to last green",
        "checkpoint.push": "Pushed to main" if d.get("ok") else "Push failed",
        "human.question": "Spec Writer asks a human to confirm its assumptions",
        "human.answer": "A human answered",
        "human.no_answer": "No answer: keeping the assumptions on purpose",
        "final.gate": "Inspector: final gate on main",
        "run.finished": "Run finished, writing the report",
    }
    if kind in texts:
        return texts[kind]
    rest = ", ".join(f"{k}={v}" for k, v in list(d.items())[:3] if not isinstance(v, (dict, list)))
    return f"{kind.replace('.', ' ')}{': ' + rest if rest else ''}"[:200]


class _Tail:
    """Reads only the new, complete lines of a growing jsonl file."""

    def __init__(self, path: Path):
        self.path, self.offset, self.buf, self.inode = path, 0, b"", None

    def replaced(self) -> bool:
        """True once the file was removed, swapped or truncated (a `--fresh` run): the caller starts over."""
        try:
            stt = self.path.stat()
            ino, size = stt.st_ino, stt.st_size
        except OSError:
            ino, size = None, 0
        gone = (self.inode is not None and ino != self.inode) or size < self.offset
        self.inode = ino
        if gone:
            self.offset, self.buf = 0, b""
        return gone

    def new(self) -> list[dict]:
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                chunk = f.read()
        except OSError:
            return []
        self.offset += len(chunk)
        self.buf += chunk
        *lines, self.buf = self.buf.split(b"\n")
        out = []
        for ln in lines:
            try:
                r = json.loads(ln)
                if isinstance(r, dict):
                    out.append(r)
            except ValueError:
                continue
        return out


class Snapshotter:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.rd = Path(cfg["run"]["run_dir"]).expanduser()
        self.lock = threading.Lock()
        self._reset()

    def _reset(self):
        self.calls_tail = _Tail(self.rd / "llm_calls.jsonl")
        self.events_tail = _Tail(self.rd / "events.jsonl")
        self.events = deque(maxlen=300)
        self.totals = {"calls": 0, "ok": 0, "failed": 0, "cached": 0, "in_tokens": 0, "out_tokens": 0, "latency": 0.0}
        self.models: dict[str, dict] = {}
        self.by_worker: dict[str, dict] = {w[0]: {"tokens": 0, "calls": 0} for w in WORKERS}
        self.holds: dict[str, tuple[str, float]] = {}
        self.human = {"questions": 0, "interventions": 0, "pending": False}
        for ref in sum(((self.cfg.get("models") or {}).get("roles") or {}).values(), []):
            self._model(ref)

    def _model(self, ref: str) -> dict:
        return self.models.setdefault(ref, {"model": ref, "calls": 0, "failed": 0, "in_tokens": 0, "out_tokens": 0,
                                            "latency": 0.0, "ok": 0})

    def _ingest(self):
        if self.calls_tail.replaced() | self.events_tail.replaced():  # both checked, either one restarts the count
            self._reset()
            self.calls_tail.replaced(), self.events_tail.replaced()
        for r in self.calls_tail.new():
            t, m = self.totals, self._model(str(r.get("model") or "?"))
            t["calls"] += 1
            if r.get("cached"):
                t["cached"] += 1
                continue
            m["calls"] += 1
            if not r.get("ok"):
                t["failed"] += 1
                m["failed"] += 1
                continue
            pt, ct, lat = int(r.get("prompt_tokens") or 0), int(r.get("completion_tokens") or 0), float(r.get("latency") or 0)
            t["ok"] += 1
            t["in_tokens"] += pt
            t["out_tokens"] += ct
            t["latency"] += lat
            m["ok"] += 1
            m["in_tokens"] += pt
            m["out_tokens"] += ct
            m["latency"] += lat
            w = self.by_worker[worker_for_tag(str(r.get("tag") or ""))]
            w["tokens"] += pt + ct
            w["calls"] += 1
        for e in self.events_tail.new():
            self.events.append(e)
            k, d = e.get("kind", ""), e.get("data") or {}
            if k in MODEL_HOLD and d.get("model"):
                cool = float(d.get("cool_s") or (3600 if k == "llm.key_rejected" else 120))
                self.holds[d["model"]] = (MODEL_HOLD[k], float(e.get("ts") or 0) + cool)
                self._model(d["model"])
            if k == "human.question":
                self.human["questions"] += 1
                self.human["pending"] = True
            elif k in ("human.answer", "human.no_answer"):
                self.human["pending"] = False
            if k in ("human.intervention", "human.answer"):
                self.human["interventions"] += 1

    def _recent(self, prefixes, now, within=60.0) -> bool:
        return any(e.get("kind", "").startswith(prefixes) and now - float(e.get("ts") or 0) < within
                   for e in reversed(self.events))

    def build(self) -> dict:
        with self.lock:
            return self._build()

    def _build(self) -> dict:
        now = time.time()
        self._ingest()
        st = read_json(self.rd / "state.json", {}) or {}
        hb = read_json(self.rd / "heartbeat.json", {}) or {}
        live = read_json(self.rd / "live.json", None)
        if not isinstance(live, dict) or now - float(live.get("ts") or 0) > LIVE_STALE_S:
            live = None
        phase = st.get("phase") or "idle"
        tasks = [{"id": t.get("id"), "title": t.get("title", ""), "status": t.get("status", ""),
                  "attempts": t.get("attempts", 0), "req_ids": t.get("req_ids", [])}
                 for t in st.get("tasks", []) if t.get("status") != "superseded"]
        running = next((t for t in tasks if t["status"] == "running"), None)
        hb_age = round(now - float(hb["ts"]), 1) if hb.get("ts") else None
        active = phase not in ("idle", "done")

        status = {w[0]: "idle" for w in WORKERS}
        doing = {w[0]: "" for w in WORKERS}
        live_worker = worker_for_tag(live["tag"]) if live else None
        if live_worker:
            status[live_worker] = "working"
            doing[live_worker] = f"{live['tag']} · {live['model'].split('/', 1)[-1]} · {live['est_tokens']} tok so far"
        if phase == "spec":
            status["spec"], doing["spec"] = "working", doing["spec"] or "reading the problem statement"
        if phase == "plan":
            status["planner"], doing["planner"] = "working", doing["planner"] or "splitting requirements into tasks"
        if phase in ("tasks", "final") and not live:
            status["inspector"] = "working"
            doing["inspector"] = f"checking {running['id']}" if running and phase == "tasks" else "final gate on main"
        if running and status["coder"] != "working" and status["test_writer"] != "working":
            doing["coder"] = f"{running['id']} attempt {running['attempts']}: {running['title']}"[:120]
        if self.human["pending"]:
            status["spec"], doing["spec"] = "waiting", "waiting for a human to confirm assumptions"
        if self._recent(("browser",), now) or (phase == "final" and (st.get("browser") or {}).get("status") == "running"):
            status["browser"], doing["browser"] = "working", "clicking through the app"
        if any(c.get("status") == "applying" for c in st.get("crs", [])) or self._recent(("cr.noticed", "cr.detected"), now):
            status["dispatcher"], doing["dispatcher"] = "working", "taking in a new story"
        elif active and self.cfg.get("cr", {}).get("gh_repo"):
            doing["dispatcher"] = "watching GitHub issues"
        if active:
            status["supervisor"] = "working"
            doing["supervisor"] = f"heartbeat {hb_age:.0f} s ago" if hb_age is not None else "watching"
            if hb_age is not None and hb_age > 180:
                status["supervisor"], doing["supervisor"] = "blocked", f"no heartbeat for {hb_age:.0f} s"
        if phase in ("report", "done"):
            status["reporter"] = "working" if phase == "report" else "idle"
            doing["reporter"] = "writing FACTORY.md and the report" if phase == "report" else "report written"
        if self._recent(("llm.waiting_for_models",), now, 90) and live_worker is None:
            w = "coder" if running else ("planner" if phase == "plan" else "spec")
            status[w], doing[w] = "waiting", "all models cooling down"

        workers = [{"id": i, "name": n, "station": s, "status": status[i], "doing": doing[i],
                    "tokens": self.by_worker[i]["tokens"], "calls": self.by_worker[i]["calls"]} for i, n, s in WORKERS]
        t = self.totals
        models = []
        for ref, m in self.models.items():
            hold = self.holds.get(ref)
            state = hold[0] if hold and hold[1] > now else ("ok" if m["ok"] else "standby")
            if live and live["model"] == ref:
                state = "streaming"
            models.append({"model": ref, "calls": m["calls"], "failed": m["failed"], "in_tokens": m["in_tokens"],
                           "out_tokens": m["out_tokens"], "avg_latency": round(m["latency"] / m["ok"], 1) if m["ok"] else 0,
                           "tok_per_s": round(m["out_tokens"] / m["latency"], 1) if m["latency"] else 0,
                           "state": state, "until": round(hold[1]) if hold and hold[1] > now else None})
        tests = (st.get("final") or {}).get("tests") or st.get("last_green_tests") or st.get("baseline") or {}
        hard_stop = st.get("hard_stop")
        live_tokens = int(live["est_tokens"]) if live else 0
        return {
            "now": now, "phase": phase, "hard_stop": hard_stop,
            "seconds_left": round(hard_stop - now) if hard_stop else None,
            "started_at": st.get("started_at"),
            "totals": {"calls": t["calls"], "ok": t["ok"], "failed": t["failed"], "cached": t["cached"],
                       "in_tokens": t["in_tokens"], "out_tokens": t["out_tokens"], "live_tokens": live_tokens,
                       "tok_per_s": round(t["out_tokens"] / t["latency"], 1) if t["latency"] else 0,
                       "avg_latency": round(t["latency"] / t["ok"], 1) if t["ok"] else 0},
            "models": models, "tasks": tasks,
            "tests": {"passed": int(tests.get("passed") or 0),
                      "failed": int(tests.get("failed") or 0) + int(tests.get("errors") or 0)} if tests else None,
            "last_green": st.get("last_green_tag"),
            "crs": [{"id": c.get("id"), "status": c.get("status"), "source": c.get("source"), "green": bool(c.get("green_at"))}
                    for c in st.get("crs", [])],
            "human": dict(self.human), "restarts": st.get("restarts", 0), "heartbeat_age": hb_age,
            "live": live, "workers": workers,
            "feed": [{"ts": e.get("ts"), "kind": e.get("kind", ""), "text": _feed_text(e.get("kind", ""), e.get("data") or {})}
                     for e in list(self.events)[-100:]][::-1],
        }


PAGE = Path(__file__).parent / "web" / "index.html"


def make_server(cfg: dict, host: str = "127.0.0.1", port: int = 8790) -> ThreadingHTTPServer:
    snap = Snapshotter(cfg)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code: int, ctype: str, body: bytes):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # only two routes; nothing else from disk is ever served
            path = self.path.split("?", 1)[0]
            try:
                if path in ("/", "/index.html"):
                    self._send(200, "text/html; charset=utf-8", PAGE.read_bytes())
                elif path == "/api/snapshot":
                    self._send(200, "application/json", json.dumps(snap.build()).encode())
                else:
                    self._send(404, "text/plain", b"not found")
            except Exception as e:  # a broken snapshot must not kill the server
                self._send(500, "text/plain", f"snapshot error: {type(e).__name__}".encode())

    return ThreadingHTTPServer((host, port), Handler)


def serve(cfg: dict, host: str = "127.0.0.1", port: int = 8790):
    srv = make_server(cfg, host, port)
    print(f"Proofline factory floor: http://{host}:{srv.server_port}  (read-only; Ctrl-C to stop)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
