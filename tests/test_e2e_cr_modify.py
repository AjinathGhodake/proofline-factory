"""E2E: streamed (SSE) replies, a 503 outage at the start, and a CR that changes existing behaviour,
so a pre-existing repo test must be updated (allowed for CR tasks) without deleting or skipping it."""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

from proofline import config as config_mod
from proofline.orchestrator import run


def answer(prompt: str, st: dict) -> str:
    hi = "HI-CHANGE" in prompt
    if "Reply with exactly this JSON" in prompt:
        return '{"ok": true}'
    if "Turn this problem statement" in prompt:
        return '{"requirements":[{"id":"R1","text":"Provide farewell(name)","acceptance":["WHEN farewell(\'Bob\') THEN \'Bye Bob\'"]}]}'
    if "A change request arrived" in prompt:
        return ('{"requirements":[{"id":"R1","status":"unchanged","text":"Provide farewell(name)","acceptance":["WHEN x THEN y"]},'
                '{"id":"R2","status":"added","text":"greet returns Hi instead of Hello (HI-CHANGE)","acceptance":["WHEN greet(\'Bob\') THEN \'Hi Bob\'"]}],'
                '"summary":"greeting changes"}')
    if "Plan the work" in prompt:
        if hi:
            return ('{"tasks":[{"title":"Change greeting to Hi (HI-CHANGE)","requirements":["R2"],"files":["greet.py"],'
                    '"test_file":"tests/test_greet_hi.py","steps":"In greet.py return Hi + name (HI-CHANGE)"}]}')
        return ('{"tasks":[{"title":"Add farewell","requirements":["R1"],"files":["greet.py"],'
                '"test_file":"tests/test_farewell.py","steps":"Add farewell(name) to greet.py"}]}')
    if "Which files must be read" in prompt:
        return '{"files":["greet.py"]}'
    if "Write an automated test" in prompt:
        if hi:
            return "FILE: tests/test_greet_hi.py\n```\nfrom greet import greet\n\n\ndef test_hi():\n    assert greet('Bob') == 'Hi Bob'\n```\n"
        return "FILE: tests/test_farewell.py\n```\nfrom greet import farewell\n\n\ndef test_bye():\n    assert farewell('Bob') == 'Bye Bob'\n```\n"
    if "Change the existing code" in prompt:
        if not st.get("cr"):
            st["cr"] = True
            Path(st["inbox"], "CHANGE_REQUEST.md").write_text("greet must say 'Hi ' instead of 'Hello '. HI-CHANGE\n")
        if hi:
            return ("greet.py\n<<<<<<< SEARCH\n    return \"Hello \" + name\n=======\n    return \"Hi \" + name\n>>>>>>> REPLACE\n\n"
                    "tests/test_greet.py\n<<<<<<< SEARCH\n    assert greet(\"Bob\") == \"Hello Bob\"\n=======\n"
                    "    assert greet(\"Bob\") == \"Hi Bob\"\n>>>>>>> REPLACE\n")
        return "greet.py\n<<<<<<< SEARCH\n=======\n\n\ndef farewell(name):\n    return \"Bye \" + name\n>>>>>>> REPLACE\n"
    return "{}"


def serve(st):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            st["posts"] = st.get("posts", 0) + 1
            if st["posts"] <= 2:  # the shared endpoint is overloaded at first
                self.send_response(503)
                self.end_headers()
                return
            msgs = req["messages"]
            prompt = msgs[1]["content"] if len(msgs) > 2 else msgs[-1]["content"]
            text = answer(prompt, st)
            assert req.get("stream") is True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for i in range(0, len(text), 7):  # tiny chunks, like a real server
                chunk = {"choices": [{"delta": {"content": text[i:i + 7]}}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_cr_changes_existing_behaviour(tmp_path):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "greet.py").write_text('def greet(name):\n    return "Hello " + name\n')
    (repo / "conftest.py").write_text("")
    (repo / "tests" / "test_greet.py").write_text('from greet import greet\n\n\ndef test_greet():\n    assert greet("Bob") == "Hello Bob"\n')
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    for c in (["git", "init", "-q", "-b", "main"], ["git", "add", "-A"], ["git", "commit", "-qm", "init"]):
        subprocess.run(c, cwd=repo, check=True, env=env)
    st = {"inbox": str(tmp_path / "inbox")}
    srv = serve(st)
    (tmp_path / "BRIEF.md").write_text("Add farewell(name) returning 'Bye ' + name.\n")
    py = sys.executable
    cfg = {
        "run": {"repo": str(repo), "brief": str(tmp_path / "BRIEF.md"), "budget_minutes": 4, "run_dir": str(tmp_path / "run"),
                "author_name": "T", "author_email": "t@example.com"},
        "models": {"endpoints": [{"name": "fake", "base_url": f"http://127.0.0.1:{srv.server_port}/v1"}],
                   "roles": {"plan": ["fake/m"], "edit": ["fake/m"]}, "retries": 4},
        "exec": {"install": "", "test": f"{py} -m pytest -q -rfE -p no:cacheprovider",
                 "test_one": f"{py} -m pytest -q -rfE -p no:cacheprovider {{files}}"},
        "cr": {"inbox": str(tmp_path / "inbox"), "poll_s": 0.3},
        "tasks": {"worker": "pipeline"},
    }
    (tmp_path / "f.yaml").write_text(yaml.safe_dump(cfg))
    assert run(config_mod.load(tmp_path / "f.yaml")) == 0
    srv.shutdown()
    s = json.loads((tmp_path / "run" / "state.json").read_text())
    by = {t["title"]: t for t in s["tasks"]}
    assert by["Add farewell"]["status"] == "passed"
    hi = by["Change greeting to Hi (HI-CHANGE)"]
    assert hi["status"] == "passed", hi.get("notes")
    assert hi["updated_existing_tests"] == ["tests/test_greet.py"]
    assert s["final"]["regressions"] == [] and s["final"]["tests"]["passed"] == 3
    assert 'return "Hi " + name' in (repo / "greet.py").read_text()
    calls = [json.loads(l) for l in (tmp_path / "run" / "llm_calls.jsonl").read_text().splitlines()]
    assert any(not c["ok"] and "503" in c.get("error", "") for c in calls)
    assert json.loads((repo / "factory-logs" / "report.json").read_text())["verdict"] == "PASS"
