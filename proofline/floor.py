"""Live status for an event scoreboard ("Factory Floor" style): POST small JSON events over HTTP.

Everything is read from the run directory (state.json, events.jsonl, llm_calls.jsonl), so the reporter
works from any process. The watchdog runs it on a timer outside the agent loop; the orchestrator sends
`done` itself at the end. A report can never raise: every error is swallowed, with a 5 second timeout.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path

from .util import read_json

STAGES = ["baseline", "spec", "plan", "build", "final-gate", "report"]
PHASE_TO_STAGE = {"baseline": "baseline", "spec": "spec", "plan": "plan", "tasks": "build",
                  "final": "final-gate", "report": "report", "done": "report"}
DONE_STATES = ("passed", "already-satisfied")
HUMAN_KINDS = ("human.intervention", "human.answer")


def _cfg(cfg: dict) -> dict:
    return (cfg.get("report") or {}).get("floor") or {}


USER_AGENT = "proofline-factory/1.0"


def _token(f: dict) -> str:
    """The team token: env var token_env (default FACTORY_TOKEN), else token_file (a 0600 file), else token."""
    t = os.environ.get(f.get("token_env") or "FACTORY_TOKEN")
    if not t and f.get("token_file"):
        try:
            t = open(os.path.expanduser(f["token_file"]), encoding="utf-8").read()
        except OSError:
            t = ""
    return (t or f.get("token") or "").strip()


def enabled(cfg: dict) -> bool:
    f = _cfg(cfg)
    return bool(f.get("url")) and bool(_token(f))


def post(cfg: dict, event: dict) -> int | None:
    """Send one event. Returns the HTTP status, or None if it could not be sent. Never raises."""
    try:
        f = _cfg(cfg)
        url = f.get("url")
        token = _token(f)
        if not url or not token:
            return None
        body = json.dumps(event, ensure_ascii=False).encode("utf-8")[:32000]
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Authorization": f"Bearer {token}", "Content-Type": "application/json",
            "User-Agent": USER_AGENT})  # some fronts refuse Python's default agent with 403
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return None


def _jsonl(path: Path) -> list[dict]:
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        pass
    return out


def _repo_url(cfg: dict) -> str | None:
    f = _cfg(cfg)
    if f.get("repo_url"):
        return f["repo_url"]
    try:
        u = subprocess.run(["git", "remote", "get-url", cfg["run"].get("remote") or "origin"], cwd=cfg["run"]["repo"],
                           capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return None
    if u.startswith("git@github.com:"):
        u = "https://github.com/" + u.split(":", 1)[1]
    if "@" in u.split("//", 1)[-1].split("/", 1)[0]:  # never send credentials embedded in a remote URL
        scheme, rest = u.split("//", 1)
        u = scheme + "//" + rest.split("@", 1)[1]
    return u[:-4] if u.endswith(".git") else (u or None)


def _now_line(st: dict, events: list[dict]) -> str:
    running = [t for t in st.get("tasks", []) if t.get("status") == "running"]
    if running:
        t = running[0]
        return f"{t['id']} attempt {t.get('attempts', 1)}: {t.get('title', '')}"[:200]
    labels = {"phase.baseline": "Installing and running the existing tests", "phase.spec": "Reading the problem statement",
              "phase.plan": "Splitting the requirements into tasks", "cr.noticed": "A new story arrived: re-planning",
              "cr.applied": "New story planned", "cr.waiting": "All tasks done; watching for new stories",
              "phase.final": "Final gate: full test suite on main", "human.question": "Asked a human to confirm its assumptions",
              "human.no_answer": "No answer: keeping its assumptions on purpose", "human.answer": "Got an answer from a human",
              "browser.check": "Clicked through the app in a browser", "run.finished": "Writing the report",
              "checkpoint.green": "Checkpoint green and pushed", "checkpoint.reverted": "Checkpoint regressed: rolled back"}
    for e in reversed(events[-200:]):
        if e.get("kind") in labels:
            return labels[e["kind"]]
    return f"Phase: {st.get('phase', 'starting')}"


def snapshot(cfg: dict) -> dict:
    """The heartbeat body, built only from files in the run directory."""
    rd = Path(cfg["run"]["run_dir"])
    st = read_json(rd / "state.json", {}) or {}
    events = _jsonl(rd / "events.jsonl")
    phase = st.get("phase") or "baseline"
    tasks = [t for t in st.get("tasks", []) if t.get("status") not in ("superseded", "skipped")]
    done = sum(1 for t in tasks if t.get("status") in DONE_STATES)
    tests = (st.get("final") or {}).get("tests") or st.get("last_green_tests") or st.get("baseline") or {}
    by_model: dict[str, dict] = {}
    calls = 0
    for r in _jsonl(rd / "llm_calls.jsonl"):
        if r.get("cached"):
            continue
        calls += 1
        m = str(r.get("model") or "?").split("/", 1)[-1]
        b = by_model.setdefault(m, {"model": m, "input_tokens": 0, "output_tokens": 0})
        b["input_tokens"] += int(r.get("prompt_tokens") or 0)
        b["output_tokens"] += int(r.get("completion_tokens") or 0)
    human = sum(1 for e in events if e.get("kind") in HUMAN_KINDS)  # same count as the run report
    pending_question = False
    for e in events:
        if e.get("kind") == "human.question":
            pending_question = True
        elif e.get("kind") in ("human.answer", "human.no_answer"):
            pending_question = False
    status = "working"
    if phase == "done":
        status = "done"
    elif pending_question:
        status = "waiting_on_human"
    elif st.get("restarts", 0) >= 4:
        status = "blocked"
    hb = {"type": "heartbeat", "stage": PHASE_TO_STAGE.get(phase, "build"), "status": status,
          "now": _now_line(st, events), "progress": {"done": done, "total": len(tasks)},
          "agents_active": sum(1 for t in tasks if t.get("status") == "running") or (0 if phase == "done" else 1),
          "human_interventions": human,
          "usage": {"llm_calls": calls, "by_model": list(by_model.values())}}
    if tests.get("passed") is not None:
        hb["tests"] = {"passed": int(tests.get("passed") or 0),
                       "failed": int(tests.get("failed") or 0) + int(tests.get("errors") or 0)}
    links = {}
    repo = _repo_url(cfg)
    if repo:
        links["repo"] = repo
    if _cfg(cfg).get("deploy_url"):
        links["deploy"] = _cfg(cfg)["deploy_url"]
    if links:
        hb["links"] = links
    return hb


class Reporter:
    """Timer-driven reporter. Call tick() often (the watchdog loop does, every 5 s): it sends the pipeline once,
    a stage_change as soon as the stage moves, and a heartbeat every `interval_s` seconds."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.interval = float(_cfg(cfg).get("interval_s") or 60)
        self.sent_pipeline = False
        self.last_stage = None
        self.last_beat = 0.0

    def tick(self):
        if not enabled(self.cfg):
            return
        try:
            st = read_json(Path(self.cfg["run"]["run_dir"]) / "state.json", {}) or {}
            if not st.get("started_at"):
                return  # no run has started (or it crashed before starting): never tell the board we are working
            if time.time() > float(st.get("hard_stop") or 0) + 60:
                return  # past this run's freeze: a "working" now would clear the finish we already reported
            hb = snapshot(self.cfg)
            if hb["status"] == "done":
                return  # `done` is sent once by the orchestrator (send_done); a later "working" would clear it
            if not self.sent_pipeline:
                if post(self.cfg, {"type": "pipeline", "stages": STAGES, "stage": hb["stage"]}) in (200, 201, 202):
                    self.sent_pipeline = True
            if hb["stage"] != self.last_stage:
                post(self.cfg, {**hb, "type": "stage_change"})
                self.last_stage = hb["stage"]
                self.last_beat = time.time()
            elif time.time() - self.last_beat >= self.interval:
                post(self.cfg, hb)
                self.last_beat = time.time()
        except Exception:
            pass


def run_active(cfg: dict, fresh_s: float = 120) -> bool:
    """A factory run is reporting for itself: its heartbeat file is recent."""
    hb = Path(cfg["run"]["run_dir"]) / "heartbeat.json"
    try:
        return time.time() - hb.stat().st_mtime < fresh_s
    except OSError:
        return False


def standby(cfg: dict, message: str = "Factory online, waiting for the problem statement",
            stop=lambda: False) -> int:
    """Before a run: keep the scoreboard tile alive (it marks a team STALLED after 3 quiet minutes) with an honest
    heartbeat. Hands over as soon as a run's own reporter is active. Returns the number of heartbeats sent."""
    if not enabled(cfg):
        return 0
    interval = float(_cfg(cfg).get("interval_s") or 60)
    post(cfg, {"type": "pipeline", "stages": STAGES, "stage": STAGES[0]})
    n = 0
    while not stop() and not run_active(cfg):
        post(cfg, {"type": "heartbeat", "stage": STAGES[0], "status": "working", "now": message[:200],
                   "agents_active": 0, "human_interventions": 0, "progress": {"done": 0, "total": 0}})
        n += 1
        end = time.time() + interval
        while time.time() < end and not stop() and not run_active(cfg):
            time.sleep(2)
    return n


def send_done(cfg: dict, message: str) -> int | None:
    try:
        hb = snapshot(cfg)
        hb.update(type="done", status="done", message=message[:200], now=message[:200])
        return post(cfg, hb)
    except Exception:
        return None
