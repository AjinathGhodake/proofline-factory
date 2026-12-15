"""Evidence pack: report.json -> RUN_REPORT.html / RUN_REPORT.md, manifest.json, verify.sh.
Every number comes from recorded tool output; nothing here asks a model."""
from __future__ import annotations

import html
import json
import shutil
import stat
from pathlib import Path

from .evidence import verify_chain
from .util import clock, read_json, sha256_file, write_json

STATUS_ICON = {"passed": "✅", "already-satisfied": "☑️", "blocked": "⛔", "pending": "…", "running": "▶",
               "stale": "♻️", "superseded": "↷", "removed": "🗑"}


def _dur(a, b):
    if not a or not b:
        return ""
    s = int(b - a)
    return f"{s // 60}m {s % 60:02d}s"


def _jsonl(path: Path) -> list[dict]:
    out = []
    if not path.exists():
        return out
    for l in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            if l.strip():
                out.append(json.loads(l))
        except json.JSONDecodeError:
            continue
    return out


def build(ctx_like, final: dict | None = None, events_path: Path | None = None) -> dict:
    st = ctx_like.state
    rd = Path(ctx_like.run_dir)
    ep = events_path or rd / "events.jsonl"
    events = _jsonl(ep)
    chain = verify_chain(ep)
    calls = _jsonl(rd / "llm_calls.jsonl")
    usage = {"calls": len(calls), "ok": sum(1 for c in calls if c.get("ok")), "failed": sum(1 for c in calls if not c.get("ok")),
             "cached": sum(1 for c in calls if c.get("cached")),
             "prompt_tokens": sum(c.get("prompt_tokens", 0) for c in calls),
             "completion_tokens": sum(c.get("completion_tokens", 0) for c in calls), "by_model": {}}
    for c in calls:
        bm = usage["by_model"].setdefault(c["model"], {"ok": 0, "failed": 0, "tokens": 0, "latency": 0.0})
        bm["ok" if c.get("ok") else "failed"] += 1
        bm["tokens"] += c.get("prompt_tokens", 0) + c.get("completion_tokens", 0)
        bm["latency"] += c.get("latency", 0) or 0
    for bm in usage["by_model"].values():
        bm["avg_latency_s"] = round(bm["latency"] / bm["ok"], 1) if bm["ok"] else None
        del bm["latency"]
    tasks = st.get("tasks", [])
    live = [t for t in tasks if t["status"] not in ("superseded", "skipped", "stale")]
    done = [t for t in live if t["status"] in ("passed", "already-satisfied")]
    crs = st.get("crs", [])
    base = st.get("baseline") or {}
    fin = final or st.get("final") or {}
    interventions = [e for e in events if e["kind"] in ("human.intervention", "human.answer")]
    restarts = [e for e in events if e["kind"] == "supervisor.restart"]
    reg = fin.get("regressions", [])
    journey_ok = not ((ctx_like.cfg.get("browser") or {}).get("journey")) or bool((st.get("journey") or {}).get("ok"))
    if fin and not reg and journey_ok and len(done) == len(live) and all(c.get("status") == "applied" for c in crs):
        verdict = "PASS"
    elif done:
        verdict = "PARTIAL"
    else:
        verdict = "FAIL"
    rep = {
        "title": ctx_like.cfg["report"]["title"], "team": ctx_like.cfg["report"].get("team", ""),
        "verdict": verdict,
        "started_at": st.get("started_at"), "finished_at": st.get("finished_at"),
        "wall_time": _dur(st.get("started_at"), st.get("finished_at") or events[-1]["ts"] if events else None),
        "start_sha": st.get("start_sha"), "final_sha": fin.get("sha") or st.get("last_green_sha"),
        "final_tag": fin.get("tag"), "repo_branch": st.get("branch"),
        "tasks_done": len(done), "tasks_total": len(live),
        "human_interventions": len(interventions), "supervisor_restarts": len(restarts),
        "toolchain": {k: v for k, v in (st.get("toolchain") or {}).items() if k != "py"},
        "test_mode": st.get("test_mode"),
        "baseline": {k: base.get(k) for k in ("passed", "failed", "errors", "skipped", "code", "parsed", "duration", "cmd")}
        | {"failing": base.get("failing", [])[:50], "flaky": base.get("flaky", [])[:50]},
        "final_tests": {k: fin.get("tests", {}).get(k) for k in ("passed", "failed", "errors", "skipped", "code", "parsed", "duration", "cmd")}
        | {"failing": fin.get("tests", {}).get("failing", [])[:50]} if fin.get("tests") else None,
        "regressions": reg,
        "requirements": st.get("requirements", []), "req_version": st.get("req_version", 1),
        "requirement_history": st.get("req_history", []),
        "assumptions": st.get("assumptions", []),
        "tasks": [{k: t.get(k) for k in ("id", "title", "req_ids", "status", "attempts", "commit", "tests_added",
                                          "test_result", "notes", "cr_version", "kind", "started_at", "finished_at")}
                  | _loop_use(t) for t in tasks],
        "crs": crs,
        "usage": usage,
        "failures": [{"ts": e["ts"], "task": e["data"].get("task"), "attempt": e["data"].get("attempt"),
                      "reason": e["data"].get("reason"), "detail": e["data"].get("detail")}
                     for e in events if e["kind"] == "task.attempt_failed"][:80],
        "timeline": [{"ts": e["ts"], "kind": e["kind"], "data": {k: v for k, v in e["data"].items() if not isinstance(v, (list, dict))}}
                     for e in events if e["kind"].split(".")[0] in ("run", "phase", "task", "cr", "checkpoint", "final", "watchdog", "supervisor")
                     and e["kind"] not in ("task.localized",)],
        "integrity": {"chain_ok": chain["ok"], "events": chain.get("n"), "chain_head": chain.get("head"),
                      "config_hash": st.get("config_hash"), "endpoint_allowlist": st.get("allowlist"),
                      "models": st.get("models")},
        "limitations": st.get("limitations", []),
        "browser": st.get("browser"),
        "questions": [e["data"] for e in events if e["kind"] == "human.question"],
        "answers": st.get("answers", []),
        "messages": [{"text": m.get("text", ""), "read_as": (m.get("route") or {}).get("read_as", ""),
                      "kind": (m.get("route") or {}).get("kind", ""), "outcome": m.get("outcome", ""),
                      "reply": m.get("reply", ""), "at": m.get("at")} for m in st.get("messages", [])],
    }
    return rep


def _loop_use(t: dict) -> dict:
    """Steps and models used across a task's attempts (from its history)."""
    hist = [h for h in t.get("history") or [] if isinstance(h, dict)]
    return {"steps": sum(int(h.get("steps") or 0) for h in hist),
            "models": list(dict.fromkeys(m for h in hist for m in h.get("models") or []))}


def _messages_md(r: dict) -> list[str]:
    if not r.get("messages"):
        return []
    L = ["", "## Messages from people"]
    for m in r["messages"]:
        L += [f"- {clock(m['at']) if m.get('at') else ''} \"{' '.join(m['text'][:300].split())}\"",
              f"  - Read as: {m.get('read_as') or m.get('kind') or '-'}", f"  - Done: {m.get('outcome') or '-'}"]
        if m.get("reply"):
            L.append(f"  - Reply: {' '.join(m['reply'][:500].split())}")
    return L


def render_md(r: dict) -> str:
    L = [f"# {r['title']}", "", f"**Verdict: {r['verdict']}** · tasks {r['tasks_done']}/{r['tasks_total']} · "
         f"change requests {sum(1 for c in r['crs'] if c.get('status') == 'applied')}/{len(r['crs'])} applied · "
         f"human interventions: {r['human_interventions']} · wall time {r['wall_time']}", ""]
    b, f = r["baseline"], r.get("final_tests") or {}
    L += ["## Tests", f"- Baseline: {b.get('passed')} passed, {b.get('failed')} failed, {b.get('errors')} errors (`{b.get('cmd')}`)",
          f"- Final: {f.get('passed')} passed, {f.get('failed')} failed, {f.get('errors')} errors" if f else "- Final: not run",
          f"- New failures vs baseline: {len(r['regressions'])}", ""]
    L += ["## Requirements → tasks → commits", "| Req | Task | Status | Commit | Tests | Steps | Models |",
          "|---|---|---|---|---|---|---|"]
    for t in r["tasks"]:
        L.append(f"| {','.join(t['req_ids'] or [])} | {t['id']} {t['title']} | {t['status']} | {(t.get('commit') or '')[:8]} | "
                 f"{', '.join(t.get('tests_added') or [])} | {t.get('steps') or ''} | {', '.join(t.get('models') or [])} |")
    if r["crs"]:
        L += ["", "## Change requests"]
        for c in r["crs"]:
            L += [f"### {c['id']} ({c.get('source')}) — {c.get('status')}",
                  f"Arrived {clock(c['arrived_at'])}, noticed {clock(c.get('noticed_at'))}, applied {clock(c.get('applied_at')) if c.get('applied_at') else '-'}, "
                  f"first commit {clock(c['first_commit_at']) if c.get('first_commit_at') else '-'}, back to green {clock(c['green_at']) if c.get('green_at') else '-'}",
                  "", f"> {c.get('text', '')[:600]}", "", f"Summary: {c.get('summary', '')}",
                  f"Impact: {json.dumps(c.get('impact', {}))}", ""]
    L += _messages_md(r)
    u = r["usage"]
    L += ["", "## Models and usage", f"{u['calls']} calls ({u['ok']} ok, {u['failed']} failed, {u['cached']} cached), "
          f"{u['prompt_tokens']} prompt + {u['completion_tokens']} completion tokens"]
    for m, v in u["by_model"].items():
        L.append(f"- `{m}`: {v['ok']} ok, {v['failed']} failed, {v['tokens']} tokens, avg {v['avg_latency_s']}s")
    if r["failures"]:
        L += ["", "## Self-corrections"]
        L += [f"- {clock(x['ts'])} {x['task']} attempt {x['attempt']}: {x['reason']}" for x in r["failures"][:30]]
    blocked = [t for t in r["tasks"] if t["status"] == "blocked"]
    if blocked or r["assumptions"]:
        L += ["", "## Blocked tasks and assumptions"]
        L += [f"- {t['id']} {t['title']}: {'; '.join(t.get('notes') or [])[:300]}" for t in blocked]
        L += [f"- Assumption: {a}" for a in r["assumptions"]]
    i = r["integrity"]
    L += ["", "## Integrity", f"- Event chain: {'OK' if i['chain_ok'] else 'BROKEN'} ({i['events']} events), head `{i['chain_head']}`",
          f"- Start SHA `{r['start_sha']}` → final `{r['final_sha']}` (tag `{r.get('final_tag')}`)",
          f"- Config hash `{i['config_hash']}`; endpoint allowlist: {', '.join(i['endpoint_allowlist'] or [])}",
          "- Verify: `sh factory-logs/verify.sh`"]
    if r["limitations"]:
        L += ["", "## Limitations", *[f"- {x}" for x in r["limitations"]]]
    return "\n".join(L) + "\n"


CSS = """
body{font:14px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;margin:0;background:#0f1115;color:#e6e6e6}
main{max-width:1100px;margin:0 auto;padding:24px}
h1{margin:0 0 4px;font-size:24px} h2{margin:28px 0 8px;font-size:18px;border-bottom:1px solid #2a2f3a;padding-bottom:4px}
.bar{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}
.tile{background:#171a21;border:1px solid #2a2f3a;border-radius:8px;padding:10px 14px;min-width:130px}
.tile b{display:block;font-size:22px} .tile span{color:#9aa3b2;font-size:12px}
.PASS{color:#4ade80} .PARTIAL{color:#fbbf24} .FAIL{color:#f87171}
table{border-collapse:collapse;width:100%;font-size:13px} td,th{border-bottom:1px solid #2a2f3a;padding:6px 8px;text-align:left;vertical-align:top}
th{color:#9aa3b2;font-weight:600} code{background:#1d212b;padding:1px 4px;border-radius:4px;font-size:12px}
.muted{color:#9aa3b2} pre{background:#171a21;padding:10px;border-radius:6px;white-space:pre-wrap;font-size:12px}
.cr{background:#171a21;border:1px solid #3b3f4a;border-left:4px solid #60a5fa;border-radius:8px;padding:12px;margin:10px 0}
"""


def _e(x) -> str:
    return html.escape("" if x is None else str(x))


def render_html(r: dict) -> str:
    b, f = r["baseline"], r.get("final_tests") or {}
    applied = sum(1 for c in r["crs"] if c.get("status") == "applied")
    tiles = [(f"<b class='{r['verdict']}'>{r['verdict']}</b>", "verdict"),
             (f"<b>{r['tasks_done']}/{r['tasks_total']}</b>", "tasks done"),
             (f"<b>{applied}/{len(r['crs'])}</b>", "change requests applied"),
             (f"<b>{b.get('passed')} → {f.get('passed', '–')}</b>", "tests passing (before → after)"),
             (f"<b>{len(r['regressions'])}</b>", "new failures vs baseline"),
             (f"<b>{r['human_interventions']}</b>", "human interventions"),
             (f"<b>{_e(r['wall_time'])}</b>", "wall time")]
    H = [f"<!doctype html><meta charset=utf-8><title>{_e(r['title'])}</title><style>{CSS}</style><main>",
         f"<h1>{_e(r['title'])}</h1><div class=muted>{_e(r['team'])} · started {clock(r['started_at']) if r['started_at'] else ''} · "
         f"start <code>{_e((r['start_sha'] or '')[:10])}</code> → final <code>{_e((r['final_sha'] or '')[:10])}</code></div>",
         "<div class=bar>" + "".join(f"<div class=tile>{v}<span>{k}</span></div>" for v, k in tiles) + "</div>"]
    H.append("<h2>Tests</h2><table><tr><th></th><th>passed</th><th>failed</th><th>errors</th><th>command</th></tr>"
             f"<tr><td>Baseline (before)</td><td>{_e(b.get('passed'))}</td><td>{_e(b.get('failed'))}</td><td>{_e(b.get('errors'))}</td><td><code>{_e(b.get('cmd'))}</code></td></tr>"
             f"<tr><td>Final (after)</td><td>{_e(f.get('passed'))}</td><td>{_e(f.get('failed'))}</td><td>{_e(f.get('errors'))}</td><td><code>{_e(f.get('cmd'))}</code></td></tr></table>")
    if b.get("failing"):
        H.append(f"<p class=muted>Pre-existing failures, quarantined and not counted against the factory: {_e(', '.join(b['failing'][:20]))}</p>")
    if r["regressions"]:
        H.append(f"<p class=FAIL>New failures: {_e(', '.join(r['regressions'][:20]))}</p>")
    for c in r["crs"]:
        imp = c.get("impact", {})
        H.append(f"<h2>Change request {_e(c['id'])} — {_e(c.get('status'))}</h2><div class=cr>"
                 f"<div class=muted>source {_e(c.get('source'))} {_e(c.get('ref'))} · arrived {clock(c['arrived_at'])} · noticed {clock(c.get('noticed_at') or c['arrived_at'])}"
                 f" · plan updated {clock(c['applied_at']) if c.get('applied_at') else '–'} · first commit {clock(c['first_commit_at']) if c.get('first_commit_at') else '–'}"
                 f" · back to green {clock(c['green_at']) if c.get('green_at') else '–'}</div>"
                 f"<pre>{_e(c.get('text', '')[:1500])}</pre><p>{_e(c.get('summary'))}</p>"
                 f"<p>Modified: {_e(', '.join(imp.get('modified', [])) or '–')} · Added: {_e(', '.join(imp.get('added', [])) or '–')} · "
                 f"Removed: {_e(', '.join(imp.get('removed', [])) or '–')} · Stale tasks: {_e(', '.join(imp.get('stale_tasks', [])) or '–')} · "
                 f"New tasks: {_e(', '.join(imp.get('new_tasks', [])) or '–')}</p></div>")
    H.append("<h2>Traceability: requirement → task → commit → test</h2><table><tr><th>Req</th><th>Task</th><th>Status</th><th>Attempts</th><th>Commit</th><th>Acceptance test</th><th>Result</th><th>Steps</th><th>Models</th></tr>")
    for t in r["tasks"]:
        H.append(f"<tr><td>{_e(','.join(t['req_ids'] or []))}</td><td>{_e(t['id'])} {_e(t['title'])}"
                 f"{' <span class=muted>(CR v' + _e(t.get('cr_version')) + ')</span>' if t.get('cr_version') else ''}</td>"
                 f"<td>{STATUS_ICON.get(t['status'], '')} {_e(t['status'])}</td><td>{_e(t.get('attempts'))}</td>"
                 f"<td><code>{_e((t.get('commit') or '')[:8])}</code></td><td>{_e(', '.join(t.get('tests_added') or []))}</td>"
                 f"<td>{_e(t.get('test_result') or '')}</td><td>{_e(t.get('steps') or '')}</td>"
                 f"<td>{_e(', '.join(t.get('models') or []))}</td></tr>")
    H.append("</table>")
    if r.get("messages"):
        H.append("<h2>Messages from people</h2><table><tr><th>Time</th><th>Message</th><th>Read as</th><th>What was done</th></tr>")
        for m in r["messages"]:
            H.append(f"<tr><td class=muted>{clock(m['at']) if m.get('at') else ''}</td><td>{_e(m['text'][:600])}</td>"
                     f"<td>{_e(m.get('read_as') or m.get('kind'))}</td><td>{_e(m.get('outcome'))}"
                     f"{'<br><span class=muted>Reply: ' + _e(m['reply'][:800]) + '</span>' if m.get('reply') else ''}</td></tr>")
        H.append("</table>")
    H.append(f"<h2>Requirements (v{_e(r['req_version'])})</h2><table><tr><th>ID</th><th>Requirement</th><th>Acceptance</th></tr>")
    for q in r["requirements"]:
        H.append(f"<tr><td>{_e(q['id'])}{' <span class=muted>' + _e(q.get('status')) + '</span>' if q.get('status') else ''}</td><td>{_e(q['text'])}</td>"
                 f"<td>{'<br>'.join(_e(a) for a in q.get('acceptance', []))}</td></tr>")
    H.append("</table>")
    if r["failures"]:
        H.append("<h2>Self-corrections</h2><table><tr><th>Time</th><th>Task</th><th>Attempt</th><th>Why it failed (fed back to the model)</th></tr>")
        for x in r["failures"][:40]:
            H.append(f"<tr><td>{clock(x['ts'])}</td><td>{_e(x['task'])}</td><td>{_e(x['attempt'])}</td><td>{_e(x['reason'])} "
                     f"<span class=muted>{_e(json.dumps(x.get('detail'))[:200] if x.get('detail') else '')}</span></td></tr>")
        H.append("</table>")
    u = r["usage"]
    H.append(f"<h2>Models and usage</h2><p>{u['calls']} calls · {u['ok']} ok · {u['failed']} failed/retried · {u['cached']} cache hits · "
             f"{u['prompt_tokens']:,} prompt + {u['completion_tokens']:,} completion tokens</p><table><tr><th>Model</th><th>ok</th><th>failed</th><th>tokens</th><th>avg latency</th></tr>")
    for m, v in u["by_model"].items():
        H.append(f"<tr><td><code>{_e(m)}</code></td><td>{v['ok']}</td><td>{v['failed']}</td><td>{v['tokens']:,}</td><td>{_e(v['avg_latency_s'])}s</td></tr>")
    H.append("</table>")
    H.append("<h2>Timeline</h2><table>")
    for e in r["timeline"][-200:]:
        H.append(f"<tr><td class=muted>{clock(e['ts'])}</td><td><code>{_e(e['kind'])}</code></td><td>{_e(', '.join(f'{k}={v}' for k, v in e['data'].items())[:220])}</td></tr>")
    H.append("</table>")
    blocked = [t for t in r["tasks"] if t["status"] == "blocked"]
    if blocked or r["assumptions"] or r["limitations"]:
        H.append("<h2>Honest gaps</h2><ul>")
        H += [f"<li>{_e(t['id'])} {_e(t['title'])}: {_e('; '.join(t.get('notes') or [])[:300])}</li>" for t in blocked]
        H += [f"<li>Assumption: {_e(a)}</li>" for a in r["assumptions"]]
        H += [f"<li>{_e(x)}</li>" for x in r["limitations"]]
        H.append("</ul>")
    i = r["integrity"]
    H.append(f"<h2>Integrity</h2><p>Event chain: <b class={'PASS' if i['chain_ok'] else 'FAIL'}>{'OK' if i['chain_ok'] else 'BROKEN'}</b> "
             f"({i['events']} events) · head <code>{_e(i['chain_head'])}</code><br>Config hash <code>{_e(i['config_hash'])}</code> · "
             f"endpoint allowlist: <code>{_e(', '.join(i['endpoint_allowlist'] or []))}</code> · models: <code>{_e(', '.join(i['models'] or []))}</code><br>"
             f"Supervisor restarts: {r['supervisor_restarts']} (automatic, not human)<br>Re-check everything offline: <code>sh factory-logs/verify.sh</code></p></main>")
    return "\n".join(H)


VERIFY_SH = r'''#!/bin/sh
# Proofline verify: recompute the event hash chain and re-run the test suite. No model, no network.
cd "$(dirname "$0")/.." || exit 1
python3 - <<'PY'
import hashlib, json, sys
prev = "0" * 64; n = 0
for i, line in enumerate(open("factory-logs/events.jsonl", encoding="utf-8"), 1):
    if not line.strip():
        continue
    try:
        rec = json.loads(line); h = rec.pop("hash")
    except (ValueError, KeyError):
        continue
    body = json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    if rec["prev"] != prev or hashlib.sha256((prev + body).encode()).hexdigest() != h:
        print(f"CHAIN BROKEN at line {i}"); sys.exit(1)
    prev = h; n += 1
m = json.load(open("factory-logs/manifest.json"))
for f, digest in m["files"].items():
    if hashlib.sha256(open(f, "rb").read()).hexdigest() != digest:
        print(f"MANIFEST MISMATCH: {f}"); sys.exit(1)
print(f"chain OK: {n} events, head {prev}")
print(f"manifest OK: {len(m['files'])} files; expected head {m['chain_head']}")
sys.exit(0 if prev == m["chain_head"] else 1)
PY
[ $? -eq 0 ] || exit 1
TEST_CMD="${TEST_CMD:-__TEST_CMD__}"
if [ "${SKIP_TESTS:-0}" = "1" ] || [ -z "$TEST_CMD" ]; then echo "tests: skipped"; exit 0; fi
echo "re-running tests: $TEST_CMD"
sh -c "$TEST_CMD"
'''


def write_pack(ctx_like, final: dict | None = None) -> dict:
    """Write everything into run_dir/pack and copy to <repo>/factory-logs/. Returns the report dict."""
    rd = Path(ctx_like.run_dir)
    out = Path(ctx_like.root) / "factory-logs"
    out.mkdir(exist_ok=True)
    shutil.copy2(rd / "events.jsonl", out / "events.jsonl")  # snapshot first, so report and chain agree
    r = build(ctx_like, final, out / "events.jsonl")
    write_json(rd / "report.json", r)
    (rd / "RUN_REPORT.md").write_text(render_md(r), encoding="utf-8")
    (rd / "RUN_REPORT.html").write_text(render_html(r), encoding="utf-8")
    names = ["llm_calls.jsonl", "report.json", "RUN_REPORT.md", "RUN_REPORT.html", "baseline.json"]
    for n in names:
        if (rd / n).exists():
            shutil.copy2(rd / n, out / n)
    if (rd / "spec").exists():
        shutil.copytree(rd / "spec", out / "spec", dirs_exist_ok=True)
    if (rd / "transcripts").exists():  # every prompt and reply: the agent logs the judges read
        shutil.copytree(rd / "transcripts", out / "transcripts", dirs_exist_ok=True)
    tc = (ctx_like.state.get("toolchain") or {}).get("test", "")
    vs = out / "verify.sh"
    vs.write_text(VERIFY_SH.replace("__TEST_CMD__", tc.replace('"', '\\"')), encoding="utf-8")
    vs.chmod(vs.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    files = {}
    for p in sorted(out.rglob("*")):
        if p.is_file() and p.name != "manifest.json":
            rel = str(p.relative_to(ctx_like.root))
            files[rel] = sha256_file(p)
    head = r["integrity"]["chain_head"]
    write_json(out / "manifest.json", {"chain_head": head, "start_sha": r["start_sha"], "final_sha": r["final_sha"],
                                       "config_hash": r["integrity"]["config_hash"], "files": files})
    return r


README_START = "<!-- proofline:feature:start -->"
README_END = "<!-- proofline:feature:end -->"


def render_factory_md(r: dict) -> str:
    """FACTORY.md for the target repo: how the factory works, how it checked itself, decisions, where it got stuck."""
    b, f = r["baseline"], r.get("final_tests") or {}
    u = r["usage"]
    L = ["# FACTORY.md", "",
         f"This change was built by **Proofline**, an automated software factory, with no human-written code. "
         f"Verdict **{r['verdict']}**: {r['tasks_done']}/{r['tasks_total']} tasks done, "
         f"{sum(1 for c in r['crs'] if c.get('status') == 'applied')} new stories applied, "
         f"{r['human_interventions']} human interventions, wall time {r['wall_time']}.", "",
         "## How the factory works", "",
         "A deterministic state machine owns the control flow; language models only fill checked slots.", "",
         "1. **Baseline**: install dependencies and run the existing test suite, twice if needed to spot flaky tests. "
         "Those results are the bar nothing may fall below.",
         "2. **Spec**: the problem statement becomes numbered requirements with acceptance criteria (schema-checked JSON).",
         "3. **Plan**: requirements become small tasks, each tied to files and to one requirement.",
         "4. **Build**, per task, test first: the model writes an acceptance test, which must FAIL on the old code; "
         "then the model edits the code until that test passes. Every edit goes through gates (below). "
         "A task gets up to three attempts with the failing output fed back.",
         "5. **New stories**: the factory watches the repository's GitHub issues during the run. A new issue is diffed "
         "against the current requirements (added / modified / removed), affected tasks are marked stale, and new tasks are planned.",
         "6. **Checkpoints**: after verified tasks the full suite runs; green means tag + push, red means roll back to the last green commit.",
         "7. **Final gate**: full suite against the baseline, one repair round, otherwise roll back to the last green checkpoint. "
         "A separate watchdog process enforces the deadline and restarts a hung run.", "",
         "## How it tested its own work", "",
         "- The agent that writes the code is not the one that judges it: every change is accepted only by gates the model cannot talk its way past:",
         "  syntax check, an anti-cheat guard (no deleted/skipped tests, no edits to the acceptance test while implementing), "
         "the task's acceptance test, and the full suite compared with the baseline (no new failures).",
         "- A test that passes on the old code is rejected as not testing anything. A test the model rewrites must still fail on the old code.",
         f"- Baseline: {b.get('passed')} passed, {b.get('failed')} failed (`{b.get('cmd')}`).",
         f"- Final: {f.get('passed')} passed, {f.get('failed')} failed; new failures vs baseline: {len(r['regressions'])}." if f
         else "- Final: the final suite did not run."]
    br = r.get("browser")
    if br:
        L.append(f"- Browser: started the app and clicked through {br.get('pages')} page(s) at {br.get('url')} in headless Chromium, "
                 f"with screenshots in `factory-logs/browser/`: "
                 + ("no console errors, crashes or failed requests." if br.get("ok") else
                    (br.get("skipped") or "; ".join(br.get("problems") or [])[:400])))
    L.append("")
    L += ["## Decisions it made, and why", ""]
    dec = []
    if r.get("questions"):
        dec.append("- It asked a person to confirm its assumptions: "
                   + (f"the answer was \"{r['answers'][-1]}\"." if r.get("answers") else "no answer came, so it kept them on purpose."))
    dec += [f"- Assumption (the brief did not say): {a}" for a in r["assumptions"]]
    for c in r["crs"]:
        if c.get("summary"):
            dec.append(f"- New story {c['id']} ({c.get('source')}): {c['summary']}")
    for t in r["tasks"]:
        for n in t.get("notes") or []:
            if "revised" in n or "contradict" in n:
                dec.append(f"- {t['id']}: {n}")
    L += dec or ["- No open questions: the brief was specific enough."]
    L += ["", "## Where it got stuck, and what the human did", ""]
    stuck = [f"- {t['id']} {t['title']}: {t['status']}. {'; '.join(t.get('notes') or [])[:300]}"
             for t in r["tasks"] if t["status"] in ("blocked", "failed")]
    stuck += [f"- {x}" for x in r["limitations"]]
    L += stuck or ["- Nothing blocked."]
    L += [f"- Automatic restarts by the supervisor: {r['supervisor_restarts']}.",
          f"- Human interventions: {r['human_interventions']} (each one is logged as an event in `factory-logs/events.jsonl`)."]
    L += _messages_md(r)
    L += ["", "## Cost", "",
          f"{u['calls']} model calls, {u['prompt_tokens']} input + {u['completion_tokens']} output tokens:"]
    L += [f"- `{m}`: {v['ok']} ok, {v['failed']} failed, {v['tokens']} tokens" for m, v in u["by_model"].items()]
    L += ["", "## Trail", "",
          "`factory-logs/` holds everything: `RUN_REPORT.md`/`.html`, the hash-chained `events.jsonl`, `llm_calls.jsonl`, "
          "every prompt and reply under `transcripts/`, and the spec/requirement history under `spec/`. "
          "`sh factory-logs/verify.sh` re-checks the event chain and re-runs the tests.", ""]
    return "\n".join(L)


def render_readme_section(r: dict) -> str:
    live = [q for q in r["requirements"] if q.get("status") != "removed"]
    L = [README_START, "## What was added (by the factory)", ""]
    L += [f"- **{q['id']}** {q['text']}" for q in live]
    tc = (r.get("toolchain") or {})
    if tc.get("test"):
        L += ["", f"Run the tests: `{tc['test']}`"]
    L += ["", "How it was built and checked: see [FACTORY.md](FACTORY.md) and `factory-logs/`.", README_END]
    return "\n".join(L)


def write_handover(root, r: dict):
    """Write FACTORY.md and the README section (replaced in place on re-runs)."""
    root = Path(root)
    (root / "FACTORY.md").write_text(render_factory_md(r), encoding="utf-8")
    readme = next((root / p for p in ("README.md", "readme.md", "Readme.md") if (root / p).exists()), root / "README.md")
    old = readme.read_text(encoding="utf-8") if readme.exists() else ""
    sec = render_readme_section(r)
    if README_START in old and README_END in old:
        new = old.split(README_START)[0] + sec + old.split(README_END, 1)[1]
    else:
        new = old.rstrip() + ("\n\n" if old.strip() else "") + sec + "\n"
    readme.write_text(new, encoding="utf-8")
