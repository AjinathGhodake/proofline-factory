"""Context for the per-task agent loop: the opening message, the nearest existing test with its helpers, compaction."""
from __future__ import annotations

import json
import re
from pathlib import Path

from .spec import prompt
from .toolchain import is_test_path, test_one_cmd

STUB = "[elided; repeat the action if you need it again]"
SAVED = "[old text left out here:"
MAX_HELPERS = 3
_TEST_NAME = re.compile(r"(\.(test|spec)\.[cm]?[jt]sx?$)|(^test_[^/]*\.py$)|(_test\.(py|go)$)|(Tests?\.(java|kt|cs)$)")
_IMPORT = re.compile(r"""(?:\bfrom\s+|\bimport\s+|\brequire\(\s*|\bimport\(\s*)['"]([^'"]+)['"]""")
_JS_EXT = ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".json")


def _is_test_file(p: str) -> bool:
    return is_test_path(p) and bool(_TEST_NAME.search(p.rsplit("/", 1)[-1]))


def _package_dir(root: Path, near: str) -> str:
    """Nearest ancestor of `near` that holds a package manifest, other than the repo root; else the repo root ('')."""
    parts = Path(near).parts[:-1]
    for i in range(len(parts), 0, -1):
        d = "/".join(parts[:i])
        if any((root / d / m).exists() for m in ("package.json", "pyproject.toml", "setup.py", "pom.xml", "build.gradle")):
            return d
    return ""


def nearest_test(ctx, near: str) -> tuple[str, list[str]]:
    """The existing test closest to `near` (same package and suffix, a page test for *Page.tsx, deepest shared folder)
    and the repo-local files it imports (relative paths and the '@/' alias for the package's src/), at most 3."""
    root = Path(ctx.root)
    suffix = Path(near).suffix
    pkg = _package_dir(root, near)
    inside = (lambda f: f == pkg or f.startswith(pkg + "/")) if pkg else (lambda f: True)
    tests = [f for f in ctx.files() if _is_test_file(f) and Path(f).suffix == suffix and inside(f)]
    if not tests:
        return "", []
    near_dir = Path(near).parent.parts
    want_page = Path(near).stem.endswith("Page")

    def score(f: str):
        shared = 0
        for a, b in zip(near_dir, Path(f).parent.parts):
            if a != b:
                break
            shared += 1
        page = want_page and Path(f).name.split(".")[0].endswith("Page")
        return (not page, -shared, f)

    best = sorted(tests, key=score)[0]
    return best, _helpers(ctx, best, pkg)


def _helpers(ctx, test: str, pkg: str) -> list[str]:
    root, files = Path(ctx.root), set(ctx.files())
    try:
        text = (root / test).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out: list[str] = []
    for spec in _IMPORT.findall(text):
        if spec.startswith("@/"):
            base = f"{pkg}/src/{spec[2:]}" if pkg else f"src/{spec[2:]}"
        elif spec.startswith("."):
            base = str((Path(test).parent / spec).as_posix())
        else:
            continue
        parts: list[str] = []
        for seg in base.split("/"):
            if seg == "..":
                if parts:
                    parts.pop()
            elif seg not in ("", "."):
                parts.append(seg)
        base = "/".join(parts)
        cands = [base + e for e in _JS_EXT] + [f"{base}/index{e}" for e in _JS_EXT[1:]]
        m = re.search(r"\.([cm]?)js(x?)$", base)
        if m:  # TypeScript's ESM style: './helpers.js' names the file helpers.ts
            stem = base[:m.start()]
            cands += [f"{stem}.{m.group(1)}ts{m.group(2)}", f"{stem}.tsx"]
        hit = next((c for c in cands if c in files), None)
        if hit and hit != test and hit not in out:
            out.append(hit)
        if len(out) >= MAX_HELPERS:
            break
    return out


def _read(ctx, rel: str, cap: int) -> str:
    try:
        return (Path(ctx.root) / rel).read_text(encoding="utf-8", errors="replace")[:cap]
    except OSError:
        return ""


def project_docs(ctx) -> str:
    """The project's own docs (context.docs_globs), whole files while they fit in context.docs_max_chars."""
    c = ctx.cfg.get("context") or {}
    left, out, seen = int(c.get("docs_max_chars") or 24000), [], set()
    for g in c.get("docs_globs") or []:
        for f in sorted(Path(ctx.root).glob(g)):
            rel = str(f.relative_to(ctx.root))
            if rel in seen or not f.is_file() or left < 200:
                continue
            seen.add(rel)
            text = _read(ctx, rel, 10 ** 6)
            if len(text) > left:
                text = text[:left] + f"\n[cut: read {rel} for the rest]"
            left -= len(text)
            out.append(f"### {rel}\n{text.strip()}")
    return "\n\n".join(out) or "(none)"


def opening_message(ctx, t: dict, test_file: str) -> str:
    from .orchestrator import clarifications
    from .repo import repo_map
    from .worker import _reqs_for, agent_rules, component_docs

    files = list(t.get("files") or []) + list(t.get("new_files") or [])
    new = [f for f in t.get("new_files") or [] if not (Path(ctx.root) / f).exists()]
    look = [f for f in files if f not in new]
    task_text = " ".join(str(v) for v in t.values() if isinstance(v, (str, list)))
    near = next((f for f in files if not is_test_path(f)), test_file)
    ex_path, helpers = nearest_test(ctx, near)
    if ex_path == test_file:
        ex_path, helpers = "", []
    example = f"### {ex_path}\n```\n{_read(ctx, ex_path, 2500)}\n```" if ex_path else "(no existing tests of this type)"
    help_txt = "\n".join(f"### {h}\n```\n{_read(ctx, h, 1500)}\n```" for h in helpers) or "(none)"
    reqs = "\n".join(f"{r['id']}: {r['text']}\n" + "\n".join(f"  - {a}" for a in r.get("acceptance", []))
                     for r in _reqs_for(ctx, t)[:3])
    rules = agent_rules(ctx, files, task_text) or component_docs(ctx, files, task_text)  # the first includes the second
    notes = list(dict.fromkeys(list(t.get("guidance") or []) + list(ctx.state.get("guidance_all") or [])))
    guidance = ("\nGUIDANCE FROM EARLIER RUNS AND THE HUMAN:\n" + "\n".join(f"- {g}" for g in notes) + "\n") if notes else ""
    guidance += clarifications(ctx)
    hist = t.get("history") or []
    history = ("\nEARLIER ATTEMPTS AT THIS TASK (do not repeat what failed):\n" + "\n".join(
        f"- attempt {h.get('attempt_no')}: models {', '.join(h.get('models') or [])}; {h.get('steps', 0)} steps; "
        f"changed {', '.join(h.get('changed') or []) or 'nothing'}; ended: {h.get('ended') or h.get('last_gate') or 'no result'}"
        for h in hist) + "\n") if hist else ""
    if t.get("retry_context"):
        history += "\nRETRY: " + t["retry_context"] + "\n"
    return prompt("agent", task=t.get("title", ""), steps=t.get("steps", ""), requirements=reqs,
                  files=", ".join(look) or "(none named; use grep and ls)",
                  new_files=(f"\nFILES THIS TASK CREATES (they do not exist yet, so do not look for them): {', '.join(new)}"
                             if new else ""), test_file=test_file,
                  test_cmd=test_one_cmd(ctx.tc, [test_file]) or "(use the test action)", example_test=example,
                  helpers=help_txt, docs=project_docs(ctx), repo_map=repo_map(ctx.root, ctx.files(), is_test_path, 6000), rules=rules,
                  guidance=guidance, history=history)


def _short_action(text: str) -> str:
    """An old action without the long file text it carried: the file itself holds that now."""
    if len(text) < 1200:
        return text
    try:
        obj = json.loads(text)
    except ValueError:
        return text[:600] + " " + STUB
    return json.dumps({k: f"{SAVED} {len(v)} characters]" if isinstance(v, str) and len(v) > 300 else v
                       for k, v in obj.items()}, ensure_ascii=False) if isinstance(obj, dict) else text


def compact(messages: list[dict], budget_tokens: int, keep_last: int = 6) -> list[dict]:
    """Keep the system and opening messages and the last `keep_last` verbatim; stub older observations, oldest first,
    until the estimated size (characters // 4) fits the budget."""
    out = [dict(m) for m in messages]
    size = lambda: sum(len(m["content"]) for m in out) // 4  # noqa: E731
    for i in range(2, max(2, len(out) - keep_last)):
        if size() <= budget_tokens and (i - 2) % 12 == 0:  # in blocks, so the start of the prompt stays the same for
            break                                          # several calls and the provider's cache can be used
        m = out[i]
        if m["role"] == "assistant":
            out[i] = {**m, "content": _short_action(m["content"])}
            continue
        if m["content"].endswith(STUB):
            continue
        out[i] = {**m, "content": f"{m['content'].splitlines()[0] if m['content'] else ''} {STUB}"}
    return out
