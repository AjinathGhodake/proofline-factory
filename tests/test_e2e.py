"""End to end: a scripted fake model server, a tiny Python repo, a change request dropped mid-run."""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

from proofline import config as config_mod
from proofline.evidence import verify_chain
from proofline.orchestrator import run

SUB_TEST = "from calc import subtract\n\n\ndef test_subtract():\n    assert subtract(5, 3) == 2\n"
MUL_TEST = "from calc import multiply\n\n\ndef test_multiply():\n    assert multiply(4, 3) == 12\n"


def reply_for(prompt: str, state: dict) -> str:
    if 'Reply with exactly this JSON' in prompt:
        return '{"ok": true}'
    if "Turn this problem statement into testable requirements" in prompt:
        return ('Sure, here you go:\n```json\n{"requirements":[{"id":"R1","text":"Provide subtract(a, b)",'
                '"acceptance":["WHEN subtract(5,3) THEN 2"]}],"assumptions":[]}\n```')
    if "A change request arrived while the work is in progress" in prompt:
        return ('{"requirements":[{"id":"R1","status":"unchanged","text":"Provide subtract(a, b)","acceptance":["WHEN subtract(5,3) THEN 2"]},'
                '{"id":"R2","status":"added","text":"Provide multiply(a, b)","acceptance":["WHEN multiply(4,3) THEN 12"]}],'
                '"summary":"adds multiply"}')
    if "Plan the work" in prompt:
        if "multiply" in prompt:
            return ('{"tasks":[{"title":"Add multiply","requirements":["R2"],"files":["calc.py"],"new_files":[],'
                    '"test_file":"tests/test_mul.py","steps":"Add multiply(a, b) to calc.py","depends_on":[]}]}')
        return ('{"tasks":[{"title":"Add subtract","requirements":["R1"],"files":["calc.py"],"new_files":[],'
                '"test_file":"tests/test_sub.py","steps":"Add subtract(a, b) to calc.py","depends_on":[]}]}')
    if "Which files must be read" in prompt:
        return '{"files":["calc.py"]}'
    if "Write an automated test" in prompt:
        if "multiply" in prompt:
            return f"FILE: tests/test_mul.py\n```python\n{MUL_TEST}```\n"
        return f"FILE: tests/test_sub.py\n```python\n{SUB_TEST}```\n"
    if "Change the existing code" in prompt:
        if not state.get("cr_dropped"):
            state["cr_dropped"] = True
            Path(state["inbox"], "CHANGE_REQUEST.md").write_text("Also add multiply(a, b) returning the product.\n")
        if "multiply" in prompt.split("FILES:")[0]:
            return "calc.py\n<<<<<<< SEARCH\n=======\n\n\ndef multiply(a, b):\n    return a * b\n>>>>>>> REPLACE\n"
        state["sub_edits"] = state.get("sub_edits", 0) + 1
        if state["sub_edits"] == 1:  # first answer is wrong on purpose: exercises the retry ladder
            return "calc.py\n<<<<<<< SEARCH\ndef nothing_like_this():\n    pass\n=======\nx = 1\n>>>>>>> REPLACE\n"
        return ("calc.py\n<<<<<<< SEARCH\ndef add(a, b):\n    return a + b\n=======\ndef add(a, b):\n    return a + b\n\n\n"
                "def subtract(a, b):\n    return a - b\n>>>>>>> REPLACE\n")
    return "{}"


def serve(state):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = json.dumps({"data": [{"id": "fake-coder"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            prompt = req["messages"][-1]["content"]
            if len(req["messages"]) > 2:  # a validator retry: repeat the original request's answer
                prompt = req["messages"][1]["content"]
            if state.get("hang_edits") and "Change the existing code" in prompt and state.get("sub_edits", 0) >= 1:
                import time as _t
                _t.sleep(state["hang_edits"])  # a stuck shared endpoint
            text = reply_for(prompt, state)
            body = json.dumps({"choices": [{"message": {"content": text}}],
                               "usage": {"prompt_tokens": len(prompt) // 4, "completion_tokens": len(text) // 4}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def make_repo(root: Path):
    root.mkdir()
    (root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (root / "conftest.py").write_text("")
    (root / "tests").mkdir()
    (root / "tests" / "test_calc.py").write_text("from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    for cmd in (["git", "init", "-q", "-b", "main"], ["git", "add", "-A"], ["git", "commit", "-qm", "init"]):
        subprocess.run(cmd, cwd=root, check=True, env=env)


def test_full_run_with_change_request(tmp_path, monkeypatch):
    from test_floor import board
    scoreboard, posts = board()
    monkeypatch.setenv("FACTORY_TOKEN", "ft_test")
    repo = tmp_path / "repo"
    make_repo(repo)
    (repo / "README.md").write_text("# calc\n\nA tiny calculator.\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "readme"], cwd=repo, check=True)
    inbox = tmp_path / "inbox"
    state = {"inbox": str(inbox)}
    srv = serve(state)
    (tmp_path / "BRIEF.md").write_text("Add a subtract(a, b) function to calc.py.\n")
    py = sys.executable
    import socket
    sk = socket.socket()
    sk.bind(("127.0.0.1", 0))
    web_port = sk.getsockname()[1]
    sk.close()
    cfg = {
        "run": {"repo": str(repo), "brief": str(tmp_path / "BRIEF.md"), "budget_minutes": 4, "stop_new_tasks_min": 2,
                "final_gate_min": 1.8, "force_finalize_min": 0.5, "run_dir": str(tmp_path / "run")},
        "report": {"floor": {"url": f"http://127.0.0.1:{scoreboard.server_port}/v1/events"}},
        "browser": {"url": f"http://127.0.0.1:{web_port}/", "serve": f"{py} -m http.server {web_port} --bind 127.0.0.1",
                    "max_pages": 2},
        "models": {"endpoints": [{"name": "fake", "base_url": f"http://127.0.0.1:{srv.server_port}/v1"}],
                   "roles": {"plan": ["fake/fake-coder"], "edit": ["fake/fake-coder"]}, "retries": 2},
        "exec": {"install": "", "test": f"{py} -m pytest -q -rfE -p no:cacheprovider",
                 "test_one": f"{py} -m pytest -q -rfE -p no:cacheprovider {{files}}"},
        "cr": {"inbox": str(inbox), "poll_s": 0.3, "expect_count": 1},
        "tasks": {"worker": "pipeline"},
    }
    (tmp_path / "factory.yaml").write_text(yaml.safe_dump(cfg))
    c = config_mod.load(tmp_path / "factory.yaml")
    assert run(c) == 0
    srv.shutdown()

    st = json.loads((tmp_path / "run" / "state.json").read_text())
    assert st["phase"] == "done"
    by_title = {t["title"]: t for t in st["tasks"]}
    assert by_title["Add subtract"]["status"] == "passed"
    assert by_title["Add subtract"]["attempts"] == 2          # the wrong first answer was corrected
    assert by_title["Add multiply"]["status"] == "passed"
    assert by_title["Add multiply"]["cr_version"] == 2
    cr = st["crs"][0]
    assert cr["status"] == "applied" and cr["impact"]["added"] == ["R2"] and cr.get("green_at")
    src = (repo / "calc.py").read_text()
    assert "def subtract" in src and "def multiply" in src
    assert st["final"]["regressions"] == []
    assert st["final"]["tests"]["passed"] == 3

    rep = json.loads((repo / "factory-logs" / "report.json").read_text())
    assert rep["verdict"] == "PASS" and rep["human_interventions"] == 0
    assert verify_chain(repo / "factory-logs" / "events.jsonl")["ok"]
    log = subprocess.run(["git", "log", "--format=%s"], cwd=repo, capture_output=True, text=True).stdout
    assert "T01 [R1] Add subtract" in log and "proofline: run report" in log
    assert "Co-authored-by" not in log
    authors = set(subprocess.run(["git", "log", "--format=%an <%ae>"], cwd=repo, capture_output=True,
                                 text=True).stdout.split("\n")) - {""}
    authors -= {"t <t@t>"}
    assert authors == {"Proofline Factory <proofline-factory@users.noreply.github.com>"}
    assert st["browser"]["pages"] >= 1 and st["browser"]["ok"], st["browser"]
    assert "factory-logs/browser/page-01.png" in subprocess.run(["git", "ls-files"], cwd=repo, capture_output=True, text=True).stdout
    fm = (repo / "FACTORY.md").read_text()
    assert "- Browser: started the app and clicked through" in fm
    assert "How the factory works" in fm and "How it tested its own work" in fm and "Decisions" in fm and "got stuck" in fm
    readme = (repo / "README.md").read_text()
    assert readme.startswith("# calc") and "proofline:feature:start" in readme and "R2" in readme
    tracked = subprocess.run(["git", "ls-files"], cwd=repo, capture_output=True, text=True).stdout
    assert "FACTORY.md" in tracked and "factory-logs/transcripts/" in tracked
    scoreboard.shutdown()
    done = [p for p in posts if p["type"] == "done"]
    assert len(done) == 1 and done[0]["message"].startswith("PASS") and done[0]["auth"] == "Bearer ft_test"
    tags = subprocess.run(["git", "tag"], cwd=repo, capture_output=True, text=True).stdout
    assert "proofline/final" in tags and "proofline/cp-1" in tags
    v = subprocess.run(["sh", "factory-logs/verify.sh"], cwd=repo, capture_output=True, text=True)
    assert v.returncode == 0, v.stdout + v.stderr
    assert "chain OK" in v.stdout and "3 passed" in v.stdout
    # tamper with the committed evidence: verify must fail
    ev = repo / "factory-logs" / "events.jsonl"
    ev.write_text(ev.read_text().replace('"phase.plan"', '"phase.PLAN"', 1))
    v2 = subprocess.run(["sh", "factory-logs/verify.sh"], cwd=repo, capture_output=True, text=True, env=dict(os.environ, SKIP_TESTS="1"))
    assert v2.returncode != 0
