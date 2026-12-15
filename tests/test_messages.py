import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from proofline.llm import LLMError, Reply
from proofline.messages import answer_question, normalize, route, run_state

FIX = Path(__file__).parent / "fixtures" / "messages"


def read(name):
    return (FIX / name).read_text(encoding="utf-8")


class FakeLLM:
    def __init__(self):
        self.replies, self.calls, self.error = [], [], None

    def script(self, *replies):
        self.replies = list(replies[0]) if len(replies) == 1 and isinstance(replies[0], list) else list(replies)

    def raise_on_chat(self, e):
        self.error = e

    def chat(self, role, msgs, max_tokens=None, tag="", start_after=None, **kw):
        self.calls.append({"role": role, "msgs": msgs, "tag": tag})
        if self.error:
            raise self.error
        return Reply(self.replies.pop(0), "a/m", 0.0, finish_reason="stop")

    def note_outcome(self, ok):
        pass


def make_ctx(tmp_path, tasks, current=None):
    events = []
    run = tmp_path / "run"
    (run / "spec").mkdir(parents=True)
    (run / "spec" / "requirements.v1.md").write_text("old reqs")
    (run / "spec" / "requirements.v2.md").write_text("R1: latest reqs")
    st = {"requirements": [{"id": "R1", "text": "auto plan", "status": "added"},
                           {"id": "R10", "text": "approve", "status": "unchanged"}],
          "tasks": tasks, "assumptions": ["which tank?"], "phase": "build", "current_task": current}
    return SimpleNamespace(state=st, cfg={"models": {"max_tokens": 4000}}, run_dir=run, llm=FakeLLM(),
                           ev=SimpleNamespace(emit=lambda k, **d: events.append((k, d))), events=events)


def tk(*ids, notes=None):
    return [{"id": i, "title": f"title {i}", "status": "blocked", "notes": notes or []} for i in ids]


@pytest.fixture
def ctx(tmp_path):
    return make_ctx(tmp_path, tk("T01", "T03", "T06", "T08"))


def route_json(kind, command=None, targets=(), confidence="high"):
    return json.dumps({"kind": kind, "targets": list(targets), "command": command, "guidance": "g",
                       "read_as": "read", "confidence": confidence})


@pytest.mark.parametrize("fixture,kind,command,target", [
    ("cr1_story.md", "new_story", None, None),
    ("cr2_split_t03.md", "task_command", "split", "T03"),
    ("cr3_t08_card.md", "task_command", "retry", "T08"),
    ("cr4_split_t06.md", "task_command", "split", "T06"),
    ("answer_decisions.txt", "answer", None, None),
    ("postfreeze_question.txt", "question", None, None),
])
def test_event_day_messages_reach_router_and_route_by_code_path(ctx, fixture, kind, command, target):
    ctx.llm.script(route_json(kind, command, [target] if target else []))
    r = route(ctx, read(fixture))
    assert (r["kind"], r["command"]) == (kind, command)
    assert target is None or r["targets"] == [target]
    assert not r["fallback"]
    assert [d for k, d in ctx.events if k == "human.message_routed"]
    assert read(fixture).strip()[:20] in ctx.llm.calls[0]["msgs"][1]["content"]


def test_unknown_target_becomes_low_confidence_hint_or_question():
    r = normalize({"kind": "task_command", "command": "split", "targets": ["T99"], "confidence": "high",
                   "guidance": "", "read_as": "split T99"}, {"tasks": tk("T01"), "requirements": []})
    assert r["kind"] == "question" and r["confidence"] == "low" and "wasn't sure" in r["read_as"]


def test_requirement_id_on_task_command_is_low_confidence():
    r = normalize({"kind": "task_command", "command": "retry", "targets": ["R10", "T01"], "confidence": "high",
                   "guidance": "", "read_as": "x"}, {"tasks": tk("T01"), "requirements": [{"id": "R10"}]})
    assert r["kind"] == "hint" and r["confidence"] == "low" and r["command"] is None
    assert "treated this as a hint" in r["read_as"]


def test_running_target_read_as_says_when():
    r = normalize({"kind": "task_command", "command": "split", "targets": ["T06"], "confidence": "high",
                   "guidance": "", "read_as": "split T06"}, {"tasks": tk("T06"), "requirements": [], "current_task": "T06"})
    assert r["kind"] == "task_command" and "when T06 finishes" in r["read_as"]


def test_router_failure_falls_back_to_story(ctx):
    ctx.llm.raise_on_chat(LLMError("down"))
    r = route(ctx, "anything")
    assert r["kind"] == "new_story" and r["fallback"] and "took it as a new story" in r["read_as"]
    assert [d for k, d in ctx.events if k == "human.message_routed"][0]["fallback"] is True


def test_invalid_kind_retries_then_falls_back(ctx):
    ctx.llm.script(route_json("bogus"), route_json("task_command"), '{"kind": "nope"}')
    r = route(ctx, "x")
    assert r["fallback"] and len(ctx.llm.calls) == 3


def test_invalid_then_valid_reply_is_used(ctx):
    ctx.llm.script(route_json("bogus"), route_json("question"))
    r = route(ctx, "what is it?")
    assert r["kind"] == "question" and not r["fallback"]


def test_run_state_lists_everything(tmp_path):
    c = make_ctx(tmp_path, tk("T01", notes=["a" * 300]), current="T01")
    s = run_state(c)
    assert "R10: approve | unchanged" in s and "T01: title T01 | blocked | " + "a" * 120 in s
    assert "a" * 121 not in s and "which tank?" in s and "build" in s and "Current task: T01" in s


def test_answer_question_writes_replies_md(ctx):
    ctx.llm.script(["Auto plan picks tanks by ..."])
    out = answer_question(ctx, "what exactly is it?")
    assert out.startswith("Auto plan")
    txt = (ctx.run_dir / "REPLIES.md").read_text()
    assert "Q: what exactly is it?" in txt and "A: Auto plan picks" in txt
    assert "R1: latest reqs" in ctx.llm.calls[0]["msgs"][1]["content"] and "old reqs" not in ctx.llm.calls[0]["msgs"][1]["content"]
    assert ctx.llm.calls[0]["role"] == "plan"
    assert [d for k, d in ctx.events if k == "human.reply"]


def test_answer_question_on_llm_error_gives_state(ctx):
    ctx.llm.raise_on_chat(LLMError("down"))
    out = answer_question(ctx, "q?")
    assert out.startswith("I couldn't answer right now; the current state is:") and "T01" in out
    assert "couldn't answer" in (ctx.run_dir / "REPLIES.md").read_text()


def test_unexpected_exception_falls_back_with_reason(ctx, monkeypatch):
    from proofline import messages

    def boom(c):
        raise KeyError("tasks")
    monkeypatch.setattr(messages, "run_state", boom)
    r = route(ctx, "x")
    assert r["fallback"] and r["fallback_reason"].startswith("KeyError")
    assert [d for k, d in ctx.events if k == "human.message_routed"][0]["fallback_reason"].startswith("KeyError")


def test_empty_read_as_gets_default():
    r = normalize({"kind": "task_command", "command": "split", "targets": ["T01"], "confidence": "high",
                   "guidance": "", "read_as": "  "}, {"tasks": tk("T01"), "requirements": []})
    assert r["read_as"] == "Read as: task_command split T01"


def test_answer_retries_once_then_succeeds(ctx):
    class Flaky(FakeLLM):
        def chat(self, *a, **k):
            if not self.calls:
                self.calls.append(1)
                raise LLMError("blip")
            return super().chat(*a, **k)
    ctx.llm = Flaky()
    ctx.llm.script(["second try"])
    assert answer_question(ctx, "q?") == "second try"
    assert [d for k, d in ctx.events if k == "human.reply"][0].get("error") is None


def test_answer_failure_after_retry_emits_error(ctx):
    ctx.llm.raise_on_chat(LLMError("down"))
    answer_question(ctx, "q?")
    ev = [d for k, d in ctx.events if k == "human.reply"][0]
    assert "couldn't answer" in ev["text"] and "down" in ev["error"] and len(ctx.llm.calls) == 2


def test_truncated_answer_is_marked(ctx):
    class Cut(FakeLLM):
        def chat(self, *a, **k):
            r = super().chat(*a, **k)
            r.finish_reason = "length"
            return r
    ctx.llm = Cut()
    ctx.llm.script(["partial", "partial two"])
    out = answer_question(ctx, "q?")
    assert out.endswith("(answer cut off)") and len(ctx.llm.calls) == 2
