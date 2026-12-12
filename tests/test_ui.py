"""The factory UI: live progress while a reply streams, the snapshot, and the read-only server."""
import json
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
