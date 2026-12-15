"""Supervisor + watchdog: the model hangs after the first task, the watchdog must finalize on time."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import yaml

from test_e2e import make_repo, serve

HERE = Path(__file__).resolve().parent.parent


def test_watchdog_finalizes_at_deadline(tmp_path):
    repo = tmp_path / "repo"
    make_repo(repo)
    inbox = tmp_path / "inbox"
    state = {"inbox": str(inbox), "hang_edits": 300}
    srv = serve(state)
    (tmp_path / "BRIEF.md").write_text("Add a subtract(a, b) function to calc.py.\n")
    py = sys.executable
    cfg = {
        "run": {"repo": str(repo), "brief": str(tmp_path / "BRIEF.md"), "budget_minutes": 1.5, "stop_new_tasks_min": 0.6,
                "final_gate_min": 0.55, "force_finalize_min": 0.9, "run_dir": str(tmp_path / "run")},
        "models": {"endpoints": [{"name": "fake", "base_url": f"http://127.0.0.1:{srv.server_port}/v1"}],
                   "roles": {"plan": ["fake/fake-coder"], "edit": ["fake/fake-coder"]}, "retries": 1, "timeout_s": 600},
        "exec": {"install": "", "test": f"{py} -m pytest -q -rfE -p no:cacheprovider",
                 "test_one": f"{py} -m pytest -q -rfE -p no:cacheprovider {{files}}"},
        "cr": {"inbox": str(inbox), "poll_s": 0.3, "expect_count": 1},
        "tasks": {"worker": "pipeline"},
    }
    (tmp_path / "factory.yaml").write_text(yaml.safe_dump(cfg))
    t0 = time.time()
    p = subprocess.run([str(HERE / "run.sh"), str(tmp_path / "factory.yaml")], capture_output=True, text=True, timeout=240,
                       env=dict(os.environ, PROOFLINE_SKIP_DOCTOR="1"))
    elapsed = time.time() - t0
    srv.shutdown()
    out = p.stdout + p.stderr
    st = json.loads((tmp_path / "run" / "state.json").read_text())
    assert st["phase"] == "done", out[-3000:]
    assert elapsed < 90, f"took {elapsed:.0f}s"
    kinds = [json.loads(l)["kind"] for l in (tmp_path / "run" / "events.jsonl").read_text().splitlines()]
    assert "watchdog.deadline" in kinds and "watchdog.finalize" in kinds
    assert (repo / "factory-logs" / "RUN_REPORT.html").exists()
    rep = json.loads((repo / "factory-logs" / "report.json").read_text())
    assert rep["verdict"] in ("PARTIAL", "PASS", "FAIL")
    assert any("watchdog" in x for x in rep["limitations"])
    # the half-done CR task was discarded: the tree is the last green checkpoint plus the evidence commit
    v = subprocess.run(["sh", "factory-logs/verify.sh"], cwd=repo, capture_output=True, text=True)
    assert v.returncode == 0, v.stdout + v.stderr
