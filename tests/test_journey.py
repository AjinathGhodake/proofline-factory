"""The user journey: a Playwright script uses the real app; what fails becomes a task, and the run is not PASS until it works."""
import json
import socket
import time
from types import SimpleNamespace

import pytest

from proofline import browser, orchestrator, report
from proofline.config import DEFAULTS, deep_merge

SCRIPT = '''
def journey(t):
    t.page.goto(t.base + "/index.html")
    t.need("there is a Generate button", t.page.get_by_role("button", name="Generate").count() == 1)
    t.page.get_by_role("button", name="Generate").click()
    t.page.wait_for_timeout(300)
    t.need("a plan appears", "3P" in t.page.inner_text("body"), "the page shows: " + t.page.inner_text("body"))
    t.check("never reached when no plan appears", True)
'''
PAGE = "<html><body><button onclick=\"%s\">Generate</button><p id=p></p></body></html>"


@pytest.fixture
def site(tmp_path):
    pytest.importorskip("playwright")
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    (tmp_path / "site").mkdir()
    (tmp_path / "j.py").write_text(SCRIPT)
    cfg = {"browser": {"url": f"http://127.0.0.1:{port}/", "serve": f"python3 -m http.server {port} --bind 127.0.0.1",
                       "journey": str(tmp_path / "j.py")}}

    def go(onclick):
        (tmp_path / "site" / "index.html").write_text(PAGE % onclick)
        return browser.journey(cfg, tmp_path / "site", tmp_path / "out")
    return SimpleNamespace(go=go, out=tmp_path / "out", cfg=cfg)


def test_journey_passes_when_the_app_works(site):
    r = site.go("p.textContent='3P: full'")
    assert r["ok"] and [c["ok"] for c in r["checks"]] == [True, True, True]


def test_journey_stops_at_a_needed_step_and_reports_failed_requests(site):
    r = site.go("fetch('/api/plan')")
    assert not r["ok"] and len(r["checks"]) == 2
    assert r["problems"] == ["a plan appears: the page shows: Generate"]
    assert r["api_errors"][0].startswith("GET /api/plan -> HTTP 404")
    assert (site.out / "journey.png").exists() and json.loads((site.out / "journey.json").read_text())["ok"] is False


def test_a_broken_script_is_reported_not_raised(site, tmp_path):
    (tmp_path / "j.py").write_text("def journey(t):\n    t.page.click('#nothing', timeout=200)\n")
    r = site.go("")
    assert not r["ok"] and "the journey stopped" in r["problems"][0]


def test_off_without_a_journey(tmp_path):
    assert browser.journey({"browser": {"url": "http://x/"}}, tmp_path, tmp_path / "o")["skipped"]


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    results = []
    monkeypatch.setattr(browser, "journey", lambda *a: results.pop(0))
    head = ["sha1"]
    events = []
    (tmp_path / "spec").mkdir()
    c = SimpleNamespace(
        cfg=deep_merge(DEFAULTS, {"browser": {"url": "http://x/", "journey": "j.py", "journey_rounds": 2}}), root=tmp_path,
        run_dir=tmp_path, beat=lambda n: None, save=lambda: None, stop_new_at=lambda: time.time() + 3600,
        ev=SimpleNamespace(emit=lambda k, **d: events.append((k, d))), llm=SimpleNamespace(models_for=lambda r: ["a/m", "b/m"]),
        git=SimpleNamespace(head=lambda: head[0], name_status=lambda b: [("M", "src/a.ts"), ("A", "src/a.test.ts"), ("D", "src/b.ts")]),
        state={"start_sha": "s", "tasks": [], "requirements": [{"id": "R1"}, {"id": "R2", "status": "removed"}]})
    return SimpleNamespace(c=c, results=results, head=head, events=events)


BAD = {"ok": False, "checks": [{"name": "a plan appears", "ok": False, "detail": ""}], "problems": ["a plan appears: empty"],
       "api_errors": ["POST /plan -> HTTP 400 bad"], "skipped": None}
GOOD = {"ok": True, "checks": [{"name": "a plan appears", "ok": True, "detail": ""}], "problems": [], "api_errors": [], "skipped": None}


def test_a_failed_journey_becomes_a_task_until_the_rounds_run_out(ctx):
    ctx.results += [BAD, BAD, BAD]
    assert orchestrator.journey_task(ctx.c) is True
    t = ctx.c.state["tasks"][0]
    assert t["status"] == "pending" and t["files"] == ["src/a.ts"] and t["req_ids"] == ["R1"] and t["start_after"] == "a/m"
    assert "a plan appears: empty" in t["steps"] and "HTTP 400" in t["steps"]
    ctx.head[0] = "sha2"
    assert orchestrator.journey_task(ctx.c) is True
    ctx.head[0] = "sha3"
    assert orchestrator.journey_task(ctx.c) is False and len(ctx.c.state["tasks"]) == 2


def test_a_working_journey_adds_nothing_and_runs_once_per_commit(ctx):
    ctx.results.append(GOOD)
    assert orchestrator.journey_task(ctx.c) is False
    assert orchestrator.check_journey(ctx.c)["ok"] is True  # no second run: results is empty
    assert ctx.c.state["tasks"] == []


@pytest.mark.parametrize("journey,verdict", [(None, "PARTIAL"), ({"ok": False}, "PARTIAL"), ({"ok": True}, "PASS")])
def test_verdict_needs_a_working_journey(tmp_path, journey, verdict):
    (tmp_path / "events.jsonl").write_text('{"ts": 1, "kind": "x", "data": {}}\n')
    st = {"tasks": [{"id": "T1", "status": "passed", "title": "t"}], "requirements": [], "journey": journey}
    cfg = deep_merge(DEFAULTS, {"browser": {"journey": "j.py"}})
    r = report.build(SimpleNamespace(state=st, run_dir=tmp_path, cfg=cfg, root=tmp_path), {"sha": "a", "regressions": []})
    assert r["verdict"] == verdict
