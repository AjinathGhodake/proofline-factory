"""Requirements (stable IDs), change-request diffs and task planning. LLM output is always schema-checked."""
from __future__ import annotations

import re
from pathlib import Path
from string import Template

from .llm import LLMError
from .protocol import ParseError, extract_json

PROMPTS = Path(__file__).parent / "prompts"


def prompt(name: str, **kw) -> str:
    text = (PROMPTS / f"{name}.md").read_text(encoding="utf-8")
    kw.setdefault("example_path", "path/to/file.ext")
    if "edit_format" not in kw:
        fmt = (PROMPTS / "edit_format.md").read_text(encoding="utf-8")
        kw["edit_format"] = Template(fmt).safe_substitute(example_path=kw["example_path"])
    return Template(text).safe_substitute(**{k: ("" if v is None else str(v)) for k, v in kw.items()})


def system() -> dict:
    return {"role": "system", "content": prompt("system")}


class Invalid(Exception):
    pass


def ask_json(ctx, role: str, user: str, validate, tag: str, tries: int = 3, max_tokens: int | None = None):
    """Ask, salvage-parse, validate; feed the exact error back. Raises Invalid after `tries`."""
    msgs = [system(), {"role": "user", "content": user}]
    last = "no reply"
    cap = int(ctx.cfg["models"]["max_tokens"])
    start_after = None
    for i in range(tries):
        try:
            rep = ctx.llm.chat(role, msgs, max_tokens=max_tokens, tag=f"{tag}-{i + 1}", start_after=start_after)
            if rep.truncated:  # cut off at the token limit: once more with a bigger budget, then on another model
                bigger = min((max_tokens or cap) * 2, cap)
                if bigger > (max_tokens or cap):  # already at the cap: a repeat call would be identical
                    rep = ctx.llm.chat(role, msgs, max_tokens=bigger, tag=f"{tag}-{i + 1}")
                if rep.truncated:
                    rep = ctx.llm.chat(role, msgs, max_tokens=max_tokens, tag=f"{tag}-{i + 1}", start_after=rep.model)
        except LLMError as e:
            last = str(e)
            ctx.ev.emit("llm.error", tag=tag, error=last[:300])
            continue
        try:
            obj = extract_json(rep.text)
            out = validate(obj)
            ctx.llm.note_outcome(True)
            return out
        except (ParseError, Invalid, KeyError, TypeError, ValueError, AttributeError) as e:
            last = f"{type(e).__name__}: {e}"
            ctx.llm.note_outcome(False)
            ctx.ev.emit("llm.invalid_output", tag=tag, attempt=i + 1, error=last[:300])
            msgs = msgs[:2] + [{"role": "assistant", "content": rep.text[:6000]},
                               {"role": "user", "content": f"Your reply was invalid: {last}\nReply again with ONLY the JSON in the requested shape."}]
    raise Invalid(f"{tag}: {last}")


# ------------------------------------------------------------------ requirements

def _norm_req(r: dict, i: int) -> dict:
    rid = str(r.get("id") or f"R{i}").strip().upper()
    if not re.fullmatch(r"R\d+", rid):
        rid = f"R{i}"
    text = str(r.get("text") or r.get("description") or r.get("requirement") or "").strip()
    if not text:
        raise Invalid(f"requirement {rid} has no text")
    acc = r.get("acceptance") or r.get("acceptance_criteria") or []
    if isinstance(acc, str):
        acc = [acc]
    return {"id": rid, "text": text, "acceptance": [str(a).strip() for a in acc if str(a).strip()][:6] or [f"WHEN used THEN {text}"]}


def _text_key(text: str) -> str:
    return re.sub(r"\W+", " ", text.lower()).strip()


def validate_reqs(obj) -> dict:
    if isinstance(obj, list):
        obj = {"requirements": obj}
    reqs = obj.get("requirements")
    if not isinstance(reqs, list) or not reqs:
        raise Invalid('expected {"requirements":[...]} with at least one item')
    out, seen, texts = [], set(), set()
    for i, r in enumerate(reqs, 1):
        if not isinstance(r, dict):
            raise Invalid("each requirement must be an object")
        n = _norm_req(r, i)
        t = _text_key(n["text"])
        if t in texts:  # a looping model repeats the same requirements; keep the first copy
            continue
        texts.add(t)
        if n["id"] in seen:
            n["id"] = f"R{i}"
        seen.add(n["id"])
        out.append(n)
    assumptions = [str(a) for a in (obj.get("assumptions") or []) if str(a).strip()]
    return {"requirements": out[:20], "assumptions": assumptions[:20]}


def bullets_fallback(brief: str) -> dict:
    items = [re.sub(r"^\s*(?:[-*•]|\d+[.)])\s+", "", l).strip() for l in brief.splitlines()
             if re.match(r"^\s*(?:[-*•]|\d+[.)])\s+\S", l)]
    if not items:
        items = [brief.strip()[:2000]]
    return {"requirements": [{"id": f"R{i}", "text": t, "acceptance": [f"WHEN the feature is used THEN {t}"]}
                             for i, t in enumerate(items[:15], 1)],
            "assumptions": ["Requirements were taken verbatim from the brief (model output was not usable)."]}


def make_requirements(ctx, brief: str, overview: str) -> dict:
    try:
        return ask_json(ctx, "plan", prompt("spec", brief=brief, overview=overview), validate_reqs, "spec")
    except Invalid as e:
        ctx.ev.emit("spec.fallback", reason=str(e)[:300])
        return bullets_fallback(brief)


def render_reqs(reqs: list[dict]) -> str:
    out = []
    for r in reqs:
        st = f" [{r['status']}]" if r.get("status") and r["status"] != "unchanged" else ""
        out.append(f"{r['id']}{st}: {r['text']}")
        out += [f"  - {a}" for a in r.get("acceptance", [])]
    return "\n".join(out)


def requirements_md(reqs: list[dict], version: int, assumptions=()) -> str:
    lines = [f"# Requirements v{version}", ""]
    for r in reqs:
        st = f" _{r['status']}_" if r.get("status") else ""
        lines.append(f"## {r['id']}{st}")
        lines.append(r["text"])
        lines += [f"- {a}" for a in r.get("acceptance", [])]
        lines.append("")
    if assumptions:
        lines += ["## Assumptions", *[f"- {a}" for a in assumptions], ""]
    return "\n".join(lines)


def diff_requirements(ctx, reqs: list[dict], cr_text: str, version: int) -> dict:
    nxt = max([int(r["id"][1:]) for r in reqs] + [0]) + 1
    known = {r["id"] for r in reqs}

    def validate(obj):
        if isinstance(obj, list):
            obj = {"requirements": obj}
        items = obj.get("requirements")
        if not isinstance(items, list) or not items:
            raise Invalid('expected {"requirements":[...]}')
        out, seen_ids, seen_texts = [], set(), set()
        for i, r in enumerate(items, 1):
            if not isinstance(r, dict):
                continue
            st = str(r.get("status", "unchanged")).lower().strip()
            if st not in ("unchanged", "modified", "removed", "added"):
                raise Invalid(f"bad status {st!r}")
            if st == "removed" and not (r.get("text") or "").strip():
                r["text"] = next((x["text"] for x in reqs if x["id"] == str(r.get("id")).upper()), "removed")
            n = _norm_req(r, nxt + i)
            n["status"] = st
            if st != "added" and n["id"] not in known:
                n["status"] = "added"
            tk = _text_key(n["text"])
            if (n["status"] != "added" and n["id"] in seen_ids) or (n["status"] == "added" and tk in seen_texts):
                continue  # repeated by a looping model
            seen_ids.add(n["id"])
            seen_texts.add(tk)
            out.append(n)
        ids = {r["id"] for r in out}
        for r in reqs:  # anything the model dropped stays unchanged
            if r["id"] not in ids:
                out.insert(0, {**r, "status": "unchanged"})
        nid = nxt
        for r in out:  # renumber added ones so they never collide
            if r["status"] == "added" and r["id"] in known:
                r["id"] = f"R{nid}"
                nid += 1
            if r["status"] == "added":
                nid = max(nid, int(r["id"][1:]) + 1)
        return {"requirements": out, "summary": str(obj.get("summary") or "")[:300]}

    try:
        return ask_json(ctx, "plan", prompt("cr", version=version, requirements=render_reqs(reqs), cr=cr_text, next=nxt),
                        validate, "cr-diff")
    except Invalid as e:
        ctx.ev.emit("cr.fallback", reason=str(e)[:300])
        return {"requirements": [{**r, "status": "unchanged"} for r in reqs] +
                [{"id": f"R{nxt}", "text": cr_text.strip()[:2000], "status": "added",
                  "acceptance": ["WHEN the change request is implemented THEN its described behaviour works"]}],
                "summary": "Change request added as one new requirement (model output was not usable)."}


# ------------------------------------------------------------------ planning

def plan_tasks(ctx, reqs: list[dict], files: list[str], repo_map: str, test_examples: list[str],
               extra: str = "", max_tasks: int = 12, docs: str = "(none)") -> list[dict]:
    existing = set(files)
    req_ids = {r["id"] for r in reqs}

    def resolve(p: str) -> str | None:
        p = (p or "").strip().strip("`")
        while p.startswith("./"):
            p = p[2:]
        if p in existing:
            return p
        hits = [f for f in existing if f.endswith("/" + p) or Path(f).name == p]
        return hits[0] if len(hits) == 1 else None

    def validate(obj):
        if isinstance(obj, list):
            obj = {"tasks": obj}
        items = obj.get("tasks")
        if not isinstance(items, list) or not items:
            raise Invalid('expected {"tasks":[...]} with at least one task')
        out = []
        for i, t in enumerate(items[:max_tasks], 1):
            title = str(t.get("title") or "").strip()
            if not title:
                raise Invalid(f"task {i} has no title")
            rids = [str(x).upper() for x in (t.get("requirements") or []) if str(x).upper() in req_ids]
            if not rids:
                rids = [reqs[min(i, len(reqs)) - 1]["id"]]
            fs, new = [], []
            for f in t.get("files") or []:
                r = resolve(f)
                if r:
                    fs.append(r)
                elif f:
                    new.append(str(f).strip())
            for f in t.get("new_files") or []:
                r = resolve(f)
                (fs if r else new).append(r or str(f).strip())
            bad = [f for f in new if f.startswith("/") or ".." in Path(f).parts]
            if bad:
                raise Invalid(f"task {i}: invalid paths {bad}")
            if not fs and not new:
                raise Invalid(f"task {i} lists no files; use paths from the map")
            tf = str(t.get("test_file") or "").strip()
            deps = [int(d) for d in (t.get("depends_on") or []) if str(d).isdigit() and 0 < int(d) < i]
            out.append({"title": title, "req_ids": rids, "files": fs[:4], "new_files": new[:3],
                        "test_file": resolve(tf) or tf, "steps": str(t.get("steps") or title)[:1500], "deps": deps,
                        **({"core": True} if t.get("core") is True else {})})
        return out

    user = prompt("plan", requirements=render_reqs(reqs), extra=extra, map=repo_map, docs=docs,
                  framework=ctx.tc.get("framework"), test_examples=", ".join(test_examples[:8]) or "(none)",
                  max_tasks=max_tasks)
    try:
        tasks = ask_json(ctx, "plan", user, validate, "plan", max_tokens=6000)
    except Invalid as e:
        ctx.ev.emit("plan.fallback", reason=str(e)[:300])
        tasks = [{"title": r["text"][:120], "req_ids": [r["id"]], "files": [], "new_files": [], "test_file": "",
                  "steps": r["text"], "deps": []} for r in reqs]
    return order_cheapest_first(tasks)


def order_cheapest_first(tasks: list[dict]) -> list[dict]:
    """Topological order on deps. The model's own order usually encodes undeclared dependencies, so it is
    kept; a task is only pulled forward when it is small (<=1 file) and has no deps."""
    n = len(tasks)
    done, order = set(), []
    while len(order) < n:
        ready = [i for i in range(n) if i not in done and all((d - 1) in done for d in tasks[i]["deps"])]
        if not ready:
            ready = [i for i in range(n) if i not in done]
        first = min(ready)
        small = [j for j in ready if not tasks[j]["deps"] and len(tasks[j]["files"]) + len(tasks[j]["new_files"]) <= 1
                 and j <= first + 1]
        i = min(small) if small else first
        done.add(i)
        order.append(tasks[i])
    return order
