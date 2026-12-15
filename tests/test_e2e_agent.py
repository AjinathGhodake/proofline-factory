"""End to end with the agent worker: a fake model that answers one JSON action per turn, a tiny repo, a full run."""
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yaml

from proofline import config as config_mod
from proofline.evidence import verify_chain
from proofline.orchestrator import run
from test_e2e import make_repo

SUB_TEST = "import calc\n\n\ndef test_subtract():\n    assert calc.subtract(5, 3) == 2\n"
AGENT = "each reply is exactly ONE JSON object"


def agent_reply(last: str) -> str:
    head = last.splitlines()[0] if last else ""
    if AGENT in last:  # the opening message: test first
        return json.dumps({"action": "write", "path": "tests/test_sub.py", "content": SUB_TEST})
    if head.startswith("[write tests/test_sub.py"):
        return 'I will run it now.\n{"action": "test"}'
    if head.startswith("[test tests/test_sub.py") and " 1 failed" in head:
        return json.dumps({"action": "edit", "path": "calc.py", "old": "    return a + b\n",
                           "new": "    return a + b\n\n\ndef subtract(a, b):\n    return a - b\n"})
    if head.startswith("[edit calc.py"):
        return '{"action": "test"}'
    if head.startswith("[test tests/test_sub.py") and " 0 failed" in head:
        return '{"action": "done", "summary": "added subtract"}'
    return '{"action": "stuck", "reason": "unexpected observation: ' + head[:60].replace('"', "'") + '"}'


def reply_for(messages: list) -> str:
    first, last = messages[1]["content"] if len(messages) > 1 else "", messages[-1]["content"]
    if AGENT in first:
        return agent_reply(last)
    prompt = first if len(messages) > 2 else last
    if "Reply with exactly this JSON" in prompt:
        return '{"ok": true}'
    if "Turn this problem statement into testable requirements" in prompt:
        return ('{"requirements":[{"id":"R1","text":"Provide subtract(a, b)",'
                '"acceptance":["WHEN subtract(5,3) THEN 2"]}],"assumptions":[]}')
    if "Plan the work" in prompt:
        return ('{"tasks":[{"title":"Add subtract","requirements":["R1"],"files":["calc.py"],"new_files":[],'
                '"test_file":"tests/test_sub.py","steps":"Add subtract(a, b) to calc.py","depends_on":[]}]}')
    return "{}"


def serve():
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, obj):
            body = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._send({"data": [{"id": "fake-coder"}]})

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            text = reply_for(req["messages"])
            self._send({"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 100, "completion_tokens": len(text) // 4}})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_agent_worker_full_run(tmp_path):
    repo = tmp_path / "repo"
    make_repo(repo)
    (repo / ".gitignore").write_text("__pycache__/\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "ignore"], cwd=repo, check=True)
    srv = serve()
    (tmp_path / "BRIEF.md").write_text("Add a subtract(a, b) function to calc.py.\n")
    py = sys.executable
    cfg = {
        "run": {"repo": str(repo), "brief": str(tmp_path / "BRIEF.md"), "budget_minutes": 4, "run_dir": str(tmp_path / "run")},
        "models": {"endpoints": [{"name": "fake", "base_url": f"http://127.0.0.1:{srv.server_port}/v1"}],
                   "roles": {"plan": ["fake/fake-coder"], "edit": ["fake/fake-coder"]}, "retries": 2},
        "exec": {"install": "", "test": f"{py} -m pytest -q -rfE -p no:cacheprovider",
                 "test_one": f"{py} -m pytest -q -rfE -p no:cacheprovider {{files}}"},
        "cr": {"inbox": str(tmp_path / "inbox"), "wait_for_cr": False},
    }
    (tmp_path / "factory.yaml").write_text(yaml.safe_dump(cfg))
    run(config_mod.load(tmp_path / "factory.yaml"))
    srv.shutdown()

    st = json.loads((tmp_path / "run" / "state.json").read_text())
    assert st["phase"] == "done"
    t = {x["title"]: x for x in st["tasks"]}["Add subtract"]
    assert t["status"] == "passed", t.get("notes")
    assert t["attempt_no"] == 1 and t["history"][-1]["steps"] == 5
    events = [json.loads(ln) for ln in (tmp_path / "run" / "events.jsonl").read_text().splitlines()]
    assert len([e for e in events if e["kind"] == "agent.step"]) >= 4
    assert verify_chain(tmp_path / "run" / "events.jsonl")["ok"]
    assert (tmp_path / "run" / "transcripts" / f"{t['id']}-a1-loop.json").exists()
    assert "def subtract" in (repo / "calc.py").read_text()
    log = subprocess.run(["git", "log", "--format=%s"], cwd=repo, capture_output=True, text=True).stdout
    assert f"{t['id']} [R1] Add subtract (tests:" in log
