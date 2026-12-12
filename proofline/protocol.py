"""Text protocol for weak models: JSON salvage, SEARCH/REPLACE + FILE blocks, fuzzy application."""
from __future__ import annotations

import ast
import difflib
import json
import re
from dataclasses import dataclass
from pathlib import Path

THINK = re.compile(r"<think>.*?</think>", re.S | re.I)


def strip_think(text: str) -> str:
    t = THINK.sub("", text or "")
    if "</think>" in t:
        t = t.split("</think>")[-1]
    elif re.search(r"<think>", t, re.I):  # reasoning never closed (ran out of tokens): nothing usable after it
        t = re.split(r"<think>", t, flags=re.I)[0]
    return t.strip()


class ParseError(Exception):
    pass


# ---------------------------------------------------------------- JSON salvage

_DIGIT = str.maketrans("123456789", "000000000")


def find_loop(text: str, min_period: int = 20, max_period: int = 1500, min_span: int = 400) -> int | None:
    """Detect a degenerate repetition loop at the END of text (weak/quantised models do this).
    Returns the index to cut at (keeping one copy of the repeated block), or None.
    The same block, digits ignored (so R13, R14... count as repeats), must repeat back to back
    at least 4 times and cover at least min_span characters, so normal code is not flagged."""
    n = len(text)
    if n < min_span:
        return None
    norm = text.translate(_DIGIT)
    for p in range(min_period, min(max_period, n // 4) + 1):
        reps = max(4, -(-min_span // p))
        if reps * p > n:
            continue
        block = norm[n - p:]
        if all(norm[n - (k + 1) * p: n - k * p] == block for k in range(1, reps)):
            start = n - reps * p
            while start - p >= 0 and norm[start - p:start] == block:
                start -= p
            return start + p
    # one long line repeated (e.g. blank or 'pass' lines that are not exactly periodic)
    lines = norm[-6000:].splitlines()
    if len(lines) >= 60:
        tail = lines[-60:]
        if len(set(l.strip() for l in tail)) <= 2:
            keep = len(norm) - len("\n".join(lines[-60:]))
            return max(0, keep)
    return None


_ECHO = ("to create a new file, or to rewrite a whole file:", "to change part of an existing file:", "output format.")


def find_block_repeat(text: str, max_same: int = 2) -> int | None:
    """Edit replies: cut where a looping model starts re-sending the same edit block a third time
    (same file + same first SEARCH line, or the same FILE: path), or echoes the format instructions."""
    seen: dict = {}
    pos, prev, lines = 0, "", text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        s = line.strip()
        low = s.lower()
        if pos > 0 and any(low.startswith(e) for e in _ECHO):
            return pos
        key, start = None, pos
        if s.upper().startswith("FILE:"):
            key = ("FILE", s[5:].strip().strip("`*"))
        elif s.startswith("<<<<<<<") and "SEARCH" in s:
            first = next((l.strip() for l in lines[i + 1:] if l.strip()), None)
            if first is not None:
                key = (prev.strip("`* "), first)
                start = pos - len(lines[i - 1]) if i > 0 and lines[i - 1].strip() == prev else pos
        if key:
            seen[key] = seen.get(key, 0) + 1
            if seen[key] > max_same:
                return max(0, start)
        if s:
            prev = s
        pos += len(line)
    return None


def _balanced(text: str, start: int) -> str | None:
    stack, in_str, esc = [], False, False
    pairs = {"{": "}", "[": "]"}
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in pairs:
            stack.append(pairs[ch])
        elif ch in "}]":
            if not stack or stack[-1] != ch:
                return None
            stack.pop()
            if not stack:
                return text[start : i + 1]
    return None


def _close_truncated(s: str) -> str:
    """Best effort for output cut off by max_tokens: drop the partial tail, close brackets."""
    stack, in_str, esc, last_ok = [], False, False, 0
    pairs = {"{": "}", "[": "]"}
    for i, ch in enumerate(s):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in pairs:
            stack.append(pairs[ch])
        elif ch in "}]" and stack:
            stack.pop()
            last_ok = i + 1
        elif ch == "," and stack:
            last_ok = i
    if not stack:
        return s
    cut = s[:last_ok].rstrip().rstrip(",")
    # recompute open brackets for the cut text
    stack, in_str, esc = [], False, False
    for ch in cut:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in pairs:
            stack.append(pairs[ch])
        elif ch in "}]" and stack:
            stack.pop()
    return cut + "".join(reversed(stack))


def _variants(s: str):
    yield s
    t = s.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")
    t = re.sub(r",\s*([}\]])", r"\1", t)
    yield t
    yield re.sub(r"(?m)^\s*//[^\n]*$", "", t)


def _try_load(s: str):
    for v in _variants(s):
        try:
            return json.loads(v)
        except json.JSONDecodeError:
            pass
        try:
            pyish = re.sub(r"\btrue\b", "True", re.sub(r"\bfalse\b", "False", re.sub(r"\bnull\b", "None", v)))
            obj = ast.literal_eval(pyish)
            if isinstance(obj, (dict, list)):
                return obj
        except Exception:
            pass
    raise ValueError


def extract_json(text: str):
    t = strip_think(text)
    cands = [m.group(1) for m in re.finditer(r"```(?:json|JSON|javascript)?\s*\n(.*?)```", t, re.S)]
    for opener in "{[":
        i = t.find(opener)
        if i >= 0:
            b = _balanced(t, i)
            cands.append(b if b else _close_truncated(t[i:]))
    cands.append(t)
    for c in cands:
        if not c:
            continue
        try:
            return _try_load(c.strip())
        except ValueError:
            continue
    raise ParseError("no parseable JSON object found in the reply")


# ---------------------------------------------------------------- edit blocks

SEARCH = re.compile(r"^\s*<{5,9}\s*SEARCH\b.*$")
DIVIDER = re.compile(r"^\s*={5,9}\s*$")
REPLACE = re.compile(r"^\s*>{5,9}\s*REPLACE\b.*$")
FILE_HDR = re.compile(r"^\s*(?:#+\s*)?(?:\*\*)?\s*FILE\s*:\s*(?:\*\*)?\s*`?([^`*\s]+?)`?\s*(?:\*\*)?\s*$", re.I)
FENCE = re.compile(r"^\s*(```+|~~~+)")
CLOSE_FENCE = re.compile(r"^\s*(```+|~~~+)\s*$")
PATHLIKE = re.compile(r"^\s*(?:#+\s*|\*\*|`|//\s*)?\s*((?:[\w.\-]+/)*[\w.\-]+\.[A-Za-z0-9]+)\s*(?:\*\*|`)?:?\s*$")


@dataclass
class Edit:
    path: str | None
    kind: str  # "replace" | "write"
    search: str = ""
    text: str = ""


def _sr_from(lines: list[str], i: int, path):
    """lines[i] is a SEARCH marker. Returns (edit, next_index)."""
    i += 1
    s, r = [], []
    while i < len(lines) and not DIVIDER.match(lines[i]):
        s.append(lines[i])
        i += 1
    i += 1
    while i < len(lines) and not REPLACE.match(lines[i]):
        if SEARCH.match(lines[i]):  # model forgot the REPLACE marker
            break
        r.append(lines[i])
        i += 1
    if i < len(lines) and REPLACE.match(lines[i]):
        i += 1
    return Edit(path, "replace", "\n".join(s), "\n".join(r)), i


def parse_edits(text: str) -> list[Edit]:
    lines = strip_think(text).splitlines()
    edits: list[Edit] = []
    last_path = None
    i = 0
    while i < len(lines):
        ln = lines[i]
        m = FILE_HDR.match(ln)
        if m:
            path = m.group(1)
            last_path = path
            i += 1
            while i < len(lines) and not lines[i].strip():
                i += 1
            if i < len(lines) and FENCE.match(lines[i]):
                i += 1
                buf = []
                while i < len(lines) and not CLOSE_FENCE.match(lines[i]):
                    buf.append(lines[i])
                    i += 1
                i += 1
                if any(SEARCH.match(b) for b in buf):
                    j = 0
                    while j < len(buf):
                        if SEARCH.match(buf[j]):
                            e, j = _sr_from(buf, j, path)
                            edits.append(e)
                        else:
                            j += 1
                else:
                    edits.append(Edit(path, "write", text="\n".join(buf) + "\n"))
            continue
        if SEARCH.match(ln):
            e, i = _sr_from(lines, i, last_path)
            edits.append(e)
            continue
        if not FENCE.match(ln):
            pm = PATHLIKE.match(ln)
            if pm:
                last_path = pm.group(1)
        i += 1
    return edits


# ---------------------------------------------------------------- fuzzy apply

def _lead(s: str) -> str:
    return s[: len(s) - len(s.lstrip())]


def _reindent(s_lines, c_lines, r_lines):
    si = next((_lead(x) for x in s_lines if x.strip()), "")
    ci = next((_lead(x) for x in c_lines if x.strip()), "")
    if si == ci:
        return r_lines
    out = []
    for l in r_lines:
        if not l.strip():
            out.append(l)
        elif l.startswith(si):
            out.append(ci + l[len(si):])
        else:
            out.append(ci + l.lstrip())
    return out


def fuzzy_replace(content: str, search: str, replace: str) -> str | None:
    if not search.strip():
        sep = "" if (not content or content.endswith("\n")) else "\n"
        return content + sep + replace + ("" if replace.endswith("\n") else "\n")
    if search in content:
        return content.replace(search, replace, 1)
    s_strip = search.strip("\n")
    if s_strip and s_strip in content:
        return content.replace(s_strip, replace.strip("\n"), 1)
    c_lines = content.split("\n")
    s_lines = s_strip.split("\n")
    r_body = replace.strip("\n")
    r_lines = r_body.split("\n") if r_body else []
    n = len(s_lines)
    for norm in (str.rstrip, str.strip):
        tgt = [norm(x) for x in s_lines]
        for i in range(len(c_lines) - n + 1):
            if [norm(x) for x in c_lines[i : i + n]] == tgt:
                new = _reindent(s_lines, c_lines[i : i + n], r_lines) if norm is str.strip else r_lines
                return "\n".join(c_lines[:i] + new + c_lines[i + n :])
    tgt = "\n".join(x.strip() for x in s_lines)
    best, best_i = 0.0, None
    for i in range(len(c_lines) - n + 1):
        cand = "\n".join(x.strip() for x in c_lines[i : i + n])
        sm = difflib.SequenceMatcher(None, tgt, cand)
        if sm.real_quick_ratio() < 0.9 or sm.quick_ratio() < 0.9:
            continue
        r = sm.ratio()
        if r > best:
            best, best_i = r, i
    if best >= 0.92 and best_i is not None:
        i = best_i
        new = _reindent(s_lines, c_lines[i : i + n], r_lines)
        return "\n".join(c_lines[:i] + new + c_lines[i + n :])
    return None


def safe_rel(path: str | None) -> str | None:
    if not path:
        return None
    p = path.strip().strip("`")
    while p.startswith("./"):
        p = p[2:]
    if p.startswith("/") or ".." in Path(p).parts:
        return None
    return p


PLACEHOLDERS = {"path/to/file.ext", "path/to/file", "path/to/file.py", "file.ext", "filename.ext"}


def apply_edits(root, edits: list[Edit], forbid=None, default_path: str | None = None) -> tuple[list[str], list[str]]:
    """Apply edits under root. forbid(path) -> reason|None. Returns (applied paths, error messages).
    default_path: the one file this step targets; used when a weak model copies the format's placeholder path."""
    root = Path(root)
    applied, errors = [], []
    for e in edits:
        if default_path and (not e.path or e.path.strip("`*") in PLACEHOLDERS):
            e.path = default_path
        p = safe_rel(e.path)
        if not p:
            errors.append(f"edit block without a valid relative file path (got {e.path!r}); put the path on the line before <<<<<<< SEARCH")
            continue
        reason = forbid(p) if forbid else None
        if reason:
            errors.append(f"{p}: {reason}")
            continue
        full = root / p
        if e.kind == "write":
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_text(e.text, encoding="utf-8")
            applied.append(p)
            continue
        if not full.exists():
            if not e.search.strip():
                full.parent.mkdir(parents=True, exist_ok=True)
                full.write_text(e.text + ("" if e.text.endswith("\n") else "\n"), encoding="utf-8")
                applied.append(p)
            else:
                errors.append(f"{p}: file does not exist; use a FILE: block to create it")
            continue
        with open(full, encoding="utf-8", errors="replace", newline="") as fh:
            content = fh.read()
        crlf = "\r\n" in content
        if crlf:
            content = content.replace("\r\n", "\n")
        new = fuzzy_replace(content, e.search.replace("\r\n", "\n"), e.text.replace("\r\n", "\n"))
        if new is None:
            first = next((l for l in e.search.splitlines() if l.strip()), "")[:80]
            errors.append(f"{p}: SEARCH block did not match the file (first line: {first!r}). Copy the lines exactly, or rewrite the whole file with a FILE: block")
            continue
        with open(full, "w", encoding="utf-8", newline="") as fh:
            fh.write(new.replace("\n", "\r\n") if crlf else new)
        if p not in applied:
            applied.append(p)
    return applied, errors
