"""`proofline ui`: a live, read-only view of the factory floor.

Everything comes from files in the run directory (state.json, heartbeat.json, events.jsonl, llm_calls.jsonl,
live.json). Nothing here writes to the run or talks to a model, so the UI cannot slow or break a run.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .orchestrator import FAILED, requeue_for_retry
from .util import read_json, redact, write_json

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
        "llm.rate_limited": f"{model} is rate-limited: switching to the next model for {int(d.get('cool_s') or 0)} s",
        "llm.breaker_open": f"{model} keeps failing, breaker open",
        "llm.key_rejected": f"{model} rejected the key, skipped for an hour",
        "llm.waiting_for_models": f"All models cooling down, waiting {d.get('seconds', '')} s",
        "llm.endpoint_started": f"Started the local backup model ({d.get('endpoint', '')})",
        "llm.endpoint_restarted": f"The local backup model had crashed: restarted it ({d.get('endpoint', '')})",
        "context.agent_rules": f"Gave the coder the repo's rules: {', '.join(map(str, d.get('files') or []))}",
        "context.component_docs": f"Gave the coder the UI kit rules + guides: {', '.join(map(str, d.get('components') or []))}",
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
        "human.message_routed": f"Dispatcher read a message as: {d.get('read_as', '')}",
        "human.message_applied": f"Dispatcher acted on a message: {d.get('outcome', '')}",
        "human.reply": f"Dispatcher replied: {str(d.get('text', ''))[:160]}",
        "final.gate": "Inspector: final gate on main",
        "run.finished": "Run finished, writing the report",
    }
    if kind in texts:
        return texts[kind]
    rest = ", ".join(f"{k}={v}" for k, v in list(d.items())[:3] if not isinstance(v, (dict, list)))
    return f"{kind.replace('.', ' ')}{': ' + rest if rest else ''}"[:200]


ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _task_details(t: dict) -> dict:
    """What the page's task pop-up shows: files, test, steps, dependencies, times and the last notes (no colour codes,
    secrets masked, each note cut to 2,000 characters)."""
    def strs(v, n=40):
        return [str(x)[:300] for x in v[:n]] if isinstance(v, list) else []
    steps = t.get("steps")
    if isinstance(steps, str):  # sometimes stored as the text of a list
        try:
            import ast
            steps = ast.literal_eval(steps) if steps.strip().startswith("[") else [steps]
        except (ValueError, SyntaxError):
            steps = [steps]
    num = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) else None  # noqa: E731
    return {"kind": str(t.get("kind") or ""), "files": strs(t.get("files")), "new_files": strs(t.get("new_files")),
            "test_file": str(t.get("test_file") or ""), "steps": strs(steps if isinstance(steps, list) else []),
            "deps": strs(t.get("deps")), "started_at": num(t.get("started_at")), "finished_at": num(t.get("finished_at")),
            "notes": [redact(ANSI_RE.sub("", str(x)))[:2000] for x in (t.get("notes") or [])[-3:]]}


SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_MARK_RE = re.compile(r"^\s*([✓✔√×✕✗])\s+(.+?)(?:\s+\d+(?:\.\d+)?\s*m?s)?\s*$")
_FAIL_RE = re.compile(r"^\s*FAIL\s+(\S+)\s+(?:>\s+(.+)|\[.*\])\s*$")
_SUM_RE = re.compile(r"^\s*Tests\s+.*\(\d+\)\s*$")


def parse_test_output(text: str) -> dict:
    """Pass/fail lines, the summary line and the first error line of each failure from vitest or jest output."""
    lines = ANSI_RE.sub("", text).splitlines()
    items, failures, summary = [], [], ""
    for i, ln in enumerate(lines):
        m = _MARK_RE.match(ln)
        if m:
            items.append({"ok": m.group(1) in "✓✔√", "name": m.group(2)[:300]})
            continue
        m = _FAIL_RE.match(ln)
        if m:
            name = m.group(2) or f"{m.group(1)} (the file did not load)"
            err = next((x.strip() for x in lines[i + 1:i + 12] if x.strip() and not x.strip().startswith(("❯", "⎯"))), "")
            failures.append({"name": name[:300], "error": err[:400]})
            continue
        if _SUM_RE.match(ln):
            summary = ln.strip()
    return {"items": items[:400], "failures": failures[:100], "summary": summary}


def _last_block_for(log: Path, needle: str) -> str:
    """The last command block in commands.log whose command line names `needle`."""
    try:
        with open(log, "rb") as fh:
            fh.seek(max(0, log.stat().st_size - 6_000_000))
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        return ""
    for blk in reversed(text.split("\n===== ")):
        cmd = next((ln for ln in blk.splitlines() if ln.startswith("$ ")), "")
        if needle and needle in cmd:
            return "===== " + blk
    return ""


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
        self.calls = deque(maxlen=60)
        self.totals = {"calls": 0, "ok": 0, "failed": 0, "cached": 0, "in_tokens": 0, "out_tokens": 0, "latency": 0.0}
        self.models: dict[str, dict] = {}
        self.by_worker: dict[str, dict] = {w[0]: {"tokens": 0, "calls": 0} for w in WORKERS}
        self.holds: dict[str, tuple[str, float]] = {}
        self.human = {"questions": 0, "interventions": 0, "pending": False, "question": []}
        self.replies = deque(maxlen=10)
        self.read_as = None  # (ts, text) of the latest routed message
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
            res = "cached" if r.get("cached") else ("ok" if r.get("ok") else "failed")
            pt_, ct_, lat_ = int(r.get("prompt_tokens") or 0), int(r.get("completion_tokens") or 0), float(r.get("latency") or 0)
            self.calls.append({"ts": r.get("ts"), "tag": str(r.get("tag") or ""), "worker": worker_for_tag(str(r.get("tag") or "")),
                               "model": str(r.get("model") or "?"), "in": pt_, "out": ct_, "latency": lat_,
                               "tok_s": round(ct_ / lat_, 1) if lat_ > 0 else 0, "result": res,
                               "attempt": r.get("attempt"), "error": redact(str(r.get("error") or ""))[:160],
                               "transcript": r.get("transcript") if TRANSCRIPT_RE.match(str(r.get("transcript") or "")) else None})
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
                q = d.get("questions") or []
                self.human["question"] = [str(x)[:500] for x in (q if isinstance(q, list) else [q])][:12]
            elif k in ("human.answer", "human.no_answer"):
                self.human["pending"] = False
            if k in ("human.intervention", "human.answer"):
                self.human["interventions"] += 1
            if k == "human.reply":
                self.replies.append({"ts": e.get("ts"), "text": redact(str(d.get("text") or ""))[:2000]})
            elif k == "human.message_routed" and d.get("read_as"):
                self.read_as = (float(e.get("ts") or 0), str(d["read_as"])[:300])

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
                  "attempts": t.get("attempts", 0), "req_ids": t.get("req_ids", []), **_task_details(t)}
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
        elif self.read_as and now - self.read_as[0] < 300:
            doing["dispatcher"] = f"read a message as: {self.read_as[1]}"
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
            "messages": _messages(st), "replies": list(reversed(self.replies)),
            "human": dict(self.human), "restarts": st.get("restarts", 0), "heartbeat_age": hb_age,
            "live": live, "workers": workers, "calls": list(reversed(self.calls)),
            "feed": [{"ts": e.get("ts"), "kind": e.get("kind", ""), "text": _feed_text(e.get("kind", ""), e.get("data") or {})}
                     for e in list(self.events)[-100:]][::-1],
        }


def _messages(st: dict) -> list[dict]:
    """The last 10 messages people sent, newest first: those already acted on and those read but waiting to apply."""
    def row(m, outcome):
        r = m.get("route") or {}
        return {"key": str(m.get("key") or ""), "text": redact(str(m.get("text") or ""))[:1000],
                "read_as": str(r.get("read_as") or ""), "kind": str(r.get("kind") or ""), "outcome": outcome,
                "reply": redact(str(m.get("reply") or ""))[:2000], "at": m.get("arrived_at") or m.get("at")}
    done = [row(m, str(m.get("outcome") or "")) for m in st.get("messages") or []]
    waiting = [row(c, "") for c in st.get("cr_pending") or [] if c.get("source") == "inbox"]
    return sorted(done + waiting, key=lambda m: float(m["at"] or 0), reverse=True)[:10]


STALL_S = 180


def apply_run_state(s: dict) -> dict:
    """One answer to "is the factory running?" for the page. The phase in state.json is only where the run got to;
    whether a run.sh is alive comes from Control. A stopped run must not show workers as busy."""
    phase, c, hb = s.get("phase") or "idle", s.get("control"), s.get("heartbeat_age")
    if c is not None:
        alive = bool(c.get("running"))
    else:  # no control (read-only view): trust a fresh heartbeat only
        alive = phase not in ("idle", "done") and hb is not None and hb < 120
    if c is not None and c.get("stopping"):
        state = "stopping"
    elif alive:
        state = "stalled" if hb is not None and hb > STALL_S else "running"
    else:
        state = phase if phase in ("idle", "done") else "stopped"
    s["run_state"] = state
    if state in ("stopped", "idle", "done"):
        for w in s.get("workers", []):
            if w.get("status") != "idle":
                w["status"], w["doing"] = "idle", ("factory stopped" if state == "stopped" else "")
    return s


PAGE = Path(__file__).parent / "web" / "index.html"
HERE = Path(__file__).resolve().parent.parent
TRANSCRIPT_RE = re.compile(r"^\d{4}-[A-Za-z0-9_.-]{1,80}\.json$")
REPO_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*/[A-Za-z0-9_.][A-Za-z0-9_.-]*$")
TIME_RE = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")


def set_yaml_values(text: str, values: dict) -> str:
    """Rewrite only the given keys of a block-style YAML file in place; every other line, comment included, stays."""
    lines = text.splitlines(keepends=True)
    for path, value in values.items():
        indent, depth, child, done = -1, 0, 0, False
        for i, ln in enumerate(lines):
            m = re.match(r"^(\s*)([A-Za-z_][\w-]*):(.*)$", ln.rstrip("\n"))
            if not m or ln.lstrip().startswith("#"):
                continue
            ind = len(m.group(1))
            if depth and ind <= indent:
                break  # left the section without finding the key
            if child is None:
                child = ind  # the indent of this section's direct children
            if ind == child and m.group(2) == path[depth]:
                if depth == len(path) - 1:
                    lines[i] = f"{m.group(1)}{path[-1]}: {json.dumps(value)}\n"
                    done = True
                    break
                indent, depth, child = ind, depth + 1, None
        if not done:
            raise ValueError("key not found in config: " + ".".join(path))
    return "".join(lines)


class Control:
    """The few actions a person may take: set the job up, start the factory, answer it, add a story."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.lock = threading.Lock()
        rd = Path(cfg["run"]["run_dir"])
        self.pid_file = rd.parent / f"{rd.name}.ui-run.pid"
        self.log_file = rd.parent / f"{rd.name}.ui-run.log"
        self.proc = None
        self.run_cmd = lambda fresh: [str(HERE / "run.sh"), cfg["_path"]] + (["--fresh"] if fresh else [])

    # --- status ---
    def _pid(self):
        try:
            pid, since = self.pid_file.read_text().split()
            os.kill(int(pid), 0)
            return int(pid), float(since)
        except (OSError, ValueError):
            return None, None

    @staticmethod
    def _is_run_sh(pid: int) -> bool:
        try:
            cmd = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=3).stdout
        except Exception:
            return False
        return "run.sh" in cmd

    def is_running(self) -> bool:
        """Ours (a live child), a run.sh in our pid file, or any run whose heartbeat is fresh (started from a terminal)."""
        if self.proc is not None and self.proc.poll() is None:
            return True
        pid, _ = self._pid()
        if pid and self._is_run_sh(pid):
            return True
        hb = read_json(Path(self.cfg["run"]["run_dir"]) / "heartbeat.json", {}) or {}
        try:
            if time.time() - float(hb.get("ts") or 0) < 120 and hb.get("pid"):
                os.kill(int(hb["pid"]), 0)
                return True
        except (OSError, ValueError, TypeError):
            pass
        return False

    def status(self) -> dict:
        running = self.is_running()
        _, since = self._pid()
        r = self.cfg["run"]
        brief = Path(r["brief"]) if r.get("brief") else None
        try:
            with open(self.log_file, "rb") as fh:
                fh.seek(max(0, self.log_file.stat().st_size - 8192))
                log = fh.read().decode("utf-8", "replace").splitlines()[-12:]
        except OSError:
            log = []
        return {"running": running, "since": since if running else None, "log": log, "stopping": self.stopping,
                "reported_done_at": self.reported_done_at(),
                "setup": {"gh_repo": self.cfg["cr"].get("gh_repo"), "hard_stop": r.get("hard_stop"),
                          "floor_url": (self.cfg.get("report") or {}).get("floor", {}).get("url"),
                          "brief_chars": len(brief.read_text(errors="replace")) if brief and brief.exists() else 0,
                          "brief": brief.read_text(errors="replace")[:300_000].rstrip("\n") if brief and brief.exists() else "",
                          "brief_path": str(brief) if brief else None, "repo_path": r["repo"],
                          "cloned": (Path(r["repo"]) / ".git").exists(),
                          "floor_token_set": bool(self._token_file() and self._token_file().exists()
                                                  and self._token_file().stat().st_size > 1)}}

    # --- actions; each returns (http code, body) ---
    def setup(self, b: dict):
        for k in ("brief", "gh_repo", "hard_stop", "floor_url", "floor_token"):
            if b.get(k) is not None and not isinstance(b[k], str):
                return 400, {"error": f"{k} must be text"}
        if b.get("hard_stop") and self.is_running():
            return 409, {"error": "the freeze time is fixed once the run has started; stop the run to change it"}
        if b.get("floor_token", "").strip() and not self._token_file():
            return 400, {"error": "report.floor.token_file is not set in the config"}
        vals = {}
        if b.get("gh_repo"):
            if not REPO_RE.match(b["gh_repo"]):
                return 400, {"error": "repo must look like owner/name"}
            vals[("cr", "gh_repo")] = b["gh_repo"]
        if b.get("hard_stop"):
            if not TIME_RE.match(b["hard_stop"]):
                return 400, {"error": "freeze time must look like 15:45"}
            vals[("run", "hard_stop")] = b["hard_stop"]
        if b.get("floor_url"):
            if not re.match(r"^https?://[^\s]+$", b["floor_url"]):
                return 400, {"error": "scoreboard URL must start with http:// or https://"}
            vals[("report", "floor", "url")] = b["floor_url"]
        from . import config as config_mod
        cpath = Path(self.cfg["_path"])
        if vals:
            new = set_yaml_values(cpath.read_text(), vals)
            tmp = cpath.with_name(cpath.name + ".ui-tmp")
            tmp.write_text(new)
            try:
                config_mod.load(tmp)  # never leave a config the factory cannot read
            except Exception as e:
                tmp.unlink(missing_ok=True)
                return 400, {"error": f"config would not load: {e}"}
            os.replace(tmp, cpath)
        if b.get("floor_token", "").strip():  # only ever to its own 0600 file; never the config, a log or the page
            tf = self._token_file()
            tf.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(tf, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(b["floor_token"].strip() + "\n")
            os.chmod(tf, 0o600)
        if b.get("brief", "").strip():
            Path(self.cfg["run"]["brief"]).write_text(b["brief"].rstrip() + "\n", encoding="utf-8")
        self.cfg = config_mod.load(cpath)
        return 200, {"ok": True}

    def _token_file(self):
        f = ((self.cfg.get("report") or {}).get("floor") or {}).get("token_file")
        return Path(os.path.expanduser(f)) if f else None

    def clone(self, b: dict):
        repo = self.cfg["cr"].get("gh_repo")
        if not repo:
            return 400, {"error": "save the repo (owner/name) first"}
        dest = Path(self.cfg["run"]["repo"])
        if (dest / ".git").exists():
            return 200, {"ok": True, "output": "already cloned"}
        if dest.exists():
            return 409, {"error": f"{dest} exists but is not a clone; never cloning over it"}
        try:
            r = subprocess.run(["gh", "repo", "clone", repo, str(dest)], capture_output=True, text=True, timeout=300)
        except Exception as e:
            return 500, {"error": f"clone failed: {e}"}
        out = (r.stdout + r.stderr)[-1500:]
        return (200, {"ok": True, "output": out}) if r.returncode == 0 else (500, {"error": "clone failed", "output": out})

    def start(self, b: dict):
        with self.lock:
            if self.is_running():
                return 409, {"error": "the factory is already running"}
            r = self.cfg["run"]
            if not r.get("brief") or not Path(r["brief"]).exists() or not Path(r["brief"]).read_text().strip():
                return 400, {"error": "paste the problem statement (brief) and save first"}
            if not (Path(r["repo"]) / ".git").exists():
                return 400, {"error": "clone the repo first"}
            self.log_file.parent.mkdir(parents=True, exist_ok=True)
            log = open(self.log_file, "ab")
            self.proc = subprocess.Popen(self.run_cmd(bool(b.get("fresh"))), cwd=str(HERE), stdin=subprocess.DEVNULL,
                                         stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            log.close()
            self.pid_file.write_text(f"{self.proc.pid} {time.time()}")
            return 200, {"ok": True, "running": True}

    def answer(self, b: dict):
        text = b.get("text") if isinstance(b.get("text"), str) else ""
        text = text.strip()
        if not text:
            return 400, {"error": "type an answer"}
        from .evidence import Evidence
        from .orchestrator import answer_path
        Path(self.cfg["run"]["run_dir"]).mkdir(parents=True, exist_ok=True)
        Evidence(self.cfg["run"]["run_dir"], quiet=True).emit("human.answer", text=text[:2000], via="ui")
        answer_path(self.cfg).write_text(text, encoding="utf-8")
        return 200, {"ok": True}

    def story(self, b: dict):
        text = b.get("text") if isinstance(b.get("text"), str) else ""
        text = text.strip()
        if not text:
            return 400, {"error": "type the story"}
        if not self.is_running():  # the watcher treats files already there at start as old: it would be ignored
            return 409, {"error": "start the factory first; a story added before the start is not picked up"}
        inbox = Path(self.cfg["cr"]["inbox"])
        inbox.mkdir(parents=True, exist_ok=True)
        f = inbox / f"story-{time.time_ns()}.md"
        tmp = inbox.parent / f".{f.name}.tmp"
        tmp.write_text(text + "\n", encoding="utf-8")
        os.replace(tmp, f)
        from .evidence import Evidence  # a typed story is human input: count it, the scoreboard checks
        Path(self.cfg["run"]["run_dir"]).mkdir(parents=True, exist_ok=True)
        Evidence(self.cfg["run"]["run_dir"], quiet=True).emit(
            "human.intervention", what=f"story added by a human: {text.splitlines()[0][:120]}", via="ui", file=f.name)
        return 200, {"ok": True, "file": f.name}

    # ---- logs: the page asks for a name from this fixed list, never a path ----
    LOG_TAIL = 200_000

    def _log_sources(self) -> dict:
        run = Path(self.cfg["run"]["run_dir"])
        repo = Path(self.cfg["run"]["repo"])
        tr = sorted((run / "transcripts").glob("*.json")) if (run / "transcripts").is_dir() else []
        return {
            "console": ("Factory console (run.sh)", run / "logs" / "console.log"),
            "commands": ("Commands: install, tests, types, build", run / "logs" / "commands.log"),
            "install": ("Latest install output", run / "logs" / "install-latest.log"),
            "test": ("Latest test output", run / "logs" / "test-latest.log"),
            "last": ("Latest other command", run / "logs" / "last-latest.log"),
            "serve": ("App dev server (browser check)", repo / "factory-logs" / "browser" / "serve.log"),
            "browser": ("Browser check result", repo / "factory-logs" / "browser" / "report.json"),
            "transcript": ("Latest model call (prompt and reply)", tr[-1] if tr else run / "transcripts" / "-"),
            "mlx": ("Local model server", Path.home() / ".proofline" / "mlx-server.log"),
            "docker": ("App and database containers (docker compose logs)", None),
        }

    logs_run = staticmethod(subprocess.run)

    def requirements(self):
        spec = Path(self.cfg["run"]["run_dir"]) / "spec"
        vs = []
        for f in spec.glob("requirements.v*.md") if spec.is_dir() else []:
            m = re.match(r"requirements\.v(\d+)\.md$", f.name)
            if m:
                vs.append((int(m.group(1)), f))
        if not vs:
            return 200, {"version": None, "text": "", "sections": [], "brief": "", "versions": []}
        vs.sort()
        text = redact(vs[-1][1].read_text(errors="replace")[:300_000])
        sections, cur = [], None
        for ln in text.splitlines():
            m = re.match(r"^#{1,3}\s*(R\d+[A-Za-z0-9.-]*)\b\s*:?\s*(.*)$", ln)
            if m:
                cur = {"id": m.group(1), "text": (m.group(2) + "\n") if m.group(2) else ""}
                sections.append(cur)
            elif cur is not None:
                cur["text"] += ln + "\n"
        for sct in sections:
            sct["text"] = sct["text"].strip("\n")
        try:
            brief = redact((spec / "brief.md").read_text(errors="replace")[:100_000])
        except OSError:
            brief = ""
        return 200, {"version": f"v{vs[-1][0]}", "text": text, "sections": sections, "brief": brief,
                     "versions": [f"v{n}" for n, _ in vs]}

    def task_detail(self, tid: str | None):
        st = read_json(Path(self.cfg["run"]["run_dir"]) / "state.json", {}) or {}
        t = next((x for x in st.get("tasks", []) if x.get("id") == tid), None) if tid else None
        if t is None:
            return 404, {"error": "no such task"}
        repo = Path(self.cfg["run"]["repo"]).resolve()
        cap = 150_000

        def git(*a):
            try:
                r = subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, timeout=10)
                return r.stdout if r.returncode == 0 else ""
            except Exception:
                return ""
        sha = str(t.get("commit") or "")
        if SHA_RE.match(sha):  # only a sha the factory stored, never a ref from the page
            code, kind = git("show", "--stat", "--patch", "--format=commit %H%nDate:   %ad%n%n%B", sha), "commit"
        elif t.get("status") == "running":
            code = git("status", "--short") + "\n" + git("diff", "HEAD")
            kind = "working tree"
        else:
            code, kind = "", "none"
        if not code.strip():
            code, kind = "", ("none" if kind != "working tree" else kind)
        cut = len(code) > cap
        code = redact(code[:cap]) + ("\n[… cut at 150 KB …]" if cut else "")
        tf = str(t.get("test_file") or (t.get("tests_created") or [""])[0] or "")
        src = ""
        if tf:
            f = (repo / tf).resolve()
            if f.is_relative_to(repo) and f.is_file():
                src = redact(f.read_text(errors="replace")[:100_000])
        block = _last_block_for(Path(self.cfg["run"]["run_dir"]) / "logs" / "commands.log", tf) if tf else ""
        run = parse_test_output(block) if block else None
        if run is not None:
            first = block.splitlines()[0] if block else ""
            run["when"] = first.replace("=====", "").strip()[:80]
            run["command"] = redact(next((ln[2:] for ln in block.splitlines() if ln.startswith("$ ")), ""))[:300]
        b, g = st.get("baseline") or {}, st.get("last_green_tests") or {}
        overall = {"baseline": b.get("passed"), "now": g.get("passed")} if (b or g) else None
        return 200, {"id": tid, "code_kind": kind, "code": code, "test_file": tf if src else tf,
                     "test_source": src, "test_run": run, "tests_overall": overall}

    def transcript(self, name: str | None):
        if not name or not TRANSCRIPT_RE.match(name):
            return 400, {"error": "unknown transcript"}
        f = Path(self.cfg["run"]["run_dir"]) / "transcripts" / name
        try:
            if f.stat().st_size > 2_000_000:
                return 413, {"error": "transcript too large to show"}
            d = json.loads(redact(f.read_text(encoding="utf-8", errors="replace")))
        except (OSError, ValueError):
            return 404, {"error": "transcript not found"}
        msgs = [{"role": str(m.get("role", "")), "content": str(m.get("content", ""))[-60_000:]}
                for m in (d.get("messages") or []) if isinstance(m, dict)]
        return 200, {"model": d.get("model"), "tag": d.get("tag"), "messages": msgs, "reply": str(d.get("reply") or "")[-60_000:]}

    def logs(self, name: str | None):
        src = self._log_sources()
        if not name:
            return 200, {"names": [{"name": k, "label": v[0]} for k, v in src.items()]}
        if name not in src:
            return 400, {"error": "unknown log"}
        label, path = src[name]
        if name == "docker":
            repo = Path(self.cfg["run"]["repo"])
            if not any((repo / f).is_file() for f in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")):
                return 200, {"name": name, "label": label, "text": "", "missing": True, "truncated": False}
            try:
                r = self.logs_run(["docker", "compose", "logs", "--tail", "200", "--no-color"], cwd=str(repo),
                                  env={**os.environ, "DOCKER_CONTEXT": "desktop-linux"}, capture_output=True,
                                  text=True, timeout=10)
                text = (r.stdout or "") + (r.stderr or "")
            except Exception as e:
                text = f"docker compose logs failed: {type(e).__name__}"
        else:
            try:
                size = path.stat().st_size
                with open(path, "rb") as fh:
                    fh.seek(max(0, size - self.LOG_TAIL))
                    text = fh.read().decode("utf-8", "replace")
            except OSError:
                return 200, {"name": name, "label": label, "text": "", "missing": True, "truncated": False}
        truncated = len(text) > self.LOG_TAIL or (name != "docker" and size > self.LOG_TAIL)
        text = redact(text[-self.LOG_TAIL:])
        return 200, {"name": name, "label": label, "text": text, "missing": False, "truncated": truncated}

    # ---- stop / restart: only the run.sh tree that runs THIS view's config, however it was started ----
    RUN_SUBS = {"run", "watchdog", "doctor", "is-done", "note", "status"}

    def run_pids(self) -> list[int]:
        """run.sh processes for this config and everything below them. A process belongs to this run only if its own
        config argument is this config file (relative arguments are resolved against that process's folder)."""
        cfgp = str(Path(self.cfg["_path"]).resolve())
        try:
            out = subprocess.run(["ps", "-axo", "pid=,ppid=,command="], capture_output=True, text=True, timeout=5).stdout
        except Exception:
            return []
        procs = {}
        for ln in out.splitlines():
            parts = ln.split(None, 2)
            if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
                procs[int(parts[0])] = (int(parts[1]), parts[2])
        me = os.getpid()

        def cwd(pid):
            try:
                r = subprocess.run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], capture_output=True, text=True, timeout=5)
                return next((x[1:] for x in r.stdout.splitlines() if x.startswith("n")), None)
            except Exception:
                return None

        def names_cfg(pid, toks):
            for t in toks:
                if not t.endswith((".yaml", ".yml")):
                    continue
                if t.startswith("/"):
                    if str(Path(t).resolve()) == cfgp:
                        return True
                elif Path(t).name == Path(cfgp).name:
                    c = cwd(pid)
                    if c and str((Path(c) / t).resolve()) == cfgp:
                        return True
            return False
        roots = set()
        for pid, (ppid, cmd) in procs.items():
            toks = cmd.split()
            if pid == me:
                continue
            is_sub = "-m" in toks and "proofline" in toks and any(t in self.RUN_SUBS for t in toks)
            is_sh = any(t.endswith("run.sh") for t in toks)
            if not (is_sub or is_sh) or not names_cfg(pid, toks):
                continue
            top = pid
            while procs.get(procs.get(top, (0, ""))[0], (0, ""))[1] and \
                    any(t.endswith("run.sh") for t in procs[procs[top][0]][1].split()):
                top = procs[top][0]
            roots.add(top)
        kids: dict[int, list[int]] = {}
        for pid, (ppid, _) in procs.items():
            kids.setdefault(ppid, []).append(pid)
        found, todo = [], list(roots)
        while todo:
            p = todo.pop()
            if p in found or p == me:
                continue
            found.append(p)
            todo.extend(kids.get(p, []))
        return found

    stopping = False

    def _term_and_wait(self, pids: list[int], wait_s: float = 20.0):
        for p in pids:
            try:
                os.kill(p, signal.SIGTERM)
            except OSError:
                pass
        end = time.time() + wait_s
        while time.time() < end:
            if self.proc is not None:
                self.proc.poll()  # reap our own child so it does not linger as a zombie
            if not self.run_pids():
                return
            time.sleep(0.3)
        for p in self.run_pids():
            try:
                os.kill(p, signal.SIGKILL)
            except OSError:
                pass

    def stop(self, b=None, then_start: bool = False, then=None):
        """Stop this config's run; then (optionally) run `then()` once nothing is left, or start fresh."""
        if then is None and then_start:
            then = lambda: self.start({"fresh": True})  # noqa: E731
        with self.lock:
            if self.stopping:
                return 409, {"error": "already stopping"}
            pids = self.run_pids()
            if pids:
                self.stopping = True
        if not pids:
            if then:
                return then()
            return 409, {"error": "no run of this config is running"}

        def work():
            try:
                self._term_and_wait(pids)
            finally:
                self.stopping = False
            if then:
                time.sleep(1)
                then()
        threading.Thread(target=work, daemon=True).start()
        return 200, {"ok": True, "stopping": len(pids), "restart": bool(then)}

    def restart(self, b=None):
        return self.stop(b, then_start=True)

    def reported_done_at(self) -> float | None:
        """When this run told the scoreboard it is done (floor.done in events.jsonl), if the scoreboard is on.
        Reopening such a run sends `working` again, which clears our finish time and rank there."""
        if not ((self.cfg.get("report") or {}).get("floor") or {}).get("url"):
            return None
        try:
            with open(Path(self.cfg["run"]["run_dir"]) / "events.jsonl", "rb") as fh:
                last = None
                for ln in fh:
                    if b'"floor.done"' in ln:
                        try:
                            last = float(json.loads(ln).get("ts") or 0) or None
                        except ValueError:
                            pass
                return last
        except OSError:
            return None

    def retry_failed(self, b=None):
        """Give every failed task a new set of tries and carry on from where the run stopped (never --fresh).
        Passed work stays on main; tasks replaced by a newer story (stale) stay as they are."""
        from .config import hard_stop_ts
        st_path = Path(self.cfg["run"]["run_dir"]) / "state.json"
        st = read_json(st_path, {}) or {}
        one = (b or {}).get("task")
        if one is not None:  # a single task: its id must be one of the run's own tasks, and it must have failed
            if not isinstance(one, str):
                return 400, {"error": "task must be a task id"}
            t = next((x for x in st.get("tasks", []) if x.get("id") == one), None)
            if t is None:
                return 404, {"error": "no such task"}
            if t.get("status") not in FAILED:
                return 409, {"error": f"{one} has not failed (it is {t.get('status')})"}
            ids = [one]
        else:
            ids = [t.get("id") for t in st.get("tasks", []) if t.get("status") in FAILED]
        if not ids:
            return 409, {"error": "no failed tasks to retry"}
        done_at = self.reported_done_at()
        if done_at and not (b or {}).get("clear_finish") is True:
            when = time.strftime("%I:%M %p", time.localtime(done_at)).lstrip("0")
            return 409, {"needs_confirm": True, "error": f"This run already reported done at {when}; retrying clears "
                                                        "that finish time on the scoreboard"}
        if not self.cfg["run"].get("hard_stop") and not self.cfg["run"].get("budget_minutes"):
            return 400, {"error": "set a freeze time first"}
        new_stop = hard_stop_ts(self.cfg, time.time())
        if new_stop - time.time() < 10 * 60:
            return 409, {"error": "less than 10 minutes before the freeze time: set a later freeze time first"}

        def requeue_and_resume():
            st = read_json(st_path, {}) or {}  # read again: the stopped run saved its last state on the way out
            done = []
            for t in st.get("tasks", []):
                if t.get("status") in FAILED and t.get("id") in ids:
                    requeue_for_retry(t)
                    done.append(t.get("id"))
            st["hard_stop"] = new_stop
            st["restarts"] = 0
            if st.get("phase") in ("final", "report", "done"):
                st["phase"] = "tasks"
                st.pop("final", None)
            write_json(st_path, st)
            try:
                (st_path.parent / "FINALIZING").unlink()
            except OSError:
                pass
            from .evidence import Evidence
            Evidence(self.cfg["run"]["run_dir"], quiet=True).emit(
                "human.intervention", what=(f"a human asked to retry {done[0]}: " + " | ".join(
                    str(n) for n in (next((x for x in st.get("tasks", []) if x.get("id") == done[0]), {}).get("notes")
                                     or [])[-1:])[:200] if one is not None and done
                    else f"a human asked to retry failed tasks: {', '.join(map(str, done))}"),
                via="ui")
            return self.start({"fresh": False})
        code, res = self.stop(then=requeue_and_resume)
        if code == 200 and "stopping" in res:
            res = {**res, "tasks": ids, "note": "stopping the run first; failed tasks are re-queued once it is down"}
        elif code == 200:
            res = {**res, "tasks": ids}
        return code, res

    def stop_for_tests(self):
        if self.proc and self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)
            self.proc.wait(5)


def make_server(cfg: dict, host: str = "127.0.0.1", port: int = 8790) -> ThreadingHTTPServer:
    snap = Snapshotter(cfg)
    control = Control(cfg) if cfg.get("_path") else None
    actions = {"/api/setup": "setup", "/api/clone": "clone", "/api/start": "start", "/api/answer": "answer",
               "/api/story": "story", "/api/stop": "stop", "/api/restart": "restart",
               "/api/retry": "retry_failed"}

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

        def _json(self, code: int, obj):
            self._send(code, "application/json", json.dumps(obj).encode())

        def _local(self) -> bool:
            p = self.server.server_port
            return self.headers.get("Host") in (f"127.0.0.1:{p}", f"localhost:{p}")

        def do_GET(self):  # only these routes; nothing else from disk is ever served
            path = self.path.split("?", 1)[0]
            if not self._local():  # a page on another host name (DNS rebinding) reads nothing
                return self._send(403, "text/plain", b"forbidden")
            try:
                if path in ("/", "/index.html"):
                    self._send(200, "text/html; charset=utf-8", PAGE.read_bytes())
                elif path == "/api/transcript":
                    if self.headers.get("X-Proofline") != "1" or control is None:
                        return self._json(403, {"error": "forbidden"})
                    q = dict(p.split("=", 1) for p in self.path.partition("?")[2].split("&") if "=" in p)
                    self._json(*control.transcript(q.get("name")))
                elif path in ("/api/requirements", "/api/task"):
                    if self.headers.get("X-Proofline") != "1" or control is None:
                        return self._json(403, {"error": "forbidden"})
                    q = dict(p.split("=", 1) for p in self.path.partition("?")[2].split("&") if "=" in p)
                    import urllib.parse
                    self._json(*(control.requirements() if path == "/api/requirements"
                                 else control.task_detail(urllib.parse.unquote(q.get("id", "")))))
                elif path == "/api/logs":
                    if self.headers.get("X-Proofline") != "1" or control is None:
                        return self._json(403, {"error": "forbidden"})
                    q = dict(p.split("=", 1) for p in self.path.partition("?")[2].split("&") if "=" in p)
                    self._json(*control.logs(q.get("name")))
                elif path == "/api/snapshot":
                    s = snap.build()
                    s["control"] = control.status() if control else None
                    self._json(200, apply_run_state(s))
                else:
                    self._send(404, "text/plain", b"not found")
            except Exception as e:  # a broken snapshot must not kill the server
                self._send(500, "text/plain", f"snapshot error: {type(e).__name__}".encode())

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            # Only the page itself may act: the address must be this machine and the page's own header present.
            # A web page elsewhere cannot set the header without a preflight we never answer.
            if not self._local() or self.headers.get("X-Proofline") != "1":
                return self._json(403, {"error": "forbidden"})
            if path not in actions or control is None:
                return self._json(404, {"error": "not found"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 300_000:
                    return self._json(413, {"error": "too large"})
                body = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(body, dict):
                    return self._json(400, {"error": "bad request"})
                code, res = getattr(control, actions[path])(body)
            except Exception as e:
                code, res = 500, {"error": f"{type(e).__name__}: {e}"[:300]}
            self._json(code, res)

    srv = ThreadingHTTPServer((host, port), Handler)
    srv.control = control
    return srv


def serve(cfg: dict, host: str = "127.0.0.1", port: int = 8790):
    srv = make_server(cfg, host, port)
    print(f"Proofline factory floor: http://{host}:{srv.server_port}  (Ctrl-C stops the UI, not the factory)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
