"""One task: localize -> test-first -> edit -> gate -> retry ladder -> commit or revert."""
from __future__ import annotations

import hashlib
import re
import time
from pathlib import Path

from . import gates
from .llm import DeadlineHit, LLMError
from .protocol import apply_edits, parse_edits
from .repo import file_context, grep_candidates, keywords
from .spec import Invalid, prompt, system
from .toolchain import is_test_path
from .util import trim_output


def _green(r: dict, base_failing=()) -> bool:
    """Green = the run passed, or the only failures are ones that already failed at baseline."""
    if r.get("timed_out"):
        return False
    if r.get("code", 1) == 0:
        return (not r.get("parsed")) or r.get("passed", 0) > 0
    if r.get("parsed") and r.get("failing") and r.get("passed", 0) > 0:
        return all(f in set(base_failing) for f in r["failing"])
    return False


def _reqs_for(ctx, t) -> list[dict]:
    return [r for r in ctx.state["requirements"] if r["id"] in t["req_ids"]] or ctx.state["requirements"][:1]


def localize(ctx, t: dict, kws: list[str]) -> list[str]:
    files = ctx.files()
    planned = [f for f in t["files"] if f in files]
    cands = planned + [f for f in grep_candidates(ctx.root, files, t["title"] + " " + t["steps"], k=10,
                                                  exclude=set(planned)) if not is_test_path(f)]
    cands = list(dict.fromkeys(cands))
    if len(cands) <= 3:
        return cands
    menu = "\n".join(cands)

    def validate(obj):
        if isinstance(obj, list):
            obj = {"files": obj}
        picks = [str(x).strip() for x in obj.get("files", [])]
        good = [p for p in picks if p in cands]
        if not good:
            raise Invalid("pick paths exactly as written in the list")
        return good[:4]

    from .spec import ask_json
    try:
        picks = ask_json(ctx, "plan", prompt("localize", task=t["title"], steps=t["steps"], menu=menu), validate,
                         f"{t['id']}-localize", tries=2, max_tokens=400)
    except Invalid:
        picks = cands[:3]
    out = list(dict.fromkeys(planned + picks))[:5]
    return out


def guess_test_file(ctx, t: dict, sel: list[str]) -> str:
    planned = t.get("test_file") or ""
    if planned and is_test_path(planned) and not (Path(ctx.root) / planned).exists():
        return planned  # a new test file the planner named
    # Never append the acceptance test to an existing file: weak models rewrite or break the old tests there.
    if planned and is_test_path(planned) and (Path(ctx.root) / planned).exists():
        pp = Path(planned)
        stem, suf = pp.stem, pp.suffix
        for marker in (".test", ".spec"):
            if stem.endswith(marker):
                return str(pp.with_name(f"{stem[: -len(marker)]}.{t['id'].lower()}{marker}{suf}"))
        if stem.endswith("Test"):
            return str(pp.with_name(f"{stem[:-4]}{t['id']}Test{suf}"))
        if stem.endswith("_test"):
            return str(pp.with_name(f"{stem[:-5]}_{t['id'].lower()}_test{suf}"))
        return str(pp.with_name(f"{stem}_{t['id'].lower()}{suf}"))
    if planned and not is_test_path(planned) and Path(planned).suffix:
        src = planned  # the planner named a source file as the "test file": test next to it instead
    else:
        src = (sel or t["files"] or t["new_files"] or ["app"])[0]
    p = Path(src)
    fw = ctx.tc.get("framework")
    if fw == "pytest":
        tdir = "tests" if (Path(ctx.root) / "tests").is_dir() else ("test" if (Path(ctx.root) / "test").is_dir() else "tests")
        return f"{tdir}/test_{p.stem}_{t['id'].lower()}.py"
    if fw in ("jest", "vitest", "mocha", "node:test", "npm"):
        ext = ".ts" if p.suffix in (".ts", ".tsx") else ".js"
        tdir = next((d for d in ("__tests__", "tests", "test") if (Path(ctx.root) / d).is_dir()), None)
        name = f"{p.stem}.{t['id'].lower()}.test{ext}"
        return f"{tdir}/{name}" if tdir else str(p.parent / name)
    if fw == "go":
        return str(p.parent / f"{p.stem}_{t['id'].lower()}_test.go")
    if fw in ("maven", "gradle"):
        s = str(p.parent).replace("src/main/", "src/test/")
        return f"{s}/{p.stem}{t['id']}Test.java"
    return t.get("test_file") or f"tests/test_{t['id'].lower()}.py"


def _example_test(ctx, near: str) -> str:
    tests = [f for f in ctx.files() if is_test_path(f) and Path(f).suffix == Path(near).suffix]
    if not tests:
        return "(no existing tests of this type)"
    same_dir = [f for f in tests if str(Path(f).parent) == str(Path(near).parent)]
    pick = (same_dir or tests)[0]
    text = (Path(ctx.root) / pick).read_text(encoding="utf-8", errors="replace")
    return f"### {pick}\n```\n{text[:2500]}\n```"


def _sources(ctx, sel: list[str], kws, extra_new=()) -> str:
    parts = [file_context(ctx.root, f, kws) for f in sel]
    parts += [f"### {f}\n(new file, create it with a FILE: block)\n" for f in extra_new if f not in sel]
    return "\n".join(parts) or "(no files selected)"


class TaskTimeout(Exception):
    pass


_RULES_CACHE: dict = {}


def agent_rules(ctx, paths, task_text: str = "") -> str:
    """Rules for agents that ship inside a dependency (e.g. a UI kit's agents/llms.txt), for tasks that touch UI files."""
    c = ctx.cfg.get("context") or {}
    exts = tuple(c.get("ui_exts") or ())
    if not exts or not any(str(p).endswith(exts) for p in paths):
        return ""
    key = str(ctx.root)
    if key not in _RULES_CACHE:
        found, seen = [], set()
        for g in c.get("rules_globs") or []:
            for f in sorted(ctx.root.glob(g)):
                try:
                    real = f.resolve()
                except OSError:
                    continue
                if real in seen or ".pnpm" in f.parts:
                    continue
                seen.add(real)
                found.append(f)
        text = ""
        for f in found[:2]:
            body = f.read_text(encoding="utf-8", errors="replace")
            text += f"\n### {f.relative_to(ctx.root)}\n{body}"
        cap = int(c.get("rules_max_chars") or 9000)
        _RULES_CACHE[key] = text[:cap]
        if text:
            ctx.ev.emit("context.agent_rules", files=[str(f.relative_to(ctx.root)) for f in found[:2]], chars=len(text[:cap]))
    rules = _RULES_CACHE[key]
    docs = component_docs(ctx, paths, task_text)
    return ("\nPROJECT UI RULES (shipped by the UI library for agents; follow them exactly: use its components, "
            "do not restyle them, do not invent props):" + rules + docs + "\n") if (rules or docs) else ""


_DOCS_CACHE: dict = {}


def component_docs(ctx, paths, task_text: str = "") -> str:
    """Per-component guides a UI library ships (agents/components/<name>.md), for the components this task names
    or the files it edits already use: e.g. 'data-table.md' when the task says 'data table' or a file has <DataTable."""
    c = ctx.cfg.get("context") or {}
    key = str(ctx.root)
    if key not in _DOCS_CACHE:
        docs, seen = {}, set()
        for g in c.get("component_docs_globs") or []:
            for d in sorted(ctx.root.glob(g)):
                if ".pnpm" in d.parts or not d.is_dir():
                    continue
                try:
                    real = d.resolve()
                except OSError:
                    continue
                if real in seen:
                    continue
                seen.add(real)
                for f in sorted(d.glob("*.md")):
                    if f.stem != "index":
                        docs.setdefault(f.stem, f)
        _DOCS_CACHE[key] = docs
    docs = _DOCS_CACHE[key]
    if not docs:
        return ""
    code = ""
    for p in paths:
        try:
            code += (ctx.root / p).read_text(encoding="utf-8", errors="replace")[:20000]
        except OSError:
            pass
    text = task_text.lower()
    scores = {}
    for stem in docs:
        words = stem.split("-")
        pascal = "".join(w[:1].upper() + w[1:] for w in words)
        n = len(re.findall(r"<" + pascal + r"\b", code)) * 2
        n += len(re.findall(r"\b" + r"[\s-]?".join(map(re.escape, words)) + r"s?\b", text))
        if n:
            scores[stem] = n + 0.1 * len(words)  # prefer the more specific name (data-table over table)
    pick = sorted(scores, key=lambda k: -scores[k])[:int(c.get("component_docs_max") or 4)]
    if not pick:
        return ""
    cap = int(c.get("component_doc_max_chars") or 4000)
    out = ""
    for stem in pick:
        body = docs[stem].read_text(encoding="utf-8", errors="replace")
        if body.startswith("---"):
            body = body.split("---", 2)[-1]
        out += f"\n### component guide: {docs[stem].relative_to(ctx.root)}\n{body.strip()[:cap]}\n"
    ctx.ev.emit("context.component_docs", components=pick)
    return out


def commit_message(t: dict, summary: str = "", already: bool = False) -> str:
    """The factory's task commit subject, e.g. 'T03 [R2] <title> (tests: ...)'."""
    reqs = ",".join(t["req_ids"])
    if already:
        return f"{t['id']} [{reqs}] test: {t['title']} (already satisfied)"
    return f"{t['id']} [{reqs}] {t['title']} (tests: {summary})"


def _check_time(deadline: float):
    if time.time() > deadline:
        raise TaskTimeout()


_ENV_SIGNS = re.compile(
    r"(Dialect needs to be explicitly supplied|ECONNREFUSED|role \S+ does not exist|database \S+ does not exist|"
    r"password authentication failed|connect ECONNRESET|getaddrinfo ENOTFOUND|(?:DATABASE_URL|JWT_SECRET|SECRET)\S* "
    r"(?:is )?(?:not set|undefined|missing|required)|Missing required env|environment variable)", re.I)


def env_hint(output: str) -> str:
    """The failure is about configuration or a service, not the logic: say so, so the model fixes the setup
    (load the env file in the test setup, use the test database, start nothing new) instead of rewriting code."""
    m = _ENV_SIGNS.search(output or "")
    if not m:
        return ""
    return ("\nNOTE: this failure looks like an ENVIRONMENT/CONFIG problem, not a logic error (" + m.group(0)[:80] +
            "). Look at how the EXISTING tests get their configuration (env file, setup file, test database, "
            "mocks) and do the same in the new test or its setup; do not change application logic to work around it.\n")


_LOCAL_MISSING = re.compile(r"(?:Cannot find module|Failed to resolve import|Failed to load url) ['\"]?(\.{1,2}/[^'\"\s)]+)")


def phantom_imports(root, output: str, test_files: list[str], planned: list[str]) -> list[str]:
    """Relative imports a test failed on that exist nowhere and are not planned by the task."""
    root = Path(root)
    plan = {str(Path(p).with_suffix("")) for p in planned} | {str(Path(p)) for p in planned}
    out = []
    for spec in dict.fromkeys(_LOCAL_MISSING.findall(output or "")):
        hits = []
        for tf in test_files:
            target = (root / tf).parent / spec
            try:
                rel = str(target.resolve().relative_to(root.resolve()))
            except (ValueError, OSError):
                continue
            hits.append(rel)
        if not hits:
            continue
        def exists(rel):
            base = root / rel
            return (base.exists() or any(base.with_name(base.name + ext).exists() for ext in
                                         (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"))
                    or any((base / f"index{ext}").exists() for ext in (".ts", ".tsx", ".js", ".jsx")))
        if not any(exists(h) or h in plan or str(Path(h).with_suffix("")) in plan for h in hits):
            out.append(spec)
    return out


_REQ_VITEST = re.compile(r"^[ \t]*(?:const|let|var)\s*\{[^}]*\}\s*=\s*require\(\s*['\"]vitest['\"]\s*\)\s*;?[ \t]*\n?", re.M)


def vitest_globals(root) -> bool:
    for name in ("vitest.config.ts", "vitest.config.js", "vitest.config.mjs", "vite.config.ts", "vite.config.js"):
        for f in [Path(root) / name] + list(Path(root).glob(f"*/*/{name}")) + list(Path(root).glob(f"*/{name}")):
            try:
                if re.search(r"globals\s*:\s*true", f.read_text(encoding="utf-8", errors="replace")):
                    return True
            except OSError:
                pass
    return False


def normalize_test_imports(root, files: list[str]) -> list[str]:
    """Models keep writing `const { describe, it, expect } = require('vitest')`, which Vitest refuses to load.
    With Vitest globals on, that line is simply unnecessary: remove it (a fixed rewrite, nothing else changes)."""
    changed = []
    globals_on = None
    for f in files:
        p = Path(root) / f
        try:
            src = p.read_text(encoding="utf-8")
        except OSError:
            continue
        if not _REQ_VITEST.search(src):
            continue
        if globals_on is None:
            globals_on = vitest_globals(root)
        if globals_on:
            p.write_text(_REQ_VITEST.sub("", src), encoding="utf-8")
            changed.append(f)
    return changed


def write_test(ctx, t: dict, sel: list[str], kws, deadline: float, base: str):
    """Returns (test_files, snapshot, result, verdict) or None. verdict: 'red' | 'already'."""
    if not ctx.tc.get("test"):
        return None
    tf = guess_test_file(ctx, t, sel)
    t["test_file"] = tf
    tf_path = Path(ctx.root) / tf
    state = (f"That file already exists; ADD new test cases to it with a SEARCH/REPLACE block (empty SEARCH appends):\n"
             f"{file_context(ctx.root, tf, kws, 6000)}") if tf_path.exists() else "(This is a new file. Create it with a FILE: block.)"
    req = _reqs_for(ctx, t)[0]
    feedback = ""
    for i in range(2):
        _check_time(deadline)
        ctx.beat(f"{t['id']} test-first {i + 1}")
        user = prompt("test", example_path=tf, task=t["title"], steps=t["steps"], req_id=req["id"], req_text=req["text"],
                      acceptance="\n".join(f"- {a}" for a in req["acceptance"]), framework=ctx.tc.get("framework"),
                      test_file=tf, test_file_state=state, example=_example_test(ctx, tf),
                      sources=_sources(ctx, sel, kws, t["new_files"]), feedback=feedback)
        rep = ctx.llm.chat("edit", [system(), {"role": "user", "content": user}], tag=f"{t['id']}-test{i + 1}")
        edits = parse_edits(rep.text)
        if not edits:
            ctx.llm.note_outcome(False)
            feedback = "\nPREVIOUS ATTEMPT FAILED: no edit blocks found. Use the FILE: or SEARCH/REPLACE format exactly.\n"
            continue

        def forbid(p):
            if p == tf or is_test_path(p):
                return gates.forbidden_reason(p)
            return "only the test file may be written in this step"
        existed = {e.path for e in edits if e.path and (Path(ctx.root) / e.path).exists()}
        applied, errs = apply_edits(ctx.root, edits, forbid, default_path=tf)
        if not applied:
            ctx.llm.note_outcome(False)
            feedback = "\nPREVIOUS ATTEMPT FAILED:\n" + "\n".join(errs) + "\n"
            ctx.git.reset_to(base)
            continue
        ctx.llm.note_outcome(True)
        t["tests_created"] = [p for p in applied if p not in existed]
        fixed = normalize_test_imports(ctx.root, applied)
        if fixed:
            ctx.ev.emit("task.test_normalized", task=t["id"], files=fixed,
                        note="removed require('vitest'): the repo runs Vitest with globals")
        syn = gates.syntax_errors(ctx, applied)
        if syn:
            feedback = "\nPREVIOUS ATTEMPT FAILED: the test has syntax errors:\n" + "\n".join(syn) + "\n"
            ctx.git.reset_to(base)
            continue
        snapshot = {p: (Path(ctx.root) / p).read_text(encoding="utf-8", errors="replace") for p in applied}
        r = gates.run_tests(ctx, applied)
        green = _green(r, ctx.state["baseline"].get("failing", []))
        bad = phantom_imports(ctx.root, r.get("output", ""), applied, t.get("new_files") or [])
        if bad and not green and i == 0:  # red for the wrong reason: no code change could ever make it pass
            ctx.ev.emit("task.test_bad_import", task=t["id"], imports=bad)
            feedback = ("\nPREVIOUS ATTEMPT FAILED: the test imports " + ", ".join(bad) + ", which does not exist and "
                        "is not one of the files this task creates. Import from the REAL modules shown in SOURCES "
                        "(check the exact relative path and export names), or from the planned new files.\n")
            ctx.git.reset_to(base)
            continue
        ran = int(r.get("passed") or 0) + int(r.get("failed") or 0)
        if not green and ran == 0 and not bad and not r.get("timed_out") and i == 0:
            # the new test file did not even load (syntax, module system, setup): it is not a failing test yet
            why = [ln.strip() for ln in re.sub(r"\x1b\[[0-9;]*m", "", r.get("output", "")).splitlines()
                   if re.search(r"(Error|Cannot|cannot|SyntaxError|not defined|Unexpected)", ln)][:4]
            ctx.ev.emit("task.test_did_not_load", task=t["id"], why=why)
            feedback = ("\nPREVIOUS ATTEMPT FAILED: the test file did not load, so NO test ran:\n" + "\n".join(why) +
                        "\nWrite it exactly like the EXAMPLE TEST (same import/require style, same framework imports, "
                        "same setup). It must load and then FAIL on an assertion.\n" + env_hint(r.get("output", "")))
            ctx.git.reset_to(base)
            continue
        ctx.ev.emit("task.test_written", task=t["id"], files=applied, result=gates.summarize(r), green=green)
        return applied, snapshot, r, ("already" if green else "red")
    ctx.git.reset_to(base)
    return None


def _restore(ctx, base: str, snapshot: dict | None):
    ctx.git.reset_to(base)
    for p, content in (snapshot or {}).items():
        f = Path(ctx.root) / p
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content, encoding="utf-8")


def run_task(ctx, t: dict) -> str:
    cfg = ctx.cfg["tasks"]
    start = time.time()
    deadline = min(start + float(cfg["max_minutes"]) * 60, ctx.final_gate_at())
    base = ctx.git.head()
    if not t.pop("resuming", False):
        t["attempt_no"] = t.get("attempt_no", 0) + 1
    t.update(status="running", base=base, started_at=start, attempts=t.get("attempts", 0))
    ctx.state["current_task"] = t["id"]
    ctx.save()
    ctx.ev.emit("task.start", task=t["id"], title=t["title"], reqs=t["req_ids"], files=t["files"] + t["new_files"])
    kws = keywords(t["title"] + " " + t["steps"])
    try:
        if cfg.get("worker", "agent") == "agent":
            if t.get("kind") == "remove" or not ctx.tc.get("test"):
                t.setdefault("notes", []).append("pipeline worker used: " + (
                    "removal task" if t.get("kind") == "remove" else "no test command"))
                return _run(ctx, t, base, kws, deadline)
            from .agent import run_agent
            return run_agent(ctx, t, base, deadline)
        return _run(ctx, t, base, kws, deadline)
    except TaskTimeout:
        _safe_restore(ctx, base)
        return _finish(ctx, t, "blocked", "task time budget used up")
    except DeadlineHit:
        _safe_restore(ctx, base)
        return _finish(ctx, t, "blocked", "run deadline reached")
    except LLMError as e:
        _safe_restore(ctx, base)
        t["requeues"] = t.get("requeues", 0) + 1
        if t["requeues"] <= 2:  # endpoint outage: put the task back and try again later
            t["not_before"] = time.time() + 60
            return _finish(ctx, t, "pending", f"model unavailable, requeued: {str(e)[:200]}")
        return _finish(ctx, t, "blocked", f"model unavailable: {str(e)[:200]}")
    except Exception as e:  # any bug or odd input: never kill the run, block this task and move on
        import traceback
        ctx.ev.emit("task.internal_error", task=t["id"], error=f"{type(e).__name__}: {e}"[:300],
                    trace=traceback.format_exc()[-1500:])
        _safe_restore(ctx, base)
        return _finish(ctx, t, "blocked", f"internal error: {type(e).__name__}: {str(e)[:200]}")


TEST_CASE = re.compile(r"^\s*(?:async\s+)?def\s+test\w*|^\s*(?:it|test)\s*\(|@Test\b|^\s*func\s+Test\w*", re.M)


def review_test(ctx, t, req, snapshot: dict, r: dict, base: str, deadline):
    """When code keeps failing on part of the task's own new acceptance test, ask whether the TEST is wrong
    (weak models often write self-contradicting cases). Returns (new_snapshot, red_result) or None.
    Guardrails: only this task's new test may change; it must keep assertions, keep at least half its cases,
    add no skip markers, and must still FAIL on the code from before the task."""
    _check_time(deadline)
    paths = list(snapshot)
    test_txt = "\n".join(f"### {p}\n```\n{c[:5000]}\n```" for p, c in snapshot.items())
    user = prompt("test_review", req_id=req["id"], req_text=req["text"],
                  acceptance="\n".join(f"- {a}" for a in req["acceptance"]), test=test_txt,
                  diff=trim_output(ctx.git.diff(base, 3), 4000), test_output=trim_output(r.get("output", ""), 3000),
                  test_file=paths[0], example_path=paths[0])
    rep = ctx.llm.chat("edit", [system(), {"role": "user", "content": user}], tag=f"{t['id']}-testreview",
                       max_tokens=int(ctx.cfg["models"]["max_tokens"]))
    text = rep.text.strip()
    m = re.search(r"REASON:\s*(.+)", text)
    reason = (m.group(1).strip() if m else "")[:300]
    edits = [e for e in parse_edits(text) if e.path in snapshot or (len(paths) == 1 and not e.path)]
    if not edits:
        ctx.ev.emit("task.test_kept", task=t["id"], verdict="test is correct" if "KEEP" in text[:50] else "no usable answer")
        return None

    def reject(why):
        ctx.ev.emit("task.test_revision_rejected", task=t["id"], reason=why, model_reason=reason)
        return None
    _restore(ctx, base, snapshot)
    applied, errs = apply_edits(ctx.root, edits, lambda p: None if p in snapshot else "only the acceptance test may change",
                                default_path=paths[0] if len(paths) == 1 else None)
    if not applied:
        return reject("; ".join(errs)[:200] or "edits did not apply")
    normalize_test_imports(ctx.root, applied)
    new = {p: (Path(ctx.root) / p).read_text(encoding="utf-8", errors="replace") for p in paths}
    for p in paths:
        old_n, new_n = len(TEST_CASE.findall(snapshot[p])), len(TEST_CASE.findall(new[p]))
        if new_n < max(1, -(-old_n // 2)):
            return reject(f"{p}: drops too many test cases ({old_n} -> {new_n})")
        if not gates.ASSERTS.search(new[p]) and "raises" not in new[p]:
            return reject(f"{p}: has no assertions")
        if any(gates.SKIP_ADDED.search("+" + line) for line in new[p].splitlines()):
            return reject(f"{p}: adds a skip marker")
    errs = gates.syntax_errors(ctx, paths)
    if errs:
        return reject(errs[0][:200])
    rb = gates.run_tests(ctx, paths)  # code is back at base here: the revised test must still fail
    if _green(rb, ctx.state["baseline"].get("failing", [])):
        return reject("the revised test passes without the task's code, so it no longer tests the task")
    ctx.ev.emit("task.test_revised", task=t["id"], reason=reason or "(model gave no reason)", files=paths,
                cases=sum(len(TEST_CASE.findall(c)) for c in new.values()), on_base=gates.summarize(rb))
    t.setdefault("notes", []).append(f"acceptance test corrected once: {reason or 'no reason given'}")
    t["test_revised"] = True
    return new, rb


def _safe_restore(ctx, base):
    try:
        lock = Path(ctx.root) / ".git" / "index.lock"
        if lock.exists():
            lock.unlink()
        _restore(ctx, base, None)
    except Exception as e:
        ctx.ev.emit("task.restore_error", error=str(e)[:300])


def _finish(ctx, t, status, note="", commit=None):
    t["status"] = status
    t["finished_at"] = time.time()
    if note.rstrip().endswith("last error:"):
        note = note.rstrip() + " (none recorded; see the task transcript)"
    if note:
        t.setdefault("notes", []).append(note)
    if commit:
        t["commit"] = commit
    ctx.state["current_task"] = None
    ctx.save()
    ctx.ev.emit(f"task.{'requeued' if status == 'pending' else status}", task=t["id"], note=note[:300],
                commit=commit or "", seconds=round(t["finished_at"] - t["started_at"], 1))
    return status


def _run(ctx, t, base, kws, deadline) -> str:
    removal = t.get("kind") == "remove"
    sel = localize(ctx, t, kws) if not removal else list(dict.fromkeys(t["files"] + ctx.stale_test_files(t)))
    ctx.ev.emit("task.localized", task=t["id"], files=sel)
    stale_tests = ctx.state.get("stale_tests", [])
    test_files, snapshot, test_res = [], None, None
    if not removal:
        wt = write_test(ctx, t, sel, kws, deadline, base)
        if wt:
            test_files, snapshot, test_res, verdict = wt
            t["tests_added"] = test_files
            t.setdefault("tests_created", [])
            if verdict == "already":
                full = gates.run_tests(ctx) if ctx.full_suite_now() else None
                if full is None or not gates.regressions(ctx.state["baseline"], full, stale_tests):
                    sha = ctx.git.commit_all(commit_message(t, already=True))
                    return _finish(ctx, t, "already-satisfied", "behaviour already present; acceptance test added", sha)
                _restore(ctx, base, None)
                test_files, snapshot = [], None
        else:
            t.setdefault("notes", []).append("no acceptance test could be written; gated on the existing suite only")
    feedback, last_hash, last_failing = "", None, []
    max_attempts = int(ctx.cfg["tasks"]["max_attempts"])
    for attempt in range(1, max_attempts + 1):
        _check_time(deadline)
        t["attempts"] = t.get("attempts", 0) + 1
        ctx.save()
        if attempt > 1:
            _restore(ctx, base, snapshot)
        whole_max = int(ctx.cfg["tasks"]["whole_file_max_lines"])
        small = all(not (Path(ctx.root) / f).exists() or
                    len((Path(ctx.root) / f).read_text(errors="replace").splitlines()) <= whole_max for f in sel)
        whole = (attempt == max_attempts or ctx.llm.degraded()) and small
        if attempt == max_attempts and test_res is not None:  # re-localize from the failure output
            files = set(ctx.files())
            hits = [f for f in re.findall(r"[\w./-]+\.\w+", test_res.get("output", "")) if f in files and not is_test_path(f)]
            sel = list(dict.fromkeys(sel + hits))[:6]
        mode_hint = ("Rewrite each file you change completely with FILE: blocks." if whole else
                     "Prefer SEARCH/REPLACE blocks for existing files; FILE: blocks for new files.")
        if removal:
            mode_hint += (" This task REMOVES behaviour: delete the code and the tests that check the removed behaviour"
                          " (you may edit or delete those tests). Leave no dead code.")
        mode_hint += agent_rules(ctx, list(sel) + list(t["new_files"]),
                                 " ".join(str(v) for v in t.values() if isinstance(v, (str, list))))
        if t.get("retry_context"):
            mode_hint += "\nRETRY: " + t["retry_context"] + "\n"
        if ctx.state.get("answers"):
            mode_hint += "\nCLARIFICATIONS FROM THE HUMAN:\n" + "\n".join(f"- {a}" for a in ctx.state["answers"]) + "\n"
        req = _reqs_for(ctx, t)[0]
        test_txt = "\n".join(f"### {p}\n```\n{c[:5000]}\n```" for p, c in (snapshot or {}).items()) or "(no new test; keep the existing test suite passing)"
        ctx.beat(f"{t['id']} edit {attempt}")
        target = (sel or t["new_files"] or ["path/to/file.ext"])[0]
        user = prompt("edit", example_path=target, task=t["title"], steps=t["steps"], req_id=req["id"], req_text=req["text"],
                      acceptance="\n".join(f"- {a}" for a in req["acceptance"]), test=test_txt,
                      test_output=trim_output((test_res or {}).get("output", "(not run)"), 3500),
                      feedback=feedback, sources=_sources(ctx, sel, kws, t["new_files"]), mode_hint=mode_hint)
        temp = 0.1 if attempt == 1 else 0.3
        rep = ctx.llm.chat("edit", [system(), {"role": "user", "content": user}], temperature=temp,
                           tag=f"{t['id']}-edit{attempt}", max_tokens=int(ctx.cfg["models"]["max_tokens"]))
        h = hashlib.sha256(rep.text.strip().encode()).hexdigest()
        if h == last_hash:
            feedback = "\nYOUR LAST ANSWER WAS IDENTICAL TO THE ONE BEFORE AND FAILED. Take a different approach.\n"
            ctx.ev.emit("task.loop_guard", task=t["id"], attempt=attempt)
            continue
        last_hash = h
        edits = parse_edits(rep.text)
        if not edits:
            ctx.llm.note_outcome(False)
            feedback = "\nPREVIOUS ATTEMPT FAILED: no edit blocks found in your reply. Use the exact OUTPUT FORMAT.\n"
            ctx.ev.emit("task.attempt_failed", task=t["id"], attempt=attempt, reason="no edit blocks")
            continue
        protected = snapshot or {}
        free_tests = removal or t.get("allow_test_edits")
        allow_tests = set(stale_tests)

        def forbid(p):
            why = gates.forbidden_reason(p)
            if why:
                return why
            if p in protected:
                return "the acceptance test must not be changed"
            if is_test_path(p) and not free_tests and p not in allow_tests:
                return "do not edit test files in this step"
            return None
        only = sel + [f for f in t["new_files"] if f not in sel]
        applied, errs = apply_edits(ctx.root, edits, forbid, default_path=only[0] if len(only) == 1 else None)
        ctx.llm.note_outcome(bool(applied))
        if errs and not applied:
            feedback = "\nPREVIOUS ATTEMPT FAILED:\n" + "\n".join(errs) + "\n"
            ctx.ev.emit("task.attempt_failed", task=t["id"], attempt=attempt, reason="edits did not apply", detail=errs[:3])
            continue
        problems = gates.syntax_errors(ctx, applied)
        allowed_changes = stale_tests if not removal else ctx.stale_test_files(t)
        if free_tests and not removal:
            edited = [p for s_, p in ctx.git.name_status(base) if s_ == "M" and is_test_path(p) and p not in protected]
            if edited:
                t["updated_existing_tests"] = edited
        problems += gates.anticheat(ctx, base, protected=protected, allow_test_changes=allowed_changes,
                                    allow_test_delete=bool(removal))
        if errs:
            problems += errs
        if problems:
            feedback = "\nPREVIOUS ATTEMPT FAILED these checks:\n" + "\n".join(problems[:10]) + "\n"
            ctx.ev.emit("task.attempt_failed", task=t["id"], attempt=attempt, reason="gate: syntax/guard", detail=problems[:5])
            continue
        if test_files:
            r = gates.run_tests(ctx, test_files)
            test_res = r
            if not _green(r, ctx.state["baseline"].get("failing", [])):
                feedback = "\nPREVIOUS ATTEMPT FAILED: the test still fails:\n" + trim_output(r["output"], 3000) + "\n" \
                    + env_hint(r.get("output", ""))
                ctx.ev.emit("task.attempt_failed", task=t["id"], attempt=attempt, reason="acceptance test red",
                            result=gates.summarize(r))
                failing_now = sorted(r.get("failing") or [])
                partial = r.get("parsed") and r.get("passed", 0) > 0 and (r.get("failed", 0) + r.get("errors", 0)) > 0
                unloadable = (int(r.get("passed") or 0) + int(r.get("failed") or 0)) == 0 and not r.get("timed_out")
                if (snapshot and not t.get("test_revised") and attempt < max_attempts and ctx.cfg["tasks"].get("review_tests", True)
                        and (partial or unloadable or (failing_now and failing_now == last_failing))):
                    prev_diff = trim_output(ctx.git.diff(base, 3), 3000)
                    try:
                        rv = review_test(ctx, t, req, snapshot, r, base, deadline)
                    except (LLMError, Invalid):
                        rv = None
                    if rv:
                        snapshot, test_res = rv
                        test_files = list(snapshot)
                        last_hash = None
                        feedback = ("\nThe acceptance test was wrong and has been corrected (see TEST above). Your previous code "
                                    "may now pass it; here it is again, re-apply it or fix it:\n" + prev_diff + "\n")
                last_failing = failing_now
                continue
        full = gates.run_tests(ctx) if (ctx.full_suite_now() or not test_files) else None
        if full is not None:
            allowed = stale_tests + (ctx.stale_test_files(t) if removal else [])
            reg = gates.regressions(ctx.state["baseline"], full, allowed)
            if reg:
                feedback = ("\nPREVIOUS ATTEMPT FAILED: your change broke tests that passed before:\n" + "\n".join(reg[:15])
                            + "\n" + trim_output(full["output"], 2500) + "\n")
                ctx.ev.emit("task.attempt_failed", task=t["id"], attempt=attempt, reason="regression", detail=reg[:5])
                continue
        ok, lint_out = gates.lint(ctx, applied)
        if not ok:
            if ctx.cfg["exec"]["lint_blocking"]:
                feedback = "\nPREVIOUS ATTEMPT FAILED lint:\n" + lint_out[-2000:] + "\n"
                ctx.ev.emit("task.attempt_failed", task=t["id"], attempt=attempt, reason="lint")
                continue
            t.setdefault("notes", []).append("lint warnings (non-blocking)")
        summary = gates.summarize(full or test_res or {"skipped_run": True})
        sha = ctx.git.commit_all(commit_message(t, summary))
        if not sha:
            feedback = "\nPREVIOUS ATTEMPT FAILED: your edits changed nothing. Make the change the task asks for.\n"
            ctx.ev.emit("task.attempt_failed", task=t["id"], attempt=attempt, reason="no change")
            continue
        t["test_result"] = summary
        t["full_suite_checked"] = full is not None
        return _finish(ctx, t, "passed", f"attempt {attempt}", sha)
    _restore(ctx, base, None)
    return _finish(ctx, t, "blocked", f"failed after {max_attempts} attempts; last error: {feedback.strip()[:300]}")


def fix_regression(ctx, failing_output: str, changed: list[str]) -> bool:
    """One repair round in the final gate. Returns True if edits were applied (caller re-runs the suite)."""
    kws = keywords(failing_output[:3000])
    src = [f for f in changed if not is_test_path(f)][:5]
    user = prompt("fix_regression", test_output=trim_output(failing_output, 4000), sources=_sources(ctx, src, kws))
    try:
        rep = ctx.llm.chat("edit", [system(), {"role": "user", "content": user}], tag="final-repair")
    except LLMError:
        return False
    applied, _ = apply_edits(ctx.root, parse_edits(rep.text),
                             lambda p: gates.forbidden_reason(p) or ("do not edit tests" if is_test_path(p) else None))
    return bool(applied)
