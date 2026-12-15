"""proofline <command> [factory.yaml]
  init      write a starter factory.yaml
  doctor    preflight checks (exit 1 on a critical failure)
  probe     test every configured model: reachability, latency, JSON and edit-format obedience
  run       run or resume the factory (normally started by run.sh)
  watchdog  the separate watchdog process (started by run.sh)
  finalize  force the report from the last green checkpoint
  report    re-render the report from the run state
  verify    verify the event chain and manifest in the repo's factory-logs/
  status    one-screen status of the current run
  answer    answer the factory's question (logged as a human intervention)
  browse    start the app and click through it in a browser, with screenshots
  note      append an event (used by run.sh for supervisor restarts)
  is-done   exit 0 if the run is finished or finalizing
"""
from __future__ import annotations

import argparse
import json
import re
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from . import config as config_mod
from .util import clock, read_json

EXAMPLE = Path(__file__).parent.parent / "factory.example.yaml"


def _cfg(path):
    try:
        return config_mod.load(path)
    except (config_mod.ConfigError, FileNotFoundError) as e:
        sys.exit(f"config error: {e}")


def cmd_init(a):
    dst = Path(a.config)
    if dst.exists():
        sys.exit(f"{dst} already exists")
    shutil.copy(EXAMPLE, dst)
    print(f"wrote {dst}; edit run.repo, run.brief and models, then: proofline doctor {dst}")


def _check(ok, label, detail="", critical=True):
    mark = "OK  " if ok else ("FAIL" if critical else "WARN")
    print(f"[{mark}] {label}{(': ' + detail) if detail else ''}")
    return ok or not critical


def cmd_doctor(a):
    cfg = _cfg(a.config)
    ok = True
    r, ex = cfg["run"], cfg["exec"]
    repo = Path(r["repo"])
    ok &= _check(sys.version_info >= (3, 11), "python >= 3.11", sys.version.split()[0])
    ok &= _check(shutil.which("git") is not None, "git installed")
    ok &= _check((repo / ".git").exists(), "repo is a git checkout", str(repo))
    if (repo / ".git").exists():
        dirty = subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout.strip()
        _check(not dirty, "repo working tree clean", "dirty files will be part of the first commit" if dirty else "", critical=False)
    if r.get("hard_stop"):  # a run started after its freeze can only do harm (it reports "working" to the board)
        from .config import hard_stop_ts, ConfigError
        try:
            hs = hard_stop_ts(cfg, time.time())
            ok &= _check(True, f"freeze time ahead: {time.strftime('%I:%M %p', time.localtime(hs))}")
        except ConfigError as e:
            ok &= _check(False, "freeze time ahead", str(e))
    brief = r.get("brief")
    ok &= _check(bool(brief and Path(brief).exists() and Path(brief).read_text().strip()), "brief file present",
                 brief or "run.brief not set")
    rd = Path(r["run_dir"])
    rd.mkdir(parents=True, exist_ok=True)
    ok &= _check(os.access(rd, os.W_OK), "run dir writable", str(rd))
    st = read_json(rd / "state.json")
    _check(not st, "no previous run state", f"phase={st.get('phase')} (use --fresh to start over)" if st else "", critical=False)
    free = shutil.disk_usage(str(rd)).free / 1e9
    ok &= _check(free > 5, "disk free > 5 GB", f"{free:.0f} GB")
    if sys.platform == "darwin":
        _check(shutil.which("caffeinate") is not None, "caffeinate available (keeps the Mac awake)", critical=False)
    if ex["mode"] == "docker":
        env = dict(os.environ, DOCKER_CONTEXT=ex.get("docker_context") or "desktop-linux")
        try:
            p = subprocess.run(["docker", "info", "--format", "{{.Name}}"], capture_output=True, text=True, timeout=20, env=env)
            ok &= _check(p.returncode == 0, f"docker reachable on context {env['DOCKER_CONTEXT']}", p.stdout.strip() or p.stderr.strip()[:200])
        except Exception as e:
            ok &= _check(False, "docker reachable", str(e))
        ok &= _check(bool(ex.get("image")), "exec.image set for docker mode", ex.get("image") or "")
    else:
        try:  # the repo's own docker compose (e.g. its database) must reach a local daemon
            p = subprocess.run(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
                               capture_output=True, text=True, timeout=10)
            host = p.stdout.strip()
            if host.startswith(("ssh://", "tcp://")):
                _check(False, f"docker context points at a remote host ({host.split('@')[-1]})",
                       "set DOCKER_CONTEXT to a local context if the repo starts containers", critical=False)
        except Exception:
            pass
    if (repo / ".git").exists():
        from .toolchain import detect, have
        tc = detect(repo, ex)
        print(f"       toolchain: lang={tc['lang']} framework={tc['framework']}")
        print(f"       install: {tc['install'] or '-'}\n       test: {tc['test'] or '-'}")
        need = {"python": "uv", "node": "npm", "go": "go"}.get(tc["lang"])
        if tc["lang"] == "java":
            need = "mvn" if tc["framework"] == "maven" else None
        if need and ex["mode"] == "host":
            ok &= _check(have(need), f"{need} installed for {tc['lang']}")
    from .llm import _ssl_ctx
    for e in cfg["models"]["endpoints"]:
        url = e["base_url"].rstrip("/") + "/models"
        headers = dict(e.get("headers") or {})
        from .llm import endpoint_key
        key = endpoint_key(e)
        if e.get("api_key_env") or e.get("api_key_file"):
            src = " or ".join(x for x in (f"env {e.get('api_key_env')}" if e.get("api_key_env") else "",
                                          e.get("api_key_file") or "") if x)
            _check(bool(key), f"key for endpoint {e['name']} ({src})",
                   "missing: this endpoint is skipped in the fallback chain" if not key else "", critical=False)
        if key:
            headers["Authorization"] = "Bearer " + key
        elif e.get("api_key_env") or e.get("api_key_file"):
            continue  # optional endpoint without a key: skipped, not a failure
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "proofline-factory/1.0", **headers})
            kw = {"context": _ssl_ctx()} if url.startswith("https") else {}
            with urllib.request.urlopen(req, timeout=15, **kw) as resp:
                data = json.loads(resp.read().decode())
            ids = [m.get("id") for m in data.get("data", [])][:12]
            ok &= _check(True, f"endpoint {e['name']} reachable", ", ".join(map(str, ids)))
        except Exception as ex_:
            if e.get("start_cmd"):  # a local server started only when the chain falls back to it
                _check(True, f"endpoint {e['name']} not running: started on demand", e["start_cmd"].split()[0], critical=False)
                continue
            ok &= _check(False, f"endpoint {e['name']} reachable", f"{url}: {ex_}")
    if r.get("push") and (repo / ".git").exists():
        p = subprocess.run(["git", "ls-remote", "--heads", r["remote"]], cwd=repo, capture_output=True, text=True, timeout=30)
        ok &= _check(p.returncode == 0, f"can reach git remote '{r['remote']}' for push", p.stderr.strip()[:200])
        u = subprocess.run(["git", "remote", "get-url", r["remote"]], cwd=repo, capture_output=True, text=True).stdout.strip()
        m = re.search(r"github\.com[:/]([^/]+/[^/.\s]+?)(?:\.git)?$", u)
        if m and have("gh"):  # reading is not pushing: ask GitHub what this login may actually do
            q = subprocess.run(["gh", "repo", "view", m.group(1), "--json", "viewerPermission", "-q", ".viewerPermission"],
                               cwd=repo, capture_output=True, text=True, timeout=30)
            perm = q.stdout.strip()
            if perm:
                ok &= _check(perm in ("WRITE", "MAINTAIN", "ADMIN"), f"push permission on {m.group(1)}: {perm}",
                             "" if perm in ("WRITE", "MAINTAIN", "ADMIN") else "the factory cannot push to main: ask for write access or a token")
    print("doctor:", "READY" if ok else "NOT READY")
    return 0 if ok else 1


PROBE_EDIT_SRC = "def greet(name):\n    return 'Hello ' + name\n\n\ndef add(a, b):\n    return a - b\n"


def _probe_agent_loop(llm) -> bool:
    """Two turns of the action protocol: a valid read of calc.py, then (given the file) one exact edit that applies."""
    from .agent_tools import apply_edit_text, parse_action
    from .protocol import ParseError
    head = ("ACTION PROBE. Fix the bug: add(a, b) in calc.py must return the sum. Reply with exactly ONE JSON object per turn. "
            'Actions: {"action": "read", "path": "calc.py"} and '
            '{"action": "edit", "path": "calc.py", "old": "exact existing text", "new": "replacement"}. '
            "Start by reading calc.py.")
    msgs = [{"role": "user", "content": head}]
    try:
        rep = llm.chat("edit", msgs, max_tokens=300)
        act = parse_action(rep.text)
        if act.name != "read" or str(act.args.get("path")) != "calc.py":
            return False
        msgs += [{"role": "assistant", "content": rep.text},
                 {"role": "user", "content": "[read calc.py 1-6 of 6]\n" + PROBE_EDIT_SRC + "\nNow make the fix with one edit action."}]
        act = parse_action(llm.chat("edit", msgs, max_tokens=300).text)
    except (ParseError, ValueError):
        return False
    if act.name != "edit" or str(act.args.get("path")) != "calc.py":
        return False
    out, _ = apply_edit_text(PROBE_EDIT_SRC, act.args.get("old"), act.args.get("new"), "calc.py")
    return out is not None and "a + b" in out


def cmd_probe(a):
    cfg = _cfg(a.config)
    from .llm import LLM, LLMError
    from .protocol import apply_edits, extract_json, parse_edits
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="proofline-probe-"))
    refs = sorted({m for refs in cfg["models"]["roles"].values() for m in refs})
    rows = []
    for ref in refs:
        one = dict(cfg)
        one["models"] = dict(cfg["models"], roles={"plan": [ref], "edit": [ref]})
        llm = LLM(one, tmp / ref.replace("/", "_"))
        row = {"model": ref}
        try:
            t0 = time.time()
            rep = llm.chat("plan", [{"role": "user", "content": 'Reply with ONLY this JSON: {"ok": true, "n": 3}'}], max_tokens=300)
            row["latency_s"] = round(time.time() - t0, 1)
            row["emits_reasoning"] = llm.last_had_reasoning
            if row["emits_reasoning"]:
                row["hint"] = "reasoning model: set no_think: true (Qwen3) or extra_body to disable thinking, and raise max_tokens"
            try:
                row["json"] = extract_json(rep.text).get("n") == 3
            except Exception:
                row["json"] = False
            for mode, instr in (("search_replace", "Use a SEARCH/REPLACE block."), ("whole_file", "Rewrite the whole file with a FILE: block.")):
                (tmp / "calc.py").write_text(PROBE_EDIT_SRC)
                from .spec import prompt
                user = (f"Fix the bug: add(a, b) must return the sum. {instr}\n\nFILE CONTENT:\n### calc.py\n```\n{PROBE_EDIT_SRC}```\n\n"
                        + prompt("edit_format"))
                rep = llm.chat("edit", [{"role": "user", "content": user}], max_tokens=800)
                applied, errs = apply_edits(tmp, parse_edits(rep.text))
                txt = (tmp / "calc.py").read_text()
                row[mode] = bool(applied) and "a + b" in txt and "Hello" in txt
            try:
                row["agent_loop"] = _probe_agent_loop(llm)
            except LLMError as e:
                row["agent_loop"], row["agent_loop_error"] = False, str(e)[:200]
        except LLMError as e:
            row["error"] = str(e)[:200]
        rows.append(row)
        print(json.dumps(row))
    bad = [r["model"] for r in rows if r.get("agent_loop") is False]
    if bad:
        print("\nnot for the agent loop: " + ", ".join(bad))
    print("\nUse the models with json=true and the best edit mode first in models.roles.")
    return 0


def cmd_run(a):
    cfg = _cfg(a.config)
    if a.fresh:
        rd = Path(cfg["run"]["run_dir"])
        if rd.exists():
            dst = rd.with_name(rd.name + time.strftime("-old-%Y%m%d-%H%M%S"))
            rd.rename(dst)
            print(f"previous run state moved to {dst}")
    from .orchestrator import run
    return run(cfg)


def cmd_watchdog(a):
    from .watchdog import main
    return main(_cfg(a.config))


def cmd_finalize(a):
    from .orchestrator import finalize
    return finalize(_cfg(a.config), "manual")


def cmd_report(a):
    cfg = _cfg(a.config)
    from .orchestrator import Ctx
    from .report import write_pack
    ctx = Ctx(cfg)
    r = write_pack(ctx, ctx.state.get("final"))
    print(f"verdict {r['verdict']}; {ctx.root / 'factory-logs' / 'RUN_REPORT.html'}")


def cmd_verify(a):
    target = Path(a.config)
    repo = Path(_cfg(target)["run"]["repo"]) if target.suffix in (".yaml", ".yml") else target
    vs = repo / "factory-logs" / "verify.sh"
    if not vs.exists():
        sys.exit(f"{vs} not found")
    return subprocess.call(["sh", str(vs)], env=dict(os.environ, SKIP_TESTS="1" if a.no_tests else "0"))


def cmd_status(a):
    cfg = _cfg(a.config)
    rd = Path(cfg["run"]["run_dir"])
    st = read_json(rd / "state.json", {}) or {}
    hb = read_json(rd / "heartbeat.json", {}) or {}
    if not st:
        print("no run yet")
        return 0
    print(f"phase {st.get('phase')} · hard stop {clock(st['hard_stop'])} · last green {st.get('last_green_tag')} · "
          f"heartbeat {int(time.time() - hb.get('ts', 0))}s ago ({hb.get('note', '')})")
    for t in st.get("tasks", []):
        print(f"  {t['id']} {t['status']:<17} {','.join(t['req_ids']):<8} {t['title'][:70]}")
    for c in st.get("crs", []):
        print(f"  {c['id']} {c.get('status')} from {c.get('source')} at {clock(c['arrived_at'])}")
    return 0


def cmd_standby(a):
    """Keep the scoreboard tile alive before the run; exits by itself once the run reports."""
    cfg = _cfg(a.config)
    from . import floor
    if not floor.enabled(cfg):
        print("scoreboard off: set report.floor.url and the token")
        return 1
    print("standby heartbeats every", int(floor._cfg(cfg).get("interval_s") or 60), "s until the run reports", flush=True)
    n = floor.standby(cfg, " ".join(a.message) or "Factory online, waiting for the problem statement")
    print(f"standby: handed over to the run after {n} heartbeats")
    return 0


def cmd_note(a):
    cfg = _cfg(a.config)
    from .evidence import Evidence
    kv = dict(x.split("=", 1) for x in a.kv if "=" in x)
    Evidence(cfg["run"]["run_dir"], quiet=True).emit(a.kind, **kv)
    return 0


def cmd_answer(a):
    """A person answers the factory's question; logged as a human intervention."""
    cfg = _cfg(a.config)
    from .evidence import Evidence
    from .orchestrator import answer_path
    text = " ".join(a.text).strip()
    if not text:
        print("give the answer text")
        return 2
    Evidence(cfg["run"]["run_dir"], quiet=True).emit("human.answer", text=text[:2000])
    answer_path(cfg).write_text(text, encoding="utf-8")
    print("answer recorded")
    return 0


def cmd_browse(a):
    cfg = _cfg(a.config)
    from .browser import check
    out = Path(cfg["run"]["run_dir"]) / "browser"
    r = check(cfg, cfg["run"]["repo"], out)
    print(f"browser check: {'OK' if r['ok'] else 'PROBLEMS'} · {len(r['pages'])} page(s) · screenshots in {out}")
    for p in r["pages"]:
        print(f"  {p.get('status')} {p['url']} '{p.get('title', '')}' {'; '.join(p['errors'])[:200]}")
    for x in ([r["skipped"]] if r["skipped"] else []) + [x for x in r["problems"] if "navigation" not in x][:5]:
        print(f"  ! {x}")
    return 0 if r["ok"] else 1


def cmd_ui(a):
    from . import ui
    ui.serve(_cfg(a.config), host=a.host, port=a.port)
    return 0


def cmd_is_done(a):
    cfg = _cfg(a.config)
    from .orchestrator import finalizing_flag
    st = read_json(Path(cfg["run"]["run_dir"]) / "state.json", {}) or {}
    return 0 if st.get("phase") == "done" or finalizing_flag(cfg).exists() else 1


def main(argv=None):
    ap = argparse.ArgumentParser(prog="proofline", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("init", "doctor", "probe", "run", "watchdog", "finalize", "report", "verify", "status", "is-done"):
        p = sub.add_parser(name)
        p.add_argument("config", nargs="?", default="factory.yaml")
        if name == "run":
            p.add_argument("--fresh", action="store_true", help="move old run state aside and start over")
        if name == "verify":
            p.add_argument("--no-tests", action="store_true")
    p = sub.add_parser("answer")
    p.add_argument("config")
    p.add_argument("text", nargs="+")
    p = sub.add_parser("browse")
    p.add_argument("config", nargs="?", default="factory.yaml")
    p = sub.add_parser("ui", help="live factory floor in the browser (read-only)")
    p.add_argument("config", nargs="?", default="factory.yaml")
    p.add_argument("--host", default="127.0.0.1", help="default 127.0.0.1; only change it on purpose")
    p.add_argument("--port", type=int, default=8790)
    p = sub.add_parser("standby")
    p.add_argument("config", nargs="?", default="factory.yaml")
    p.add_argument("message", nargs="*")
    p = sub.add_parser("note")
    p.add_argument("config")
    p.add_argument("kind")
    p.add_argument("kv", nargs="*")
    a = ap.parse_args(argv)
    fn = {"init": cmd_init, "doctor": cmd_doctor, "probe": cmd_probe, "run": cmd_run, "watchdog": cmd_watchdog,
          "finalize": cmd_finalize, "report": cmd_report, "verify": cmd_verify, "status": cmd_status,
          "note": cmd_note, "is-done": cmd_is_done, "answer": cmd_answer, "browse": cmd_browse, "ui": cmd_ui,
          "standby": cmd_standby}[a.cmd]
    sys.exit(fn(a) or 0)


if __name__ == "__main__":
    main()
