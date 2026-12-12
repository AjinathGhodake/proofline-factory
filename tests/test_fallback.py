"""A rate-limited first model must hand the call to the next one at once, and stay skipped."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from proofline.llm import LLM


def server(kind, hits):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            hits.append(kind)
            if kind == "daily429":
                body = b'{"error":{"message":"Rate limit exceeded: free-models-per-day"}}'
                self.send_response(429)
                self.send_header("Retry-After", "30")
            elif kind == "down":
                body = b"busy"
                self.send_response(503)
            else:
                body = json.dumps({"choices": [{"message": {"content": "hello"}}],
                                   "usage": {"prompt_tokens": 3, "completion_tokens": 1}}).encode()
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
    s = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


def make(tmp_path, first_kind, hits):
    a, b = server(first_kind, hits), server("ok", hits)
    cfg = {"models": {"endpoints": [{"name": "fast", "base_url": f"http://127.0.0.1:{a.server_port}/v1"},
                                    {"name": "event", "base_url": f"http://127.0.0.1:{b.server_port}/v1"}],
                      "roles": {"edit": ["fast/m", "event/q"]}, "max_concurrency": 1, "retries": 6,
                      "retries_before_fallback": 2, "timeout_s": 5, "temperature": 0.1, "max_tokens": 50,
                      "context_tokens": 8000}}
    return LLM(cfg, tmp_path), (a, b)


def test_daily_429_falls_through_at_once_and_stays_skipped(tmp_path):
    hits = []
    llm, srvs = make(tmp_path, "daily429", hits)
    t0 = time.time()
    r = llm.chat("edit", [{"role": "user", "content": "hi"}])
    assert r.model == "event/q" and r.text == "hello"
    assert time.time() - t0 < 3, "must not wait out Retry-After when a fallback exists"
    assert hits == ["daily429", "ok"]
    assert llm.breaker["fast/m"][1] - time.time() > 3000  # daily cap: skipped for an hour
    llm.chat("edit", [{"role": "user", "content": "again"}])
    assert hits == ["daily429", "ok", "ok"]
    for s in srvs:
        s.shutdown()


def test_5xx_on_first_model_tries_twice_then_falls_through(tmp_path, monkeypatch):
    import proofline.llm as m
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    hits = []
    llm, srvs = make(tmp_path, "down", hits)
    r = llm.chat("edit", [{"role": "user", "content": "hi"}])
    assert r.model == "event/q" and hits == ["down", "down", "ok"]
    for s in srvs:
        s.shutdown()


def test_start_cmd_launches_server_only_when_needed(tmp_path):
    import socket
    import sys
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    srv = tmp_path / "srv.py"
    srv.write_text(f"""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, obj):
        b = json.dumps(obj).encode(); self.send_response(200)
        self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b)
    def do_GET(self): self._send({{"data": [{{"id": "m"}}]}})
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self._send({{"choices": [{{"message": {{"content": "local hello"}}}}]}})
HTTPServer(("127.0.0.1", {port}), H).serve_forever()
""")
    hits = []
    ok = server("ok", hits)
    cfg = {"models": {"endpoints": [
        {"name": "event", "base_url": f"http://127.0.0.1:{ok.server_port}/v1"},
        {"name": "local", "base_url": f"http://127.0.0.1:{port}/v1", "start_cmd": f"{sys.executable} {srv}",
         "start_log": str(tmp_path / "local.log"), "start_wait_s": 20}],
        "roles": {"edit": ["event/q", "local/m"]}, "max_concurrency": 1, "retries": 2, "timeout_s": 5,
        "temperature": 0.1, "max_tokens": 50, "context_tokens": 8000}}
    llm = LLM(cfg, tmp_path)
    assert llm.chat("edit", [{"role": "user", "content": "hi"}]).model == "event/q"
    assert not llm._started, "the local server must not start while the first model works"
    ok.shutdown()
    ok.server_close()
    try:
        r = llm.chat("edit", [{"role": "user", "content": "again"}])
        assert r.model == "local/m" and r.text == "local hello" and llm._started == {"local"}
    finally:
        import subprocess
        subprocess.run(["pkill", "-f", str(srv)])


def big_server(hits, code=200, tokens=400):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            hits.append(code)
            if code != 200:
                body = b'{"error":{"message":"Insufficient credits"}}'
            else:
                body = json.dumps({"choices": [{"message": {"content": "x " * tokens}}],
                                   "usage": {"prompt_tokens": 10, "completion_tokens": tokens}}).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
    s = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


def cfg_for(a, b, **fast):
    return {"models": {"endpoints": [{"name": "fast", "base_url": f"http://127.0.0.1:{a.server_port}/v1", **fast},
                                    {"name": "event", "base_url": f"http://127.0.0.1:{b.server_port}/v1"}],
                       "roles": {"edit": ["fast/m", "event/q"]}, "max_concurrency": 1, "retries": 2,
                       "retries_before_fallback": 1, "timeout_s": 5, "temperature": 0.1, "max_tokens": 50,
                       "context_tokens": 8000}}


def test_slow_model_is_demoted_after_two_slow_replies(tmp_path):
    hits_a, hits_b = [], []
    a, b = big_server(hits_a), big_server(hits_b)
    llm = LLM(cfg_for(a, b, min_tok_s=10_000_000, slow_calls=2, demote_s=300), tmp_path)  # every reply counts as slow
    for i in range(3):
        llm.chat("edit", [{"role": "user", "content": f"q{i}"}])
    assert len(hits_a) == 2 and len(hits_b) == 1  # third call skipped the slow model
    assert llm.breaker["fast/m"][1] - time.time() > 250
    for s in (a, b):
        s.shutdown()


def test_fast_model_is_kept(tmp_path):
    hits_a, hits_b = [], []
    a, b = big_server(hits_a), big_server(hits_b)
    llm = LLM(cfg_for(a, b, min_tok_s=1), tmp_path)
    for i in range(3):
        llm.chat("edit", [{"role": "user", "content": f"q{i}"}])
    assert len(hits_a) == 3 and not hits_b
    for s in (a, b):
        s.shutdown()


def test_no_credit_402_skips_model_for_an_hour(tmp_path):
    hits_a, hits_b = [], []
    a, b = big_server(hits_a, code=402), big_server(hits_b)
    llm = LLM(cfg_for(a, b), tmp_path)
    r = llm.chat("edit", [{"role": "user", "content": "q"}])
    assert r.model == "event/q" and hits_a == [402]  # not retried
    assert llm.breaker["fast/m"][1] - time.time() > 3000
    llm.chat("edit", [{"role": "user", "content": "q2"}])
    assert hits_a == [402]
    for s in (a, b):
        s.shutdown()
