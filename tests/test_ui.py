"""The factory UI: live progress while a reply streams, the snapshot, and the read-only server."""
import json
import os
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from proofline.llm import LLM


def slow_stream_server(chunks, gap):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for c in chunks:
                self.wfile.write(b"data: " + json.dumps({"choices": [{"delta": {"content": c}}]}).encode() + b"\n\n")
                self.wfile.flush()
                time.sleep(gap)
            self.wfile.write(b"data: [DONE]\n\n")
    s = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


def test_live_json_written_and_cleared(tmp_path):
    srv = slow_stream_server(["abcd" * 10, "efgh" * 10, "ijkl" * 10, "mnop" * 10], 0.6)
    cfg = {"models": {"endpoints": [{"name": "event", "base_url": f"http://127.0.0.1:{srv.server_port}/v1",
                                     "api_key": "llm_SECRET123"}],
                      "roles": {"edit": ["event/qwen3-coder-next"]}, "max_concurrency": 1, "retries": 1,
                      "timeout_s": 5, "temperature": 0.1, "max_tokens": 50, "context_tokens": 8000}}
    llm = LLM(cfg, tmp_path)
    seen, stop = [], threading.Event()

    def watch():
        while not stop.is_set():
            p = tmp_path / "live.json"
            if p.exists():
                try:
                    seen.append(p.read_text())
                except OSError:
                    pass
            time.sleep(0.05)
    w = threading.Thread(target=watch)
    w.start()
    r = llm.chat("edit", [{"role": "user", "content": "hi"}], tag="T2-edit1")
    stop.set()
    w.join()
    srv.shutdown()
    assert r.text.startswith("abcd")
    assert seen, "live.json must exist while the reply streams"
    last = json.loads(seen[-1])
    assert last["tag"] == "T2-edit1" and last["model"] == "event/qwen3-coder-next"
    assert last["chars"] > 0 and last["est_tokens"] == last["chars"] // 4
    assert last["tail"] and last["tail"] in "abcd" * 10 + "efgh" * 10 + "ijkl" * 10 + "mnop" * 10 and len(last["tail"]) <= 400
    calls = [json.loads(x) for x in (tmp_path / "llm_calls.jsonl").read_text().splitlines()]
    assert calls[-1]["transcript"] == "0001-T2-edit1.json" and (tmp_path / "transcripts" / "0001-T2-edit1.json").exists()
    assert all("SECRET" not in s and "Authorization" not in s for s in seen)
    assert not (tmp_path / "live.json").exists(), "live.json must be removed when the call ends"


# ---------- snapshot ----------
from proofline import ui  # noqa: E402


def _cfg(rd):
    return {"run": {"run_dir": str(rd)}}


def _jsonl(path, rows):
    with open(path, "a") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def test_snapshot_empty_run_dir(tmp_path):
    snap = ui.Snapshotter(_cfg(tmp_path / "nothing-yet")).build()
    assert snap["phase"] == "idle"
    assert snap["totals"]["calls"] == 0 and snap["live"] is None
    assert {w["id"] for w in snap["workers"]} == {"spec", "planner", "test_writer", "coder", "inspector",
                                                  "browser", "dispatcher", "supervisor", "reporter"}
    assert all(w["status"] == "idle" for w in snap["workers"])
    json.dumps(snap)


def _run(tmp_path, live_tag="T2-edit1", live_age=0.0):
    now = time.time()
    (tmp_path / "state.json").write_text(json.dumps({
        "phase": "tasks", "hard_stop": now + 3600, "last_green_tag": "proofline/cp-1",
        "last_green_tests": {"passed": 41, "failed": 3},
        "tasks": [{"id": "T1", "title": "Add model", "status": "passed", "attempts": 1, "req_ids": ["R1"]},
                  {"id": "T2", "title": "Add <b>route</b>", "status": "running", "attempts": 2, "req_ids": ["R2"]}],
        "crs": [{"id": "CR1", "status": "green", "source": "gh#4", "arrived_at": now - 100}]}))
    _jsonl(tmp_path / "events.jsonl", [
        {"seq": 1, "ts": now - 50, "kind": "task.start", "data": {"task": "T2", "title": "Add route"}},
        {"seq": 2, "ts": now - 20, "kind": "task.attempt_failed", "data": {"task": "T2", "attempt": 1, "reason": "acceptance test red"}},
        {"seq": 3, "ts": now - 10, "kind": "llm.rate_limited", "data": {"model": "or/nemotron", "cool_s": 3600}}])
    _jsonl(tmp_path / "llm_calls.jsonl", [
        {"model": "event/qwen3-coder-next", "tag": "T1-test1", "ok": True, "cached": False, "latency": 10.0, "prompt_tokens": 1000, "completion_tokens": 200},
        {"model": "event/qwen3-coder-next", "tag": "T1-edit1", "ok": True, "cached": False, "latency": 30.0, "prompt_tokens": 2000, "completion_tokens": 400},
        {"model": "or/nemotron", "tag": "T2-edit1", "ok": False, "error": "429"},
        {"model": "event/qwen3-coder-next", "tag": "T0", "ok": True, "cached": True, "prompt_tokens": 0, "completion_tokens": 0}])
    if live_tag:
        (tmp_path / "live.json").write_text(json.dumps({"tag": live_tag, "model": "event/qwen3-coder-next",
                                                        "started": now - 5 - live_age, "chars": 800,
                                                        "est_tokens": 200, "ts": now - live_age}))
    return _cfg(tmp_path)


def test_snapshot_counts(tmp_path):
    snap = ui.Snapshotter(_run(tmp_path)).build()
    t = snap["totals"]
    assert (t["calls"], t["ok"], t["failed"], t["cached"]) == (4, 2, 1, 1)
    assert (t["in_tokens"], t["out_tokens"], t["live_tokens"]) == (3000, 600, 200)
    q = next(m for m in snap["models"] if m["model"] == "event/qwen3-coder-next")
    assert (q["calls"], q["in_tokens"], q["out_tokens"], q["avg_latency"]) == (2, 3000, 600, 20.0)
    assert next(m for m in snap["models"] if m["model"] == "or/nemotron")["state"] == "rate_limited"
    w = {x["id"]: x for x in snap["workers"]}
    assert w["coder"]["status"] == "working" and "T2" in w["coder"]["doing"]
    assert w["test_writer"]["status"] == "idle"
    assert w["dispatcher"]["calls"] == 0
    assert w["coder"]["tokens"] == 2400 and w["test_writer"]["tokens"] == 1200
    assert snap["tests"] == {"passed": 41, "failed": 3} and snap["last_green"] == "proofline/cp-1"
    assert [x["id"] for x in snap["tasks"]] == ["T1", "T2"] and snap["tasks"][1]["title"] == "Add <b>route</b>"
    assert snap["feed"][0]["kind"] == "llm.rate_limited" and snap["feed"][0]["text"]
    assert 3500 < snap["seconds_left"] <= 3600


def test_live_tag_maps_to_test_writer(tmp_path):
    w = {x["id"]: x for x in ui.Snapshotter(_run(tmp_path, live_tag="T2-test1")).build()["workers"]}
    assert w["test_writer"]["status"] == "working" and w["coder"]["status"] != "working"


def test_stale_live_ignored(tmp_path):
    snap = ui.Snapshotter(_run(tmp_path, live_age=60)).build()
    assert snap["live"] is None and snap["totals"]["live_tokens"] == 0


def test_incremental_calls(tmp_path):
    s = ui.Snapshotter(_run(tmp_path, live_tag=None))
    assert s.build()["totals"]["calls"] == 4
    _jsonl(tmp_path / "llm_calls.jsonl", [{"model": "event/qwen3-coder-next", "tag": "T2-edit2", "ok": True,
                                           "cached": False, "latency": 5.0, "prompt_tokens": 10, "completion_tokens": 5}])
    with open(tmp_path / "llm_calls.jsonl", "a") as f:
        f.write('{"model": "event/q", "tag": "torn')  # a line still being written
    t = s.build()["totals"]
    assert t["calls"] == 5 and t["in_tokens"] == 3010


# ---------- server ----------
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402


def test_server_routes(tmp_path):
    (tmp_path / "factory.yaml").write_text("secret: llm_SECRET123\n")
    srv = ui.make_server(_run(tmp_path), host="127.0.0.1", port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        with urllib.request.urlopen(base + "/") as r:
            assert r.status == 200 and "text/html" in r.headers["Content-Type"]
            assert b"Proofline" in r.read()
        with urllib.request.urlopen(base + "/api/snapshot") as r:
            assert r.headers["Cache-Control"] == "no-store"
            assert json.loads(r.read())["phase"] == "tasks"
        for bad in ("/../factory.yaml", "/factory.yaml", "/state.json", "/x"):
            try:
                urllib.request.urlopen(base + bad)
                raise AssertionError(bad + " must be 404")
            except urllib.error.HTTPError as e:
                assert e.code == 404
    finally:
        srv.shutdown()


def test_cli_ui_defaults_to_localhost():
    from proofline import cli
    import argparse
    seen = {}
    real = ui.serve
    ui.serve = lambda cfg, host, port: seen.update(host=host, port=port)
    try:
        cli.cmd_ui(argparse.Namespace(config="factory.example.yaml", host="127.0.0.1", port=8790))
    finally:
        ui.serve = real
    assert seen == {"host": "127.0.0.1", "port": 8790}


def test_fresh_run_resets_counts(tmp_path):
    s = ui.Snapshotter(_run(tmp_path, live_tag=None))
    assert s.build()["totals"]["calls"] == 4
    (tmp_path / "llm_calls.jsonl").unlink()   # `proofline run --fresh`: the old run dir is moved aside
    (tmp_path / "events.jsonl").unlink()
    _jsonl(tmp_path / "llm_calls.jsonl", [{"model": "event/q", "tag": "spec", "ok": True, "cached": False,
                                           "latency": 2.0, "prompt_tokens": 7, "completion_tokens": 3}])
    snap = s.build()
    assert snap["totals"]["calls"] == 1 and snap["totals"]["in_tokens"] == 7
    assert snap["feed"] == [] and all(m["state"] != "rate_limited" for m in snap["models"])


def test_story_shipped_flag_from_green_at(tmp_path):
    cfg = _run(tmp_path, live_tag=None)
    st = json.loads((tmp_path / "state.json").read_text())
    st["crs"] = [{"id": "CR1", "status": "applied", "source": "gh#4", "green_at": time.time()},
                 {"id": "CR2", "status": "applying", "source": "gh#5"}]
    (tmp_path / "state.json").write_text(json.dumps(st))
    crs = ui.Snapshotter(cfg).build()["crs"]
    assert [c["green"] for c in crs] == [True, False]


# ---------- control room ----------
import shutil  # noqa: E402
from pathlib import Path  # noqa: E402

import yaml  # noqa: E402

from proofline import config as config_mod  # noqa: E402

EXAMPLE = Path(__file__).resolve().parent.parent / "factory.example.yaml"


def test_set_yaml_values_keeps_the_rest():
    text = EXAMPLE.read_text()
    out = ui.set_yaml_values(text, {("run", "hard_stop"): "15:45", ("cr", "gh_repo"): "acme/library",
                                    ("report", "floor", "url"): "http://10.0.0.5:8787/v1/events"})
    d = yaml.safe_load(out)
    assert d["run"]["hard_stop"] == "15:45" and d["cr"]["gh_repo"] == "acme/library"
    assert d["report"]["floor"]["url"] == "http://10.0.0.5:8787/v1/events"
    assert d["models"] == yaml.safe_load(text)["models"] and d["browser"]["url"] == yaml.safe_load(text)["browser"]["url"]
    assert "# Any OpenAI-compatible endpoint works" in out and len(out.splitlines()) == len(text.splitlines())


def _control_env(tmp_path):
    cfgp = tmp_path / "factory.yaml"
    text = EXAMPLE.read_text().replace("repo: ../target", "repo: ./target").replace("inbox: ~/proofline-inbox", "inbox: ./inbox")
    import datetime as _dt
    import re as _re
    later = (_dt.datetime.now() + _dt.timedelta(hours=1)).strftime("%H:%M")  # never a freeze in the past
    text = _re.sub(r'(hard_stop:\s*)"?\d{1,2}:\d{2}"?', lambda m: m.group(1) + f'"{later}"', text, count=1)
    cfgp.write_text(text.replace("  # author_name", "  run_dir: ./run\n  # author_name", 1))
    cfg = config_mod.load(cfgp)
    srv = ui.make_server(cfg, host="127.0.0.1", port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return cfg, srv, f"http://127.0.0.1:{srv.server_port}"


def _post(base, path, body, headers=None):
    h = {"Content-Type": "application/json", "X-Proofline": "1"} if headers is None else headers
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(), headers=h, method="POST")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_post_needs_page_header_and_local_host(tmp_path):
    cfg, srv, base = _control_env(tmp_path)
    try:
        assert _post(base, "/api/story", {"text": "x"}, headers={"Content-Type": "application/json"})[0] == 403
        assert _post(base, "/api/story", {"text": "x"}, headers={"Content-Type": "application/json", "X-Proofline": "1",
                                                                  "Host": "evil.example:80"})[0] == 403
        assert not (tmp_path / "inbox").exists()
    finally:
        srv.shutdown()


def test_setup_writes_brief_and_config(tmp_path):
    cfg, srv, base = _control_env(tmp_path)
    try:
        code, res = _post(base, "/api/setup", {"brief": "Build the loan tracker.\n- R1 ...", "gh_repo": "acme/library",
                                              "hard_stop": "15:45", "floor_url": "http://10.0.0.5:8787/v1/events"})
        assert code == 200, res
        assert (tmp_path / "BRIEF.md").read_text().startswith("Build the loan tracker.")
        d = yaml.safe_load((tmp_path / "factory.yaml").read_text())
        assert (d["cr"]["gh_repo"], d["run"]["hard_stop"]) == ("acme/library", "15:45")
        with urllib.request.urlopen(base + "/api/snapshot") as r:
            setup = json.loads(r.read())["control"]["setup"]
        assert setup["gh_repo"] == "acme/library" and setup["brief_chars"] > 10 and setup["cloned"] is False
        assert _post(base, "/api/setup", {"gh_repo": "bad repo; rm -rf /"})[0] == 400
    finally:
        srv.shutdown()


def test_answer_and_story(tmp_path):
    cfg, srv, base = _control_env(tmp_path)
    srv.control.is_running = lambda: True
    try:
        assert _post(base, "/api/answer", {"text": "Yes, CSV export is per loan."})[0] == 200
        assert (tmp_path / "run" / "ANSWER.txt").read_text() == "Yes, CSV export is per loan."
        kinds = [json.loads(x)["kind"] for x in (tmp_path / "run" / "events.jsonl").read_text().splitlines()]
        assert "human.answer" in kinds
        assert _post(base, "/api/story", {"text": "As a librarian I can archive a loan."})[0] == 200
        files = list((tmp_path / "inbox").iterdir())
        assert len(files) == 1 and "archive a loan" in files[0].read_text()
        assert _post(base, "/api/answer", {"text": "  "})[0] == 400
    finally:
        srv.shutdown()


def test_start_runs_once_and_needs_brief_and_repo(tmp_path):
    cfg, srv, base = _control_env(tmp_path)
    ctl = srv.control
    ctl.run_cmd = lambda fresh: ["/bin/sleep", "30"]
    try:
        code, res = _post(base, "/api/start", {})
        assert code == 400 and "brief" in res["error"].lower()
        (tmp_path / "BRIEF.md").write_text("Build it.")
        (tmp_path / "target" / ".git").mkdir(parents=True)
        code, res = _post(base, "/api/start", {})
        assert code == 200 and res["running"] is True
        assert _post(base, "/api/start", {})[0] == 409
        with urllib.request.urlopen(base + "/api/snapshot") as r:
            assert json.loads(r.read())["control"]["running"] is True
    finally:
        ctl.stop_for_tests()
        srv.shutdown()


def test_pending_question_text_in_snapshot(tmp_path):
    cfg = _run(tmp_path, live_tag=None)
    _jsonl(tmp_path / "events.jsonl", [{"seq": 9, "ts": time.time(), "kind": "human.question",
                                        "data": {"questions": ["A1: CSV per loan?", "A2: admins only?"], "wait_s": 120}}])
    h = ui.Snapshotter(cfg).build()["human"]
    assert h["pending"] is True and h["question"] == ["A1: CSV per loan?", "A2: admins only?"]


def test_story_counts_as_human_intervention(tmp_path):
    cfg, srv, base = _control_env(tmp_path)
    srv.control.is_running = lambda: True
    try:
        assert _post(base, "/api/story", {"text": "Archive a loan\nAs a librarian I can archive."})[0] == 200
        ev = [json.loads(x) for x in (tmp_path / "run" / "events.jsonl").read_text().splitlines()]
        hi = [e for e in ev if e["kind"] == "human.intervention"]
        assert hi and "Archive a loan" in hi[0]["data"]["what"]
    finally:
        srv.shutdown()


def test_floor_token_goes_only_to_its_file(tmp_path):
    cfg, srv, base = _control_env(tmp_path)
    tok = tmp_path / "floor-token"
    cfgp = tmp_path / "factory.yaml"
    cfgp.write_text(cfgp.read_text().replace("token_env: FACTORY_TOKEN", f"token_env: FACTORY_TOKEN\n    token_file: {tok}"))
    srv.control.cfg = config_mod.load(cfgp)
    try:
        assert _post(base, "/api/setup", {"floor_token": "ft_TEAMSECRET"})[0] == 200
        assert tok.read_text().strip() == "ft_TEAMSECRET" and (tok.stat().st_mode & 0o777) == 0o600
        assert "ft_TEAMSECRET" not in (tmp_path / "factory.yaml").read_text()
        with urllib.request.urlopen(base + "/api/snapshot") as r:
            body = r.read().decode()
        assert "ft_TEAMSECRET" not in body and json.loads(body)["control"]["setup"]["floor_token_set"] is True
    finally:
        srv.shutdown()


def test_clone_never_over_an_existing_folder(tmp_path):
    cfg, srv, base = _control_env(tmp_path)
    try:
        _post(base, "/api/setup", {"gh_repo": "acme/library"})
        (tmp_path / "target").mkdir()
        code, res = _post(base, "/api/clone", {})
        assert code == 409 and "exists" in res["error"]
    finally:
        srv.shutdown()


def test_set_yaml_values_only_direct_children():
    text = "report:\n  extra:\n    floor:\n      url: a\n  floor:\n    url: b\n"
    d = yaml.safe_load(ui.set_yaml_values(text, {("report", "floor", "url"): "c"}))
    assert d["report"]["extra"]["floor"]["url"] == "a" and d["report"]["floor"]["url"] == "c"


def test_terminal_started_run_counts_as_running(tmp_path):
    cfg, srv, base = _control_env(tmp_path)
    (tmp_path / "run").mkdir()
    (tmp_path / "run" / "heartbeat.json").write_text(json.dumps({"ts": time.time(), "pid": os.getpid(), "note": "x"}))
    (tmp_path / "BRIEF.md").write_text("Build it.")
    (tmp_path / "target" / ".git").mkdir(parents=True)
    srv.control.run_cmd = lambda fresh: ["/bin/sleep", "30"]
    try:
        assert _post(base, "/api/start", {})[0] == 409
    finally:
        srv.control.stop_for_tests()
        srv.shutdown()


def test_reused_pid_does_not_block_start(tmp_path):
    cfg, srv, base = _control_env(tmp_path)
    srv.control.pid_file.parent.mkdir(parents=True, exist_ok=True)
    srv.control.pid_file.write_text(f"{os.getpid()} {time.time()}")  # alive, but it is pytest, not run.sh
    try:
        with urllib.request.urlopen(base + "/api/snapshot") as r:
            assert json.loads(r.read())["control"]["running"] is False
    finally:
        srv.shutdown()


def test_freeze_time_locked_while_running_and_story_needs_a_run(tmp_path):
    cfg, srv, base = _control_env(tmp_path)
    try:
        code, res = _post(base, "/api/story", {"text": "too early"})
        assert code == 409 and "start" in res["error"].lower()
        assert not (tmp_path / "inbox").exists()
        srv.control.is_running = lambda: True
        code, res = _post(base, "/api/setup", {"hard_stop": "15:00"})
        assert code == 409 and "freeze" in res["error"].lower()
        assert _post(base, "/api/setup", {"gh_repo": "-x/y"})[0] == 400
        assert _post(base, "/api/setup", {"brief": 5})[0] == 400
    finally:
        srv.shutdown()


def _get(base, path, header=True):
    req = urllib.request.Request(base + path, headers={"X-Proofline": "1"} if header else {})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}") if e.headers.get_content_type() == "application/json" else {}


def test_logs_allowlist_tail_and_redaction(tmp_path):
    cfg, srv, base = _control_env(tmp_path)
    logs = tmp_path / "run" / "logs"
    logs.mkdir(parents=True)
    (logs / "console.log").write_text("x" * 300_000 + "\nkey sk-abcdefghijklmnopqrstuvwxyz123456 end\n")
    try:
        code, res = _get(base, "/api/logs?name=console")
        assert code == 200 and res["truncated"] is True and len(res["text"]) <= 200_000
        assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in res["text"] and "end" in res["text"]
        assert _get(base, "/api/logs?name=console", header=False)[0] == 403
        assert _get(base, "/api/logs?name=../../etc/passwd")[0] == 400
        code, res = _get(base, "/api/logs?name=test")
        assert code == 200 and res["missing"] is True and res["text"] == ""
        code, res = _get(base, "/api/logs")
        assert code == 200 and "console" in [n["name"] for n in res["names"]]
    finally:
        srv.shutdown()


def test_docker_logs_run_in_repo_with_context(tmp_path):
    cfg, srv, base = _control_env(tmp_path)
    (tmp_path / "target").mkdir()
    (tmp_path / "target" / "docker-compose.yml").write_text("services: {}\n")
    seen = {}

    def fake(cmd, **kw):
        seen.update(cmd=cmd, cwd=kw.get("cwd"), ctx=kw.get("env", {}).get("DOCKER_CONTEXT"))
        return subprocess.CompletedProcess(cmd, 0, stdout="db  | ready token=ghp_abcdefghijklmnopqrstuvwxyz0123456789\n", stderr="")
    srv.control.logs_run = fake
    try:
        code, res = _get(base, "/api/logs?name=docker")
        assert code == 200 and "ready" in res["text"] and "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in res["text"]
        assert seen["cmd"][:3] == ["docker", "compose", "logs"] and seen["cwd"] == str(tmp_path / "target")
        assert seen["ctx"] == "desktop-linux"
    finally:
        srv.shutdown()


def test_snapshot_lists_recent_calls_newest_first(tmp_path):
    _jsonl(tmp_path / "llm_calls.jsonl", [
        {"model": "event/m1", "tag": "T1-test", "ok": True, "cached": False, "latency": 2.0, "prompt_tokens": 100,
         "completion_tokens": 40, "attempt": 1, "transcript": "0001-T1-test.json", "ts": 1000.0},
        {"model": "event/m1", "tag": "T1-edit1", "ok": False, "error": "http 429", "ts": 1001.0},
    ])
    s = ui.Snapshotter(_cfg(tmp_path)).build()
    assert [c["tag"] for c in s["calls"]] == ["T1-edit1", "T1-test"]
    assert s["calls"][1]["transcript"] == "0001-T1-test.json" and s["calls"][1]["worker"] == "test_writer"
    assert s["calls"][0]["result"] == "failed"


def test_model_events_in_plain_words():
    assert ui._feed_text("llm.endpoint_started", {"endpoint": "local"}) == "Started the local backup model (local)"
    t = ui._feed_text("context.component_docs", {"components": ["table", "dialog"]})
    assert "table" in t and "dialog" in t
    assert "rules" in ui._feed_text("context.agent_rules", {"files": ["AGENTS.md"]})


def test_transcript_endpoint_names_only_and_redacted(tmp_path):
    cfg, srv, base = _control_env(tmp_path)
    td = tmp_path / "run" / "transcripts"
    td.mkdir(parents=True)
    (td / "0003-T1-edit1.json").write_text(json.dumps({"model": "m", "tag": "T1-edit1", "messages": [
        {"role": "user", "content": "use key sk-abcdefghijklmnopqrstuvwxyz123456"}], "reply": "done"}))
    try:
        code, res = _get(base, "/api/transcript?name=0003-T1-edit1.json")
        assert code == 200 and res["reply"] == "done" and "sk-abcdefghijklmnopqrstuvwxyz123456" not in json.dumps(res)
        assert _get(base, "/api/transcript?name=../state.json")[0] == 400
        assert _get(base, "/api/transcript?name=0003-T1-edit1.json", header=False)[0] == 403
    finally:
        srv.shutdown()


def test_saved_brief_comes_back_after_reload(tmp_path):
    cfg, srv, base = _control_env(tmp_path)
    try:
        assert _post(base, "/api/setup", {"brief": "Build the loan tracker.\nLine two."})[0] == 200
        with urllib.request.urlopen(base + "/api/snapshot") as r:
            su = json.loads(r.read())["control"]["setup"]
        assert su["brief"] == "Build the loan tracker.\nLine two."
    finally:
        srv.shutdown()


def test_task_details_for_the_popup(tmp_path):
    (tmp_path / "state.json").write_text(json.dumps({"phase": "tasks", "tasks": [{
        "id": "T01", "title": "Reading list model", "status": "blocked", "attempts": 3, "req_ids": ["R2"],
        "kind": "build", "files": ["backend/models/index.js"], "new_files": ["backend/migrations/x.js"],
        "test_file": "backend/models/index.t01.test.js", "steps": "['Create model', 'Add migration']", "deps": ["T00"],
        "started_at": 100.0, "finished_at": 200.0,
        "notes": ["failed: \u001b[31mFAIL\u001b[39m key sk-abcdefghijklmnopqrstuvwxyz123456 " + "z" * 5000]}]}))
    t = ui.Snapshotter(_cfg(tmp_path)).build()["tasks"][0]
    assert t["files"] == ["backend/models/index.js"] and t["new_files"] == ["backend/migrations/x.js"]
    assert t["test_file"].endswith("t01.test.js") and t["deps"] == ["T00"] and t["kind"] == "build"
    assert t["steps"] == ["Create model", "Add migration"] and t["started_at"] == 100.0 and t["finished_at"] == 200.0
    n = t["notes"][-1]
    assert "\u001b" not in n and "FAIL" in n and "sk-abcdefghijklmnopqrstuvwxyz123456" not in n and len(n) <= 2000


def _fake_run(tmp, cfg_path, name):
    """A process tree shaped like run.sh: bash run.sh <cfg> -> python ... -m proofline run <abs cfg>."""
    d = tmp / name
    d.mkdir()
    sh = d / "run.sh"
    sh.write_text(f'#!/bin/bash\npython3 -c "import time; time.sleep(300)" -m proofline run {cfg_path} &\nwait\n')
    sh.chmod(0o755)
    return subprocess.Popen(["bash", str(sh), str(cfg_path)], cwd=d, start_new_session=True,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_stop_ends_only_this_configs_run_tree(tmp_path):
    cfg, srv, base = _control_env(tmp_path)
    other = tmp_path / "other.yaml"
    other.write_text("x")
    mine = _fake_run(tmp_path, cfg["_path"], "a")
    theirs = _fake_run(tmp_path, other, "b")
    try:
        time.sleep(0.8)
        pids = srv.control.run_pids()
        assert mine.pid in pids and theirs.pid not in pids and len(pids) >= 2
        code, res = _post(base, "/api/stop", {})
        assert code == 200, res
        for _ in range(50):
            if mine.poll() is not None and not srv.control.run_pids():
                break
            time.sleep(0.2)
        assert mine.poll() is not None and srv.control.run_pids() == []
        assert theirs.poll() is None, "another config's run must keep running"
        assert _post(base, "/api/stop", {})[0] == 409
    finally:
        for p in (mine, theirs):
            try:
                os.killpg(p.pid, 9)
            except OSError:
                pass
        srv.shutdown()


def test_restart_stops_a_terminal_run_then_starts_fresh(tmp_path):
    cfg, srv, base = _control_env(tmp_path)
    (tmp_path / "BRIEF.md").write_text("Build it.")
    (tmp_path / "target" / ".git").mkdir(parents=True)
    d = tmp_path / "term"
    d.mkdir()
    (d / "run.sh").write_text("#!/bin/bash\nsleep 300 &\nwait\n")
    (d / "run.sh").chmod(0o755)
    term = subprocess.Popen(["bash", "./run.sh", "../factory.yaml", "--fresh"], cwd=d, start_new_session=True)
    asked = []
    srv.control.run_cmd = lambda fresh: asked.append(fresh) or ["/bin/sleep", "30"]
    try:
        time.sleep(0.8)
        assert term.pid in srv.control.run_pids()
        assert _post(base, "/api/restart", {})[0] == 200
        for _ in range(60):
            if asked:
                break
            time.sleep(0.2)
        assert term.poll() is not None and asked == [True]
    finally:
        try:
            os.killpg(term.pid, 9)
        except OSError:
            pass
        srv.control.stop_for_tests()
        srv.shutdown()


def test_retry_failed_requeues_only_failed_and_resumes(tmp_path):
    cfg, srv, base = _control_env(tmp_path)
    (tmp_path / "BRIEF.md").write_text("Build it.")
    (tmp_path / "target" / ".git").mkdir(parents=True)
    rd = tmp_path / "run"
    rd.mkdir()
    (rd / "FINALIZING").write_text("x")
    (rd / "state.json").write_text(json.dumps({"phase": "done", "restarts": 4, "hard_stop": time.time() - 60,
        "final": {"sha": "abc"}, "tasks": [
            {"id": "T01", "status": "passed", "attempts": 1},
            {"id": "T02", "status": "blocked", "attempts": 3, "notes": ["test ran 0 tests"]},
            {"id": "T03", "status": "reverted", "attempts": 2},
            {"id": "T04", "status": "stale", "attempts": 1}]}))
    asked = []
    srv.control.run_cmd = lambda fresh: asked.append(fresh) or ["/bin/sleep", "30"]
    try:
        code, res = _post(base, "/api/retry", {})
        assert code == 200 and res["tasks"] == ["T02", "T03"], res
        for _ in range(30):
            if asked:
                break
            time.sleep(0.2)
        assert asked == [False], "resume, never --fresh"
        st = json.loads((rd / "state.json").read_text())
        s = {t["id"]: t for t in st["tasks"]}
        assert s["T01"]["status"] == "passed" and s["T04"]["status"] == "stale"
        assert s["T02"]["status"] == "pending" and s["T02"]["attempts"] == 0 and "0 tests" in s["T02"]["retry_context"]
        assert s["T03"]["status"] == "pending"
        assert st["phase"] == "tasks" and "final" not in st and st["restarts"] == 0 and st["hard_stop"] > time.time()
        assert not (rd / "FINALIZING").exists()
        ev = [json.loads(x) for x in (rd / "events.jsonl").read_text().splitlines()]
        assert any(e["kind"] == "human.intervention" and "T02" in e["data"]["what"] for e in ev)
    finally:
        srv.control.stop_for_tests()
        srv.shutdown()


def test_retry_failed_refuses_without_failed_tasks(tmp_path):
    cfg, srv, base = _control_env(tmp_path)
    (tmp_path / "run").mkdir()
    (tmp_path / "run" / "state.json").write_text(json.dumps({"phase": "tasks", "tasks": [{"id": "T01", "status": "passed"}]}))
    try:
        code, res = _post(base, "/api/retry", {})
        assert code == 409 and "no failed" in res["error"]
    finally:
        srv.shutdown()


def test_retry_after_reported_done_needs_extra_confirm(tmp_path):
    cfg, srv, base = _control_env(tmp_path)
    (tmp_path / "BRIEF.md").write_text("Build it.")
    (tmp_path / "target" / ".git").mkdir(parents=True)
    rd = tmp_path / "run"
    rd.mkdir()
    (rd / "state.json").write_text(json.dumps({"phase": "done", "hard_stop": 0, "tasks": [{"id": "T02", "status": "blocked"}]}))
    from proofline.evidence import Evidence
    Evidence(rd, quiet=True).emit("floor.done", http=202)
    srv.control.cfg.setdefault("report", {}).setdefault("floor", {})["url"] = "http://127.0.0.1:9/v1/events"
    asked = []
    srv.control.run_cmd = lambda fresh: asked.append(fresh) or ["/bin/sleep", "30"]
    try:
        with urllib.request.urlopen(base + "/api/snapshot") as r:
            assert json.loads(r.read())["control"]["reported_done_at"]
        code, res = _post(base, "/api/retry", {})
        assert code == 409 and res.get("needs_confirm") and "clears that finish time" in res["error"]
        assert json.loads((rd / "state.json").read_text())["tasks"][0]["status"] == "blocked" and not asked
        code, res = _post(base, "/api/retry", {"clear_finish": True})
        assert code == 200, res
    finally:
        srv.control.stop_for_tests()
        srv.shutdown()


VITEST_FAIL = """
===== 03:13:41 PM  exit=1  0.8s
$ CI=1 npx vitest run backend/tests/m.test.js

 RUN  v4.0.18 /x

 \u001b[31m❯\u001b[39m backend/tests/m.test.js (3 tests | 2 failed) 39ms
     ✓ keeps old rows 1ms
     × should be defined 2ms
     × rejects duplicates 37ms

 FAIL  backend/tests/m.test.js > ReadingList model > should be defined
AssertionError: expected undefined to be defined
 ❯ backend/tests/m.test.js:5:3

 FAIL  backend/tests/m.test.js > ReadingList model > rejects duplicates
TypeError: Cannot read properties of undefined (reading 'create')

 Test Files  1 failed (1)
      Tests  2 failed | 1 passed (3)
"""


def test_parse_test_output_names_and_first_errors():
    r = ui.parse_test_output(VITEST_FAIL)
    assert [(i["ok"], i["name"]) for i in r["items"]][-3:] == [(True, "keeps old rows"), (False, "should be defined"),
                                                               (False, "rejects duplicates")]
    assert r["summary"] == "Tests  2 failed | 1 passed (3)"
    f = {x["name"]: x["error"] for x in r["failures"]}
    assert f["ReadingList model > should be defined"] == "AssertionError: expected undefined to be defined"
    assert f["ReadingList model > rejects duplicates"].startswith("TypeError")
    r = ui.parse_test_output(" FAIL  backend/tests/e.test.js [ backend/tests/e.test.js ]\nError: Cannot find module 'supertest'\n")
    assert r["failures"] == [{"name": "backend/tests/e.test.js (the file did not load)", "error": "Error: Cannot find module 'supertest'"}]


def _git(repo, *a):
    subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)


def test_task_code_tests_and_requirements(tmp_path):
    cfg, srv, base = _control_env(tmp_path)
    repo = tmp_path / "target"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "f@example.com")
    _git(repo, "config", "user.name", "factory")
    (repo / "m.test.js").write_text("test('x', () => {}) // sk-abcdefghijklmnopqrstuvwxyz123456\n")
    (repo / "app.js").write_text("export const a = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "T01: add a")
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    (repo / "app.js").write_text("export const a = 2\n")  # uncommitted work of a running task
    rd = tmp_path / "run"
    (rd / "spec").mkdir(parents=True)
    (rd / "logs").mkdir()
    (rd / "spec" / "requirements.v1.md").write_text("# Requirements v1\n\n## R1\nold\n")
    (rd / "spec" / "requirements.v2.md").write_text("# Requirements v2\n\n## R1\nUsers see a list.\n\n## R2\nEmpty list says so.\n")
    (rd / "spec" / "brief.md").write_text("Build a list.")
    (rd / "logs" / "commands.log").write_text(VITEST_FAIL.replace("backend/tests/m.test.js", "m.test.js"))
    (rd / "state.json").write_text(json.dumps({"phase": "tasks", "baseline": {"passed": 12, "failed": 0},
        "last_green_tests": {"passed": 20, "failed": 0}, "tasks": [
        {"id": "T01", "status": "passed", "commit": sha, "test_file": "m.test.js"},
        {"id": "T02", "status": "running", "test_file": "../../etc/passwd"},
        {"id": "T03", "status": "passed", "commit": "HEAD; rm -rf /"}]}))
    try:
        code, r = _get(base, "/api/requirements")
        assert code == 200 and r["version"] == "v2" and [s["id"] for s in r["sections"]] == ["R1", "R2"]
        assert r["sections"][1]["text"].strip() == "Empty list says so." and r["brief"] == "Build a list."
        code, t = _get(base, "/api/task?id=T01")
        assert code == 200 and "T01: add a" in t["code"] and "app.js" in t["code"] and t["code_kind"] == "commit"
        assert "abcdefghijklmnop" not in t["test_source"] and "test('x'" in t["test_source"]
        assert t["test_run"]["summary"].startswith("Tests  2 failed") and t["tests_overall"] == {"baseline": 12, "now": 20}
        code, t = _get(base, "/api/task?id=T02")
        assert code == 200 and t["code_kind"] == "working tree" and "a = 2" in t["code"] and t["test_source"] == ""
        code, t = _get(base, "/api/task?id=T03")
        assert code == 200 and t["code"] == "" and t["code_kind"] == "none"
        assert _get(base, "/api/task?id=T99")[0] == 404
        assert _get(base, "/api/task?id=T01", header=False)[0] == 403
    finally:
        srv.shutdown()


def test_retry_one_task_leaves_other_failed_tasks(tmp_path):
    cfg, srv, base = _control_env(tmp_path)
    (tmp_path / "BRIEF.md").write_text("Build it.")
    (tmp_path / "target" / ".git").mkdir(parents=True)
    rd = tmp_path / "run"
    rd.mkdir()
    (rd / "state.json").write_text(json.dumps({"phase": "done", "restarts": 3, "tasks": [
        {"id": "T02", "status": "blocked", "attempts": 3, "notes": ["route 404"]},
        {"id": "T04", "status": "blocked", "attempts": 3},
        {"id": "T05", "status": "passed"}]}))
    asked = []
    srv.control.run_cmd = lambda fresh: asked.append(fresh) or ["/bin/sleep", "30"]
    try:
        assert _post(base, "/api/retry", {"task": "T05"})[0] == 409, "a passed task is not retried"
        assert _post(base, "/api/retry", {"task": "T99"})[0] == 404
        assert _post(base, "/api/retry", {"task": ["T02"]})[0] == 400
        code, res = _post(base, "/api/retry", {"task": "T02"})
        assert code == 200 and res["tasks"] == ["T02"], res
        for _ in range(30):
            if asked:
                break
            time.sleep(0.2)
        st = json.loads((rd / "state.json").read_text())
        s = {t["id"]: t for t in st["tasks"]}
        assert s["T02"]["status"] == "pending" and s["T02"]["attempts"] == 0 and "route 404" in s["T02"]["retry_context"]
        assert s["T04"]["status"] == "blocked" and st["phase"] == "tasks" and asked == [False]
        ev = [json.loads(x) for x in (rd / "events.jsonl").read_text().splitlines()]
        assert any(e["kind"] == "human.intervention" and e["data"]["what"].startswith("a human asked to retry T02") for e in ev)
    finally:
        srv.control.stop_for_tests()
        srv.shutdown()


def test_run_state_is_the_truth_not_the_saved_phase():
    w = lambda: [{"id": "inspector", "status": "working", "doing": "checking T1"}]
    s = ui.apply_run_state({"phase": "tasks", "heartbeat_age": 1700, "workers": w(), "control": {"running": False, "stopping": False}})
    assert s["run_state"] == "stopped" and s["workers"][0]["status"] == "idle"
    assert ui.apply_run_state({"phase": "tasks", "heartbeat_age": 5, "workers": w(), "control": {"running": True}})["run_state"] == "running"
    assert ui.apply_run_state({"phase": "tasks", "heartbeat_age": 400, "workers": w(), "control": {"running": True}})["run_state"] == "stalled"
    assert ui.apply_run_state({"phase": "tasks", "workers": w(), "control": {"running": True, "stopping": True}})["run_state"] == "stopping"
    assert ui.apply_run_state({"phase": "done", "workers": w(), "control": {"running": False}})["run_state"] == "done"
    assert ui.apply_run_state({"phase": "tasks", "heartbeat_age": 30, "workers": w(), "control": None})["run_state"] == "running"
