import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from proofline import gates
from proofline.agent import GateResult, check_gates, run_agent
from proofline.config import DEFAULTS, deep_merge
from proofline.llm import Reply
from proofline.orchestrator import Ctx

PYTEST = f"{sys.executable} -m pytest -q -rfE -p no:cacheprovider"
CALC = "def add(a, b):\n    return a + b\n"
SUB_TEST = "import calc\n\n\ndef test_sub():\n    assert calc.subtract(3, 1) == 2\n"
ADD_TEST = "import calc\n\n\ndef test_add_again():\n    assert calc.add(1, 2) == 3\n"
TWO_TEST = SUB_TEST + "\n\ndef test_sub_neg():\n    assert calc.subtract(1, 3) == -2\n"


def act(**kw) -> str:
    return json.dumps(kw)


def write_test_action(content):
    return act(action="write", path="tests/test_sub.py", content=content)


def run_test():
    return act(action="test")


def edit_add_subtract():
    return act(action="edit", path="calc.py", old="    return a + b\n",
               new="    return a + b\n\n\ndef subtract(a, b):\n    return a - b\n")


def bad_edit():
    return act(action="edit", path="calc.py", old="    return a + b\n",
               new="    return a + b\n\n\ndef subtract(a, b):\n    return a + b + 0\n")


def fix_edit():
    return act(action="edit", path="calc.py", old="    return a + b + 0\n", new="    return a - b\n")


def done():
    return act(action="done", summary="added subtract")


def stuck(reason, split=None):
    return act(action="stuck", reason=reason, **({"split": split} if split else {}))


def truncated(text):
    return ("TRUNC", text)


def happy():
    return [write_test_action(SUB_TEST), run_test(), edit_add_subtract(), run_test(), done()]


class FakeLLM:
    def __init__(self):
        self.replies, self.calls = [], []

    def chat(self, role, messages, max_tokens=None, temperature=None, tag="", start_after=None, cache_salt="", until=None):
        self.calls.append({"role": role, "messages": [dict(m) for m in messages], "tag": tag,
                           "start_after": start_after, "cache_salt": cache_salt})
        text, model = self.replies.pop(0)
        fin, self.last_loop_cut = "stop", 0
        if isinstance(text, tuple):
            text, fin, self.last_loop_cut = text[1], "length", 500 if text[0] == "LOOP" else 0
        return Reply(text=text, model=model, latency=0.0, prompt_tokens=10, completion_tokens=5, finish_reason=fin)

    def models_for(self, role):
        return ["a/m", "b/m"]

    def note_outcome(self, ok):
        pass


def _git(root, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", *args], cwd=root, check=True, env=env, capture_output=True, text=True).stdout


@pytest.fixture
def loop_env(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text(CALC)
    (repo / "conftest.py").write_text("")
    (repo / ".gitignore").write_text("__pycache__/\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text("from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    cfg = deep_merge(DEFAULTS, {"run": {"repo": str(repo), "run_dir": str(tmp_path / "run")},
                                "exec": {"test": PYTEST, "test_one": PYTEST + " {files}", "lint": ""}})
    ctx = Ctx(cfg)
    ctx.ev.quiet = True
    ctx.tc = {"test": PYTEST, "test_one": PYTEST + " {files}", "lint": "", "lang": "python", "framework": "pytest"}
    t = {"id": "T01", "title": "Add subtract", "steps": "Add subtract(a, b) to calc.py", "req_ids": ["R1"],
         "files": ["calc.py"], "new_files": [], "test_file": "tests/test_sub.py", "status": "running",
         "started_at": time.time(), "notes": [], "kind": "build", "attempts": 0}
    ctx.state = {"requirements": [{"id": "R1", "text": "Provide subtract(a, b)", "acceptance": ["subtract(3, 1) is 2"]}],
                 "stale_tests": [], "tasks": [t]}
    ctx.state["baseline"] = gates.run_tests(ctx)
    ctx.llm = FakeLLM()
    events = []
    emit = ctx.ev.emit

    def record(kind, **data):
        events.append((kind, data))
        return emit(kind, **data)
    ctx.ev.emit = record
    base = ctx.git.head()

    def script(replies, models=None):
        models = models or ["a/m"] * len(replies)
        ctx.llm.replies = list(zip(replies, models))

    def transcript():
        f = sorted((tmp_path / "run" / "transcripts").glob("T01-a*-loop.json"))[-1]
        return json.loads(f.read_text())

    def observations():
        return [m["content"] for m in transcript()["messages"][2:] if m["role"] == "user"]

    return SimpleNamespace(
        ctx=ctx, t=t, base=base, repo=repo, script=script, calls=ctx.llm.calls, observations=observations,
        transcript=transcript, events=lambda kind: [d for k, d in events if k == kind],
        git_log=lambda: _git(repo, "log", "--format=%s").splitlines(),
        worktree_clean_at_base=lambda: ctx.git.head() == base and not _git(repo, "status", "--porcelain").strip())


def far_future():
    return time.time() + 600


def test_happy_path_red_then_edit_then_done_commits(loop_env):
    loop_env.script(happy())
    assert run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future()) == "passed"
    assert loop_env.git_log()[0].startswith("T01 [R1] Add subtract (tests:")
    t = loop_env.t
    assert t["commit"] and t["full_suite_checked"] is True and t["tests_added"] == ["tests/test_sub.py"]
    assert t["history"][-1]["steps"] == 5 and t["history"][-1]["models"] == ["a/m"] and t["last_model"] == "a/m"
    assert "calc.py" in t["history"][-1]["changed"]
    steps = loop_env.events("agent.step")
    assert len(steps) == 5 and steps[0]["action"] == "write" and steps[0]["model"] == "a/m"
    assert all(len(s["args"]) <= 200 for s in steps)
    assert loop_env.transcript()["steps"] == 5


def test_gate_failure_feeds_back_instead_of_restarting(loop_env):
    loop_env.script([write_test_action(SUB_TEST), run_test(), bad_edit(), done(), fix_edit(), done()])
    assert run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future()) == "passed"
    obs = loop_env.observations()
    assert "acceptance test" in obs[3]          # the failed gate came back as an observation
    assert obs[3].splitlines()[0].startswith("[")  # starts with a header line, so compaction stubs it well


def test_truncated_reply_gets_smaller_action_hint(loop_env):
    loop_env.script([truncated('{"action":"write","path":"tests/test_sub.py","content":"imp')] + happy())
    assert run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future()) == "passed"
    assert "cut off" in loop_env.observations()[0]
    assert not (loop_env.repo / "tests" / "test_sub.py").read_text().startswith("imp\n")


def test_three_invalid_replies_switch_model(loop_env):
    loop_env.script(["no json", "still none", "nope"] + happy(), models=["a/m"] * 3 + ["b/m"] * 5)
    assert run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future()) == "passed"
    assert [c["start_after"] for c in loop_env.calls[:4]] == [None, None, None, "a/m"]
    sw = loop_env.events("agent.model_switch")
    assert sw and sw[0]["from"] == "a/m" and sw[0]["to"] == "b/m"
    assert loop_env.t["history"][-1]["models"] == ["a/m", "b/m"] and loop_env.t["last_model"] == "b/m"


def test_start_after_from_task_pins_first_call(loop_env):
    loop_env.t["start_after"] = "a/m"
    loop_env.script(happy(), models=["b/m"] * 5)
    run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future())
    assert loop_env.calls[0]["start_after"] == "a/m" and "start_after" not in loop_env.t


def test_step_budget_blocks_with_last_gate_note(loop_env):
    loop_env.ctx.cfg["tasks"]["max_steps"] = 4
    loop_env.script([write_test_action(SUB_TEST), run_test(), bad_edit(), done()])
    assert run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future()) == "blocked"
    note = loop_env.t["notes"][-1]
    assert "step budget" in note and note.split(":", 1)[1].strip()
    assert "acceptance test" in note
    assert loop_env.worktree_clean_at_base()
    assert loop_env.t["history"][-1]["last_gate"]


def test_already_satisfied_commits_test_only(loop_env):
    loop_env.script([write_test_action(ADD_TEST), run_test(), done()])
    assert run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future()) == "already-satisfied"
    assert loop_env.git_log()[0] == "T01 [R1] test: Add subtract (already satisfied)"
    assert loop_env.ctx.git("show", "--name-only", "--format=", "HEAD").split() == ["tests/test_sub.py"]


def test_already_green_test_rewritten_to_fail_is_not_committed(loop_env):
    loop_env.ctx.cfg["tasks"]["max_steps"] = 4
    loop_env.ctx.full_suite_now = lambda: False   # no full suite run to catch it by accident
    loop_env.script([write_test_action(ADD_TEST), run_test(), write_test_action(SUB_TEST), done()])
    assert run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future()) == "blocked"
    assert "already satisfied" not in "\n".join(loop_env.git_log())
    last = loop_env.observations()[-1]
    assert last.startswith("[done refused:") and "acceptance test" in last


@pytest.mark.parametrize("content, reason", [(SUB_TEST, "acceptance test red"), ("def test_x(:\n", "syntax")])
def test_already_satisfied_reruns_gates_before_commit(loop_env, content, reason):
    from proofline.agent import _already_satisfied
    (loop_env.repo / "tests" / "test_sub.py").write_text(content)
    sha, g = _already_satisfied(loop_env.ctx, loop_env.t, loop_env.base, "tests/test_sub.py")
    assert not sha and not g.ok and g.reason == reason
    assert loop_env.ctx.git.head() == loop_env.base


def test_stuck_records_split_proposal(loop_env):
    loop_env.script([write_test_action(SUB_TEST),
                     stuck("too big", split=[{"title": "A", "steps": "a", "files": ["calc.py"]}])])
    assert run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future()) == "blocked"
    assert loop_env.t["split_proposal"][0]["title"] == "A"
    assert "too big" in loop_env.t["notes"][-1]
    assert loop_env.worktree_clean_at_base()


def test_cache_salt_is_per_attempt_and_step(loop_env):
    loop_env.script(happy())
    run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future())
    assert [c["cache_salt"] for c in loop_env.calls[:2]] == ["T01:1:0", "T01:1:1"]
    assert [c["tag"] for c in loop_env.calls[:2]] == ["T01-s0", "T01-s1"]


def test_dropping_test_cases_fails_gate(loop_env):   # red with 2 cases, later rewritten to 1
    loop_env.ctx.cfg["tasks"]["max_steps"] = 5
    loop_env.script([write_test_action(TWO_TEST), run_test(), write_test_action(SUB_TEST), edit_add_subtract(), done()])
    assert run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future()) == "blocked"
    assert "fewer test cases" in loop_env.observations()[-1]


def test_refused_write_emits_event(loop_env):
    loop_env.script([act(action="write", path="calc.py", content="x = 1\n")] + happy())
    assert run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future()) == "passed"
    ref = loop_env.events("agent.refused")
    assert ref and ref[0]["action"] == "write" and "failing test first" in ref[0]["why"]


def test_check_gates_reports_red_acceptance_test(loop_env):
    from proofline.agent_tools import Action, Toolbox
    tb = Toolbox(loop_env.ctx, loop_env.t, loop_env.base, "tests/test_sub.py")
    tb.run(Action("write", {"path": "tests/test_sub.py", "content": SUB_TEST}))
    tb.run(Action("test", {}))
    g = check_gates(loop_env.ctx, loop_env.t, loop_env.base, tb)
    assert isinstance(g, GateResult) and not g.ok and "acceptance test" in g.feedback


def test_history_survives_a_timeout(loop_env):
    from proofline.worker import TaskTimeout
    loop_env.script(happy())
    with pytest.raises(TaskTimeout):
        run_agent(loop_env.ctx, loop_env.t, loop_env.base, time.time() - 1)
    assert loop_env.t["history"][-1]["steps"] == 0


# -- run_task wiring


def test_run_task_counts_attempts_and_keeps_number_on_resume(loop_env, monkeypatch):
    from proofline import agent, worker
    seen = []
    monkeypatch.setattr(agent, "run_agent", lambda ctx, t, base, deadline: seen.append(t["attempt_no"]) or "passed")
    loop_env.ctx.state["hard_stop"] = time.time() + 3600
    worker.run_task(loop_env.ctx, loop_env.t)
    worker.run_task(loop_env.ctx, loop_env.t)
    loop_env.t["resuming"] = True
    worker.run_task(loop_env.ctx, loop_env.t)
    assert seen == [1, 2, 2] and "resuming" not in loop_env.t


def test_run_task_pipeline_worker_uses_old_path(loop_env, monkeypatch):
    from proofline import agent, worker
    monkeypatch.setattr(agent, "run_agent", lambda *a: pytest.fail("agent used"))
    monkeypatch.setattr(worker, "_run", lambda ctx, t, base, kws, deadline: "passed")
    loop_env.ctx.state["hard_stop"] = time.time() + 3600
    loop_env.ctx.cfg["tasks"]["worker"] = "pipeline"
    assert worker.run_task(loop_env.ctx, loop_env.t) == "passed"


@pytest.mark.parametrize("setup, why", [(lambda env: env.t.update(kind="remove"), "removal task"),
                                        (lambda env: env.ctx.tc.update(test=""), "no test command")])
def test_run_task_routes_to_pipeline_when_agent_cannot_work(loop_env, monkeypatch, setup, why):
    from proofline import agent, worker
    ran = []
    monkeypatch.setattr(agent, "run_agent", lambda *a: ran.append("agent") or "passed")
    monkeypatch.setattr(worker, "_run", lambda ctx, t, base, kws, deadline: ran.append("pipeline") or "passed")
    loop_env.ctx.state["hard_stop"] = time.time() + 3600
    setup(loop_env)
    assert worker.run_task(loop_env.ctx, loop_env.t) == "passed"
    assert ran == ["pipeline"] and loop_env.t["notes"][-1] == f"pipeline worker used: {why}"


def test_finish_never_writes_an_empty_last_error(loop_env):
    from proofline.worker import _finish
    _finish(loop_env.ctx, loop_env.t, "blocked", "failed after 3 attempts; last error: ")
    assert loop_env.t["notes"][-1] == "failed after 3 attempts; last error: (none recorded; see the task transcript)"


def test_defaults():
    assert DEFAULTS["tasks"]["worker"] == "agent" and DEFAULTS["tasks"]["max_steps"] == 30


# -- why the previous attempt ended reaches the next one


def _second_opening(env):
    from proofline.orchestrator import requeue_for_retry
    requeue_for_retry(env.t, human=False)
    env.t["attempt_no"] = 2
    n = len(env.calls)
    env.script(happy())
    assert run_agent(env.ctx, env.t, env.base, far_future()) == "passed"
    return env.calls[n]["messages"][1]["content"]


def test_retry_after_stuck_names_the_stuck_reason(loop_env):
    loop_env.script([write_test_action(SUB_TEST), stuck("needs the zebra migration first")])
    assert run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future()) == "blocked"
    assert "zebra migration" in loop_env.t["history"][-1]["ended"]
    loop_env.t["notes"] = []  # the reason must come from the history, not only from the notes
    msg = _second_opening(loop_env)
    assert "zebra migration" in msg and "no result" not in msg


def test_retry_after_step_budget_names_the_last_failure(loop_env):
    loop_env.ctx.cfg["tasks"]["max_steps"] = 3
    loop_env.script([write_test_action(SUB_TEST), run_test(),
                     act(action="edit", path="calc.py", old="def zebra():\n", new="x")])
    assert run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future()) == "blocked"
    ended = loop_env.t["history"][-1]["ended"]
    assert "step budget used up" in ended and "was not found" in ended
    loop_env.ctx.cfg["tasks"]["max_steps"] = 30
    loop_env.t["notes"] = []
    msg = _second_opening(loop_env)
    assert "step budget used up" in msg and "was not found" in msg


@pytest.mark.parametrize("exc, why", [("timeout", "task time budget used up"), ("deadline", "run deadline reached"),
                                      ("llm", "model unavailable")])
def test_history_records_why_an_attempt_was_cut_short(loop_env, exc, why):
    from proofline.llm import DeadlineHit, LLMError
    from proofline.worker import TaskTimeout
    err = {"timeout": TaskTimeout(), "deadline": DeadlineHit("hard stop"), "llm": LLMError("all endpoints down")}[exc]

    def boom(*a, **k):
        raise err
    loop_env.ctx.llm.chat = boom
    with pytest.raises(type(err)):
        run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future())
    assert why in loop_env.t["history"][-1]["ended"]


def test_loop_cut_reply_is_not_reported_as_the_length_limit(loop_env):
    loop_env.script([("LOOP", '{"action":"write","path":"tests/test_sub.py","content":"ab ab ab')] + happy())
    assert run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future()) == "passed"
    first = loop_env.observations()[0]
    assert "repeat" in first and "length limit" not in first


def test_start_after_pin_is_kept_while_the_attempt_runs(loop_env):
    loop_env.t["start_after"] = "a/m"
    seen = []
    chat = loop_env.ctx.llm.chat

    def watching(*a, **k):
        seen.append(loop_env.t.get("start_after"))
        return chat(*a, **k)
    loop_env.ctx.llm.chat = watching
    loop_env.script(happy(), models=["b/m"] * 5)
    assert run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future()) == "passed"
    assert seen == ["a/m"] * 5 and "start_after" not in loop_env.t


@pytest.mark.parametrize("exc", [SystemExit(143), KeyboardInterrupt()])
def test_stopping_the_run_does_not_end_the_attempt(loop_env, exc):
    loop_env.t["start_after"] = "a/m"

    def stop(*a, **k):
        raise exc
    loop_env.ctx.llm.chat = stop
    with pytest.raises(type(exc)):
        run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future())
    assert loop_env.t["start_after"] == "a/m" and not loop_env.t.get("history")


def test_history_keeps_only_the_action_that_ran(loop_env):
    """A reply with several actions and made-up results must not stay in the conversation: the model then believes
    the later actions ran."""
    first = write_test_action(SUB_TEST)
    loop_env.script([first + run_test() + "The test now passes." + done()] + happy()[1:])
    assert run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future()) == "passed"
    said = [m["content"] for m in loop_env.transcript()["messages"] if m["role"] == "assistant"]
    assert json.loads(said[0]) == json.loads(first)
    assert "2 more" in loop_env.observations()[0]


def test_interim_report_files_are_not_counted_against_the_next_task(loop_env):
    """After a checkpoint the factory rewrites factory-logs/; when a previous run committed that folder, every next
    task was refused for changing it (seen live: a finished task used up 60 steps)."""
    logs = loop_env.repo / "factory-logs"
    logs.mkdir()
    (logs / "RUN_REPORT.md").write_text("old\n")
    _git(loop_env.repo, "add", "-f", "factory-logs")
    _git(loop_env.repo, "commit", "-qm", "report of an earlier run")
    (logs / "RUN_REPORT.md").write_text("interim\n" * 2000)
    (logs / "events.jsonl").write_text("{}\n")
    loop_env.script(happy())
    assert run_agent(loop_env.ctx, loop_env.t, loop_env.ctx.git.head(), far_future()) == "passed"
    files = _git(loop_env.repo, "show", "--name-only", "--format=", "HEAD").split()
    assert files and not any(f.startswith("factory-logs") for f in files)
    loop_env.ctx.git("add", "-f", "factory-logs")  # the final report still commits it
    assert loop_env.ctx.git.commit_all("report", logs=True)
    assert "factory-logs/events.jsonl" in _git(loop_env.repo, "show", "--name-only", "--format=", "HEAD").split()


def test_same_refused_edit_three_times_switches_model(loop_env):
    nope = act(action="edit", path="calc.py", old="not in the file", new="x")
    loop_env.script([write_test_action(SUB_TEST), run_test(), nope, act(action="read", path="calc.py"), nope, nope,
                     edit_add_subtract(), done()], models=["a/m"] * 6 + ["b/m"] * 2)
    assert run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future()) == "passed"
    sw = loop_env.events("agent.model_switch")
    assert len(sw) == 1 and sw[0]["to"] == "b/m" and "refused 3 times" in sw[0]["why"]
    assert loop_env.calls[6]["start_after"] == "a/m" and loop_env.calls[5]["start_after"] is None
    assert "refused 2 times" in loop_env.observations()[4]


def test_done_is_refused_when_existing_code_was_thrown_away(loop_env):
    body = "def keep():\n" + "".join(f"    value_{i} = {i}\n" for i in range(30)) + "    return value_0\n"
    (loop_env.repo / "calc.py").write_text(CALC + "\n\n" + body)
    _git(loop_env.repo, "commit", "-qam", "more")
    base = loop_env.ctx.git.head()
    sub = "\n\ndef subtract(a, b):\n    return a - b\n"
    loop_env.script([write_test_action(SUB_TEST), run_test(), act(action="write", path="calc.py", content=CALC + sub), done(),
                     act(action="write", path="calc.py", content=CALC + "\n\n" + body + sub), done()])
    assert run_agent(loop_env.ctx, loop_env.t, base, far_future()) == "passed"
    assert "done refused: incomplete" in loop_env.observations()[3] and "existing lines were deleted" in loop_env.observations()[3]
    assert "value_29" in (loop_env.repo / "calc.py").read_text()


# ---------------------------------------------------------------- independent review, core tasks

def reviewed(loop_env, *verdicts):
    """roles.review is set: the fake model answers review calls from `verdicts`, the rest from the script."""
    loop_env.ctx.cfg["models"]["roles"] = {"edit": ["a/m", "b/m"], "review": ["b/m"]}
    plain, left, asked = loop_env.ctx.llm.chat, list(verdicts), []

    def chat(role, messages, **kw):
        if role != "review":
            return plain(role, messages, **kw)
        asked.append(messages[-1]["content"])
        return Reply(text=left.pop(0), model="b/m", latency=0.0, prompt_tokens=1, completion_tokens=1, finish_reason="stop")
    loop_env.ctx.llm.chat = chat
    return asked


OK = '{"verdict": "accept", "problems": []}'
NO = '{"verdict": "reject", "problems": [{"kind": "fake", "file": "calc.py", "problem": "always 0", "fix": "subtract"}]}'


def test_reviewer_objection_goes_back_to_the_agent(loop_env):
    (loop_env.repo / "README.md").write_text("Subtraction must be exact.\n")
    asked = reviewed(loop_env, NO, OK)
    loop_env.script(happy() + [done()])
    assert run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future()) == "passed"
    assert "done refused: review" in loop_env.observations()[4] and "always 0" in loop_env.observations()[4]
    assert "Subtraction must be exact." in asked[0] and "def subtract" in asked[0] and "subtract(3, 1) is 2" in asked[0]
    assert [e["ok"] for e in loop_env.events("review.done")] == [False, True]


def test_an_objection_that_stays_blocks_the_task_for_another_model(loop_env):
    reviewed(loop_env, NO, NO, NO)
    loop_env.script(happy() + [done(), done()])
    assert run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future()) == "blocked"
    assert "still objects after 3 reviews" in loop_env.t["notes"][-1] and "always 0" in loop_env.t["notes"][-1]
    assert loop_env.worktree_clean_at_base() and "still objects" in loop_env.t["history"][-1]["ended"]


def test_an_unusable_reviewer_does_not_block_work(loop_env):
    reviewed(loop_env, "hm", "hm")
    loop_env.script(happy())
    assert run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future()) == "passed"
    assert loop_env.events("review.skipped")


def test_a_test_that_is_green_at_once_is_reviewed_before_it_is_committed(loop_env):
    reviewed(loop_env, NO, OK)
    loop_env.script([write_test_action(ADD_TEST), run_test(), done(), done()])
    assert run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future()) == "already-satisfied"
    assert "done refused: review" in loop_env.observations()[2]


def test_core_task_starts_on_the_review_model(loop_env):
    reviewed(loop_env, OK)
    loop_env.t["core"] = True
    loop_env.ctx.llm.models_for = lambda role: ["b/m", "a/m"] if role == "review" else ["a/m", "b/m"]
    loop_env.script(happy())
    run_agent(loop_env.ctx, loop_env.t, loop_env.base, far_future())
    assert loop_env.calls[0]["start_after"] == "a/m"  # the next one is b/m


def test_new_type_errors_are_refused_and_old_ones_are_not(loop_env):
    old = "src/a.ts(3,1): error TS1: old one"
    (loop_env.repo / "types.txt").write_text(old + "\n")
    _git(loop_env.repo, "add", "-A")
    _git(loop_env.repo, "commit", "-qm", "types")
    ctx = loop_env.ctx
    ctx.tc["typecheck"] = "cat types.txt; exit 2"
    ctx.state["type_baseline"] = {k: len(v) for k, v in gates.type_errors(ctx).items()}
    assert gates.new_type_errors(ctx) == []
    (loop_env.repo / "types.txt").write_text("src/a.ts(9,1): error TS1: old one\napps/api typecheck: src/b.ts(2,5): error TS2: new one\n")
    assert gates.new_type_errors(ctx) == ["src/b.ts:2: TS2: new one"]  # the old one only moved
    base = ctx.git.head()
    loop_env.script(happy() + [write_test_action(SUB_TEST), act(action="stuck", reason="x")])
    assert run_agent(ctx, loop_env.t, base, far_future()) == "blocked"
    assert "done refused: type errors" in loop_env.observations()[4] and "new one" in loop_env.observations()[4]
