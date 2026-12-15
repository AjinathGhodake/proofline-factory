import json
import time
from types import SimpleNamespace

import pytest

from proofline import orchestrator
from proofline.orchestrator import requeue_blocked, split_task


def blocked_task(**kw):
    t = {"id": "T01", "title": "Add calc", "status": "blocked", "req_ids": ["R1"], "files": ["calc.py"],
         "new_files": [], "steps": "write add()", "deps": [], "notes": ["failed: boom"], "attempts": 3}
    t.update(kw)
    return t


@pytest.fixture
def orch_ctx(tmp_path):
    events = []
    st = {"tasks": [], "requirements": [{"id": "R1", "text": "add", "acceptance": []}]}
    (tmp_path / "spec").mkdir()
    ctx = SimpleNamespace(state=st, cfg={"tasks": {"retry_blocked": 2, "max_minutes": 12, "max_tasks": 12}},
                          save=lambda: None, run_dir=tmp_path, stop_new_at=lambda: time.time() + 3600,
                          ev=SimpleNamespace(emit=lambda k, **d: events.append((k, d))), events=events)
    return ctx


@pytest.fixture
def fake_planner(monkeypatch):
    seen = {}

    def plan(ctx, reqs, extra="", max_tasks=None):
        seen["last_prompt"], seen["max_tasks"] = extra, max_tasks
        return [{"title": "part one", "req_ids": ["R1"], "files": ["calc.py"], "new_files": [], "test_file": "",
                 "steps": "s1", "deps": []},
                {"title": "part two", "req_ids": ["R1"], "files": ["calc.py"], "new_files": [], "test_file": "",
                 "steps": "s2", "deps": [1]}]

    monkeypatch.setattr(orchestrator, "_plan", plan)
    class Planner:
        seen = None

        @property
        def last_prompt(self):
            return self.seen["last_prompt"]

    Planner.seen = seen
    return Planner()


def put(ctx, *tasks):
    ctx.state["tasks"][:] = list(tasks)
    return tasks[0]


def test_first_auto_retry_starts_on_next_model(orch_ctx):
    t = put(orch_ctx, blocked_task(history=[{"attempt_no": 1, "models": ["a/m", "b/m"], "last_gate": "x"}],
                                   last_model="b/m"))
    assert requeue_blocked(orch_ctx)
    assert t["status"] == "pending" and t["start_after"] == "b/m" and t["auto_retries"] == 1
    assert t["retries"] == 1 and "boom" in t["retry_context"]


def test_second_auto_retry_splits(orch_ctx, fake_planner):
    t = put(orch_ctx, blocked_task(auto_retries=1, history=[{"attempt_no": 2, "models": ["a/m"], "last_gate": "gate x"}],
                                   split_proposal=[{"title": "A", "steps": "a", "files": ["calc.py"]}]),
            {"id": "T02", "status": "pending", "req_ids": ["R2"], "files": [], "new_files": [], "deps": []})
    assert requeue_blocked(orch_ctx)
    assert t["status"] == "superseded"
    subs = [x for x in orch_ctx.state["tasks"] if x["id"] in t["superseded_by"]]
    assert 2 <= len(subs) <= 3 and subs[1]["deps"] == [subs[0]["id"]] and subs[0]["deps"] == []
    assert all(s["req_ids"] == t["req_ids"] and s["status"] == "pending" for s in subs)
    assert '"title": "A"' in fake_planner.last_prompt and "gate x" in fake_planner.last_prompt
    assert "Add calc" in fake_planner.last_prompt and fake_planner.seen["max_tasks"] == 3
    ids = [x["id"] for x in orch_ctx.state["tasks"]]
    assert ids.index(subs[0]["id"]) < ids.index("T02")  # inserted at the first pending position
    assert any(k == "task.split" and d["task"] == "T01" and d["into"] == t["superseded_by"] for k, d in orch_ctx.events)


def test_no_third_auto_retry(orch_ctx):
    t = put(orch_ctx, blocked_task(auto_retries=2))
    assert not requeue_blocked(orch_ctx) and t["status"] == "blocked"


def test_split_failure_leaves_task_blocked(orch_ctx, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("planner down")

    monkeypatch.setattr(orchestrator, "_plan", boom)
    t = put(orch_ctx, blocked_task(auto_retries=1))
    assert not requeue_blocked(orch_ctx) and t["status"] == "blocked" and t["auto_retries"] == 2


def test_split_task_uses_explicit_guidance(orch_ctx, fake_planner):
    t = put(orch_ctx, blocked_task())
    ids = split_task(orch_ctx, t, guidance="do the parsing first")
    assert len(ids) == 2 and "do the parsing first" in fake_planner.last_prompt


def test_human_retry_does_not_use_up_escalation(tmp_path):
    from tests.test_ui import _control_env, _post
    cfg, srv, base = _control_env(tmp_path)
    (tmp_path / "BRIEF.md").write_text("Build it.")
    (tmp_path / "target" / ".git").mkdir(parents=True)
    rd = tmp_path / "run"
    rd.mkdir()
    (rd / "state.json").write_text(json.dumps({"phase": "done", "hard_stop": time.time() - 60, "tasks": [
        {"id": "T02", "status": "blocked", "attempts": 3, "auto_retries": 1, "notes": ["x"]}]}))
    srv.control.run_cmd = lambda fresh: ["/bin/sleep", "30"]
    try:
        code, res = _post(base, "/api/retry", {})
        assert code == 200, res
        for _ in range(30):
            t = json.loads((rd / "state.json").read_text())["tasks"][0]
            if t["status"] == "pending":
                break
            time.sleep(0.2)
        assert t["status"] == "pending" and t["auto_retries"] == 1 and t["human_retries"] == 1
    finally:
        srv.control.stop_for_tests()
        srv.shutdown()


def test_skipped_tasks_are_not_counted_live(tmp_path):
    from proofline import floor, report
    rd = tmp_path / "run"
    rd.mkdir()
    tasks = [{"id": "T01", "status": "passed", "req_ids": []}, {"id": "T02", "status": "skipped", "req_ids": []},
             {"id": "T03", "status": "superseded", "req_ids": []}]
    (rd / "state.json").write_text(json.dumps({"phase": "tasks", "tasks": tasks}))
    snap = floor.snapshot({"run": {"run_dir": str(rd)}})
    assert snap["progress"]["total"] == 1, snap
    ctx = SimpleNamespace(state={"tasks": tasks, "crs": [], "requirements": []}, run_dir=rd,
                      cfg={"report": {"title": "t"}})
    (rd / "events.jsonl").write_text("")
    assert report.build(ctx)["tasks_total"] == 1


def test_blocked_sub_task_is_not_retried_or_split_again(orch_ctx, fake_planner):
    t = put(orch_ctx, blocked_task(auto_retries=1))
    assert requeue_blocked(orch_ctx)
    subs = [x for x in orch_ctx.state["tasks"] if x["id"] in t["superseded_by"]]
    assert all(s["split_from"] == "T01" for s in subs)
    for s in subs:
        s["status"] = "blocked"
    assert not requeue_blocked(orch_ctx)
    assert all(s["status"] == "blocked" for s in subs)
    assert not any(k in ("task.retry", "task.split") and d["task"] != "T01" for k, d in orch_ctx.events)
