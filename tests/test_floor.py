"""Scoreboard reporting: pipeline/stage_change/heartbeat from run files, done at the end, never raising."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from proofline import floor


def board(status=202):
    got = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            got.append({"auth": self.headers.get("Authorization"), "ua": self.headers.get("User-Agent"), **body})
            self.send_response(status)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, got


def write_run(rd, phase="tasks"):
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "state.json").write_text(json.dumps({
        "phase": phase, "tasks": [{"id": "T01", "title": "Add list endpoint", "status": "passed"},
                                  {"id": "T02", "title": "Add list screen", "status": "running", "attempts": 2},
                                  {"id": "T03", "title": "old", "status": "superseded"}],
        "last_green_tests": {"passed": 41, "failed": 3, "errors": 0},
        "started_at": time.time() - 60, "hard_stop": time.time() + 3600}))  # a live run, before its freeze
    (rd / "llm_calls.jsonl").write_text("\n".join(json.dumps(r) for r in [
        {"model": "shared/qwen-coder", "prompt_tokens": 100, "completion_tokens": 20},
        {"model": "shared/qwen-coder", "prompt_tokens": 50, "completion_tokens": 5},
        {"model": "shared/qwen-coder", "cached": True, "prompt_tokens": 0, "completion_tokens": 0}]) + "\n")
    (rd / "events.jsonl").write_text(json.dumps({"kind": "human.intervention", "data": {}}) + "\n")


def cfg_for(tmp_path, url):
    return {"run": {"run_dir": str(tmp_path / "run"), "repo": str(tmp_path), "remote": "origin"},
            "report": {"floor": {"url": url, "token_env": "FT_TEST_TOKEN", "interval_s": 0.2,
                                 "repo_url": "https://example.com/r"}}}


def test_reporter_sends_pipeline_stage_and_heartbeat(tmp_path, monkeypatch):
    srv, got = board()
    monkeypatch.setenv("FT_TEST_TOKEN", "ft_secret")
    write_run(tmp_path / "run")
    cfg = cfg_for(tmp_path, f"http://127.0.0.1:{srv.server_port}/v1/events")
    rep = floor.Reporter(cfg)
    rep.tick()
    time.sleep(0.25)
    rep.tick()
    srv.shutdown()
    kinds = [g["type"] for g in got]
    assert kinds[:3] == ["pipeline", "stage_change", "heartbeat"]
    assert got[0]["stages"] == floor.STAGES and got[0]["auth"] == "Bearer ft_secret"
    hb = got[2]
    assert hb["stage"] == "build" and hb["status"] == "working"
    assert hb["progress"] == {"done": 1, "total": 2}
    assert hb["tests"] == {"passed": 41, "failed": 3}
    assert hb["now"].startswith("T02 attempt 2")
    assert hb["usage"]["llm_calls"] == 2
    assert hb["usage"]["by_model"] == [{"model": "qwen-coder", "input_tokens": 150, "output_tokens": 25}]
    assert hb["human_interventions"] == 1 and hb["links"]["repo"] == "https://example.com/r"
    assert len(json.dumps(hb)) < 32000


def test_done_and_no_crash_when_board_is_down(tmp_path, monkeypatch):
    monkeypatch.setenv("FT_TEST_TOKEN", "x")
    write_run(tmp_path / "run", phase="report")
    cfg = cfg_for(tmp_path, "http://127.0.0.1:9/v1/events")  # nothing listens: must not raise
    floor.Reporter(cfg).tick()
    assert floor.send_done(cfg, "shipped") is None
    srv, got = board(status=400)
    cfg = cfg_for(tmp_path, f"http://127.0.0.1:{srv.server_port}/v1/events")
    assert floor.send_done(cfg, "shipped") == 400
    srv.shutdown()
    assert got[-1]["type"] == "done" and got[-1]["status"] == "done" and got[-1]["message"] == "shipped"


def test_off_without_token(tmp_path, monkeypatch):
    monkeypatch.delenv("FT_TEST_TOKEN", raising=False)
    write_run(tmp_path / "run")
    assert not floor.enabled(cfg_for(tmp_path, "http://127.0.0.1:9/v1/events"))


def test_repo_url_strips_credentials(tmp_path):
    import subprocess
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "remote", "add", "origin", "https://user:tok@github.com/o/r.git"], cwd=tmp_path, check=True)
    assert floor._repo_url({"run": {"repo": str(tmp_path), "remote": "origin"}, "report": {}}) == "https://github.com/o/r"


def test_token_from_file(tmp_path, monkeypatch):
    from proofline import floor as fl
    monkeypatch.delenv("FACTORY_TOKEN", raising=False)
    tf = tmp_path / "t"
    tf.write_text("team_abc\n")
    cfg = {"report": {"floor": {"url": "http://127.0.0.1:1", "token_file": str(tf)}}}
    assert fl.enabled(cfg) and fl._token(cfg["report"]["floor"]) == "team_abc"
    cfg["report"]["floor"]["token_file"] = str(tmp_path / "missing")
    assert not fl.enabled(cfg)


def test_reports_use_own_user_agent(tmp_path, monkeypatch):
    from proofline import floor as fl
    srv, got = board()
    monkeypatch.setenv("FACTORY_TOKEN", "t")
    cfg = {"report": {"floor": {"url": f"http://127.0.0.1:{srv.server_port}/v1/events"}}}
    assert fl.post(cfg, {"type": "pipeline", "stages": ["a"]}) == 202
    assert got[0]["ua"] == fl.USER_AGENT and not got[0]["ua"].startswith("Python-urllib")
    srv.shutdown()


def test_standby_beats_until_the_run_reports(tmp_path, monkeypatch):
    import json as _j
    import time as _t
    from proofline import floor as fl
    srv, got = board()
    monkeypatch.setenv("FACTORY_TOKEN", "t")
    rd = tmp_path / "run"
    rd.mkdir()
    cfg = {"run": {"run_dir": str(rd)}, "report": {"floor": {"url": f"http://127.0.0.1:{srv.server_port}/v1/events",
                                                             "interval_s": 0.2}}}
    calls = {"n": 0}

    def stop():  # the run starts reporting after a few heartbeats
        calls["n"] += 1
        if calls["n"] == 6:
            (rd / "heartbeat.json").write_text(_j.dumps({"ts": _t.time()}))
        return calls["n"] > 200
    n = fl.standby(cfg, stop=stop)
    kinds = [g["type"] for g in got]
    assert kinds[0] == "pipeline" and kinds.count("heartbeat") == n >= 1 and "done" not in kinds
    hb = [g for g in got if g["type"] == "heartbeat"][0]
    assert hb["status"] == "working" and hb["now"].startswith("Factory online") and hb["human_interventions"] == 0
    assert fl.run_active(cfg) and calls["n"] < 200
    srv.shutdown()


def test_reporter_silent_without_a_started_run_or_after_the_freeze(tmp_path, monkeypatch):
    import json as _json
    import time as _t
    from proofline import floor as fl
    sent = []
    monkeypatch.setattr(fl, "post", lambda cfg, body: sent.append(body.get("type")) or 202)
    rd = tmp_path / "run"
    rd.mkdir()
    cfg = {"run": {"run_dir": str(rd), "repo": str(tmp_path)},
           "report": {"floor": {"url": "http://x/v1/events", "token": "t", "interval_s": 0}}}
    rep = fl.Reporter(cfg)
    rep.tick()
    assert sent == []  # empty run dir: a fresh start that never really started
    (rd / "state.json").write_text(_json.dumps({"phase": "baseline", "started_at": _t.time() - 600,
                                                "hard_stop": _t.time() - 300}))
    rep.tick()
    assert sent == []  # past its freeze: would clear the reported finish
    (rd / "state.json").write_text(_json.dumps({"phase": "baseline", "started_at": _t.time(), "hard_stop": _t.time() + 3600}))
    rep.tick()
    assert "pipeline" in sent  # a real, live run still reports
