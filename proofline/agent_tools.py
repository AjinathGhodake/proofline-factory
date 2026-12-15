"""Agent tools: parse one JSON action from a model turn and execute it against the repo, test-first and fenced."""
from __future__ import annotations

import difflib
import fnmatch
import json
import os
import shlex
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from . import gates
from .protocol import ParseError, extract_json, fuzzy_replace, safe_rel
from .toolchain import is_test_path
from .util import trim_output
from .worker import _green, env_hint, phantom_imports

ACTIONS = ("read", "grep", "ls", "edit", "write", "test", "run", "plan", "done", "stuck")
READ_LINES = 200
GREP_MAX = 50
LS_MAX = 200
OUT_CHARS = 3000
RUN_TIMEOUT_S = 120
_SHELL_META = set(";&|<>`$(){}*?!\n\r")
_BAD_FLAGS = ("--output", "--outfile", "--outdir", "--no-index")
_SAFE_TEST_PATH = re.compile(r"^[A-Za-z0-9._/@-]+$")
_DEFAULT_COMMANDS = ["git status", "git diff", "git log", "tsc --noEmit", "pnpm exec tsc", "npx tsc",
                     "python -m py_compile"]


@dataclass
class Action:
    name: str
    args: dict
    note: str = ""


@dataclass
class Observation:
    text: str
    ok: bool = True
    header: str = ""


def parse_action(text: str) -> Action:
    """One JSON object per turn: {"action": "...", ...args}. Extra objects are ignored and noted."""
    obj = extract_json(text)
    if isinstance(obj, list):
        obj = next((o for o in obj if isinstance(o, dict)), None)
    if not isinstance(obj, dict) or "action" not in obj:
        raise ParseError('reply with exactly one JSON object with an "action" key, e.g. {"action": "read", "path": "src/a.py"}')
    name = str(obj["action"]).strip().lower()
    if name not in ACTIONS:
        raise ParseError(f"unknown action {name!r}; the action must be one of: {', '.join(ACTIONS)}")
    args = {k: v for k, v in obj.items() if k != "action"}
    extra = _count_actions(text) - 1
    note = (f"your reply held {extra} more action(s) after this one; they did not run. Only this result is real: "
            "send the next action now, one per reply") if extra > 0 else ""
    return Action(name, args, note)


def first_action_end(text: str) -> int | None:
    """Where the first complete action object ends, or None while it is still being written. Used to stop the stream
    there: a model left to run on writes further actions and makes up their results."""
    low = text.lower()
    start = low.rfind("</think>") + len("</think>") if "</think>" in low else 0
    if "<think>" in low[start:]:
        return None
    dec, i = json.JSONDecoder(strict=False), text.find("{", start)
    while i >= 0:
        try:
            obj, end = dec.raw_decode(text, i)
        except ValueError:
            if re.match(r'\{\s*"action"', text[i:]):  # the action itself is unfinished: braces inside it are not actions
                return None
            end = i + 1
        else:
            if isinstance(obj, dict) and "action" in obj:
                return end
        i = text.find("{", end)
    return None


def _count_actions(text: str) -> int:
    """Top-level JSON objects with an "action" key (text inside a string value does not count)."""
    dec, n, i = json.JSONDecoder(strict=False), 0, text.find("{")
    while i >= 0:
        try:
            obj, end = dec.raw_decode(text, i)
            n += isinstance(obj, dict) and "action" in obj
        except ValueError:
            end = i + 1
        i = text.find("{", end)
    return n


_MISSING_MODULE = re.compile(r"(?:Cannot find module|Cannot find package|Failed to resolve import|Failed to load url) "
                             r"['\"]?([^'\"\s)]+)|No module named ['\"]([\w.]+)")
_MISSING_NAME = re.compile(r"cannot import name ['\"](\w+)['\"] from ['\"]([\w.]+)['\"]")
_CODE_EXT = re.compile(r"\.(?:d\.ts|[cm]?[jt]sx?|py|vue|svelte)$")


def missing_behaviour(root, out: str, test_file: str, planned: list[str]) -> list[str]:
    """What a test that did not load is waiting for, when that is only what this task has to write: files it creates,
    or a name missing from an existing Python module. [] when anything else is missing too."""
    root, found = Path(root), []
    stems = {re.sub(r"/(?:index|__init__)$", "", _CODE_EXT.sub("", p)): p for p in planned if not (root / p).exists()}
    for js, py in _MISSING_MODULE.findall(out or ""):
        spec = py.replace(".", "/") if py else _CODE_EXT.sub("", js)
        if js.startswith("."):
            spec = os.path.normpath(os.path.join(os.path.dirname(test_file), spec))
            hit = stems.get(spec)
        else:
            tail = spec.split("/", 1)[1] if spec.startswith(("@/", "~/")) else spec
            hit = next((p for s, p in stems.items() if s == tail or s.endswith("/" + tail)), None)
        if hit is None:
            return []
        found.append(hit)
    for name, mod in _MISSING_NAME.findall(out or ""):
        rel = mod.replace(".", "/")
        if not ((root / f"{rel}.py").exists() or (root / rel / "__init__.py").exists()):
            return []
        found.append(f"{name} in {rel}.py")
    return list(dict.fromkeys(found))


def _dotgit_name(part: str) -> bool:
    """One path part names the .git folder on some filesystem: case folded, ignorable (zero-width) code points
    dropped, trailing dots/spaces and an NTFS stream suffix stripped (git's is_hfs_dotgit/is_ntfs_dotgit), or
    the NTFS short name git~1."""
    s = "".join(c for c in part if unicodedata.category(c) != "Cf")
    s = s.rstrip(". ").split(":")[0].rstrip(". ").casefold()
    return s in (".git", "git~1")


def touches_git_dir(root, p: str) -> bool:
    """`p` (relative to the repo root) is in or is the .git folder, by name or by any alias of the real folder."""
    if any(_dotgit_name(x) for x in Path(p).parts):
        return True
    root = Path(root)
    real = root / ".git"
    try:
        if not real.exists():
            return False
        target = root / p
        for top in (target, target.resolve()):
            for anc in (top, *top.parents):
                if anc.exists() and os.path.samefile(anc, real):
                    return True
    except (OSError, ValueError):  # an unreadable or malformed path is not the .git folder; the action fails on its own
        pass
    return False


def _numbered(lines: list[str], first: int) -> str:
    return "\n".join(f"{first + i:4d}| {ln[:300]}" for i, ln in enumerate(lines))


def _squash(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def _capped(text: str) -> str:
    out = trim_output(text, OUT_CHARS)
    return out if len(out) == len(text) or "[trimmed]" in out else out + "\n[trimmed]"


def _nearest(content: str, old: str) -> str:
    lines, want = content.splitlines(), old.strip("\n").splitlines()
    if not lines or not want:
        return "(file is empty)"
    n = len(want)
    best, at = -1.0, 0
    for i in range(max(1, len(lines) - n + 1)):
        r = difflib.SequenceMatcher(None, "\n".join(lines[i:i + n]), "\n".join(want)).ratio()
        if r > best:
            best, at = r, i
    lo = max(0, at - 2)
    return _numbered(lines[lo:lo + max(8, n)], lo + 1)


def _places(content: str, old: str, most: int = 6) -> str:
    """Each place `old` occurs, with two lines before and after, so the next edit can copy a unique block."""
    lines, out, at = content.splitlines(), [], content.find(old)
    while at >= 0 and len(out) < most:
        first = content.count("\n", 0, at)
        last = first + old.rstrip("\n").count("\n")
        lo = max(0, first - 2)
        out.append(_numbered(lines[lo:last + 3][:12], lo + 1))
        at = content.find(old, at + len(old))
    return "\n  ...\n".join(out)


def apply_edit_text(content: str, old: str, new: str, name: str = "the file") -> tuple[str | None, str]:
    """The edit action's text rule: 'old' matches exactly once (or only by whitespace drift). Returns (new content, "") or (None, error)."""
    if not isinstance(old, str) or not old.strip() or not isinstance(new, str):
        return None, "'old' (non-empty text to replace) and 'new' are required"
    if old == new:
        return None, "this edit changes nothing ('old' and 'new' are the same)"
    n = content.count(old)
    if n > 1:
        return None, (f"'old' matches {n} places in {name}; include more surrounding lines so it matches exactly one. "
                      f"The places, with the lines around them:\n{_places(content, old)}")
    out = content.replace(old, new, 1) if n == 1 else None
    if n == 0 and _squash(old) in _squash(content):  # whitespace/indent drift only; a typo in 'old' is not guessed at
        out = fuzzy_replace(content, old, new)
    if out is None:
        return None, f"'old' was not found in {name}. Nearest region:\n{_nearest(content, old)}"
    return out, ""


class Toolbox:
    def __init__(self, ctx, t: dict, base: str, test_file: str):
        self.ctx, self.t, self.base, self.test_file = ctx, t, base, test_file
        self.red_seen = False
        self.already_green = False
        self.changed: list[str] = []
        self.todo: list[str] = []
        self.red_snapshot: dict[str, str] = {}

    # -- dispatch
    def run(self, a: Action) -> Observation:
        fn = getattr(self, "_" + a.name, None)
        if a.name not in ACTIONS or a.name in ("done", "stuck") or fn is None:
            raise ValueError(f"Toolbox does not handle {a.name!r}")
        try:
            return fn(a.args)
        except (KeyError, TypeError, ValueError) as e:
            return Observation(f"bad arguments for {a.name}: {type(e).__name__}: {e}", ok=False)
        except OSError as e:  # a directory, a too-long name, ...; UnicodeError is a ValueError, caught above
            return Observation(f"{a.name} failed: {type(e).__name__}: {e}", ok=False)

    @staticmethod
    def _bad(msg: str) -> Observation:
        return Observation(msg, ok=False)

    def _rel(self, raw, key: str = "path"):
        p = safe_rel(str(raw)) if raw else None
        if not p:
            return None, self._bad(f"'{key}' must be a relative path inside the repo (no '..', not absolute)")
        if touches_git_dir(self.ctx.root, p):
            return None, self._bad(f"{p}: the .git folder is off limits")
        root = Path(self.ctx.root).resolve()
        try:
            (root / p).resolve().relative_to(root)
        except (ValueError, OSError):
            return None, self._bad(f"{p} resolves outside the repo")
        return p, None

    def _path(self, args: dict, key: str = "path"):
        return self._rel(args.get(key), key)

    # -- read-only tools
    def _read(self, args: dict) -> Observation:
        p, err = self._path(args)
        if err:
            return err
        why = gates.forbidden_reason(p)
        if why and ".env" in why:
            return self._bad(f"{p}: {why}")
        f = Path(self.ctx.root) / p
        if not f.is_file():
            if p in (self.t.get("new_files") or []):
                return self._bad(f"{p} does not exist yet: this task creates it (after the acceptance test has run red)")
            return self._bad(f"{p} does not exist (use ls or grep to find the right path)")
        lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(1, int(args.get("start") or 1))
        last = args.get("end")
        stop = min(int(last), start - 1 + READ_LINES) if last not in (None, "") else start - 1 + READ_LINES
        chunk = lines[start - 1:max(stop, start - 1)]
        if not chunk:
            return self._bad(f"{p} has {len(lines)} lines; start={start} is past the end")
        end = start - 1 + len(chunk)
        header = f"[read {p} {start}-{end} of {len(lines)}]"
        more = f"\n[more: read again with \"start\": {end + 1}]" if end < len(lines) else ""
        return Observation(header + "\n" + _numbered(chunk, start) + more, header=header)

    def _grep(self, args: dict) -> Observation:
        pat = str(args.get("pattern") or "")
        if not pat:
            return self._bad("'pattern' is required")
        try:
            rx = re.compile(pat)
        except re.error:
            rx = re.compile(re.escape(pat))
        scope, root = "", Path(self.ctx.root).resolve()
        if args.get("path") or args.get("dir"):
            scope, err = self._rel(args.get("path") or args.get("dir"))
            if err:
                return err
        glob = str(args.get("glob") or "").strip()
        pats = [glob, glob.replace("**/", "")] if glob else []
        hits, total = [], 0
        for rel in self.ctx.files():
            try:
                (root / rel).resolve().relative_to(root)
            except (ValueError, OSError):
                continue
            if scope not in ("", ".") and rel != scope and not rel.startswith(scope.rstrip("/") + "/"):
                continue
            if pats and not any(fnmatch.fnmatchcase(rel, g) for g in pats):
                continue
            try:
                text = (Path(self.ctx.root) / rel).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            for n, ln in enumerate(text.splitlines(), 1):
                if rx.search(ln):
                    total += 1
                    if len(hits) < GREP_MAX:
                        hits.append(f"{rel}:{n}: {ln.strip()[:200]}")
        header = f"[grep {pat} {total} matches]"
        tail = f"\n[trimmed: showing {GREP_MAX} of {total}; narrow the pattern or pass \"path\"]" if total > GREP_MAX else ""
        return Observation(header + "\n" + "\n".join(hits) + tail, header=header)

    def _ls(self, args: dict) -> Observation:
        d, err = self._rel(args.get("dir") or args.get("path") or ".", "dir")
        if err:
            return err
        d = "" if d == "." else d.rstrip("/")
        names = set()
        for rel in self.ctx.files():
            if d and not rel.startswith(d + "/"):
                continue
            rest = rel[len(d) + 1:] if d else rel
            names.add(rest.split("/")[0] + ("/" if "/" in rest else ""))
        if not names:
            return self._bad(f"{d or '.'} is empty or does not exist")
        items = sorted(names)
        header = f"[ls {d or '.'} {len(items)} entries]"
        tail = f"\n[trimmed: showing {LS_MAX} of {len(items)}]" if len(items) > LS_MAX else ""
        return Observation(header + "\n" + "\n".join(items[:LS_MAX]) + tail, header=header)

    # -- writes
    def _gate_write(self, p: str):
        why = gates.forbidden_reason(p)
        if why:
            return self._bad(f"{p}: {why}")
        if is_test_path(p) and p != self.test_file:
            if not (self.t.get("allow_test_edits") or p in self.ctx.state.get("stale_tests", [])):
                return self._bad(f"{p} is an existing test file; only the acceptance test {self.test_file} may be changed")
        elif not is_test_path(p) and p != self.test_file and not (self.red_seen or self.already_green):
            return self._bad(f"write a failing test first: save it to {self.test_file} and run the test action "
                             "until it runs and fails on an assertion; code edits come after that")
        return None

    def _save(self, p: str, content: str, verb: str) -> Observation:
        f = Path(self.ctx.root) / p
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content, encoding="utf-8")
        if p not in self.changed:
            self.changed.append(p)
        if p == self.test_file:
            self.already_green = False  # a changed acceptance test is classified again by its next run
        header = f"[{verb} {p} {len(content.splitlines())} lines]"
        return Observation(header, header=header)

    def _write(self, args: dict) -> Observation:
        p, err = self._path(args)
        if err:
            return err
        if not isinstance(args.get("content"), str):
            return self._bad("'content' (the whole file text) is required")
        if "[old text left out here:" in args["content"]:  # copied from a shortened earlier action (agent_context.SAVED)
            return self._bad("'content' holds a marker for text that was left out of the conversation; read the file and send real text")
        return self._gate_write(p) or self._save(p, args["content"], "write")

    def _edit(self, args: dict) -> Observation:
        p, err = self._path(args)
        if err:
            return err
        old, new = args.get("old"), args.get("new")
        if not isinstance(old, str) or not old.strip() or not isinstance(new, str):
            return self._bad("'old' (non-empty text to replace) and 'new' are required")
        if "[old text left out here:" in new:
            return self._bad("'new' holds a marker for text that was left out of the conversation; read the file and send real text")
        refused = self._gate_write(p)
        if refused:
            return refused
        f = Path(self.ctx.root) / p
        if not f.is_file():
            return self._bad(f"{p} does not exist; use write to create it")
        content = f.read_text(encoding="utf-8", errors="replace")
        out, why = apply_edit_text(content, old, new, p)
        if out is None:
            return self._bad(why)
        o = self._save(p, out, "edit")
        a, b = content.splitlines(), out.splitlines()  # show the result, so the next edit starts from the real text
        i = next((k for k, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
        j = next((k for k, (x, y) in enumerate(zip(a[::-1], b[::-1])) if x != y), 0)
        first, last = max(0, i - 3), min(len(b), max(i + 1, len(b) - j) + 3, i + 60)
        o.text += "\n" + _numbered(b[first:last], first + 1)
        return o

    @staticmethod
    def _nearest(content: str, old: str) -> str:
        return _nearest(content, old)

    # -- running things
    def _test(self, args: dict) -> Observation:
        p = self.test_file
        if args.get("path"):
            p, err = self._path(args)
            if err:
                return err
            if not (is_test_path(p) and _SAFE_TEST_PATH.match(p) and not p.startswith("-")):
                return self._bad("'path' must be a test file path made of letters, digits and . _ / @ - only")
        r = gates.run_tests(self.ctx, [p])
        out = r.get("output", "")
        green = _green(r, self.ctx.state.get("baseline", {}).get("failing", []))
        bad = phantom_imports(self.ctx.root, out, [p], self.t.get("new_files") or [])
        loaded = int(r.get("passed") or 0) + int(r.get("failed") or 0) > 0 and not bad and not r.get("timed_out")
        header = f"[test {p}: {gates.summarize(r)}]"
        body = _capped(re.sub(r"\x1b\[[0-9;]*m", "", out))
        waiting = [] if loaded or r.get("timed_out") or p != self.test_file else missing_behaviour(
            self.ctx.root, out, p, self.t.get("new_files") or [])
        if waiting:  # the code this task adds is what is missing: that is a red test, not a broken one
            if not self.red_seen:
                self._mark_red()
            return Observation(f"{header}\nThe test fails because this does not exist yet: {', '.join(waiting)}. That counts "
                               f"as the failing test. Create it now, then run the test again.\n{body}", header=header)
        if not loaded:
            planned = [f for f in self.t.get("new_files") or [] if not (Path(self.ctx.root) / f).exists()]
            why = (f"it imports {', '.join(bad)}, which exists nowhere and is not a file this task creates; import the real modules"
                   if bad else "the run timed out" if r.get("timed_out") else
                   "no test ran: fix the syntax/import/setup so it loads, copying the style of an existing test")
            if planned:
                why += f" (the files this task creates: {', '.join(planned)})"
            return Observation(f"{header}\nThe test file did not load: {why}\n{body}{env_hint(out)}", ok=False, header=header)
        if p == self.test_file and not (self.red_seen or self.already_green):
            if green:
                self.already_green = not [c for c in self.changed if not is_test_path(c) and c != self.test_file]
            else:
                self._mark_red()
        return Observation(f"{header}\n{body}{env_hint(out) if not green else ''}", header=header)

    def _mark_red(self):
        self.red_seen = True
        self.red_snapshot = {self.test_file: (Path(self.ctx.root) / self.test_file).read_text(
            encoding="utf-8", errors="replace")}

    def _allowed_commands(self) -> list[list[str]]:
        cfg, tc = self.ctx.cfg, self.ctx.tc
        cmds = []
        for src in (tc, cfg.get("exec") or {}):
            for k in ("test", "test_one", "lint"):
                v = str(src.get(k) or "").strip()
                if v and v != "auto":
                    cmds.append(v.split("{")[0].strip())
        cmds += list((cfg.get("tasks") or {}).get("agent_commands") or _DEFAULT_COMMANDS)
        out = []
        for c in cmds:
            try:
                toks = shlex.split(c)
            except ValueError:
                continue
            if toks:
                out.append(toks)
        return out

    def _run(self, args: dict) -> Observation:
        raw = str(args.get("cmd") or "").strip()
        if not raw:
            return self._bad("'cmd' is required")
        try:
            argv = shlex.split(raw)
        except ValueError as e:
            return self._bad(f"cannot parse the command: {e}")
        if set(raw) & {"\n", "\r"} or any(set(tok) & _SHELL_META for tok in argv):
            return self._bad("no shell operators or wildcards (; & && || | > < ` $ ( ) { } * ? !): run one plain command")
        allowed = self._allowed_commands()
        pre = next((c for c in allowed if argv[:len(c)] == c), None)
        if pre is None:
            return self._bad("command not allowed; allowed prefixes: " + ", ".join(" ".join(c) for c in allowed))
        for tok in argv[len(pre):]:
            vals = [tok, *re.split(r"[=:,\s]+", tok)]  # values nest: --flag=x, -o key=x, "addopts=--flag x"
            if tok.lower().startswith(_BAD_FLAGS):
                return self._bad(f"{tok.split('=')[0]} is not allowed (it writes outside the fence or reads outside the repo)")
            if any(v.startswith(("/", "~")) or ".." in Path(v).parts for v in vals):
                return self._bad(f"argument {tok!r} must stay inside the repo (no absolute paths, no '..')")
            if any(v and touches_git_dir(self.ctx.root, v) for v in vals):
                return self._bad(f"argument {tok!r}: the .git folder is off limits")
        res = self.ctx.sh(shlex.join(argv), timeout=RUN_TIMEOUT_S)
        header = f"[run {shlex.join(argv)[:80]} exit {res.code}]"
        return Observation(header + "\n" + _capped(res.out), ok=res.code == 0 and not res.timed_out, header=header)

    def _plan(self, args: dict) -> Observation:
        todo = args.get("todo")
        if isinstance(todo, str):
            todo = [todo]
        if not isinstance(todo, list) or not todo:
            return self._bad("'todo' must be a list of short steps")
        self.todo = [str(x) for x in todo]
        header = f"[plan {len(self.todo)} items]"
        return Observation(header + "\n" + "\n".join(f"- {x}" for x in self.todo), header=header)
