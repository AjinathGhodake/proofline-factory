"""The factory asks a person (status waiting_on_human), takes the answer from `proofline answer`, or decides on
purpose when no answer comes. The browser check clicks through a real page."""
import json
import threading
import time
from types import SimpleNamespace

import pytest
import yaml

from proofline import cli, floor
from proofline.evidence import Evidence
from proofline.orchestrator import ask_human, clarifications


def fake_ctx(tmp_path, wait_s):
    rd = tmp_path / "run"
    rd.mkdir()
    cfg = {"run": {"run_dir": str(rd), "repo": str(tmp_path), "remote": "origin"}, "ask": {"wait_s": wait_s},
           "report": {"floor": {}}}
    st = {"phase": "spec", "assumptions": ["Prices are in INR", "Only admins can delete"], "tasks": []}

    def save():
        (rd / "state.json").write_text(json.dumps(st))
    save()
    return SimpleNamespace(cfg=cfg, state=st, run_dir=rd, ev=Evidence(rd, quiet=True), save=save, beat=lambda n="": None,
                           lock=threading.RLock()), cfg


def test_question_answered(tmp_path):
    ctx, cfg = fake_ctx(tmp_path, wait_s=20)
    (tmp_path / "factory.yaml").write_text(yaml.safe_dump({
        "run": {"repo": str(tmp_path), "run_dir": str(ctx.run_dir)},
        "models": {"endpoints": [{"name": "x", "base_url": "http://127.0.0.1:1/v1"}], "roles": {"plan": ["x/m"]}}}))
    seen = {}

    def human():
        time.sleep(1.5)
        seen["status"] = floor.snapshot(cfg)["status"]  # while the factory waits
        try:
            cli.main(["answer", str(tmp_path / "factory.yaml"), "Prices", "are", "in", "USD"])
        except SystemExit as e:
            seen["rc"] = e.code
    th = threading.Thread(target=human)
    th.start()
    t0 = time.time()
    ask_human(ctx)
    th.join()
    assert seen["status"] == "waiting_on_human" and seen["rc"] == 0
    assert time.time() - t0 < 15
    assert ctx.state["answers"] == ["Prices are in USD"]
    assert ctx.state["assumptions"][0].startswith("Human answer")
    assert "USD" in clarifications(ctx)
    assert (ctx.run_dir / "QUESTIONS.md").exists()
    hb = floor.snapshot(cfg)
    assert hb["status"] == "working" and hb["human_interventions"] == 1


def test_no_answer_decides_on_purpose(tmp_path):
    ctx, cfg = fake_ctx(tmp_path, wait_s=1)
    ask_human(ctx)
    kinds = [json.loads(l)["kind"] for l in (ctx.run_dir / "events.jsonl").read_text().splitlines()]
    assert kinds == ["human.question", "human.no_answer"]
    assert floor.snapshot(cfg)["status"] == "working" and not ctx.state.get("answers")


def test_ask_off_by_default(tmp_path):
    ctx, cfg = fake_ctx(tmp_path, wait_s=0)
    ask_human(ctx)
    assert not (ctx.run_dir / "events.jsonl").read_text().strip()


def test_browser_check_clicks_through(tmp_path):
    pytest.importorskip("playwright")
    from proofline.browser import check
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text('<html><head><title>Home</title></head><body><h1>Orders</h1><a href="/b.html">B</a></body></html>')
    (site / "b.html").write_text('<html><head><title>B</title></head><body><p>x</p><script>throw new Error("boom")</script></body></html>')
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    cfg = {"browser": {"url": f"http://127.0.0.1:{port}/", "serve": f"python3 -m http.server {port} --bind 127.0.0.1"}}
    r = check(cfg, site, tmp_path / "out")
    assert [p["title"] for p in r["pages"]] == ["Home", "B"]
    assert not r["ok"] and r["problems"] == [f"http://127.0.0.1:{port}/b.html: pageerror: boom"]
    assert (tmp_path / "out" / "page-01.png").stat().st_size > 1000
    assert json.loads((tmp_path / "out" / "report.json").read_text())["pages"][0]["status"] == 200


def test_browser_check_reports_app_down(tmp_path):
    from proofline.browser import check
    r = check({"browser": {"url": "http://127.0.0.1:9/", "serve": "exit 3", "ready_timeout_s": 5}}, tmp_path, tmp_path / "o")
    assert not r["ok"] and ("did not answer" in " ".join(r["problems"]) or r["skipped"])


def test_late_answer_applies_to_later_tasks(tmp_path):
    from proofline.orchestrator import absorb_late_answer, answer_path
    ctx, cfg = fake_ctx(tmp_path, wait_s=1)
    ask_human(ctx)  # times out
    assert not ctx.state.get("answers")
    assert absorb_late_answer(ctx) is False
    answer_path(cfg).write_text("Use 422 when the list is full")
    assert absorb_late_answer(ctx) is True and ctx.state["answers"] == ["Use 422 when the list is full"]
    assert "422" in clarifications(ctx)
    assert absorb_late_answer(ctx) is False  # applied once
    kinds = [json.loads(l)["kind"] for l in (ctx.run_dir / "events.jsonl").read_text().splitlines()]
    assert kinds[-1] == "human.answer_applied"
