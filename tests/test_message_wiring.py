"""Human messages: read for intent on arrival (watcher thread), shown back at once, applied between tasks."""
import json
import queue
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from proofline import orchestrator
from proofline.agent_context import opening_message
from proofline.config import DEFAULTS
from proofline.cr import CRWatcher
from proofline.llm import Reply
from proofline.orchestrator import absorb_late_answer, apply_message, ask_human
from proofline.repo import list_files


class FakeLLM:
    def __init__(self):
        self.replies, self.calls = [], []

    def script(self, replies):
        self.replies = list(replies)

    def chat(self, role, msgs, max_tokens=None, tag="", start_after=None, **kw):
        self.calls.append({"role": role, "tag": tag, "msgs": msgs})
        return Reply(self.replies.pop(0), "a/m", 0.0, finish_reason="stop")

    def note_outcome(self, ok):
        pass


def route_json(kind, command=None, targets=(), guidance="g", confidence="high"):
    return json.dumps({"kind": kind, "targets": list(targets), "command": command, "guidance": guidance,
                       "read_as": f"read as {kind}", "confidence": confidence})


def routed(kind, command=None, targets=(), guidance="g", text="a message", key=None):
    r = {"kind": kind, "targets": list(targets), "command": command, "guidance": guidance,
         "read_as": f"read as {kind}", "confidence": "high", "fallback": False}
    return {"key": key or f"inbox:m-{time.time_ns()}:abc", "source": "inbox", "ref": "m.md", "text": text,
            "arrived_at": time.time(), "hash": "abc", "route": r}


def _tasks():
    mk = lambda i, s: {"id": i, "title": f"title {i}", "status": s, "req_ids": ["R1"], "files": ["calc.py"],  # noqa: E731
                       "new_files": [], "steps": "do it", "deps": [], "notes": [], "attempts": 0}
    return [mk("T01", "passed"), mk("T02", "pending"), mk("T03", "pending"), mk("T04", "pending"),
            mk("T05", "blocked"), mk("T06", "pending")]


class Ctx:
    def __init__(self, root: Path, llm):
        self.root = root
        self.run_dir = root / "run"
        (self.run_dir / "spec").mkdir(parents=True)
        (root / "inbox").mkdir()
        self.cfg = {"exec": {}, "tasks": dict(DEFAULTS["tasks"]), "context": {}, "models": {"max_tokens": 4000},
                    "run": {"run_dir": str(self.run_dir)}, "ask": {"wait_s": 0},
                    "cr": {"inbox": str(root / "inbox"), "poll_s": 1, "wait_for_cr": False, "expect_count": 0}}
        self.tc = {"test": "pytest -q", "test_one": "pytest -q {files}", "lang": "python", "framework": "pytest"}
        self.state = {"requirements": [{"id": "R1", "text": "add numbers", "acceptance": ["1+1 is 2"], "status": "added"}],
                      "tasks": _tasks(), "crs": [], "req_version": 1, "cr_pending": [], "assumptions": [],
                      "phase": "tasks"}
        self.lock = threading.RLock()
        self.llm = llm
        self.events = []
        self.ev = SimpleNamespace(emit=lambda k, **d: self.events.append((k, d)))
        self.saves = 0

    def save(self):
        self.saves += 1

    def beat(self, note=""):
        pass

    def files(self):
        return list_files(self.root)

    def stop_new_at(self):
        return time.time() - 1  # the tasks loop drains once, then stops


def _env(tmp_path):
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_calc.py").write_text("from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    subprocess.run("git init -q && git add -A", shell=True, cwd=tmp_path, check=True)
    llm = FakeLLM()
    ctx = Ctx(tmp_path, llm)
    env = SimpleNamespace(ctx=ctx, llm=llm, root=tmp_path)
    env.events = lambda kind: [d for k, d in ctx.events if k == kind]
    return env


@pytest.fixture
def orch_env(tmp_path):
    return _env(tmp_path)


@pytest.fixture
def watch_env(tmp_path):
    env = _env(tmp_path)
    env.watcher = CRWatcher(env.ctx)
    return env


@pytest.fixture
def fake_planner(monkeypatch):
    def plan(ctx, reqs, extra="", max_tasks=None):
        return [{"title": "part one", "req_ids": ["R1"], "files": ["calc.py"], "new_files": [], "test_file": "",
                 "steps": "s1", "deps": []},
                {"title": "part two", "req_ids": ["R1"], "files": ["calc.py"], "new_files": [], "test_file": "",
                 "steps": "s2", "deps": [1]}]
    monkeypatch.setattr(orchestrator, "_plan", plan)


@pytest.fixture
def fake_apply_cr(monkeypatch):
    seen = []

    def apply_cr(ctx, cr):
        seen.append(cr)
        ctx.state["crs"].append({**cr, "id": f"CR{len(ctx.state['crs']) + 1}", "status": "applied"})
        ctx.state["cr_pending"] = [c for c in ctx.state["cr_pending"] if c.get("key") != cr.get("key")]
    monkeypatch.setattr(orchestrator, "apply_cr", apply_cr)
    return seen


def drop_inbox(env, text, name="msg.md"):
    (env.root / "inbox" / name).write_text(text)


def task(env, tid):
    return next(t for t in env.ctx.state["tasks"] if t["id"] == tid)


def write_answer(env, text):
    orchestrator.answer_path(env.ctx.cfg).write_text(text, encoding="utf-8")


# ---------------------------------------------------------------- the watcher thread

def test_inbox_message_is_routed_on_watcher_thread_and_queued(watch_env):
    watch_env.llm.script([route_json("task_command", "split", ["T03"])])
    drop_inbox(watch_env, "T03 · break it in multiple steps")
    watch_env.watcher.poll_once()
    cr = watch_env.watcher.q.get_nowait()
    assert cr["route"]["command"] == "split"
    assert watch_env.events("human.message_routed")
    pending = watch_env.ctx.state["cr_pending"]
    assert len(pending) == 1 and pending[0]["route"]["command"] == "split"  # persisted with its reading


def test_question_is_answered_at_once_and_not_queued(watch_env):
    watch_env.llm.script([route_json("question"), "It plans tanks by ..."])
    drop_inbox(watch_env, "what exactly is it?")
    watch_env.watcher.poll_once()
    assert watch_env.watcher.q.empty() and watch_env.events("human.reply")
    st = watch_env.ctx.state
    assert st["cr_pending"] == []
    m = st["messages"][-1]
    assert m["text"] == "what exactly is it?" and m["route"]["kind"] == "question" and "It plans tanks" in m["reply"]
    assert m["outcome"] and m["at"]
    assert (watch_env.ctx.run_dir / "REPLIES.md").exists()


def test_github_issue_skips_router(watch_env):
    watch_env.watcher._found("gh:o/r#4", "github-issue", "Archive a loan\n\nAs a librarian...", "o/r#4")
    cr = watch_env.watcher.q.get_nowait()
    assert "route" not in cr and watch_env.llm.calls == []
    assert not watch_env.events("human.message_routed")


def test_router_crash_on_watcher_thread_still_queues_as_story(watch_env, monkeypatch):
    from proofline import messages

    def boom(ctx, text):
        raise RuntimeError("router exploded")
    monkeypatch.setattr(messages, "route", boom)
    drop_inbox(watch_env, "a new story")
    watch_env.watcher.poll_once()
    cr = watch_env.watcher.q.get_nowait()
    assert cr["route"]["kind"] == "new_story" and cr["route"]["fallback"] is True


# ---------------------------------------------------------------- applying between tasks

def test_split_command_supersedes_task_without_new_requirement(orch_env, fake_planner):
    apply_message(orch_env.ctx, routed("task_command", "split", ["T03"], guidance="smaller steps"))
    assert task(orch_env, "T03")["status"] == "superseded"
    assert orch_env.ctx.state["req_version"] == 1
    assert len(orch_env.ctx.state["requirements"]) == 1


def test_command_on_task_that_passed_meanwhile_is_refused(orch_env):
    task(orch_env, "T06")["status"] = "passed"
    apply_message(orch_env.ctx, routed("task_command", "split", ["T06"]))
    assert task(orch_env, "T06")["status"] == "passed"
    assert "already passed" in orch_env.events("human.reply")[-1]["text"]
    assert orch_env.events("human.reply")[-1]["text"] == (
        "T06 already passed, so I didn't split it. If the behaviour should change, send it as a change to the story.")


def test_retry_on_failed_task_requeues_with_guidance(orch_env):
    apply_message(orch_env.ctx, routed("task_command", "retry", ["T05"], guidance="mock the clock"))
    t = task(orch_env, "T05")
    assert t["status"] == "pending" and t["guidance"] == ["mock the clock"] and t["human_retries"] == 1


def test_retry_on_passed_task_reopens_it_with_the_complaint(orch_env):
    apply_message(orch_env.ctx, routed("task_command", "retry", ["T01"], guidance="it deleted the port calls"))
    t = task(orch_env, "T01")
    assert t["status"] == "pending" and t["guidance"] == ["it deleted the port calls"]
    assert "passed its tests" in t["retry_context"] and "it deleted the port calls" in t["retry_context"]
    assert not orch_env.events("human.reply")


def test_skip_marks_task_skipped_with_note(orch_env):
    apply_message(orch_env.ctx, routed("task_command", "skip", ["T04"], guidance="not needed", text="drop T04"))
    t = task(orch_env, "T04")
    assert t["status"] == "skipped" and any("not needed" in n for n in t["notes"])


def test_hint_reaches_next_opening_message(orch_env):
    apply_message(orch_env.ctx, routed("hint", None, ["T04"], guidance="use renderRoutes"))
    assert "use renderRoutes" in opening_message(orch_env.ctx, task(orch_env, "T04"), "x.test.tsx")


def test_hint_without_real_targets_goes_to_all_upcoming_tasks(orch_env):
    apply_message(orch_env.ctx, routed("hint", None, ["T99", "R1"], guidance="keep the old API"))
    assert orch_env.ctx.state["guidance_all"] == ["keep the old API"]
    assert not any(t.get("guidance") for t in orch_env.ctx.state["tasks"])


def test_answer_kind_is_applied_as_an_answer(orch_env):
    apply_message(orch_env.ctx, routed("answer", text="1. yes 2. admins only"))
    assert orch_env.ctx.state["answers"] == ["1. yes 2. admins only"]


def test_question_kind_is_answered(orch_env):
    orch_env.llm.script(["Because ..."])
    apply_message(orch_env.ctx, routed("question", text="why?"))
    assert orch_env.events("human.reply")[-1]["text"] == "Because ..."
    assert orch_env.ctx.state["messages"][-1]["reply"] == "Because ..."


def test_story_kinds_go_to_apply_cr(orch_env, fake_apply_cr):
    cr = routed("new_story", text="As a user I can export")
    apply_message(orch_env.ctx, cr)
    assert fake_apply_cr[0]["key"] == cr["key"]
    assert orch_env.ctx.state["messages"][-1]["outcome"].startswith("new story CR1")


def test_message_without_route_is_routed_when_applied(orch_env):
    orch_env.llm.script([route_json("hint", None, ["T02"], guidance="small diff")])
    cr = routed("hint")
    cr.pop("route")
    apply_message(orch_env.ctx, cr)
    assert task(orch_env, "T02")["guidance"] == ["small diff"]


def test_every_outcome_is_recorded_and_emitted(orch_env):
    cr = routed("hint", None, ["T02"], guidance="small diff", text="T02: keep the diff small")
    orch_env.ctx.state["cr_pending"].append({k: v for k, v in cr.items()})
    apply_message(orch_env.ctx, cr)
    m = orch_env.ctx.state["messages"][-1]
    assert m["key"] == cr["key"] and m["text"] == cr["text"] and m["route"]["kind"] == "hint" and m["outcome"] and m["at"]
    ev = orch_env.events("human.message_applied")[-1]
    assert ev == {"key": cr["key"], "kind": "hint", "outcome": m["outcome"]}
    assert orch_env.ctx.state["cr_pending"] == []


def _watcher_stub(*crs):
    w = SimpleNamespace(q=queue.Queue())
    for c in crs:
        w.q.put(dict(c))

    def drain():
        out = []
        while not w.q.empty():
            out.append(w.q.get_nowait())
        return out
    w.drain = drain
    return w


def test_routed_message_survives_restart_once(orch_env):
    cr = routed("hint", None, ["T02"], guidance="small diff")
    key = cr["key"]
    orch_env.ctx.state["cr_pending"].append(cr)  # persisted with its route, then the orchestrator restarted
    orchestrator.phase_tasks(orch_env.ctx, _watcher_stub(cr))  # also queued live: must still apply only once
    orchestrator.phase_tasks(orch_env.ctx, _watcher_stub())  # a second restart
    assert len([m for m in orch_env.ctx.state["messages"] if m["key"] == key]) == 1
    assert task(orch_env, "T02")["guidance"] == ["small diff"]
    assert orch_env.llm.calls == []  # the stored route is used, not read again


def test_drain_applies_inbox_via_router_and_others_via_apply_cr(orch_env, fake_apply_cr):
    gh = {"key": "gh:o/r#5", "source": "github-issue", "ref": "o/r#5", "text": "story", "arrived_at": time.time(), "hash": "x"}
    hint = routed("hint", None, ["T02"], guidance="small diff")
    orchestrator.phase_tasks(orch_env.ctx, _watcher_stub(gh, hint))
    assert [c["key"] for c in fake_apply_cr] == ["gh:o/r#5"]
    assert task(orch_env, "T02")["guidance"] == ["small diff"]


# ---------------------------------------------------------------- answers

def test_late_answer_that_is_a_question_is_answered_not_applied(orch_env):
    orch_env.ctx.state["asked"] = True
    write_answer(orch_env, "recheck again. i want to understand it thoroughly, exactly what it is?")
    orch_env.llm.script([route_json("question"), "Here is what it is ..."])
    absorb_late_answer(orch_env.ctx)
    assert "recheck again" not in " ".join(orch_env.ctx.state.get("answers", []))
    assert orch_env.events("human.reply")
    absorb_late_answer(orch_env.ctx)  # the same text again: not read or answered twice
    assert len(orch_env.llm.calls) == 2


def test_late_answer_that_is_an_answer_is_applied(orch_env):
    orch_env.ctx.state["asked"] = True
    write_answer(orch_env, "1. yes 2. CSV")
    orch_env.llm.script([route_json("answer")])
    assert absorb_late_answer(orch_env.ctx)
    assert orch_env.ctx.state["answers"] == ["1. yes 2. CSV"]
    assert orch_env.events("human.answer_applied")


def test_late_answer_that_is_a_hint_goes_through_apply_message(orch_env):
    orch_env.ctx.state["asked"] = True
    write_answer(orch_env, "T02: use the helper")
    orch_env.llm.script([route_json("hint", None, ["T02"], guidance="use the helper")])
    assert absorb_late_answer(orch_env.ctx)
    assert task(orch_env, "T02")["guidance"] == ["use the helper"]
    assert orch_env.ctx.state["messages"][-1]["key"].startswith("answer:")
    assert not orch_env.ctx.state.get("answers")
    assert not absorb_late_answer(orch_env.ctx)


def test_late_answer_router_failure_is_still_an_answer(orch_env):
    orch_env.ctx.state["asked"] = True
    write_answer(orch_env, "1. yes")
    orch_env.llm.script(["not json", "still not", "nope"])
    assert absorb_late_answer(orch_env.ctx)
    assert orch_env.ctx.state["answers"] == ["1. yes"]


def test_ask_human_answers_a_question_and_keeps_waiting(orch_env, monkeypatch):
    ctx = orch_env.ctx
    ctx.state["assumptions"] = ["CSV per loan?"]
    ctx.cfg["ask"]["wait_s"] = 60
    orch_env.llm.script([route_json("question"), "It means ...", route_json("answer")])
    sleeps = []

    def fake_sleep(s):
        sleeps.append(s)
        if len(sleeps) == 1:
            write_answer(orch_env, "what do you mean by CSV?")
        elif len(sleeps) == 3:
            write_answer(orch_env, "yes, one CSV per loan")
    monkeypatch.setattr(orchestrator.time, "sleep", fake_sleep)
    ask_human(ctx)
    assert ctx.state["answers"] == ["yes, one CSV per loan"]
    assert "what do you mean by CSV?" in ctx.state["answers_seen"]
    assert orch_env.events("human.reply")[-1]["text"] == "It means ..."
    assert len(orch_env.llm.calls) == 3  # the question was read once, not on every poll


# ---------------------------------------------------------------- report and UI

def _report_ctx(tmp_path, messages):
    rd = tmp_path / "run"
    rd.mkdir()
    (rd / "events.jsonl").write_text("")
    tasks = [{"id": "T01", "title": "Add", "status": "passed", "req_ids": ["R1"],
              "history": [{"attempt_no": 1, "steps": 7, "models": ["a/m", "b/m"]},
                          {"attempt_no": 2, "steps": 5, "models": ["b/m"]}]}]
    st = {"tasks": tasks, "crs": [], "requirements": [], "messages": messages}
    return SimpleNamespace(state=st, run_dir=rd, cfg={"report": {"title": "t"}})


MSG = {"key": "inbox:m:1", "text": "T03 break it in multiple steps", "at": 1765650000.0,
       "route": {"kind": "task_command", "command": "split", "targets": ["T03"], "read_as": "Will split T03"},
       "outcome": "split T03 into T07, T08"}


def test_report_lists_messages_from_people(tmp_path):
    from proofline import report
    r = report.build(_report_ctx(tmp_path, [MSG]))
    md = report.render_md(r)
    assert "## Messages from people" in md
    assert "T03 break it in multiple steps" in md and "Will split T03" in md and "split T03 into T07, T08" in md
    html = report.render_html(r)
    assert "Messages from people" in html and "Will split T03" in html
    fm = report.render_factory_md(r)
    assert "## Messages from people" in fm and "split T03 into T07, T08" in fm


def test_report_tasks_carry_steps_and_models(tmp_path):
    from proofline import report
    r = report.build(_report_ctx(tmp_path, []))
    t = r["tasks"][0]
    assert t["steps"] == 12 and t["models"] == ["a/m", "b/m"]
    assert "12" in report.render_md(r)


def test_snapshot_shows_messages_and_replies(tmp_path):
    from proofline import ui
    rd = tmp_path / "run"
    rd.mkdir()
    waiting = {"key": "inbox:w:2", "source": "inbox", "text": "T04: use renderRoutes", "arrived_at": 1765650100.0,
               "route": {"kind": "hint", "targets": ["T04"], "read_as": "A hint for T04"}}
    gh = {"key": "gh:o/r#1", "source": "github-issue", "text": "issue", "arrived_at": 1765650100.0}
    (rd / "state.json").write_text(json.dumps({"phase": "tasks", "tasks": [{"id": "T09", "status": "skipped"}],
                                               "messages": [{**MSG, "reply": "ok"}], "cr_pending": [waiting, gh]}))
    (rd / "events.jsonl").write_text(json.dumps({"seq": 1, "ts": time.time(), "kind": "human.reply",
                                                 "data": {"text": "It plans tanks by ..."}}) + "\n" +
                                     json.dumps({"seq": 2, "ts": time.time(), "kind": "human.message_routed",
                                                 "data": {"kind": "hint", "read_as": "A hint for T04"}}) + "\n")
    snap = ui.Snapshotter({"run": {"run_dir": str(rd)}}).build()
    msgs = snap["messages"]
    assert [m["key"] for m in msgs] == ["inbox:w:2", "inbox:m:1"]  # newest first, issues are not messages
    assert msgs[0]["read_as"] == "A hint for T04" and msgs[0]["outcome"] == ""
    assert msgs[1]["read_as"] == "Will split T03" and msgs[1]["reply"] == "ok"
    assert snap["replies"][0]["text"] == "It plans tanks by ..."
    assert any(t["id"] == "T09" for t in snap["tasks"])  # the Skipped filter needs them
    disp = next(w for w in snap["workers"] if w["id"] == "dispatcher")
    assert "A hint for T04" in disp["doing"]
    feed = " ".join(f["text"] for f in snap["feed"])
    assert "A hint for T04" in feed and "It plans tanks" in feed


def test_late_answer_story_that_fails_to_apply_does_not_stop_the_loop(orch_env, monkeypatch):
    def boom(ctx, cr):
        ctx.state["crs"].append({**cr, "id": "CR1", "status": "applying"})
        raise RuntimeError("planner down")
    monkeypatch.setattr(orchestrator, "apply_cr", boom)
    orch_env.ctx.state["asked"] = True
    write_answer(orch_env, "Also: export to CSV")
    orch_env.llm.script([route_json("new_story")])
    assert absorb_late_answer(orch_env.ctx)
    assert orch_env.ctx.state["crs"][0]["status"] == "error" and orch_env.events("cr.error")


def test_real_evidence_takes_events_with_a_kind_field(orch_env):
    from proofline.evidence import Evidence
    ev = Evidence(orch_env.ctx.run_dir, quiet=True)
    orch_env.ctx.ev = ev
    orch_env.llm.script([route_json("hint", None, ["T02"], guidance="small diff")])
    cr = routed("hint")
    cr.pop("route")
    apply_message(orch_env.ctx, cr)
    rows = [json.loads(x) for x in (orch_env.ctx.run_dir / "events.jsonl").read_text().splitlines()]
    by = {r["kind"]: r["data"] for r in rows}
    assert by["human.message_routed"]["kind"] == "hint" and by["human.message_applied"]["kind"] == "hint"


def test_late_skip_aimed_at_the_next_ready_task_is_not_run(orch_env, monkeypatch):
    ctx = orch_env.ctx
    ctx.state["tasks"] = [t for t in ctx.state["tasks"] if t["id"] in ("T03", "T04")]
    ctx.state["asked"] = True
    ctx.stop_new_at = lambda: time.time() + 3600
    ran = []

    def run_task(c, t):
        ran.append(t["id"])
        t["status"] = "passed"
        return "passed"
    monkeypatch.setattr(orchestrator, "run_task", run_task)
    monkeypatch.setattr(orchestrator, "checkpoint", lambda c, verified=False: True)
    write_answer(orch_env, "skip T03, we do not need it")
    orch_env.llm.script([route_json("task_command", "skip", ["T03"], guidance="not needed")])
    orchestrator.phase_tasks(ctx, _watcher_stub())
    assert ran == ["T04"] and task(orch_env, "T03")["status"] == "skipped"


def test_task_changed_after_it_was_picked_is_not_run(orch_env, monkeypatch):
    """Belt and braces: if a task stops being pending between the pick and the run, it is not run."""
    ctx = orch_env.ctx
    ctx.state["tasks"] = [t for t in ctx.state["tasks"] if t["id"] in ("T03", "T04")]
    ctx.stop_new_at = lambda: time.time() + 3600
    ran, calls = [], []

    def absorb(c):  # first call (before the pick) does nothing; the pick then sees T03 ready
        calls.append(1)
        return False
    monkeypatch.setattr(orchestrator, "absorb_late_answer", absorb)
    real_sorted = sorted

    def picking_sorted(it, *a, **kw):  # T03 is skipped just after it was picked
        out = real_sorted(it, *a, **kw)
        if out and out[0]["id"] == "T03" and out[0]["status"] == "pending" and len(calls) == 1:
            out[0]["status"] = "skipped"
        return out
    monkeypatch.setattr(orchestrator, "sorted", picking_sorted, raising=False)

    def run_task(c, t):
        ran.append(t["id"])
        t["status"] = "passed"
        return "passed"
    monkeypatch.setattr(orchestrator, "run_task", run_task)
    monkeypatch.setattr(orchestrator, "checkpoint", lambda c, verified=False: True)
    orchestrator.phase_tasks(ctx, _watcher_stub())
    assert ran == ["T04"]


def test_watcher_question_whose_answer_breaks_is_still_replied_and_recorded(watch_env, monkeypatch):
    from proofline import messages

    def boom(ctx, text):
        raise OSError("disk full")
    monkeypatch.setattr(messages, "answer_question", boom)
    watch_env.llm.script([route_json("question")])
    drop_inbox(watch_env, "what is R2 for?")
    watch_env.watcher.poll_once()
    st = watch_env.ctx.state
    assert watch_env.watcher.q.empty() and st["cr_pending"] == []
    m = st["messages"][-1]
    assert m["outcome"].startswith("could not answer") and m["reply"].startswith("I couldn't answer right now")
    assert watch_env.events("human.reply")


def test_requeue_for_retry_human_and_automatic():
    from proofline.orchestrator import requeue_for_retry
    t = {"id": "T1", "status": "blocked", "notes": ["a", "b", "boom"], "attempts": 3, "retries": 1, "last_model": "x/m"}
    why = requeue_for_retry(t, guidance="mock the clock")
    assert why == "b | boom" and "boom" in t["retry_context"]
    assert (t["status"], t["attempts"], t["retries"], t["human_retries"], t["not_before"]) == ("pending", 0, 1, 1, 0)
    assert t["guidance"] == ["mock the clock"] and "start_after" not in t
    a = {"id": "T2", "status": "blocked", "notes": ["boom"], "attempts": 3, "last_model": "x/m"}
    requeue_for_retry(a, human=False)
    assert (a["status"], a["attempts"], a["retries"], a["start_after"]) == ("pending", 3, 1, "x/m")
    assert "human_retries" not in a and "guidance" not in a


def test_split_sub_tasks_carry_the_parent_hint_and_the_split_guidance(orch_env, fake_planner):
    task(orch_env, "T03")["guidance"] = ["use the zebra helper"]
    apply_message(orch_env.ctx, routed("task_command", "split", ["T03"], guidance="parse before you format"))
    subs = [t for t in orch_env.ctx.state["tasks"] if t["id"] in task(orch_env, "T03")["superseded_by"]]
    assert subs
    for s in subs:
        msg = opening_message(orch_env.ctx, s, "tests/test_x.py")
        assert "use the zebra helper" in msg and "parse before you format" in msg


def test_ask_human_applies_a_hint_sent_as_an_answer_and_keeps_waiting(orch_env, monkeypatch):
    ctx = orch_env.ctx
    ctx.state["assumptions"] = ["CSV per loan?"]
    ctx.cfg["ask"]["wait_s"] = 60
    orch_env.llm.script([route_json("hint", None, ["T04"], guidance="use renderRoutes"), route_json("answer")])
    sleeps = []

    def fake_sleep(s):
        sleeps.append(s)
        if len(sleeps) == 1:
            write_answer(orch_env, "T04: use renderRoutes")
        elif len(sleeps) == 3:
            write_answer(orch_env, "yes, one CSV per loan")
    monkeypatch.setattr(orchestrator.time, "sleep", fake_sleep)
    ask_human(ctx)
    assert task(orch_env, "T04")["guidance"] == ["use renderRoutes"]
    assert ctx.state["answers"] == ["yes, one CSV per loan"]
    assert len(orch_env.llm.calls) == 2


def test_plan_leaves_out_requirements_removed_before_planning(orch_env, monkeypatch):
    ctx = orch_env.ctx
    ctx.state["requirements"] = [{"id": "R1", "text": "keep", "status": "unchanged"},
                                 {"id": "R2", "text": "dropped", "status": "removed"}]
    seen = []
    monkeypatch.setattr(orchestrator, "_plan", lambda c, reqs, *a, **k: seen.append([r["id"] for r in reqs]) or [])
    orchestrator.phase_plan(ctx, None)
    assert seen == [["R1"]]
