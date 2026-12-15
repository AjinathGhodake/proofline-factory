"""The factory state machine. Code owns control flow; the model only fills checked slots.
Phases: baseline -> spec -> plan -> tasks (+ change requests) -> final -> report -> done. Resumable."""
from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

from . import gates
from .agent_context import project_docs
from .config import hard_stop_ts
from .cr import CRWatcher, sha_short
from .evidence import Evidence
from .llm import LLM
from .protocol import extract_json
from .repo import Git, list_files, repo_map
from . import browser, floor, messages
from .report import write_handover, write_pack
from .spec import diff_requirements, make_requirements, plan_tasks, requirements_md
from .toolchain import detect, is_test_path, wrap
from .util import clock, log_command, read_json, run as run_cmd, trim_output, write_json
from .worker import fix_regression, run_task

DONE_STATES = ("passed", "already-satisfied")
FAILED = ("blocked", "failed", "reverted")


def requeue_for_retry(t: dict, human: bool = True, guidance: str | None = None) -> str:
    """Put a failed task back in the queue with what went wrong last time. A human retry (UI, message) starts the
    try counter again and is counted apart; an automatic one counts a retry and starts on the next model.
    Returns the reason given to the model."""
    why = " | ".join(str(n) for n in (t.get("notes") or [])[-2:])[:900]
    t.update(status="pending", not_before=0,
             retry_context=f"This task was tried before and did not pass. What went wrong last time: {why}. "
                           "Do not repeat that approach; read the current code again, it may have changed.")
    if human:
        # attempts=0 is the pipeline worker's per-try counter; the agent path only counts it up and
        # keys its cache and history on attempt_no, so nothing there relies on the reset
        t.update(attempts=0, retries=t.get("retries", 0), human_retries=t.get("human_retries", 0) + 1)
    else:
        t.update(retries=t.get("retries", 0) + 1, start_after=t.get("last_model"))
    if guidance:
        t.setdefault("guidance", []).append(guidance)
    return why


class Ctx:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.root = Path(cfg["run"]["repo"])
        self.run_dir = Path(cfg["run"]["run_dir"])
        self.run_dir.mkdir(parents=True, exist_ok=True)
        (self.run_dir / "spec").mkdir(exist_ok=True)
        self.lock = threading.RLock()
        self.ev = Evidence(self.run_dir)
        self.state: dict = read_json(self.run_dir / "state.json", {}) or {}
        r = cfg["run"]
        self.git = Git(self.root, r.get("author_name"), r.get("author_email"), r.get("no_verify", True))
        self.tc: dict = self.state.get("toolchain") or {}
        self.llm: LLM | None = None
        self.container = self.state.get("container")

    # -- persistence
    def save(self):
        with self.lock:
            write_json(self.run_dir / "state.json", self.state)

    def beat(self, note: str = ""):
        write_json(self.run_dir / "heartbeat.json", {"ts": time.time(), "pid": os.getpid(), "note": note})

    # -- execution
    def sh(self, cmd: str, timeout: float):
        c, env = wrap(cmd, self.root, self.cfg["exec"], self.container)
        res = run_cmd(c, self.root, timeout, env)
        log_command(self.run_dir / "logs", cmd, res)
        return res

    def files(self) -> list[str]:
        return list_files(self.root)

    # -- clock
    def hard_stop(self) -> float:
        return self.state["hard_stop"]

    def margin(self, key: str) -> float:
        return float((self.state.get("margins") or {}).get(key, self.cfg["run"][key]))

    def stop_new_at(self) -> float:
        return self.hard_stop() - self.margin("stop_new_tasks_min") * 60

    def final_gate_at(self) -> float:
        return self.hard_stop() - self.margin("final_gate_min") * 60

    def force_at(self) -> float:
        return self.hard_stop() - self.margin("force_finalize_min") * 60

    # -- policy helpers
    def full_suite_now(self) -> bool:
        b = self.state.get("baseline") or {}
        if float(b.get("duration") or 0) <= float(self.cfg["tasks"]["full_suite_max_s"]):
            return True
        every = max(1, int(self.cfg["tasks"]["full_suite_every"]) if b.get("duration", 0) < 60 else 3)
        return (self.state.get("passed_since_cp", 0) + 1) % every == 0

    def stale_test_files(self, t: dict) -> list[str]:
        out = []
        for o in self.state.get("tasks", []):
            if o["status"] == "stale" and set(o["req_ids"]) & set(t["req_ids"]):
                out += o.get("tests_created") or []
        return out


# ====================================================================== phases

def effective_margins(cfg: dict, total_min: float) -> dict:
    """The defaults (30/25/8 min) suit a 2-hour run. Short runs scale them so work can actually start."""
    r = cfg["run"]
    m = {k: float(r[k]) for k in ("stop_new_tasks_min", "final_gate_min", "force_finalize_min")}
    if m["stop_new_tasks_min"] > 0.4 * total_min:
        f = 0.25 * total_min / m["stop_new_tasks_min"]
        m = {k: round(v * f, 2) for k, v in m.items()}
    return m


def _tag_prefix(ctx) -> str:
    """Checkpoint and final tags live under run.tag_prefix (default "proofline"), so a second run on another branch
    never overwrites the first run's evidence tags."""
    return str(ctx.cfg["run"].get("tag_prefix") or "proofline").strip("/")


def adopt_config_freeze(ctx) -> bool:
    """On resume, the freeze time in the CURRENT config wins over the one saved when the run started, as long as
    it is still ahead: a corrected freeze must not leave a resumed run finalizing at the old, past time."""
    st, hs = ctx.state, ctx.cfg["run"].get("hard_stop")
    if not hs or st.get("phase") in ("report", "done") or not st.get("started_at"):
        return False
    try:
        new = hard_stop_ts(ctx.cfg, time.time())
    except Exception:  # the configured time has passed too: keep what the run had
        return False
    if abs(new - float(st.get("hard_stop") or 0)) < 30:
        m = effective_margins(ctx.cfg, (new - st["started_at"]) / 60)
        if m != st.get("margins"):  # same freeze, new end-of-run margins in the config: use them
            st["margins"] = m
            ctx.ev.emit("run.margins_updated", margins_min=m)
            return True
        return False
    old = st.get("hard_stop")
    st["hard_stop"] = new
    st["margins"] = effective_margins(ctx.cfg, (new - st["started_at"]) / 60)
    if st.get("phase") == "final" and not st.get("final"):
        st["phase"] = "tasks" if st.get("tasks") else "spec"
    ctx.ev.emit("run.freeze_updated", old=clock(old) if old else None, new=clock(new))
    return True


def _start(ctx: Ctx):
    cfg, st = ctx.cfg, ctx.state
    started = time.time()
    ctx.git.ensure_excludes([".venv/", "node_modules/", "__pycache__/", ".pytest_cache/", "factory-logs/"])
    dirty = ctx.git.has_changes()
    if dirty:  # reverts use reset --hard: commit what was there so nothing of the user's is ever lost
        ctx.git.commit_all("proofline: snapshot of the working tree before the run")
    st.update(
        phase="baseline", started_at=started, hard_stop=hard_stop_ts(cfg, started), start_sha=ctx.git.head(),
        branch=ctx.git.branch(), config_hash=cfg["_hash"], allowlist=sorted(LLM(cfg, ctx.run_dir).allow),
        models=sorted({m for refs in cfg["models"]["roles"].values() for m in refs}), req_version=1, tasks=[], crs=[],
        cp_n=0, last_green_sha=None, passed_since_cp=0, stale_tests=[], limitations=[], restarts=0,
    )
    st["last_green_sha"] = st["start_sha"]
    st["margins"] = effective_margins(cfg, (st["hard_stop"] - started) / 60)
    brief_path = cfg["run"].get("brief")
    brief = Path(brief_path).read_text(encoding="utf-8") if brief_path and Path(brief_path).exists() else ""
    (ctx.run_dir / "spec" / "brief.md").write_text(brief, encoding="utf-8")
    ctx.save()
    ctx.ev.emit("run.start", start_sha=st["start_sha"], branch=st["branch"], hard_stop=clock(st["hard_stop"]),
                config_hash=cfg["_hash"], allowlist=st["allowlist"], models=st["models"], pid=os.getpid(),
                stdin_is_tty=sys.stdin.isatty() if sys.stdin else False, repo_dirty_at_start=dirty,
                brief_chars=len(brief), margins_min=st["margins"])
    if not brief.strip():
        raise SystemExit("run.brief is missing or empty: write the problem statement to the brief file first")


def _probe(ctx: Ctx):
    try:
        t0 = time.time()
        rep = ctx.llm.chat("plan", [{"role": "user", "content": 'Reply with exactly this JSON: {"ok": true}'}],
                           max_tokens=200, tag="probe")
        ok = extract_json(rep.text).get("ok") is True
        ctx.ev.emit("run.probe", model=rep.model, json_ok=ok, latency_s=round(time.time() - t0, 1))
    except Exception as e:
        ctx.ev.emit("run.probe", ok=False, error=str(e)[:300])


def ensure_container(ctx: Ctx):
    ex = ctx.cfg["exec"]
    if ex.get("mode") != "docker":
        return
    name = f"proofline-{ctx.root.name}".lower()
    env = {"DOCKER_CONTEXT": ex.get("docker_context") or "desktop-linux"}
    alive = run_cmd(f"docker inspect -f '{{{{.State.Running}}}}' {name}", ctx.root, 30, env)
    if alive.code != 0 or "true" not in alive.out:
        run_cmd(f"docker rm -f {name}", ctx.root, 30, env)
        r = run_cmd(f"docker run -d --name {name} -v {ctx.root}:/w -w /w {ex['image']} sleep infinity", ctx.root, 300, env)
        if r.code != 0:
            raise SystemExit(f"could not start the toolchain container: {r.out[-500:]}")
    ctx.container = name
    ctx.state["container"] = name


def suite_broken(r: dict) -> list[str] | None:
    """The runner started but no test ran (a missing package, bad config): every task gate would fail. Returns
    the telling output lines, or None when the suite ran."""
    found = int(r.get("passed") or 0) + int(r.get("failed") or 0) + int(r.get("errors") or 0)
    if r.get("code") in (0, None) or r.get("timed_out") or found:
        return None
    return [ln.strip() for ln in r.get("output", "").splitlines()
            if any(k in ln.lower() for k in ("cannot find", "missing", "not found", "error:", "econnrefused"))][:4]


def phase_baseline(ctx: Ctx, watcher):
    st = ctx.state
    ctx.ev.emit("phase.baseline")
    tc = detect(ctx.root, ctx.cfg["exec"])
    ctx.tc = tc
    st["toolchain"] = tc
    ensure_container(ctx)
    ctx.save()
    if tc.get("install"):
        ctx.beat("install")
        r = ctx.sh(tc["install"], float(ctx.cfg["exec"]["install_timeout_s"]))
        ctx.ev.emit("baseline.install", code=r.code, seconds=round(r.duration, 1), cmd=tc["install"][:200])
        if r.code != 0:
            st["limitations"].append(f"dependency install exited {r.code}: {trim_output(r.out, 400)}")
    ctx.beat("baseline tests")
    r1 = gates.run_tests(ctx)
    failing, flaky = set(r1.get("failing", [])), set()
    if (r1.get("failed") or r1.get("errors") or r1.get("code")) and not r1.get("timed_out") and r1.get("parsed"):
        ctx.beat("baseline tests (rerun for flakes)")
        r2 = gates.run_tests(ctx)
        f2 = set(r2.get("failing", []))
        flaky = failing ^ f2
        failing = failing & f2
    no_runner = (not r1.get("parsed") and r1.get("code") not in (0, 5)
                 and ("not found" in r1.get("output", "") or r1.get("code") == 127))
    if no_runner or not tc.get("test"):
        st["test_mode"] = "none"
        st["limitations"].append("the test suite could not be run; tasks were gated on syntax and the guard only")
        tc["test"] = ""
    else:
        st["test_mode"] = "tests"
        hints = suite_broken(r1)
        if hints is not None:
            st["suite_broken"] = True
            st["limitations"].append("the existing test suite could not run at the start (exit "
                                     f"{r1.get('code')}, no test ran): " + " | ".join(hints)[:400])
            ctx.ev.emit("baseline.suite_broken", code=r1.get("code"), hints=hints)
            print("\n!! BASELINE: the test suite exits with no test run. Check the install command. "
                  + " | ".join(hints)[:300] + "\n", flush=True)
    base = {k: r1.get(k) for k in ("passed", "failed", "errors", "skipped", "code", "parsed", "duration", "cmd", "timed_out")}
    base.update(failing=sorted(failing), flaky=sorted(flaky))
    st["baseline"] = base
    write_json(ctx.run_dir / "baseline.json", base | {"output_tail": trim_output(r1.get("output", ""), 4000)})
    ctx.ev.emit("baseline.done", result=gates.summarize(r1), pre_existing_failures=len(failing), flaky=len(flaky),
                seconds=r1.get("duration"), test_mode=st["test_mode"], lang=tc.get("lang"), framework=tc.get("framework"))
    types = gates.type_errors(ctx)
    if types is not None:
        st["type_baseline"] = {k: len(v) for k, v in types.items()}
        ctx.ev.emit("baseline.types", errors=sum(len(v) for v in types.values()), cmd=tc["typecheck"])
    st["phase"] = "spec"
    ctx.save()


def _overview(ctx: Ctx) -> str:
    files = ctx.files()
    return f"PROJECT DOCS:\n{project_docs(ctx)}\n\nFILES:\n" + repo_map(ctx.root, files, is_test_path, 5000)


def phase_spec(ctx: Ctx, watcher):
    st = ctx.state
    ctx.ev.emit("phase.spec")
    ctx.beat("spec")
    brief = (ctx.run_dir / "spec" / "brief.md").read_text(encoding="utf-8")
    res = make_requirements(ctx, brief, _overview(ctx))
    st["requirements"] = res["requirements"]
    st["assumptions"] = res.get("assumptions", [])
    st["req_history"] = [{"version": 1, "at": time.time(), "requirements": res["requirements"]}]
    (ctx.run_dir / "spec" / "requirements.v1.md").write_text(
        requirements_md(res["requirements"], 1, st["assumptions"]), encoding="utf-8")
    ctx.ev.emit("spec.done", requirements=len(res["requirements"]), assumptions=len(st["assumptions"]),
                ids=[r["id"] for r in res["requirements"]])
    ask_human(ctx)
    st["phase"] = "plan"
    ctx.save()


def answer_path(cfg) -> Path:
    return Path(cfg["run"]["run_dir"]) / "ANSWER.txt"


def ask_human(ctx: Ctx):
    """Where the brief was unclear the spec wrote assumptions. With ask.wait_s > 0 the factory asks a person to
    confirm or correct them (status waiting_on_human), waits that long, then goes on; with no answer it keeps
    its assumptions on purpose. Either way the decision is written down."""
    st = ctx.state
    qs = st.get("assumptions") or []
    wait = float((ctx.cfg.get("ask") or {}).get("wait_s") or 0)
    if not qs or wait <= 0 or st.get("asked"):
        return
    st["asked"] = True
    ap = answer_path(ctx.cfg)
    ap.unlink(missing_ok=True)
    text = "The brief was unclear. I assumed:\n" + "\n".join(f"{i}. {q}" for i, q in enumerate(qs, 1))
    (ctx.run_dir / "QUESTIONS.md").write_text(text + f"\n\nAnswer with: proofline answer <config> \"...\" "
                                             f"(waiting up to {int(wait)} s)\n", encoding="utf-8")
    ctx.ev.emit("human.question", questions=qs, wait_s=wait)
    ctx.save()
    print(f"\nQUESTION for a human (answer within {int(wait)} s with `proofline answer`):\n{text}\n", flush=True)
    end = time.time() + wait
    while time.time() < end:
        ctx.beat("waiting on human")
        if ap.exists():
            ans = ap.read_text(encoding="utf-8").strip()
            if ans and ans not in (st.get("answers_seen") or []):
                r = messages.route(ctx, ans)
                if r.get("kind") == "question":  # a question back, not an answer: reply and keep waiting
                    st.setdefault("answers_seen", []).append(ans)
                    messages.record(ctx, _answer_cr(ans), r, "answered", messages.answer_question(ctx, ans))
                    ctx.save()
                    time.sleep(2)
                    continue
                if r.get("kind") not in ("answer", None) and not r.get("fallback"):  # a story, command or hint
                    st.setdefault("answers_seen", []).append(ans)
                    cr = _answer_cr(ans, r)
                    try:
                        apply_message(ctx, cr)
                    except Exception as e:  # a story that failed to apply must not stop the wait
                        _cr_failed(ctx, cr, e)
                    time.sleep(2)
                    continue
                messages.record(ctx, _answer_cr(ans), r, "applied as the answer to the open questions")
                st.setdefault("answers", []).append(ans)
                st["assumptions"] = [f"Human answer to the open questions: {ans}"] + qs
                ctx.save()
                return
        time.sleep(2)
    ctx.ev.emit("human.no_answer", decision="kept the assumptions above, on purpose")


def requeue_blocked(ctx) -> bool:
    """The queue is empty and there is time left: retry each blocked task with a different approach. The first
    automatic retry starts on the next model after the one that answered last; the second splits the task into
    smaller chained sub-tasks. Human retries are counted apart and never use these up."""
    st = ctx.state
    limit = int(ctx.cfg["tasks"].get("retry_blocked", 2))
    need = float(ctx.cfg["tasks"].get("max_minutes", 12)) * 60 * 0.5
    if limit <= 0 or ctx.stop_new_at() - time.time() < need:
        return False
    again = [t for t in st["tasks"] if t["status"] == "blocked" and t.get("auto_retries", 0) < limit
             and not t.get("split_from")]
    changed = False
    for t in again:
        n = t.get("auto_retries", 0)
        t["auto_retries"] = n + 1
        if n == 0:
            why = requeue_for_retry(t, human=False)
            ctx.ev.emit("task.retry", task=t["id"], retry=t["retries"], why=why[:300])
            changed = True
            continue
        try:
            split_task(ctx, t, proposal=t.get("split_proposal"))
            changed = True
        except Exception as e:  # the planner failed: the task stays blocked, and this attempt is used up
            ctx.ev.emit("task.split_failed", task=t["id"], error=str(e)[:300])
    if again:
        ctx.save()
    return changed


def split_task(ctx, t: dict, guidance: str = "", proposal: list[dict] | None = None) -> list[str]:
    """Replace a task that keeps failing with 2-3 smaller sub-tasks for the same requirements, chained in order.
    The model's own split proposal (if it made one) is only a starting point: the planner still validates it."""
    st = ctx.state
    reqs = [r for r in st.get("requirements", []) if r["id"] in set(t.get("req_ids") or [])] or st.get("requirements", [])
    last = (t.get("history") or [{}])[-1]
    lines = [f"\nCONTEXT: the task below failed repeatedly as one piece. Split it into 2-3 smaller tasks for the same "
             f"requirements, in the order they should be done.",
             f"Original task: {t.get('title', '')}",
             f"Original steps: {t.get('steps', '')}",
             f"Original files: {', '.join(list(t.get('files') or []) + list(t.get('new_files') or [])) or '(none)'}",
             f"Last attempt: {json.dumps(last, default=str)[:1200]}"]
    if guidance:
        lines.append(f"Guidance: {guidance}")
    if proposal:
        lines.append("A suggested split from the failed attempt (a starting point; keep only what is sound): "
                     + json.dumps(proposal, default=str)[:1500])
    subs = _assign_ids(ctx, _plan(ctx, reqs, extra="\n".join(lines) + "\n", max_tasks=3)[:3], kind=t.get("kind", "build"))
    for i, s in enumerate(subs):
        s["req_ids"] = list(t.get("req_ids") or s["req_ids"])
        s["deps"] = [subs[i - 1]["id"]] if i else []
        for k in ("allow_test_edits", "cr_version"):
            if t.get(k) is not None:
                s[k] = t[k]
        # the end of the automatic ladder for this line of work: no retry or split of a sub-task without a person
        s["split_from"], s["auto_retries"] = t["id"], int(ctx.cfg["tasks"].get("retry_blocked", 2))
        notes = list(t.get("guidance") or []) + ([guidance] if guidance else [])
        if notes:
            s["guidance"] = notes
    ids = [s["id"] for s in subs]
    first_pending = next((i for i, x in enumerate(st["tasks"]) if x["status"] == "pending"), len(st["tasks"]))
    st["tasks"][first_pending:first_pending] = subs
    t["status"] = "superseded"
    t["superseded_by"] = ids
    write_json(ctx.run_dir / "spec" / "tasks.json", st["tasks"])
    ctx.save()
    ctx.ev.emit("task.split", task=t["id"], into=ids, why=" | ".join((t.get("notes") or [])[-2:])[:300])
    return ids


def absorb_late_answer(ctx) -> bool:
    """An answer sent after the question's wait ran out still counts: it is applied from the next task on."""
    st = ctx.state
    if not st.get("asked"):
        return False
    ap = answer_path(ctx.cfg)
    try:
        ans = ap.read_text(encoding="utf-8").strip() if ap.exists() else ""
    except OSError:
        return False
    if not ans or ans in (st.get("answers") or []) or ans in (st.get("answers_seen") or []):
        return False
    r = messages.route(ctx, ans)
    cr = _answer_cr(ans, r)
    if r.get("kind") == "question":  # answered, no state change
        st.setdefault("answers_seen", []).append(ans)
        messages.record(ctx, cr, r, "answered", messages.answer_question(ctx, ans))
        ctx.save()
        return False
    if r.get("kind") not in ("answer", None) and not r.get("fallback"):  # a story, command or hint sent as an answer
        st.setdefault("answers_seen", []).append(ans)
        try:
            apply_message(ctx, cr)
        except Exception as e:  # a story that failed to apply must not stop the tasks loop
            _cr_failed(ctx, cr, e)
        return True
    messages.record(ctx, cr, r, "applied as a late answer to the open questions")
    st.setdefault("answers", []).append(ans)
    ctx.ev.emit("human.answer_applied", text=ans[:500], late=True,
                note="answer arrived after the wait; applies to the tasks that start from now")
    ctx.save()
    return True


def _answer_cr(ans: str, r: dict | None = None) -> dict:
    """`proofline answer` text in the shape of a message, keyed by its content."""
    h = sha_short(ans)
    cr = {"key": f"answer:{h}", "source": "answer", "ref": "ANSWER.txt", "text": ans, "arrived_at": time.time(), "hash": h}
    if r is not None:
        cr["route"] = r
    return cr


def apply_message(ctx, cr: dict) -> None:
    """Act on a person's message, between tasks. The router's reading is used if the watcher stored one."""
    st = ctx.state
    r = cr.get("route") or messages.route(ctx, cr["text"])
    kind, cmd = r.get("kind"), r.get("command")
    guidance = (str(r.get("guidance") or "").strip() or str(cr.get("text") or "").strip())[:2000]
    by_id = {t.get("id"): t for t in st.get("tasks", [])}
    targets = [x for x in r.get("targets") or [] if x in by_id]  # unknown ids and requirement ids are ignored
    outcomes, replies = [], []
    if kind in ("new_story", "change_story"):
        try:
            apply_cr(ctx, cr)
        except Exception as e:
            messages.record(ctx, cr, r, f"could not apply as a story: {type(e).__name__}: {e}"[:300])
            raise
        rec = next((c for c in reversed(st.get("crs", [])) if c.get("key") == cr.get("key")), {})
        outcomes.append(f"new story {rec.get('id', '')}".strip() + (f" ({rec['status']})" if rec.get("status") else ""))
    elif kind == "task_command" and cmd in messages.COMMANDS:
        for tid in targets:
            t = by_id[tid]
            if cmd == "retry" and t.get("status") in DONE_STATES:  # green tests, but a person says the result is wrong
                requeue_for_retry(t, guidance=guidance)
                t["retry_context"] = (f"This task passed its tests and was committed, but a person says the result is wrong: "
                                      f"{guidance[:900]} Read the current code. First extend the acceptance test so it fails "
                                      "because of that problem, then fix the code. `git log -p -2 -- path/to/file` shows code that was deleted.")
                ctx.ev.emit("task.retry", task=tid, retry=t.get("retries", 0), why="a person says the result is wrong", via="message")
                outcomes.append(f"{tid} had passed: queued again to fix what you reported")
            elif t.get("status") in DONE_STATES:
                text = (f"{tid} already passed, so I didn't {cmd} it. "
                        "If the behaviour should change, send it as a change to the story.")
                messages.reply(ctx, text, cr.get("text", ""))
                replies.append(text)
                outcomes.append(f"{tid} already passed: {cmd} not applied")
            elif cmd == "retry" and t.get("status") in FAILED:
                why = requeue_for_retry(t, guidance=guidance)
                ctx.ev.emit("task.retry", task=tid, retry=t.get("retries", 0), why=why[:300], via="message")
                outcomes.append(f"{tid} queued again with the guidance")
            elif cmd == "split" and t.get("status") in ("pending",) + FAILED:
                try:
                    outcomes.append(f"split {tid} into {', '.join(split_task(ctx, t, guidance))}")
                except Exception as e:
                    ctx.ev.emit("task.split_failed", task=tid, error=str(e)[:300])
                    outcomes.append(f"could not split {tid}: {type(e).__name__}: {e}"[:300])
            elif cmd == "skip" and t.get("status") in ("pending",) + FAILED:
                t["status"] = "skipped"
                t.setdefault("notes", []).append(f"skipped by a person: {guidance}"[:600])
                outcomes.append(f"skipped {tid}")
            else:
                text = f"{tid} is {t.get('status')}, so I didn't {cmd} it."
                messages.reply(ctx, text, cr.get("text", ""))
                replies.append(text)
                outcomes.append(f"{tid} is {t.get('status')}: nothing done")
        if not targets:
            outcomes.append("no task named: nothing done")
    elif kind == "hint" and guidance:
        if targets:
            for tid in targets:
                by_id[tid].setdefault("guidance", []).append(guidance)
            outcomes.append(f"guidance added to {', '.join(targets)}")
        else:
            st.setdefault("guidance_all", []).append(guidance)
            outcomes.append("guidance added to all upcoming tasks")
    elif kind == "answer":
        text = str(cr.get("text") or "").strip()
        if text and text not in (st.get("answers") or []):
            st.setdefault("answers", []).append(text)
        outcomes.append("applied as an answer to the open questions")
    elif kind == "question":
        replies.append(messages.answer_question(ctx, cr.get("text", "")))
        outcomes.append("answered")
    else:
        outcomes.append("nothing to do")
    outcome = "; ".join(outcomes)
    if not any(m.get("key") == cr.get("key") for m in st.get("messages", [])):
        messages.record(ctx, cr, r, outcome, "\n\n".join(replies))
    if kind == "task_command":
        write_json(ctx.run_dir / "spec" / "tasks.json", st["tasks"])
    ctx.save()
    ctx.ev.emit("human.message_applied", key=cr.get("key"), kind=kind, outcome=outcome)


def clarifications(ctx) -> str:
    ans = ctx.state.get("answers") or []
    return ("\nCLARIFICATIONS FROM THE HUMAN (these override any assumption):\n" + "\n".join(f"- {a}" for a in ans) + "\n") if ans else ""


def _plan(ctx: Ctx, reqs, extra="", max_tasks=None) -> list[dict]:
    files = ctx.files()
    tests = [f for f in files if is_test_path(f)]
    rmap = repo_map(ctx.root, files, is_test_path, 12000)
    return plan_tasks(ctx, reqs, files, rmap, tests, extra=extra + clarifications(ctx), docs=project_docs(ctx),
                      max_tasks=max_tasks or int(ctx.cfg["tasks"]["max_tasks"]))


def _assign_ids(ctx: Ctx, tasks: list[dict], cr_version=None, kind="build") -> list[dict]:
    n = len(ctx.state.get("tasks", []))
    for i, t in enumerate(tasks, 1):
        t.update(id=f"T{n + i:02d}", status="pending", attempts=0, kind=t.get("kind", kind), cr_version=cr_version,
                 tests_added=[], notes=[])
    return tasks


def phase_plan(ctx: Ctx, watcher):
    st = ctx.state
    ctx.ev.emit("phase.plan")
    ctx.beat("plan")
    tasks = _assign_ids(ctx, _plan(ctx, [r for r in st["requirements"] if r.get("status") != "removed"]))
    st["tasks"] = tasks
    write_json(ctx.run_dir / "spec" / "tasks.json", tasks)
    ctx.ev.emit("plan.done", tasks=len(tasks), ids=[t["id"] for t in tasks])
    st["phase"] = "tasks"
    ctx.save()


# ---------------------------------------------------------------- change requests

def apply_cr(ctx: Ctx, cr: dict):
    st = ctx.state
    rec = {**cr, "id": f"CR{len(st['crs']) + 1}", "noticed_at": time.time(), "status": "applying"}
    with ctx.lock:
        st["cr_pending"] = [c for c in st.get("cr_pending", []) if c.get("key") != cr.get("key")]
        st["crs"].append(rec)
    ctx.save()
    ctx.ev.emit("cr.noticed", cr=rec["id"], source=rec["source"], wait_s=round(rec["noticed_at"] - rec["arrived_at"], 1))
    (ctx.run_dir / "spec" / f"{rec['id']}.md").write_text(rec["text"], encoding="utf-8")
    ctx.beat("cr diff")
    v = st.get("req_version", 1)
    res = diff_requirements(ctx, [r for r in st["requirements"] if r.get("status") != "removed"], rec["text"], v)
    new = res["requirements"]
    mod = [r["id"] for r in new if r["status"] == "modified"]
    add = [r["id"] for r in new if r["status"] == "added"]
    rem = [r["id"] for r in new if r["status"] == "removed"]
    if not (mod or add or rem):  # model saw no change: never ignore a CR
        nxt = max(int(r["id"][1:]) for r in new) + 1
        new.append({"id": f"R{nxt}", "text": rec["text"][:2000], "status": "added",
                    "acceptance": ["WHEN the change request is implemented THEN its described behaviour works"]})
        add = [f"R{nxt}"]
    touched = set(mod) | set(rem)
    stale, superseded = [], []
    for t in st["tasks"]:
        if not set(t["req_ids"]) & touched:
            continue
        if t["status"] in DONE_STATES:
            t["status"] = "stale"
            stale.append(t["id"])
            st["stale_tests"] = sorted(set(st["stale_tests"]) | set(t.get("tests_created") or []))
        elif t["status"] in ("pending", "blocked"):
            t["status"] = "superseded"
            superseded.append(t["id"])
    version = v + 1
    old_by_id = {r["id"]: r for r in st["requirements"]}
    st["requirements"] = [r for r in st["requirements"] if r["id"] not in {x["id"] for x in new}] + new
    st["req_version"] = version
    st["req_history"].append({"version": version, "at": time.time(), "cr": rec["id"], "requirements": new})
    (ctx.run_dir / "spec" / f"requirements.v{version}.md").write_text(requirements_md(new, version), encoding="utf-8")
    new_tasks = []
    for rid in rem:
        files = sorted({f for t in st["tasks"] if rid in t["req_ids"] for f in t["files"] + t["new_files"]})
        new_tasks.append({"title": f"Remove {rid}: {old_by_id.get(rid, {}).get('text', '')[:80]}", "req_ids": [rid],
                          "files": [f for f in files if (ctx.root / f).exists()], "new_files": [], "test_file": "",
                          "steps": f"Remove the behaviour '{old_by_id.get(rid, {}).get('text', rid)}' and the tests that check it.",
                          "deps": [], "kind": "remove"})
    build_reqs = [r for r in new if r["id"] in set(mod) | set(add)]
    if build_reqs:
        done_files = sorted({f for t in st["tasks"] if set(t["req_ids"]) & set(mod) for f in t["files"] + t["new_files"]})
        extra = ("\nCONTEXT: a change request arrived mid-run. Requirements marked [modified] are ALREADY implemented in "
                 f"their old form (files: {', '.join(done_files) or 'see map'}); plan tasks that CHANGE that behaviour. "
                 f"Change request text:\n{rec['text'][:1500]}\n")
        new_tasks += _plan(ctx, build_reqs, extra=extra, max_tasks=6)
    new_tasks = _assign_ids(ctx, new_tasks, cr_version=version)
    for t in new_tasks:  # a CR changes behaviour: old tests that encode it may be updated (not deleted/skipped)
        if t.get("kind") != "remove":
            t["allow_test_edits"] = True
    first_pending = next((i for i, t in enumerate(st["tasks"]) if t["status"] == "pending"), len(st["tasks"]))
    st["tasks"][first_pending:first_pending] = new_tasks
    rec.update(status="applied", applied_at=time.time(), version=version, summary=res.get("summary", ""),
               impact={"modified": mod, "added": add, "removed": rem, "stale_tasks": stale,
                       "superseded_tasks": superseded, "new_tasks": [t["id"] for t in new_tasks]},
               task_ids=[t["id"] for t in new_tasks])
    write_json(ctx.run_dir / "spec" / "tasks.json", st["tasks"])
    ctx.save()
    ctx.ev.emit("cr.applied", cr=rec["id"], version=version, modified=mod, added=add, removed=rem, stale=stale,
                new_tasks=rec["task_ids"], plan_s=round(rec["applied_at"] - rec["noticed_at"], 1))


def _cr_failed(ctx: Ctx, cr: dict, e: Exception):
    import traceback
    ctx.ev.emit("cr.error", error=f"{type(e).__name__}: {e}"[:300], trace=traceback.format_exc()[-1200:])
    for c in ctx.state["crs"]:
        if c.get("key") == cr.get("key") and c.get("status") == "applying":
            c["status"] = "error"
            c["error"] = f"{type(e).__name__}: {e}"[:300]
    ctx.save()


def _cr_progress(ctx: Ctx, green: bool):
    for c in ctx.state["crs"]:
        if c.get("status") != "applied":
            continue
        mine = [t for t in ctx.state["tasks"] if t["id"] in c.get("task_ids", [])]
        if not c.get("first_commit_at") and any(t.get("commit") for t in mine):
            c["first_commit_at"] = min(t["finished_at"] for t in mine if t.get("commit"))
        if green and not c.get("green_at") and mine and all(t["status"] not in ("pending", "running") for t in mine) \
                and any(t["status"] in DONE_STATES for t in mine):
            c["green_at"] = time.time()
            ctx.ev.emit("cr.green", cr=c["id"], minutes_from_arrival=round((c["green_at"] - c["arrived_at"]) / 60, 1),
                        done=sum(1 for t in mine if t["status"] in DONE_STATES), total=len(mine))


# ---------------------------------------------------------------- checkpoints

def checkpoint(ctx: Ctx, verified: bool = False) -> bool:
    st = ctx.state
    head = ctx.git.head()
    if head == st["last_green_sha"]:
        return True
    if not verified:
        ctx.beat("checkpoint suite")
        full = gates.run_tests(ctx)
        reg = gates.regressions(st["baseline"], full, st.get("stale_tests", []))
        if not reg:
            st["last_green_tests"] = {k: full.get(k) for k in ("passed", "failed", "errors", "skipped", "code", "parsed",
                                                               "duration", "cmd", "failing")}
        if reg:
            culprits = [t for t in st["tasks"] if t.get("commit") and t["status"] in DONE_STATES
                        and t.get("finished_at", 0) >= st.get("last_green_at", 0)]
            for t in culprits:
                t["status"] = "blocked"
                t.setdefault("notes", []).append("reverted at checkpoint: the full suite regressed")
            ctx.git.reset_to(st["last_green_sha"])
            st["passed_since_cp"] = 0
            ctx.ev.emit("checkpoint.reverted", to=st["last_green_sha"], regressions=reg[:10], tasks=[t["id"] for t in culprits])
            ctx.save()
            return False
    st["cp_n"] += 1
    tag = f"{_tag_prefix(ctx)}/cp-{st['cp_n']}"
    ctx.git.tag(tag)
    st.update(last_green_sha=head, last_green_tag=tag, last_green_at=time.time(), passed_since_cp=0)
    ctx.ev.emit("checkpoint.green", tag=tag, sha=head)
    _cr_progress(ctx, green=True)
    if ctx.cfg["run"]["push"]:
        ok, err = ctx.git.push(ctx.cfg["run"]["remote"], _tag_prefix(ctx))
        ctx.ev.emit("checkpoint.push", ok=ok, error=err)
    ctx.save()
    try:
        write_pack(ctx)  # interim report, so a crash always leaves one
    except Exception as e:
        ctx.ev.emit("report.interim_error", error=str(e)[:200])
    return True


def phase_tasks(ctx: Ctx, watcher):
    st = ctx.state
    ctx.ev.emit("phase.tasks", pending=sum(1 for t in st["tasks"] if t["status"] == "pending"))
    for t in st["tasks"]:  # resume after a crash mid-task
        if t["status"] == "running":
            ctx.git.reset_to(t.get("base") or st["last_green_sha"])
            t["status"] = "pending"
            t["resuming"] = True
            ctx.ev.emit("task.resumed", task=t["id"])
    with ctx.lock:  # change requests detected or half-applied before a crash are applied again
        half = [c for c in st["crs"] if c.get("status") == "applying"]
        st["crs"] = [c for c in st["crs"] if c.get("status") != "applying"]
        known = {c.get("key") for c in st.get("cr_pending", [])}
        st.setdefault("cr_pending", []).extend(
            {k: c[k] for k in ("key", "source", "ref", "text", "arrived_at", "hash", "route") if k in c}
            for c in half if c.get("key") not in known)
        for c in st["cr_pending"]:
            watcher.q.put(dict(c))
    waiting_logged = False
    while True:
        ctx.beat("tasks loop")
        for cr in watcher.drain():
            if cr.get("key") in {c.get("key") for c in st["crs"]} | {m.get("key") for m in st.get("messages", [])}:
                continue
            try:
                if cr.get("source") == "inbox":
                    apply_message(ctx, cr)
                else:
                    apply_cr(ctx, cr)
            except Exception as e:
                _cr_failed(ctx, cr, e)
        absorb_late_answer(ctx)  # may apply a message (skip, split, retry): before the next task is chosen
        if time.time() >= ctx.stop_new_at():
            ctx.ev.emit("phase.stop_new_tasks", at=clock())
            break
        pending = [x for x in st["tasks"] if x["status"] == "pending"]
        ready = sorted((x for x in pending if x.get("not_before", 0) <= time.time()),
                       key=lambda x: x.get("retries", 0))  # new work first; retries of failed tasks use idle time
        t = ready[0] if ready else None
        if t is None and pending:  # only requeued tasks left: wait for their retry time
            time.sleep(5)
            continue
        if t is None and requeue_blocked(ctx):
            continue
        if t is None:
            checkpoint(ctx)
            if journey_task(ctx):
                continue
            applied = sum(1 for c in st["crs"] if c.get("status") == "applied")
            if ctx.cfg["cr"]["wait_for_cr"] and applied < int(ctx.cfg["cr"]["expect_count"]):
                if not waiting_logged:
                    ctx.ev.emit("cr.waiting", until=clock(ctx.stop_new_at()))
                    waiting_logged = True
                time.sleep(min(5.0, float(ctx.cfg["cr"]["poll_s"])))
                continue
            break
        waiting_logged = False
        if t.get("status") != "pending":  # a message applied since it was picked (skip, split): choose again
            continue
        status = run_task(ctx, t)
        if status in DONE_STATES:
            st["passed_since_cp"] = st.get("passed_since_cp", 0) + 1
            _cr_progress(ctx, green=False)
            if t.get("full_suite_checked") or status == "already-satisfied":
                checkpoint(ctx, verified=bool(t.get("full_suite_checked")))
            elif st["passed_since_cp"] >= 3:
                checkpoint(ctx)
        else:
            _cr_progress(ctx, green=False)
        ctx.save()
    st["phase"] = "final"
    ctx.save()


def check_journey(ctx: Ctx) -> dict | None:
    """Use the finished app as its user would (browser.journey), once per commit. None when no journey is configured."""
    st = ctx.state
    if not (ctx.cfg.get("browser") or {}).get("journey"):
        return None
    sha = ctx.git.head()
    if (st.get("journey") or {}).get("sha") != sha:
        ctx.beat("user journey in the browser")
        r = browser.journey(ctx.cfg, ctx.root, ctx.run_dir / "journey")
        st["journey"] = {**r, "sha": sha, "rounds": (st.get("journey") or {}).get("rounds", 0)}
        ctx.save()
        ctx.ev.emit("journey.check", ok=r["ok"], passed=sum(c["ok"] for c in r["checks"]), checks=len(r["checks"]),
                    problems=r["problems"][:10], skipped=r["skipped"])
    return st["journey"]


def journey_task(ctx: Ctx) -> bool:
    """The queue is empty: if the user journey fails, queue a task to fix it. True when a task was added."""
    st = ctx.state
    j = check_journey(ctx)
    if not j or j["ok"] or j["skipped"] or j["rounds"] >= int(ctx.cfg["browser"].get("journey_rounds", 3)):
        return False
    if time.time() > ctx.stop_new_at() - 120:
        return False
    changed = [p for s, p in ctx.git.name_status(st["start_sha"]) if s != "D" and not is_test_path(p)
               and p.endswith(gates.CODE_EXT)]
    live = [r["id"] for r in st["requirements"] if r.get("status") != "removed"]
    said = "\n".join(f"- {x}" for x in j["problems"][:4])
    calls = "\n".join(f"- {x}" for x in list(dict.fromkeys(j["api_errors"]))[:4])
    t = _assign_ids(ctx, [{
        "title": "Make the feature work for a real user in the running app", "req_ids": live, "files": changed[:8],
        "new_files": [], "test_file": "", "deps": [],
        "steps": "The unit tests pass, but a person using the running app in a browser hits these problems:\n" + said
                 + (f"\nFailed requests seen in the browser:\n{calls}" if calls else "")
                 + "\nFind the real cause by reading the code from the page to the endpoint to the service, and the project's "
                   "docs. Your test must use real records and the real response shape, and fail because of the first problem."}])[0]
    edit = ctx.llm.models_for("edit") if hasattr(ctx.llm, "models_for") else []
    if len(edit) > 1:  # the first model built what does not work: let the next one look at it
        t["start_after"] = edit[0]
    j["rounds"] += 1
    st["tasks"].append(t)
    write_json(ctx.run_dir / "spec" / "tasks.json", st["tasks"])
    ctx.save()
    ctx.ev.emit("journey.task", task=t["id"], round=j["rounds"], problems=j["problems"][:4])
    return True


def mark_reverted(ctx: Ctx, why: str):
    """After a reset, any 'done' task whose commit is no longer in HEAD is reported as blocked, never as passed."""
    for t in ctx.state.get("tasks", []):
        if t["status"] in DONE_STATES and t.get("commit") and not ctx.git.is_ancestor(t["commit"]):
            t["status"] = "blocked"
            t.setdefault("notes", []).append(why)
    ctx.save()


def phase_final(ctx: Ctx, watcher):
    st = ctx.state
    ctx.ev.emit("phase.final")
    checkpoint(ctx)
    ctx.beat("final suite")
    full = gates.run_tests(ctx)
    reg = gates.regressions(st["baseline"], full, st.get("stale_tests", []))
    if reg and ctx.llm and time.time() < ctx.force_at() - 300:
        changed = [p for _, p in ctx.git.name_status(st["start_sha"])]
        if fix_regression(ctx, full.get("output", ""), changed):
            full = gates.run_tests(ctx)
            reg = gates.regressions(st["baseline"], full, st.get("stale_tests", []))
            if not reg:
                ctx.git.commit_all("proofline: final repair round (tests green vs baseline)")
    if reg:
        ctx.git.reset_to(st["last_green_sha"])
        mark_reverted(ctx, "reverted in the final gate: the full suite regressed")
        ctx.ev.emit("final.reverted", to=st["last_green_sha"], regressions=reg[:10])
        full = gates.run_tests(ctx)
        reg = gates.regressions(st["baseline"], full, st.get("stale_tests", []))
    _cr_progress(ctx, green=not reg)
    ctx.git.tag(f"{_tag_prefix(ctx)}/final")
    st["final"] = {"sha": ctx.git.head(), "tag": f"{_tag_prefix(ctx)}/final", "regressions": reg,
                   "tests": {k: full.get(k) for k in ("passed", "failed", "errors", "skipped", "code", "parsed",
                                                       "duration", "cmd", "failing")}}
    ctx.ev.emit("final.gate", result=gates.summarize(full), regressions=len(reg), sha=st["final"]["sha"])
    if (ctx.cfg.get("browser") or {}).get("url") and time.time() < ctx.force_at() - 180:
        ctx.beat("browser check")
        b = browser.check(ctx.cfg, ctx.root, ctx.root / "factory-logs" / "browser")
        st["browser"] = {k: b.get(k) for k in ("ok", "url", "problems", "skipped")} | {"pages": len(b.get("pages", []))}
        ctx.ev.emit("browser.check", ok=b["ok"], pages=len(b["pages"]), problems=b["problems"][:10], skipped=b["skipped"])
        if not b["ok"] and not b["skipped"]:
            st["limitations"].append("browser check found problems: " + "; ".join(b["problems"][:5])[:600])
    if time.time() < ctx.force_at() - 180:
        check_journey(ctx)
    j = st.get("journey")
    if j and not j["ok"]:
        st["limitations"].append("using the app as its user would fails: " + (j["skipped"] or "; ".join(j["problems"][:5]))[:900])
    st["phase"] = "report"
    ctx.save()


def phase_report(ctx: Ctx, watcher=None):
    st = ctx.state
    st["finished_at"] = time.time()
    done = sum(1 for t in st["tasks"] if t["status"] in DONE_STATES)
    ctx.ev.emit("run.finished", tasks_done=done, tasks=len([t for t in st["tasks"] if t["status"] not in ("superseded", "skipped")]),
                crs_applied=sum(1 for c in st["crs"] if c.get("status") == "applied"))
    ctx.save()
    r = write_pack(ctx, st.get("final"))
    try:
        write_handover(ctx.root, r)
    except Exception as e:  # never lose the run over the handover docs
        ctx.ev.emit("report.handover_error", error=str(e)[:200])
    try:
        ctx.git.clear_lock()
        ctx.git("add", "-f", "factory-logs")
        ctx.git.commit_all(f"proofline: run report and evidence (verdict {r['verdict']}, {r['tasks_done']}/{r['tasks_total']} tasks)", logs=True)
    except Exception as e:  # the report files still exist on disk even if the commit fails
        print(f"evidence commit FAILED: {e}", flush=True)
    if ctx.cfg["run"]["push"]:
        ok, err = ctx.git.push(ctx.cfg["run"]["remote"], _tag_prefix(ctx))
        print(f"push: {'ok' if ok else 'FAILED ' + err}", flush=True)
    code = floor.send_done(ctx.cfg, f"{r['verdict']}: {r['tasks_done']}/{r['tasks_total']} tasks, "
                                    f"{len(st.get('crs', []))} new stories, tests "
                                    f"{((st.get('final') or {}).get('tests') or {}).get('passed')} passed")
    ctx.ev.emit("floor.done", http=code)
    st["phase"] = "done"
    st["report_sha"] = ctx.git.head()
    ctx.save()
    print(f"\nProofline verdict: {r['verdict']} · {r['tasks_done']}/{r['tasks_total']} tasks · report: "
          f"{ctx.root / 'factory-logs' / 'RUN_REPORT.html'}", flush=True)


PHASES = {"baseline": phase_baseline, "spec": phase_spec, "plan": phase_plan, "tasks": phase_tasks,
          "final": phase_final, "report": phase_report}


def finalizing_flag(cfg) -> Path:
    return Path(cfg["run"]["run_dir"]) / "FINALIZING"


def run(cfg: dict) -> int:
    if finalizing_flag(cfg).exists():
        print("watchdog is finalizing; orchestrator will not start")
        return 0
    ctx = Ctx(cfg)
    st = ctx.state

    def on_term(signum, frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, on_term)
    if st.get("phase") == "done":
        print("run already finished; see factory-logs/RUN_REPORT.html")
        return 0
    if not st:
        _start(ctx)
    else:
        st["restarts"] = st.get("restarts", 0) + 1
        ctx.ev.emit("run.resume", phase=st["phase"], restarts=st["restarts"])
        adopt_config_freeze(ctx)
        ctx.save()
    if st.get("restarts", 0) >= 4 and st["phase"] not in ("final", "report", "done"):
        ctx.ev.emit("run.restart_guard", phase=st["phase"], restarts=st["restarts"])
        st["phase"] = "final" if st.get("baseline") else "report"
    ctx.llm = LLM(cfg, ctx.run_dir, ctx.ev, deadline=ctx.force_at() - 30)
    ctx.llm.beat = ctx.beat
    if st.get("restarts", 0) == 0 and st["phase"] == "baseline":
        _probe(ctx)
    if cfg["exec"].get("mode") == "docker" and st.get("toolchain"):
        ensure_container(ctx)
    watcher = CRWatcher(ctx)
    watcher.start()
    try:
        while st["phase"] != "done":
            if st["phase"] in ("baseline", "spec", "plan") and time.time() >= ctx.final_gate_at():
                ctx.ev.emit("run.out_of_time", phase=st["phase"])
                st["phase"] = "final" if st.get("baseline") else "report"
            PHASES[st["phase"]](ctx, watcher)
    finally:
        watcher.stop()
        ctx.save()
    return 0


def finalize(cfg: dict, reason: str) -> int:
    """Called by the watchdog after it stopped the orchestrator: last green tag, report, commit, push."""
    ctx = Ctx(cfg)
    st = ctx.state
    if not st or st.get("phase") == "done":
        return 0
    ctx.ev.emit("watchdog.finalize", reason=reason, phase=st.get("phase"))
    for t in st.get("tasks", []):
        if t["status"] == "running":
            t["status"] = "blocked"
            t.setdefault("notes", []).append("stopped by the deadline")
    try:
        if st.get("last_green_sha"):
            ctx.git.reset_to(st["last_green_sha"])
            mark_reverted(ctx, "not verified by a green checkpoint before the deadline; discarded")
    except Exception as e:
        ctx.ev.emit("watchdog.reset_error", error=str(e)[:300])
    if not st.get("final"):
        try:
            head = ctx.git.head()
            if head == st.get("last_green_sha") and st.get("last_green_tests"):
                tests, reg = st["last_green_tests"], []
            elif st.get("baseline"):
                remaining = st["hard_stop"] - time.time() - 120
                full = gates.run_tests(ctx, timeout=max(30, min(remaining, float(cfg["exec"]["test_timeout_s"]))))
                reg = gates.regressions(st["baseline"], full, st.get("stale_tests", []))
                tests = {k: full.get(k) for k in ("passed", "failed", "errors", "skipped", "code", "parsed",
                                                  "duration", "cmd", "failing")}
            else:
                tests, reg = {}, []
            st["final"] = {"sha": head, "tag": st.get("last_green_tag"), "regressions": reg, "tests": tests}
        except Exception as e:
            ctx.ev.emit("watchdog.final_tests_error", error=str(e)[:300])
    st.setdefault("limitations", []).append(f"finalized by the watchdog ({reason}); unfinished work was discarded back to the last green checkpoint")
    try:
        phase_report(ctx)
    except Exception as e:
        ctx.ev.emit("watchdog.report_error", error=str(e)[:300])
        st["phase"] = "done"
        ctx.save()
    return 0
