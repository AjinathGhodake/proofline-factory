"""Read each human message for intent (story, task command, hint, answer, question) before anything acts on it."""
from __future__ import annotations

import re
import time

from . import spec
from .llm import LLMError
from .spec import Invalid
from .util import atomic_write, clock

KINDS = ("new_story", "change_story", "task_command", "hint", "answer", "question")
COMMANDS = ("retry", "split", "skip")

_FALLBACK_READ_AS = "I couldn't work out what you meant, so I took it as a new story."
_UNSURE_HINT = "I wasn't sure; I treated this as a hint. Re-send it naming the task and what to do."
_COULDNT = "I couldn't answer right now; the current state is:\n\n"
_UNSURE_QUESTION = "I wasn't sure; I treated this as a question. Re-send it naming the task and what to do."


def run_state(ctx) -> str:
    st = ctx.state
    lines = ["Requirements:"]
    for r in st.get("requirements") or []:
        lines.append(f"{r.get('id')}: {r.get('text')} | {r.get('status', '')}")
    lines.append("Tasks:")
    for t in st.get("tasks") or []:
        notes = t.get("notes") or []
        last = str(notes[-1] if isinstance(notes, list) else notes).replace("\n", " ")[:120] if notes else ""
        lines.append(f"{t.get('id')}: {t.get('title')} | {t.get('status', '')} | {last}")
    lines.append("Open assumptions:")
    lines += [f"- {a}" for a in st.get("assumptions") or []] or ["- none"]
    lines.append(f"Phase: {st.get('phase') or 'unknown'}")
    lines.append(f"Current task: {st.get('current_task') or 'none'}")
    return "\n".join(lines)


def _validate(obj) -> dict:
    if not isinstance(obj, dict):
        raise Invalid("expected a JSON object")
    kind = str(obj.get("kind") or "").strip().lower()
    if kind not in KINDS:
        raise Invalid(f"kind must be one of {', '.join(KINDS)}")
    cmd = obj.get("command")
    cmd = str(cmd).strip().lower() if cmd not in (None, "", "null") else None
    if cmd is not None and cmd not in COMMANDS:
        raise Invalid(f"command must be one of {', '.join(COMMANDS)} or null")
    if kind == "task_command" and cmd is None:
        raise Invalid("a task_command needs a command")
    if kind != "task_command":
        cmd = None
    targets = obj.get("targets") or []
    if not isinstance(targets, list):
        raise Invalid("targets must be a list of ids")
    conf = str(obj.get("confidence") or "high").strip().lower()
    if conf not in ("high", "low"):
        raise Invalid("confidence must be high or low")
    return {"kind": kind, "targets": [str(t).strip().upper() for t in targets if str(t).strip()],
            "command": cmd, "guidance": str(obj.get("guidance") or "").strip(),
            "read_as": str(obj.get("read_as") or "").strip(), "confidence": conf, "fallback": False}


def _default_read_as(r: dict) -> str:
    return " ".join(["Read as:", r["kind"]] + ([r["command"]] if r.get("command") else []) + list(r.get("targets") or []))


def normalize(r: dict, state: dict) -> dict:
    out = dict(r)
    out.setdefault("fallback", False)
    if not str(out.get("read_as") or "").strip():
        out["read_as"] = _default_read_as(out)
    tasks = {t.get("id") for t in state.get("tasks") or []}
    reqs = {q.get("id") for q in state.get("requirements") or []}
    targets = list(out.get("targets") or [])
    if out.get("kind") in ("task_command", "hint"):
        if any(t not in tasks and (t not in reqs or out["kind"] == "task_command") for t in targets):
            out["confidence"] = "low"
        if out["kind"] == "task_command" and not targets:
            out["confidence"] = "low"
    if out.get("confidence") == "low" and out.get("kind") != "question":
        known = any(t in tasks for t in targets)
        out["kind"] = "hint" if known else "question"
        out["command"] = None
        out["read_as"] = (str(out.get("read_as") or "").rstrip() + " " + (_UNSURE_HINT if known else _UNSURE_QUESTION)).strip()
    cur = state.get("current_task")
    if cur and cur in targets and out.get("kind") != "question":
        out["read_as"] = str(out.get("read_as") or "") + f" (will take effect when {cur} finishes)"
    return out


def route(ctx, text: str) -> dict:
    try:
        user = spec.prompt("route", state=run_state(ctx), message=text)
        res = spec.ask_json(ctx, "plan", user, _validate, "route", max_tokens=800)
        res = normalize(res, ctx.state)
    except Exception as e:  # never raises: a message is never dropped
        res = fallback_route(f"{type(e).__name__}: {e}")
    ctx.ev.emit("human.message_routed", **{k: res[k] for k in ("kind", "targets", "command", "read_as", "confidence", "fallback", "fallback_reason") if k in res})
    return res


def _latest_requirements(ctx) -> str:
    files = list((ctx.run_dir / "spec").glob("requirements.v*.md"))
    files = [f for f in files if re.fullmatch(r"requirements\.v\d+\.md", f.name)]
    if not files:
        return "(none yet)"
    best = max(files, key=lambda f: int(re.findall(r"\d+", f.name)[0]))
    return best.read_text(encoding="utf-8", errors="replace")


def answer_question(ctx, text: str) -> str:
    state = run_state(ctx)
    error = ""
    try:
        user = spec.prompt("reply", state=state, requirements=_latest_requirements(ctx), question=text)
        msgs = [spec.system(), {"role": "user", "content": user}]
        ans = ""
        for attempt in (1, 2):
            try:
                rep = ctx.llm.chat("plan", msgs, max_tokens=1500, tag=f"reply-{attempt}")
            except LLMError as e:
                error = str(e)[:200]
                continue
            error = ""
            ans = rep.text.strip()
            if getattr(rep, "truncated", False):
                ans = (ans + " (answer cut off)").strip()
                continue
            break
        if error or not ans:
            raise LLMError(error or "no answer")
    except LLMError as e:
        ans = _COULDNT + state
        error = error or str(e)[:200]
    path = ctx.run_dir / "REPLIES.md"
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    atomic_write(path, old + f"## {clock()} Q: {text}\n\nA: {ans}\n\n")
    extra = {"error": error} if error else {}
    ctx.ev.emit("human.reply", text=ans[:2000], **extra)
    return ans


def fallback_route(error: str) -> dict:
    """The reading used when the router itself could not run: a new story, as before routing existed."""
    return {"fallback_reason": error[:200], "kind": "new_story", "targets": [], "command": None, "guidance": "",
            "read_as": _FALLBACK_READ_AS, "confidence": "low", "fallback": True}


def reply(ctx, text: str, about: str) -> None:
    """A short reply to a person (e.g. why a command was not applied): REPLIES.md and the UI."""
    path = ctx.run_dir / "REPLIES.md"
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    atomic_write(path, old + f"## {clock()} About: {about[:300]}\n\n{text}\n\n")
    ctx.ev.emit("human.reply", text=text[:2000])


def record(ctx, cr: dict, r: dict, outcome: str, reply_text: str = "") -> dict:
    """Write down what a person sent, how it was read and what was done (state["messages"])."""
    m = {"key": cr.get("key"), "text": str(cr.get("text") or "")[:4000], "route": r, "outcome": outcome,
         "at": time.time(), "arrived_at": cr.get("arrived_at"), "source": cr.get("source")}
    if reply_text:
        m["reply"] = reply_text[:4000]
    with ctx.lock:
        ctx.state.setdefault("messages", []).append(m)
        ctx.state["cr_pending"] = [c for c in ctx.state.get("cr_pending", []) if c.get("key") != cr.get("key")]
    return m


def couldnt_answer(ctx, text: str, error: str) -> str:
    """The reply when answering itself broke: the plain run state, so the question is never left hanging."""
    try:
        state = run_state(ctx)
    except Exception:
        state = "(the run state could not be read)"
    ans = _COULDNT + state
    try:
        reply(ctx, ans, text)
    except Exception:
        ctx.ev.emit("human.reply", text=ans[:2000], error=error[:200])
    return ans
