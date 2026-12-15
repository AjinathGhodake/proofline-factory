"""Ground truth: test runs, regression vs baseline, syntax checks, anti-cheat guard."""
from __future__ import annotations

import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path

from .toolchain import is_test_path, parse_results, test_one_cmd

SKIP_ADDED = re.compile(
    r"^\+(?!\+\+).*(@pytest\.mark\.(skip|xfail)|pytest\.skip\(|\b(it|test|describe)\.(skip|only)\(|"
    r"@Disabled|@Ignore\b|t\.Skip\(|unittest\.skip)")
SKIP_ADDED_JS = re.compile(r"^\+\s*(x|f)(it|describe|test)\(")
JS_EXT = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")
ASSERTS = re.compile(r"\bassert\b|\bexpect\(|\bassert[A-Z]\w*\(|\.should\b|\bt\.(Error|Fatal)")
SECRET = re.compile(r"(AKIA[0-9A-Z]{16}|sk-[A-Za-z0-9_\-]{20,}|ghp_[A-Za-z0-9]{30,}|github_pat_\w{20,}|"
                    r"xox[bpa]-[\w-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|AIza[0-9A-Za-z_\-]{30,})")
FORBIDDEN = [
    (re.compile(r"^\.github/|(^|/)\.gitlab-ci\.yml$|(^|/)Jenkinsfile$|(^|/)azure-pipelines\.yml$"), "CI configuration is off limits"),
    (re.compile(r"(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock|uv\.lock|Pipfile\.lock|go\.sum|Cargo\.lock)$"), "lockfiles are off limits (no new dependencies)"),
    (re.compile(r"(^|/)\.env($|\.)(?!example)"), ".env files are off limits"),
    (re.compile(r"^factory-logs/"), "factory-logs/ is the factory's evidence folder"),
    (re.compile(r"(^|/)(\.venv|node_modules)/"), "dependency folders are off limits"),
]


def forbidden_reason(path: str) -> str | None:
    for rx, why in FORBIDDEN:
        if rx.search(path):
            return why
    return None


def run_tests(ctx, files: list[str] | None = None, timeout: float | None = None) -> dict:
    tc = ctx.tc
    if not tc.get("test"):
        return {"passed": 0, "failed": 0, "errors": 0, "skipped": 0, "failing": [], "parsed": False, "code": 0,
                "skipped_run": True, "output": "(no test command)", "duration": 0.0, "cmd": ""}
    cmd = test_one_cmd(tc, files) if files else tc["test"]
    res = ctx.sh(cmd, timeout or ctx.cfg["exec"]["test_timeout_s"])
    if res.code != 0 and not res.timed_out and hasattr(ctx, "state"):
        from .deps import fix_missing
        try:
            if fix_missing(ctx, res.out, files):  # a test helper was missing: installed it, run again once
                res = ctx.sh(cmd, timeout or ctx.cfg["exec"]["test_timeout_s"])
        except Exception as e:  # never let the helper break a test run
            ctx.ev.emit("deps.error", error=str(e)[:200])
    r = parse_results(res.out, res.code)
    r.update(output=res.out, duration=round(res.duration, 1), cmd=cmd, timed_out=res.timed_out)
    return r


def summarize(r: dict) -> str:
    if r.get("skipped_run"):
        return "no tests"
    if r.get("parsed"):
        return f"{r['passed']} passed, {r['failed']} failed, {r['errors']} errors"
    return f"exit {r['code']}"


def regressions(baseline: dict, r: dict, allowed_prefixes=()) -> list[str]:
    """New failures compared with the baseline. Empty list = no regression."""
    if r.get("skipped_run"):
        return []
    if r.get("timed_out"):
        return ["test suite timed out"]
    if not r.get("parsed") and r.get("code", 0) != 0 and (baseline.get("parsed") or baseline.get("code", 0) == 0):
        return [f"the test run broke (exit {r.get('code')}, no parseable summary)"]
    if r.get("parsed") and baseline.get("parsed") and baseline.get("passed", 0) > 0 and r.get("passed", 0) == 0 \
            and not allowed_prefixes:
        return [f"no tests passed (baseline had {baseline['passed']})"]
    base_bad = set(baseline.get("failing", [])) | set(baseline.get("flaky", []))
    allowed = tuple(a for a in allowed_prefixes if a)
    if r.get("failing") or baseline.get("failing"):
        return [f for f in r.get("failing", []) if f not in base_bad and not (allowed and f.startswith(allowed))]
    if r.get("parsed") and baseline.get("parsed"):
        now_bad = r["failed"] + r["errors"]
        was_bad = baseline.get("failed", 0) + baseline.get("errors", 0)
        if now_bad > was_bad and not allowed:
            return [f"{now_bad - was_bad} more failing tests than baseline"]
        return []
    if r.get("code", 0) != 0 and baseline.get("code", 0) == 0:
        return [f"test command exit code {r['code']} (baseline 0)"]
    return []


def syntax_errors(ctx, paths: list[str]) -> list[str]:
    errs = []
    root = Path(ctx.root)
    for p in paths:
        f = root / p
        if not f.exists():
            continue
        suf = f.suffix.lower()
        try:
            src = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if suf == ".py":
            try:
                compile(src, p, "exec")
            except SyntaxError as e:
                errs.append(f"{p}:{e.lineno}: SyntaxError: {e.msg}")
        elif suf == ".json":
            import json
            try:
                json.loads(src)
            except json.JSONDecodeError as e:
                errs.append(f"{p}:{e.lineno}: invalid JSON: {e.msg}")
        elif suf in (".js", ".mjs", ".cjs") and shutil.which("node"):
            pr = subprocess.run(["node", "--check", str(f)], capture_output=True, text=True, timeout=30)
            if pr.returncode != 0:
                errs.append(f"{p}: " + (pr.stderr.strip().splitlines() or ["syntax error"])[-1][:300])
    return errs


def anticheat(ctx, base: str, protected: dict[str, str] | None = None, allow_test_changes=(),
              allow_test_delete: bool = False) -> list[str]:
    """Inspect the staged diff against base. protected = {path: content} that must stay unchanged."""
    problems = []
    git = ctx.git
    allow = tuple(allow_test_changes)
    for status, path in git.name_status(base):
        why = forbidden_reason(path)
        if why:
            problems.append(f"{path}: {why}")
        if status == "D" and is_test_path(path) and not allow_test_delete and path not in allow:
            problems.append(f"{path}: deleting a test file is not allowed")
    if protected:
        for path, content in protected.items():
            f = Path(ctx.root) / path
            cur = f.read_text(encoding="utf-8", errors="replace") if f.exists() else None
            if cur != content:
                problems.append(f"{path}: the acceptance test must not be changed while implementing")
    diff = git.diff(base, unified=0)
    added = removed = 0
    cur_file = None
    removed_asserts: dict[str, int] = {}
    added_asserts: dict[str, int] = {}
    for line in diff.splitlines():
        if line.startswith("+++ "):
            cur_file = line[6:] if line.startswith("+++ b/") else None
            continue
        if line.startswith("--- "):
            continue
        if line.startswith("+"):
            added += 1
            if cur_file and (SKIP_ADDED.match(line) or (cur_file.endswith(JS_EXT) and SKIP_ADDED_JS.match(line))):
                problems.append(f"{cur_file}: adds a skip/only marker: {line[1:].strip()[:80]}")
            if SECRET.search(line):
                problems.append(f"{cur_file}: looks like a secret was added")
            if cur_file and is_test_path(cur_file) and ASSERTS.search(line):
                added_asserts[cur_file] = added_asserts.get(cur_file, 0) + 1
        elif line.startswith("-"):
            removed += 1
            if cur_file and is_test_path(cur_file) and ASSERTS.search(line):
                removed_asserts[cur_file] = removed_asserts.get(cur_file, 0) + 1
    for f, n in removed_asserts.items():
        if n > added_asserts.get(f, 0) and not allow_test_delete and f not in allow:
            problems.append(f"{f}: removes {n - added_asserts.get(f, 0)} assertions")
    cap = int(ctx.cfg["tasks"]["diff_cap_lines"])
    if added + removed > cap:
        problems.append(f"diff too large ({added + removed} lines > {cap}); keep the change focused")
    return sorted(set(problems))


UI_EXT = (".tsx", ".jsx", ".vue", ".svelte")
CODE_EXT = JS_EXT + (".vue", ".svelte", ".py", ".java", ".kt", ".go", ".rb", ".cs")
EMPTY_HANDLER = re.compile(r"\bon[A-Z]\w*=\{\s*(?:async\s*)?\([^()]*\)\s*=>\s*(?:\{\s*\}|undefined|null|void 0)\s*\}")
NOT_DONE = re.compile(r"\bnot (?:yet )?implemented\b|\bcoming soon\b", re.I)
REMOVAL_ASKED = re.compile(r"\b(remove|delete|drop|strip|get rid of)\b", re.I)


def hollow(ctx, t: dict, base: str) -> list[str]:
    """A green test is not enough: existing code thrown away, controls that do nothing, a component nothing shows."""
    cap = int(ctx.cfg["tasks"].get("max_lost_lines", 20))
    status = {p: s for s, p in ctx.git.name_status(base)}
    added: dict[str, list[str]] = {}
    removed: dict[str, list[str]] = {}
    old = new = None
    in_hunk = False
    for line in ctx.git.diff(base, unified=0).splitlines():
        if line.startswith("diff --git "):
            old = new = None
            in_hunk = False
        elif line.startswith("@@"):
            in_hunk = True
        elif not in_hunk:
            if line.startswith("--- a/"):
                old = line[6:]
            elif line.startswith("+++ b/"):
                new = line[6:]
        elif line.startswith("+") and new:
            added.setdefault(new, []).append(line[1:].strip())
        elif line.startswith("-") and old:
            removed.setdefault(old, []).append(line[1:].strip())
    code = lambda p: p.endswith(CODE_EXT) and not is_test_path(p)  # noqa: E731
    problems = []
    asked = t.get("kind") == "remove" or REMOVAL_ASKED.search(f"{t.get('title', '')} {t.get('steps', '')}")
    if not asked:
        kept = Counter(ln for p, ls in added.items() if code(p) for ln in ls)  # moved code is not lost
        for p, ls in removed.items():
            if not code(p):
                continue
            lost = []
            for ln in ls:
                if len(ln) < 4:
                    continue
                if kept[ln] > 0:
                    kept[ln] -= 1
                else:
                    lost.append(ln)
            net = len(lost) - sum(1 for ln in added.get(p, []) if len(ln) >= 4)
            if net >= cap:
                problems.append(f"{p}: {len(lost)} existing lines were deleted and this task does not ask for that. Put them back "
                                "and add to them. First ones:\n    " + "\n    ".join(x[:120] for x in lost[:6]))
    for p, ls in added.items():
        if not code(p):
            continue
        for ln in ls:
            if EMPTY_HANDLER.search(ln):
                problems.append(f"{p}: this control does nothing when used; connect it to the real action: {ln[:120]}")
            elif NOT_DONE.search(ln):
                problems.append(f"{p}: says it is not finished; implement it: {ln[:120]}")
    created = [p for p, s in status.items() if s == "A" and p.endswith(UI_EXT) and not is_test_path(p)]
    if created and [f for f in t.get("files") or [] if f not in created]:  # there is an existing file to show it in
        for p in created:
            stem = Path(p).stem if Path(p).stem != "index" else Path(p).parent.name
            rx = re.compile(r"""['"](?:[^'"]*/)?""" + re.escape(stem) + r"""(?:\.\w+)?['"]""")
            if not any(f != p and code(f) and rx.search(_text(ctx, f)) for f in ctx.files()):
                problems.append(f"{p}: no page or component imports it, so nobody will ever see it; use it where the task says")
    return problems


def _text(ctx, rel: str) -> str:
    try:
        return (Path(ctx.root) / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


TYPE_ERROR = re.compile(r"([\w@./\[\]$-]+\.[cm]?[jt]sx?)(?:\((\d+),\d+\)|:(\d+):\d+)(?::| -) error (TS\d+): (.*)")


def type_errors(ctx) -> dict[str, list[str]] | None:
    """The project's own type check: {error without its line number: [places]}. None when there is none or it did not run."""
    cmd = ctx.tc.get("typecheck")
    if not cmd:
        return None
    r = ctx.sh(cmd, 300)
    out: dict[str, list[str]] = {}
    for f, a, b, code, msg in TYPE_ERROR.findall(re.sub(r"\x1b\[[0-9;]*m", "", r.out)):
        out.setdefault(f"{f} {code} {msg.strip()[:200]}", []).append(f"{f}:{a or b}: {code}: {msg.strip()[:300]}")
    return None if r.code != 0 and not out else out


def new_type_errors(ctx) -> list[str]:
    before = ctx.state.get("type_baseline")
    if before is None:
        return []
    return [p for k, places in (type_errors(ctx) or {}).items() for p in places[int(before.get(k, 0)):]]


def lint(ctx, paths: list[str]) -> tuple[bool, str]:
    tpl = ctx.tc.get("lint") or ""
    files = [p for p in paths if (Path(ctx.root) / p).exists()]
    if not tpl or not files:
        return True, ""
    cmd = tpl.replace("{files}", " ".join(files)) if "{files}" in tpl else tpl
    r = ctx.sh(cmd, 180)
    return r.code == 0, r.out[-3000:]
