"""One task as an agent loop: the model acts one JSON action at a time, code runs the tools and, on done, the gates."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from . import gates
from .agent_context import _helpers, _package_dir, _read, compact, opening_message, project_docs
from .agent_tools import Observation, Toolbox, first_action_end, parse_action
from .llm import DeadlineHit, LLMError
from .protocol import ParseError
from .spec import Invalid, ask_json, prompt, system
from .toolchain import is_test_path
from .util import trim_output, write_json
from .worker import TEST_CASE, TaskTimeout, _check_time, _finish, _green, _reqs_for, _restore, commit_message, env_hint, guess_test_file

MAX_INVALID = 3
MAX_SAME_REFUSED = 3  # the same refused edit/write/run this many times: another model takes over
GATE_OUT = 3000


@dataclass
class GateResult:
    ok: bool
    reason: str
    feedback: str
    summary: str = ""
    full_checked: bool = False


def _fail(reason: str, feedback: str) -> GateResult:
    return GateResult(False, reason, feedback)


def check_gates(ctx, t: dict, base: str, tb: Toolbox) -> GateResult:
    """Today's gates in today's order (see worker._run): syntax, anti-cheat, acceptance test cases kept, the acceptance
    test green, the full suite against the baseline when it is due, lint."""
    removal = t.get("kind") == "remove"
    stale = list(ctx.state.get("stale_tests", []))
    changed = [p for s, p in ctx.git.name_status(base) if s != "D"]
    syn = gates.syntax_errors(ctx, changed)
    if syn:
        return _fail("syntax", "the change has syntax errors:\n" + "\n".join(syn[:10]))
    allow = stale + [tb.test_file] + (ctx.stale_test_files(t) if removal else [])
    if t.get("allow_test_edits") and not removal:
        edited = [p for s, p in ctx.git.name_status(base) if s == "M" and is_test_path(p) and p != tb.test_file]
        if edited:
            t["updated_existing_tests"] = edited
    problems = gates.anticheat(ctx, base, protected=None, allow_test_changes=allow, allow_test_delete=removal)
    if problems:
        return _fail("guard", "the change fails these checks:\n" + "\n".join(problems[:10]))
    hollow = gates.hollow(ctx, t, base)
    if hollow:
        return _fail("incomplete", "the change is not a finished, working feature:\n" + "\n".join(hollow[:10]))
    types = gates.new_type_errors(ctx)
    if types:
        return _fail("type errors", "your change adds type errors (the project's own type check):\n" + "\n".join(types[:12]))
    for p, old in tb.red_snapshot.items():
        f = Path(ctx.root) / p
        now = f.read_text(encoding="utf-8", errors="replace") if f.exists() else ""
        old_n, new_n = len(TEST_CASE.findall(old)), len(TEST_CASE.findall(now))
        if new_n < old_n:
            return _fail("test cases dropped", f"{p} has fewer test cases than when it ran red ({old_n} -> {new_n}); "
                                               "put the dropped cases back and make the code pass them")
    test_res = None
    if ctx.tc.get("test"):
        if not (tb.red_seen or tb.already_green):
            return _fail("no red test", f"the acceptance test {tb.test_file} has not run red yet: write it, run the test "
                                        "action until it fails on an assertion, then change the code")
        test_res = gates.run_tests(ctx, [tb.test_file])
        if not _green(test_res, ctx.state.get("baseline", {}).get("failing", [])):
            out = test_res.get("output", "")
            return _fail("acceptance test red", f"the acceptance test still fails ({gates.summarize(test_res)}):\n"
                         + trim_output(out, GATE_OUT) + env_hint(out))
    full = gates.run_tests(ctx) if ctx.full_suite_now() else None
    if full is not None:
        reg = gates.regressions(ctx.state["baseline"], full, stale + (ctx.stale_test_files(t) if removal else []))
        if reg:
            return _fail("regression", "your change broke tests that passed before:\n" + "\n".join(reg[:15]) + "\n"
                         + trim_output(full.get("output", ""), 2500))
    ok, lint_out = gates.lint(ctx, changed)
    if not ok:
        if ctx.cfg["exec"]["lint_blocking"]:
            return _fail("lint", "lint failed:\n" + lint_out[-2000:])
        t.setdefault("notes", []).append("lint warnings (non-blocking)")
    return GateResult(True, "", "", gates.summarize(full or test_res or {"skipped_run": True}), full is not None)


def review(ctx, t: dict, base: str, test_file: str) -> list[str]:
    """Another model reads the change against the requirement and the project's docs. Returns what must be fixed."""
    root = Path(ctx.root)
    changed = [p for s, p in ctx.git.name_status(base) if s != "D"]
    imported = [h for p in changed for h in _helpers(ctx, p, _package_dir(root, p))]
    near = list(dict.fromkeys(changed + imported + [f for f in t.get("files") or []]))[:12]
    reqs = "\n".join(f"{r['id']}: {r['text']}\n" + "\n".join(f"  - {a}" for a in r.get("acceptance", [])) for r in _reqs_for(ctx, t))
    later = "; ".join(x["title"] for x in ctx.state.get("tasks", []) if x.get("status") == "pending") or "(none)"
    user = prompt("review", task=t.get("title", ""), steps=t.get("steps", ""), requirements=reqs, later=later,
                  docs=project_docs(ctx), diff=ctx.git.diff(base, unified=3)[:24000],
                  sources="\n".join(f"### {p}\n```\n{_read(ctx, p, 9000)}\n```" for p in near))

    def valid(obj):
        if str(obj.get("verdict")).lower() not in ("accept", "reject"):
            raise Invalid('"verdict" must be "accept" or "reject"')
        bad = [p for p in obj.get("problems") or [] if isinstance(p, dict) and p.get("problem")]
        if str(obj["verdict"]).lower() == "accept":
            return []
        if not bad:
            raise Invalid('a "reject" needs at least one problem')
        return [f"[{p.get('kind', '')}] {p.get('file', '')}: {p['problem']} Fix: {p.get('fix', '')}"[:700] for p in bad[:6]]
    return ask_json(ctx, "review", user, valid, f"{t['id']}-review", tries=2)


def _review_gate(ctx, t: dict, base: str, test_file: str, st: dict) -> GateResult | None:
    """None = go on and commit. An unusable reviewer never blocks work; an objection that stays is put on record."""
    limit = int(ctx.cfg["tasks"].get("review_rounds") or 0)
    if not limit or not (ctx.cfg["models"].get("roles") or {}).get("review"):
        return None
    try:
        problems = review(ctx, t, base, test_file)
    except (Invalid, LLMError) as e:
        ctx.ev.emit("review.skipped", task=t["id"], error=str(e)[:300])
        return None
    st["reviews"] = st.get("reviews", 0) + 1
    ctx.ev.emit("review.done", task=t["id"], round=st["reviews"], ok=not problems, problems=problems)
    if not problems:
        return None
    if st["reviews"] >= limit:  # not passed: the retry ladder gives it to another model, then splits it
        return _fail("review exhausted", f"the reviewer still objects after {st['reviews']} reviews: " + " | ".join(problems))
    return _fail("review", "an independent reviewer found that this does not really work yet:\n- " + "\n- ".join(problems))


def _already_satisfied(ctx, t: dict, base: str, test_file: str) -> tuple[str, GateResult]:
    """The acceptance test was green before any code change: commit it alone, as worker._run does, after the gates
    that apply to a test-only change (syntax, anti-cheat, the test green again, the full suite when due)."""
    syn = gates.syntax_errors(ctx, [test_file])
    if syn:
        return "", _fail("syntax", "the acceptance test has syntax errors:\n" + "\n".join(syn[:10]))
    problems = gates.anticheat(ctx, base, protected=None,
                               allow_test_changes=list(ctx.state.get("stale_tests", [])) + [test_file])
    if problems:
        return "", _fail("guard", "the change fails these checks:\n" + "\n".join(problems[:10]))
    r = gates.run_tests(ctx, [test_file])
    if not _green(r, ctx.state.get("baseline", {}).get("failing", [])):
        out = r.get("output", "")
        return "", _fail("acceptance test red", f"the acceptance test fails now ({gates.summarize(r)}):\n"
                         + trim_output(out, GATE_OUT) + env_hint(out))
    full = gates.run_tests(ctx) if ctx.full_suite_now() else None
    reg = gates.regressions(ctx.state["baseline"], full, ctx.state.get("stale_tests", [])) if full is not None else []
    if reg:
        return "", _fail("regression", "the acceptance test is green, but adding it broke tests that passed before:\n"
                         + "\n".join(reg[:15]) + "\n" + trim_output(full.get("output", ""), 2500))
    sha = ctx.git.commit_all(commit_message(t, already=True))
    if not sha:
        return "", _fail("no change", "nothing to commit: write the acceptance test, run it, then call done")
    return sha, GateResult(True, "", "", gates.summarize(full or r), full is not None)


def _next_model(ctx, ref: str) -> str:
    refs = list(ctx.llm.models_for("edit")) if hasattr(ctx.llm, "models_for") else []
    return refs[(refs.index(ref) + 1) % len(refs)] if ref in refs else ""


def _split(raw) -> list[dict]:
    out = []
    for s in raw if isinstance(raw, list) else []:
        if isinstance(s, dict) and str(s.get("title") or "").strip():
            files = s.get("files") if isinstance(s.get("files"), list) else []
            out.append({"title": str(s["title"])[:120], "steps": str(s.get("steps") or "")[:800],
                        "files": [str(f) for f in files][:10]})
    return out


def _cut_short(e: Exception) -> str:
    """Why an exception ended the attempt, in the words run_task's notes use."""
    if isinstance(e, TaskTimeout):
        return "task time budget used up"
    if isinstance(e, DeadlineHit):
        return "run deadline reached"
    if isinstance(e, LLMError):
        return f"model unavailable: {e}"[:300]
    return f"internal error: {type(e).__name__}: {e}"[:300]


def run_agent(ctx, t: dict, base: str, deadline: float) -> str:
    tid, attempt_no = t["id"], t.get("attempt_no", 1)
    tcfg, mcfg = ctx.cfg["tasks"], ctx.cfg["models"]
    max_steps = int(tcfg.get("max_steps", 30))
    budget = min(int(int(mcfg["context_tokens"]) * 0.8) - int(mcfg["max_tokens"]), int(tcfg.get("context_tokens") or 10 ** 9))
    test_file = guess_test_file(ctx, t, t["files"])
    t["test_file"] = test_file
    existed = (Path(ctx.root) / test_file).exists()
    t["attempts"] = t.get("attempts", 0) + 1
    tb = Toolbox(ctx, t, base, test_file)
    messages = [system(), {"role": "user", "content": opening_message(ctx, t, test_file)}]
    tpath = Path(ctx.run_dir) / "transcripts" / f"{tid}-a{attempt_no}-loop.json"
    if t.get("core") and not t.get("start_after") and hasattr(ctx.llm, "models_for"):  # the central rules: the review model
        strong, refs = list(ctx.llm.models_for("review"))[:1], list(ctx.llm.models_for("edit"))
        if strong and strong[0] in refs[1:]:
            t["start_after"] = refs[refs.index(strong[0]) - 1]
    pin = t.get("start_after")  # kept until the attempt ends, so a resume after a crash starts on the same model
    models: list[str] = []
    st = {"step": 0, "last_gate": "", "last_fail": "", "ended": "", "recorded": False}
    invalid = 0
    refused: dict[tuple, int] = {}

    def record():
        if not st["recorded"]:
            st["recorded"] = True
            t.pop("start_after", None)
            t.setdefault("history", []).append({"attempt_no": attempt_no, "models": list(models), "steps": st["step"],
                                                "changed": list(tb.changed), "last_gate": st["last_gate"],
                                                "ended": st["ended"] or st["last_gate"]})

    def end(status: str, note: str, sha=None) -> str:
        st["ended"] = st["ended"] or note
        record()
        return _finish(ctx, t, status, note, sha)

    def commit_done(sha: str, g: GateResult, status: str, note: str) -> str:
        t["test_result"] = g.summary
        t["full_suite_checked"] = g.full_checked
        t["tests_added"] = [test_file]
        t["tests_created"] = [] if existed else [test_file]
        return end(status, note, sha)

    def logged(rep, action: str, args: str, ok: bool, chars: int):
        ctx.ev.emit("agent.step", task=tid, step=st["step"], action=action, args=args, ok=ok, obs_chars=chars,
                    model=rep.model, tokens=rep.prompt_tokens + rep.completion_tokens)
        write_json(tpath, {"task": tid, "attempt_no": attempt_no, "test_file": test_file, "steps": st["step"],
                           "models": models, "messages": messages})

    try:
        while st["step"] < max_steps:
            step = st["step"]
            _check_time(deadline)
            ctx.beat(f"{tid} step {step + 1}")
            rep = ctx.llm.chat("edit", compact(messages, budget), tag=f"{tid}-s{step}",
                               cache_salt=f"{tid}:{attempt_no}:{step}", start_after=pin, until=first_action_end)
            st["step"] = step + 1
            if rep.model and rep.model not in models:
                models.append(rep.model)
            t["last_model"] = rep.model
            messages.append({"role": "assistant", "content": rep.text})
            action, args, a, why = "invalid", "", None, ""
            if rep.truncated:
                action = "truncated"
            else:
                try:
                    a = parse_action(rep.text)
                except ParseError as e:
                    why = str(e)
            if a is None:
                invalid += 1
                if rep.truncated and getattr(ctx.llm, "last_loop_cut", 0):
                    header = "[reply cut off]"
                    text = (f"{header}\nYour reply started repeating itself, so it was cut there and nothing ran. "
                            "Send one short JSON action, without repeating text.")
                elif rep.truncated:
                    header = "[reply cut off]"
                    text = (f"{header}\nYour reply was cut off at the length limit before the action was complete, so "
                            "nothing ran. Send a smaller action: change a few lines with edit instead of rewriting a "
                            "whole file, or write a big file in parts.")
                else:
                    header = "[invalid reply]"
                    text = f"{header}\n{why}. Reply with one JSON action and nothing else."
                if invalid >= MAX_INVALID:
                    ctx.ev.emit("agent.model_switch", task=tid, **{"from": rep.model, "to": _next_model(ctx, rep.model)},
                                why=f"{invalid} invalid replies in a row")
                    pin, invalid = rep.model, 0
                obs = Observation(text, ok=False, header=header)
            else:
                invalid = 0
                # only what ran stays in the conversation: extra actions and made-up results would be believed later
                messages[-1]["content"] = json.dumps({"action": a.name, **a.args}, ensure_ascii=False)
                action, args = a.name, json.dumps(a.args, ensure_ascii=False)[:200]
                if a.name == "stuck":
                    reason = str(a.args.get("reason") or "no reason given").strip()[:300]
                    split = _split(a.args.get("split"))
                    if split:
                        t["split_proposal"] = split
                    _restore(ctx, base, None)
                    logged(rep, action, args, True, 0)
                    return end("blocked", f"agent stuck: {reason}")
                if a.name == "done":
                    if tb.already_green and not [c for c in tb.changed if c != test_file]:
                        ctx.beat(f"{tid} review")
                        sha, g = "", _review_gate(ctx, t, base, test_file, st)  # a weak test is green at once too
                        if g is None:
                            sha, g = _already_satisfied(ctx, t, base, test_file)
                        if g.ok:
                            logged(rep, action, args, True, 0)
                            return commit_done(sha, g, "already-satisfied",
                                               "behaviour already present; acceptance test added")
                    else:
                        g = check_gates(ctx, t, base, tb)
                        if g.ok:
                            ctx.beat(f"{tid} review")
                            g = _review_gate(ctx, t, base, test_file, st) or g
                        if g.ok:
                            sha = ctx.git.commit_all(commit_message(t, g.summary))
                            if sha:
                                logged(rep, action, args, True, 0)
                                return commit_done(sha, g, "passed", f"agent: {st['step']} steps")
                            g = _fail("no change", "your edits changed nothing; make the change the task asks for")
                    st["last_gate"] = " ".join(f"{g.reason}: {g.feedback}".split())[:300]
                    if g.reason == "review exhausted":
                        _restore(ctx, base, None)
                        st["ended"] = " ".join(g.feedback.split())[:600]
                        return end("blocked", st["ended"])
                    header = f"[done refused: {g.reason}]"
                    obs = Observation(f"{header}\n{g.feedback}\nFix this, then call done again.", ok=False, header=header)
                else:
                    obs = tb.run(a)
                    if not obs.ok and a.name in ("edit", "write", "run"):
                        ctx.ev.emit("agent.refused", task=tid, action=a.name, why=obs.text.splitlines()[0][:300])
                        key = (a.name, str(a.args.get("path") or a.args.get("cmd")), str(a.args.get("old") or "").strip())
                        refused[key] = refused.get(key, 0) + 1
                        if refused[key] >= 2:
                            obs.text += (f"\n[this same {a.name} has now been refused {refused[key]} times: sending it again "
                                         "cannot work, so do something different]")
                        if refused[key] >= MAX_SAME_REFUSED:
                            refused[key] = 0
                            ctx.ev.emit("agent.model_switch", task=tid, **{"from": rep.model, "to": _next_model(ctx, rep.model)},
                                        why=f"the same {a.name} was refused {MAX_SAME_REFUSED} times")
                            pin = rep.model
                if a.note:
                    obs.text += f"\n[note: {a.note}]"
            if not obs.ok:
                st["last_fail"] = " ".join(" ".join(obs.text.splitlines()[:3]).split())[:300]
            if tb.todo and action != "plan":
                obs.text += "\n[your plan]\n" + "\n".join(f"- {x}" for x in tb.todo)
            messages.append({"role": "user", "content": obs.text})
            logged(rep, action, args, obs.ok, len(obs.text))
        _restore(ctx, base, None)
        st["ended"] = (f"step budget used up after {st['step']} steps; last failure: "
                       f"{st['last_fail'] or st['last_gate'] or 'none recorded'}")
        return end("blocked", f"step budget used up after {st['step']} steps: "
                              f"{st['last_gate'] or 'no gate result recorded'}")
    except Exception as e:
        st["ended"] = st["ended"] or _cut_short(e)
        raise
    except (SystemExit, KeyboardInterrupt):  # the run was stopped, not the attempt: a resume picks it up again
        st["recorded"] = True
        raise
    finally:
        record()

