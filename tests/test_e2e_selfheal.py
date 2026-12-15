"""E2E replay of the 12-12 dry run on a quantised local model: the spec repeats itself, the model writes a
self-contradicting acceptance test, and its edit replies loop. Proofline must dedupe the requirements, cut the
loop short, correct its own test once (guarded) and pass the task. A weakened test revision must be rejected."""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yaml

from proofline import config as config_mod
from proofline.orchestrator import run

REQ = '{"id":"R%d","text":"Provide double(x) returning 2 * x","acceptance":["WHEN double(2) THEN 4"]}'
BAD_TEST = ("FILE: tests/test_double.py\n```\nimport pytest\n\nfrom calc import double\n\n\n"
            "def test_double_two():\n    assert double(2) == 4\n\n\n"
            "def test_double_rejects_two():\n    with pytest.raises(ValueError):\n        double(2)\n```\n")
CODE = "calc.py\n<<<<<<< SEARCH\n=======\n\n\ndef double(x):\n    return 2 * x\n>>>>>>> REPLACE\n"


def answer(prompt: str, st: dict) -> str:
    if "Reply with exactly this JSON" in prompt:
        return '{"ok": true}'
    if "Turn this problem statement" in prompt:  # a looping model repeats the same requirement
        return '{"requirements":[' + ",".join(REQ % i for i in (1, 2, 3)) + "]}"
    if "Plan the work" in prompt:
        return ('{"tasks":[{"title":"Add double","requirements":["R1"],"files":["calc.py"],'
                '"test_file":"tests/test_double.py","steps":"Add double(x) to calc.py"}]}')
    if "Which files must be read" in prompt:
        return '{"files":["calc.py"]}'
    if "Write an automated test" in prompt:
        return BAD_TEST
    if "Decide whether the TEST itself is wrong" in prompt:
        st["reviews"] = st.get("reviews", 0) + 1
        if st["mode"] == "weak":  # tries to "fix" the test by making it trivially true
            return "REASON: simplify\nFILE: tests/test_double.py\n```\ndef test_a():\n    assert True\n\n\ndef test_b():\n    assert 1\n```\n"
        return ("REASON: test_double_rejects_two expects an error for valid input, which contradicts the requirement.\n"
                "FILE: tests/test_double.py\n```\nfrom calc import double\n\n\n"
                "def test_double_two():\n    assert double(2) == 4\n\n\n"
                "def test_double_negative():\n    assert double(-3) == -6\n```\n")
    if "Change the existing code" in prompt:
        return CODE + ">>>>>>> REPLACE\n" * 400  # correct edit, then a degenerate loop
    return "{}"


def serve(st):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            msgs = req["messages"]
            text = answer(msgs[1]["content"] if len(msgs) > 2 else msgs[-1]["content"], st)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                for i in range(0, len(text), 40):
                    chunk = {"choices": [{"delta": {"content": text[i:i + 40]}}]}
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
            except (BrokenPipeError, ConnectionResetError):
                pass  # the client hung up on a loop: expected

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _go(tmp_path, mode):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "calc.py").write_text("def inc(x):\n    return x + 1\n")
    (repo / "conftest.py").write_text("")
    (repo / "tests" / "test_calc.py").write_text("from calc import inc\n\n\ndef test_inc():\n    assert inc(1) == 2\n")
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    for c in (["git", "init", "-q", "-b", "main"], ["git", "add", "-A"], ["git", "commit", "-qm", "init"]):
        subprocess.run(c, cwd=repo, check=True, env=env)
    st = {"mode": mode}
    srv = serve(st)
    (tmp_path / "BRIEF.md").write_text("Add double(x) returning 2 * x.\n")
    py = sys.executable
    cfg = {
        "run": {"repo": str(repo), "brief": str(tmp_path / "BRIEF.md"), "budget_minutes": 4, "run_dir": str(tmp_path / "run"),
                "author_name": "T", "author_email": "t@example.com"},
        "models": {"endpoints": [{"name": "fake", "base_url": f"http://127.0.0.1:{srv.server_port}/v1"}],
                   "roles": {"plan": ["fake/m"], "edit": ["fake/m"]}},
        "exec": {"install": "", "test": f"{py} -m pytest -q -rfE -p no:cacheprovider",
                 "test_one": f"{py} -m pytest -q -rfE -p no:cacheprovider {{files}}"},
        "cr": {"inbox": str(tmp_path / "inbox"), "wait_for_cr": False},
        "tasks": {"worker": "pipeline"},
    }
    (tmp_path / "f.yaml").write_text(yaml.safe_dump(cfg))
    run(config_mod.load(tmp_path / "f.yaml"))
    srv.shutdown()
    s = json.loads((tmp_path / "run" / "state.json").read_text())
    events = [json.loads(l) for l in (tmp_path / "run" / "events.jsonl").read_text().splitlines()]
    calls = [json.loads(l) for l in (tmp_path / "run" / "llm_calls.jsonl").read_text().splitlines()]
    return s, events, calls, st, repo


def test_self_heal_contradictory_test_and_loops(tmp_path):
    s, events, calls, st, repo = _go(tmp_path, "good")
    assert len(s["requirements"]) == 1  # the repeated requirement was deduplicated
    t = s["tasks"][0]
    assert t["status"] == "passed", t.get("notes")
    assert st["reviews"] == 1
    rev = [e for e in events if e["kind"] == "task.test_revised"]
    assert rev and "contradicts" in rev[0]["data"]["reason"]
    assert "pytest.raises" not in (repo / "tests" / "test_double.py").read_text()
    edits = [c for c in calls if "edit" in c["tag"] and c["ok"]]
    full = len(CODE + ">>>>>>> REPLACE\n" * 400) // 4
    assert edits and all(c.get("loop_cut_chars") and c["completion_tokens"] < full // 5 for c in edits)  # cut early
    assert s["final"]["tests"]["passed"] == 3


def test_weakened_test_revision_is_rejected(tmp_path):
    s, events, calls, st, repo = _go(tmp_path, "weak")
    assert st["reviews"] == 1  # asked once only
    rej = [e for e in events if e["kind"] == "task.test_revision_rejected"]
    assert rej and "no longer tests the task" in rej[0]["data"]["reason"]
    assert not [e for e in events if e["kind"] == "task.test_revised"]
    assert s["tasks"][0]["status"] == "blocked"  # the contradictory test still stands, so it cannot pass
