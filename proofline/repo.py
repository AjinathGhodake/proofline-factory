"""Git operations and a cheap repo map (file list + regex symbols + keyword grep)."""
from __future__ import annotations

import re
import subprocess
from collections import Counter
from pathlib import Path


class GitError(Exception):
    pass


class Git:
    def __init__(self, root, author_name=None, author_email=None, no_verify=True):
        self.root = Path(root)
        self.ident = []
        if author_name:
            self.ident += ["-c", f"user.name={author_name}"]
        if author_email:
            self.ident += ["-c", f"user.email={author_email}"]
        self.no_verify = no_verify

    def __call__(self, *args, check=True, timeout=120) -> str:
        p = subprocess.run(["git", *self.ident, *args], cwd=self.root, capture_output=True, text=True,
                           timeout=timeout, errors="replace")
        if check and p.returncode != 0:
            raise GitError(f"git {' '.join(args)}: {p.stderr.strip()[:500]}")
        return p.stdout

    def head(self) -> str:
        return self("rev-parse", "HEAD").strip()

    def branch(self) -> str:
        return self("rev-parse", "--abbrev-ref", "HEAD").strip()

    def stage_all(self, logs: bool = False):
        """factory-logs/ is written by the factory itself (interim reports between tasks): it is never part of a
        task's change, only of the final report's commit (logs=True)."""
        self("add", "-A")
        if not logs:
            self("reset", "-q", "--", "factory-logs", check=False)

    def name_status(self, base: str) -> list[tuple[str, str]]:
        self.stage_all()
        out = []
        for line in self("diff", "--cached", "--name-status", "--no-renames", base).splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                out.append((parts[0][0], parts[-1]))
        return out

    def diff(self, base: str, unified: int = 0) -> str:
        self.stage_all()
        return self("diff", "--cached", f"-U{unified}", "--no-renames", base)

    def has_changes(self) -> bool:
        return bool(self("status", "--porcelain").strip())

    def commit_all(self, msg: str, logs: bool = False) -> str | None:
        self.stage_all(logs)
        if not self("diff", "--cached", "--name-only").strip():
            return None
        args = ["commit", "-q", "-m", msg]
        if self.no_verify:
            args.append("--no-verify")
        self(*args)
        return self.head()

    def is_ancestor(self, a: str, b: str = "HEAD") -> bool:
        p = subprocess.run(["git", "merge-base", "--is-ancestor", a, b], cwd=self.root, capture_output=True)
        return p.returncode == 0

    def clear_lock(self):
        lock = self.root / ".git" / "index.lock"
        if lock.exists():
            lock.unlink()

    def reset_to(self, sha: str):
        self.clear_lock()
        self("reset", "-q", "--hard", sha)
        self("clean", "-fdq", "-e", "factory-logs")

    def tag(self, name: str, sha: str | None = None):
        self("tag", "-f", name, *([sha] if sha else []))

    def push(self, remote: str, tag_prefix: str = "proofline") -> tuple[bool, str]:
        try:
            self("push", "-q", remote, "HEAD", timeout=120)
            self("push", "-q", "-f", remote, f"refs/tags/{tag_prefix}/*:refs/tags/{tag_prefix}/*", timeout=120, check=False)
            return True, ""
        except (GitError, subprocess.TimeoutExpired) as e:
            return False, str(e)[:300]

    def ensure_excludes(self, patterns: list[str]):
        ex = self.root / ".git" / "info" / "exclude"
        ex.parent.mkdir(parents=True, exist_ok=True)
        cur = ex.read_text() if ex.exists() else ""
        add = [p for p in patterns if p not in cur.splitlines()]
        if add:
            ex.write_text(cur + ("\n" if cur and not cur.endswith("\n") else "") + "\n".join(add) + "\n")


SKIP_DIRS = {"node_modules", ".venv", "venv", "env", "dist", "build", ".git", "__pycache__", "target", ".next",
             "coverage", "vendor", ".idea", ".vscode", ".pytest_cache", ".mypy_cache", "factory-logs", ".gradle", "out"}
TEXT_EXT = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".java", ".go", ".rb", ".php", ".cs", ".kt",
            ".rs", ".vue", ".svelte", ".html", ".css", ".scss", ".sql", ".json", ".yaml", ".yml", ".toml", ".md",
            ".txt", ".cfg", ".ini", ".xml", ".gradle", ".sh", ".env.example", ".properties"}
CODE_EXT = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".java", ".go", ".rb", ".php", ".cs", ".kt",
            ".rs", ".vue", ".svelte", ".sql", ".html", ".css"}

SYMBOLS = {
    ".py": re.compile(r"^\s*(?:async\s+)?(?:def|class)\s+(\w+)", re.M),
    ".js": re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function\*?\s+(\w+)|class\s+(\w+)|(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s*)?(?:\(|function|\w+\s*=>))|^\s*(?:router|app)\.(get|post|put|patch|delete)\(\s*['\"]([^'\"]+)", re.M),
    ".java": re.compile(r"^\s*(?:public|private|protected)?\s*(?:static\s+)?(?:final\s+)?(?:class|interface|enum|record)\s+(\w+)|^\s*(?:public|private|protected)\s+[\w<>\[\], ]+\s+(\w+)\s*\(", re.M),
    ".go": re.compile(r"^func\s+(?:\([^)]*\)\s*)?(\w+)|^type\s+(\w+)", re.M),
}
for _e in (".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte"):
    SYMBOLS[_e] = SYMBOLS[".js"]
SYMBOLS[".kt"] = SYMBOLS[".java"]


def list_files(root) -> list[str]:
    root = Path(root)
    try:
        out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=root, capture_output=True,
                             text=True, timeout=60).stdout.splitlines()
    except Exception:
        out = [str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()]
    files = []
    for f in out:
        parts = Path(f).parts
        if any(p in SKIP_DIRS for p in parts):
            continue
        p = root / f
        suf = p.suffix.lower()
        if suf not in TEXT_EXT and p.name not in ("Dockerfile", "Makefile"):
            continue
        try:
            if p.stat().st_size > 400_000:
                continue
        except OSError:
            continue
        files.append(f)
    return sorted(set(files))


def symbols(root, path: str) -> list[str]:
    rx = SYMBOLS.get(Path(path).suffix.lower())
    if not rx:
        return []
    try:
        text = (Path(root) / path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for m in rx.finditer(text):
        name = next((g for g in m.groups() if g), None)
        if name and name not in out:
            out.append(name)
    return out[:25]


def repo_map(root, files: list[str], is_test, budget_chars: int = 12000) -> str:
    lines = []
    src = [f for f in files if Path(f).suffix.lower() in CODE_EXT and not is_test(f)]
    tests = [f for f in files if is_test(f)]
    other = [f for f in files if f not in src and f not in tests]
    for f in src:
        syms = symbols(root, f)
        lines.append(f"{f}: {', '.join(syms)}" if syms else f)
    if tests:
        lines.append("# tests")
        lines += tests[:60]
    if other:
        lines.append("# other files")
        lines += other[:60]
    out, n = [], 0
    for l in lines:
        if n + len(l) > budget_chars:
            out.append(f"... ({len(lines) - len(out)} more entries)")
            break
        out.append(l)
        n += len(l) + 1
    return "\n".join(out)


STOP = set("the and for with that this from into when then should must will have task tests test code file files "
           "add update return returns value values using use new make sure also only each".split())


def keywords(text: str) -> list[str]:
    words = []
    for tok in re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", text or ""):
        words.append(tok.lower())
        for part in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", tok):
            if len(part) > 2:
                words.append(part.lower())
    c = Counter(w for w in words if w not in STOP)
    return [w for w, _ in c.most_common(30)]


def grep_candidates(root, files: list[str], text: str, k: int = 8, exclude=()) -> list[str]:
    kws = keywords(text)
    if not kws:
        return []
    scores = {}
    for f in files:
        if f in exclude or Path(f).suffix.lower() not in CODE_EXT:
            continue
        low_path = f.lower()
        s = sum(3 for w in kws if w in low_path)
        try:
            body = (Path(root) / f).read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            continue
        s += sum(min(body.count(w), 5) for w in kws)
        if s:
            scores[f] = s
    return [f for f, _ in sorted(scores.items(), key=lambda x: -x[1])[:k]]


def file_context(root, path: str, kws: list[str], max_chars: int = 9000) -> str:
    p = Path(root) / path
    if not p.exists():
        return f"### {path}\n(new file, does not exist yet)\n"
    text = p.read_text(encoding="utf-8", errors="replace")
    if len(text) <= max_chars:
        return f"### {path}\n```\n{text}\n```\n"
    lines = text.splitlines()
    keep = set(range(min(40, len(lines))))
    for i, l in enumerate(lines):
        low = l.lower()
        if any(w in low for w in kws[:12]):
            keep.update(range(max(0, i - 15), min(len(lines), i + 25)))
    out, prev, size = [], -2, 0
    for i in sorted(keep):
        if i != prev + 1:
            out.append("... (lines omitted) ...")
        out.append(lines[i])
        size += len(lines[i]) + 1
        prev = i
        if size > max_chars:
            out.append("... (truncated) ...")
            break
    return f"### {path} (partial view; {len(lines)} lines total; SEARCH blocks must copy exact lines shown)\n```\n" + "\n".join(out) + "\n```\n"
