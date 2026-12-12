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
