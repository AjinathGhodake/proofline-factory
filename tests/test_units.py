import json

import pytest

from proofline.evidence import Evidence, verify_chain
from proofline.protocol import ParseError, apply_edits, extract_json, fuzzy_replace, parse_edits, strip_think
from proofline.spec import Invalid, bullets_fallback, order_cheapest_first, validate_reqs
from proofline.toolchain import is_test_path, parse_results


# ------------------------------------------------------------------ JSON salvage

@pytest.mark.parametrize("text", [
    '{"a": 1}',
    'Sure! Here it is:\n```json\n{"a": 1}\n```\nHope that helps',
    '<think>let me think {"a": 2}</think>{"a": 1}',
    "{'a': 1}",
    '{"a": 1,}',
    'prefix {"a": 1} suffix {"b": 2}',
    '{"a": 1, "list": [1, 2',  # truncated by max_tokens
])
def test_extract_json_salvages(text):
    obj = extract_json(text)
    assert obj["a"] == 1


def test_extract_json_python_literals():
    assert extract_json("{'ok': True, 'x': None}") == {"ok": True, "x": None}


def test_extract_json_fails_cleanly():
    with pytest.raises(ParseError):
        extract_json("no json here at all")


def test_strip_think_unclosed():
    assert strip_think("<think>abc</think> done") == "done"
    assert strip_think("reasoning...</think>answer") == "answer"


# ------------------------------------------------------------------ edit blocks

def test_parse_search_replace_with_path_and_fence():
    text = """Here is the change:
```python
src/app.py
<<<<<<< SEARCH
def a():
    return 1
=======
def a():
    return 2
>>>>>>> REPLACE
```
"""
    edits = parse_edits(text)
    assert len(edits) == 1
    assert edits[0].path == "src/app.py" and edits[0].kind == "replace"
    assert "return 2" in edits[0].text


def test_parse_file_block_and_bold_path():
    text = "FILE: **pkg/new.py**\n```python\nx = 1\n```\n\n**pkg/old.py**\n<<<<<<< SEARCH\na\n=======\nb\n>>>>>>> REPLACE\n"
    edits = parse_edits(text)
    assert [(e.path, e.kind) for e in edits] == [("pkg/new.py", "write"), ("pkg/old.py", "replace")]
    assert edits[0].text == "x = 1\n"


def test_fuzzy_whitespace_and_indent():
    content = "class A:\n    def f(self):\n        return 1   \n"
    out = fuzzy_replace(content, "def f(self):\n    return 1", "def f(self):\n    return 2")
    assert out == "class A:\n    def f(self):\n        return 2\n"


def test_fuzzy_near_match():
    content = "def total(items):\n    s = 0\n    for i in items:\n        s += i\n    return s\n"
    out = fuzzy_replace(content, "def total(items):\n    s = 0\n    for i in items:\n        s += i\n    return  s", "def total(items):\n    return sum(items)")
    assert out is not None and "sum(items)" in out


def test_fuzzy_no_match():
    assert fuzzy_replace("a\nb\n", "zzz\nyyy", "q") is None


def test_apply_edits_rejects_escape_and_forbidden(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    edits = parse_edits("FILE: ../evil.py\n```\nboom\n```\nFILE: .github/workflows/ci.yml\n```\nx\n```\n"
                        "a.py\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n>>>>>>> REPLACE\n")
    from proofline.gates import forbidden_reason
    applied, errs = apply_edits(tmp_path, edits, forbidden_reason)
    assert applied == ["a.py"]
    assert len(errs) == 2
    assert not (tmp_path.parent / "evil.py").exists()
    assert (tmp_path / "a.py").read_text() == "x = 2\n"


# ------------------------------------------------------------------ evidence

def test_chain_detects_tampering(tmp_path):
    ev = Evidence(tmp_path, quiet=True)
    for i in range(5):
        ev.emit("x", i=i)
    assert verify_chain(tmp_path / "events.jsonl")["ok"]
    lines = (tmp_path / "events.jsonl").read_text().splitlines()
    rec = json.loads(lines[2])
    rec["data"]["i"] = 99
    lines[2] = json.dumps(rec)
    (tmp_path / "events.jsonl").write_text("\n".join(lines) + "\n")
    res = verify_chain(tmp_path / "events.jsonl")
    assert not res["ok"] and "line 3" in res["error"]


def test_chain_continues_across_instances(tmp_path):
    Evidence(tmp_path, quiet=True).emit("a")
    Evidence(tmp_path, quiet=True).emit("b")
    assert verify_chain(tmp_path / "events.jsonl") == {"ok": True, "n": 2, "head": Evidence(tmp_path, quiet=True).head()}


# ------------------------------------------------------------------ toolchain parsing

def test_parse_pytest():
    out = "....F\nFAILED tests/test_a.py::test_x - assert 1 == 2\n1 failed, 4 passed in 0.12s\n"
    r = parse_results(out, 1)
    assert (r["passed"], r["failed"], r["failing"]) == (4, 1, ["tests/test_a.py::test_x"])


def test_parse_jest():
    r = parse_results("Tests:       1 failed, 4 passed, 5 total\n", 1)
    assert (r["passed"], r["failed"]) == (4, 1)


def test_parse_maven():
    r = parse_results("[INFO] Tests run: 10, Failures: 1, Errors: 0, Skipped: 2\n", 1)
    assert (r["passed"], r["failed"], r["skipped"]) == (7, 1, 2)


def test_is_test_path():
    assert is_test_path("tests/test_a.py") and is_test_path("src/a.test.ts") and is_test_path("pkg/a_test.go")
    assert is_test_path("src/test/java/AppTest.java") and not is_test_path("src/app.py")


# ------------------------------------------------------------------ spec

def test_validate_reqs_normalizes():
    out = validate_reqs([{"text": "Do X", "acceptance": "WHEN a THEN b"}, {"id": "r7", "description": "Do Y"}])
    assert [r["id"] for r in out["requirements"]] == ["R1", "R7"]
    assert out["requirements"][1]["acceptance"]


def test_validate_reqs_rejects_empty():
    with pytest.raises(Invalid):
        validate_reqs({"requirements": []})


def test_bullets_fallback():
    out = bullets_fallback("Build:\n- add login\n- add logout\n")
    assert [r["text"] for r in out["requirements"]] == ["add login", "add logout"]


def test_order_respects_deps():
    ts = [{"title": "a", "files": ["x", "y"], "new_files": [], "deps": []},
          {"title": "b", "files": ["z"], "new_files": [], "deps": [1]}]
    assert [t["title"] for t in order_cheapest_first(ts)] == ["a", "b"]


# ------------------------------------------------------------------ review fixes

def test_crashed_suite_is_a_regression_even_with_baseline_failures():
    from proofline.gates import regressions
    base = {"failing": ["tests/a.py::x"], "parsed": True, "passed": 5, "failed": 1, "errors": 0, "code": 1}
    crashed = {"failing": [], "parsed": False, "code": 4, "passed": 0, "failed": 0, "errors": 0}
    assert regressions(base, crashed)
    same = {"failing": ["tests/a.py::x"], "parsed": True, "code": 1, "passed": 6, "failed": 1, "errors": 0}
    assert regressions(base, same) == []


def test_skip_markers_no_false_positive_on_fit():
    from proofline.gates import JS_EXT, SKIP_ADDED, SKIP_ADDED_JS
    assert not SKIP_ADDED.match("+    model.fit(X, y)") and not SKIP_ADDED.match("+def fit(self):")
    assert SKIP_ADDED_JS.match("+  fit('x', () => {})") and "a.test.ts".endswith(JS_EXT)
    assert SKIP_ADDED.match("+@pytest.mark.skip")


def test_green_ignores_baseline_failures():
    from proofline.worker import _green
    r = {"code": 1, "parsed": True, "passed": 3, "failing": ["t.py::old"]}
    assert _green(r, ["t.py::old"]) and not _green(r, [])


def test_crlf_preserved(tmp_path):
    (tmp_path / "w.py").write_bytes(b"a = 1\r\nb = 2\r\n")
    applied, errs = apply_edits(tmp_path, parse_edits("w.py\n<<<<<<< SEARCH\nb = 2\n=======\nb = 3\n>>>>>>> REPLACE\n"))
    assert applied == ["w.py"] and (tmp_path / "w.py").read_bytes() == b"a = 1\r\nb = 3\r\n"


def test_torn_line_tolerated(tmp_path):
    ev = Evidence(tmp_path, quiet=True)
    ev.emit("a")
    with open(tmp_path / "events.jsonl", "a") as f:
        f.write('{"seq": 2, "trunc')
    ev.emit("b")
    res = verify_chain(tmp_path / "events.jsonl")
    assert res["ok"] and res["n"] == 2 and res["torn_lines"] == 1


def test_unclosed_think_is_empty():
    assert strip_think("<think>endless reasoning that ran out of tokens") == ""


def test_placeholder_path_mapped(tmp_path):
    (tmp_path / "lib.py").write_text("x = 1\n")
    edits = parse_edits("path/to/file.ext\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n>>>>>>> REPLACE\n")
    applied, errs = apply_edits(tmp_path, edits, default_path="lib.py")
    assert applied == ["lib.py"] and (tmp_path / "lib.py").read_text() == "x = 2\n"


def test_acceptance_test_goes_to_a_new_file(tmp_path):
    from types import SimpleNamespace
    from proofline.worker import guess_test_file
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_library.py").write_text("")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.test.ts").write_text("")
    ctx = SimpleNamespace(root=tmp_path, tc={"framework": "pytest"})
    t = {"id": "T03", "test_file": "tests/test_library.py", "files": ["library.py"], "new_files": []}
    assert guess_test_file(ctx, t, ["library.py"]) == "tests/test_library_t03.py"
    t2 = {"id": "T04", "test_file": "src/a.test.ts", "files": [], "new_files": []}
    assert guess_test_file(ctx, t2, []) == "src/a.t04.test.ts"


def test_loop_detection_and_false_positives():
    from proofline.protocol import find_block_repeat, find_loop
    good = "lib.py\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n>>>>>>> REPLACE\n"
    loop = good + ">>>>>>> REPLACE\n" * 300
    cut = find_loop(loop)
    assert cut is not None and len(good) <= cut <= len(good) + 40
    from proofline.protocol import parse_edits
    assert len(parse_edits(loop[:cut])) == 1
    js = '{"requirements":[' + ",".join('{"id":"R%d","text":"same requirement text here","acceptance":["a"]}' % i for i in range(1, 40))
    cut = find_loop(js)
    assert cut is not None and cut < len(js) // 2
    tests = "\n".join(f"def test_{i}():\n    assert add({i}, {i}) == {2 * i}\n" for i in range(12))
    assert find_loop(tests) is None and find_block_repeat(tests) is None
    rep = good * 3
    assert find_block_repeat(rep) == 2 * len(good)
    echo = good + "\nTo create a new file, or to rewrite a whole file:\nFILE: x.py\n"
    assert find_block_repeat(echo) == len(good) + 1


def test_requirement_dedupe():
    from proofline.spec import validate_reqs
    r = {"requirements": [{"id": "R1", "text": "Borrow a book."}, {"id": "R2", "text": "Return a book"},
                          {"id": "R3", "text": "borrow a book"}]}
    assert [x["text"] for x in validate_reqs(r)["requirements"]] == ["Borrow a book.", "Return a book"]


def test_agent_rules_only_for_ui_tasks(tmp_path):
    from types import SimpleNamespace
    from proofline import config as config_mod, worker
    d = tmp_path / "apps" / "web" / "node_modules" / "@acme" / "ui-kit" / "agents"
    d.mkdir(parents=True)
    (d / "llms.txt").write_text("Use <Button variant=...>. Never pass className to kit components.\n")
    events = []
    ctx = SimpleNamespace(root=tmp_path, cfg={"context": config_mod.DEFAULTS["context"]},
                          ev=SimpleNamespace(emit=lambda k, **d: events.append(k)))
    worker._RULES_CACHE.clear()
    assert worker.agent_rules(ctx, ["apps/api/src/routes.ts"]) == ""
    txt = worker.agent_rules(ctx, ["apps/web/src/pages/List.tsx"])
    assert "Never pass className" in txt and "PROJECT UI RULES" in txt
    assert events == ["context.agent_rules"]


def test_pnpm_workspace_detection_and_parsing(tmp_path):
    import json as _j
    from proofline.toolchain import detect, parse_results, test_one_cmd
    (tmp_path / "package.json").write_text(_j.dumps({"name": "root", "scripts": {"test": "pnpm -r test"}}))
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (tmp_path / "pnpm-workspace.yaml").write_text("packages:\n  - 'apps/*'\n")
    for d in ("api", "web"):
        (tmp_path / "apps" / d).mkdir(parents=True)
        (tmp_path / "apps" / d / "package.json").write_text(_j.dumps({"scripts": {"test": "vitest run"},
                                                                      "devDependencies": {"vitest": "^4"}}))
    tc = detect(tmp_path, {"mode": "host"})
    assert tc["framework"] == "vitest" and tc["workspace"] == ["apps/api", "apps/web"]
    assert tc["test"] == "CI=1 pnpm test"
    cmd = test_one_cmd(tc, ["apps/web/src/List.test.tsx"])
    assert cmd == "CI=1 pnpm --filter ./apps/web run test src/List.test.tsx"
    two = test_one_cmd(tc, ["apps/api/a.test.ts", "apps/web/b.test.tsx"])
    assert two == ("rc=0; CI=1 pnpm --filter ./apps/api run test a.test.ts || rc=1; "
                   "CI=1 pnpm --filter ./apps/web run test b.test.tsx || rc=1; exit $rc")
    out = ("apps/api test:  \x1b[32m✓\x1b[39m src/a.test.ts (3 tests) 12ms\n"
           "apps/api test:       Tests  3 passed (3)\n"
           "apps/web test:  × src/List.test.tsx > shows rows 30ms\n"
           "apps/web test:       Tests  1 failed | 4 passed (5)\n")
    r = parse_results(out, 1)
    assert r["parsed"] and r["passed"] == 7 and r["failed"] == 1
    assert r["failing"] == ["src/List.test.tsx > shows rows"]


def test_models_without_key_are_skipped(tmp_path, monkeypatch):
    from proofline.llm import LLM
    cfg = {"models": {"endpoints": [{"name": "fast", "base_url": "https://fast.example/v1", "api_key_env": "PL_FAST_KEY"},
                                    {"name": "event", "base_url": "https://event.example/v1", "api_key_env": "PL_EVENT_KEY"}],
                      "roles": {"plan": ["fast/a", "event/b"], "edit": ["fast/a", "event/b"]},
                      "max_concurrency": 1, "retries": 1}}
    monkeypatch.setenv("PL_EVENT_KEY", "x")
    monkeypatch.delenv("PL_FAST_KEY", raising=False)
    assert LLM(cfg, tmp_path).models_for("edit") == ["event/b"]
    monkeypatch.setenv("PL_FAST_KEY", "y")
    assert LLM(cfg, tmp_path).models_for("edit") == ["fast/a", "event/b"]
    monkeypatch.delenv("PL_FAST_KEY")
    monkeypatch.delenv("PL_EVENT_KEY")
    assert LLM(cfg, tmp_path).models_for("edit") == ["fast/a", "event/b"]


def test_api_key_file(tmp_path, monkeypatch):
    from proofline.llm import LLM, endpoint_key
    kf = tmp_path / "k"
    kf.write_text("llm_abc\n")
    monkeypatch.delenv("PL_NOPE", raising=False)
    ep = {"name": "e", "base_url": "https://e.example/v1", "api_key_env": "PL_NOPE", "api_key_file": str(kf)}
    assert endpoint_key(ep) == "llm_abc"
    cfg = {"models": {"endpoints": [ep, {"name": "f", "base_url": "https://f.example/v1", "api_key_file": str(tmp_path / "missing")}],
                      "roles": {"edit": ["f/x", "e/y"]}, "max_concurrency": 1, "retries": 1}}
    assert LLM(cfg, tmp_path).models_for("edit") == ["e/y"]


def test_component_docs_follow_the_task_and_the_code(tmp_path):
    from types import SimpleNamespace
    from proofline import config as config_mod, worker
    kit = tmp_path / "apps" / "web" / "node_modules" / "@acme" / "ui-kit" / "agents"
    (kit / "components").mkdir(parents=True)
    (kit / "llms.txt").write_text("Never pass className.\n")
    for name, body in {"table": "Table guide", "data-table": "DataTable guide", "dialog": "Dialog guide",
                       "button": "Button guide", "index": "all"}.items():
        (kit / "components" / f"{name}.md").write_text(f"---\nname: {name}\n---\n# {body}\n")
    page = tmp_path / "apps" / "web" / "src" / "Orders.tsx"
    page.parent.mkdir(parents=True)
    page.write_text("export const Orders = () => <Button>Add</Button>\n")
    events = []
    ctx = SimpleNamespace(root=tmp_path, cfg={"context": config_mod.DEFAULTS["context"]},
                          ev=SimpleNamespace(emit=lambda k, **d: events.append((k, d))))
    worker._RULES_CACHE.clear()
    worker._DOCS_CACHE.clear()
    txt = worker.agent_rules(ctx, ["apps/web/src/Orders.tsx"], "Show orders in a data table; confirm delete in a dialog")
    assert "Never pass className" in txt
    assert "DataTable guide" in txt and "Dialog guide" in txt and "Button guide" in txt
    assert "name: table" not in txt and "# all" not in txt  # frontmatter stripped, index skipped
    picked = [d for k, d in events if k == "context.component_docs"][0]["components"]
    assert picked[0] == "button" or "data-table" in picked
    assert worker.agent_rules(ctx, ["apps/api/src/orders.ts"], "data table") == ""


def test_command_log_redacts_and_keeps_latest(tmp_path):
    from proofline.util import CmdResult, log_command, redact
    assert "llm_" in redact("token llm_abcdefghijkl here") and "abcdefghijkl" not in redact("token llm_abcdefghijkl here")
    assert "SECRETVALUE" not in redact("//npm.example.com/:_authToken=SECRETVALUE")
    log_command(tmp_path, "pnpm install", CmdResult(0, "done\nAuthorization: Bearer sk-abcdefghij123\n", 3.2))
    log_command(tmp_path, "CI=1 pnpm test", CmdResult(1, "Tests 1 failed | 4 passed (5)\n", 9.0))
    log = (tmp_path / "commands.log").read_text()
    assert "$ pnpm install" in log and "exit=1" in log and "abcdefghij123" not in log
    assert "4 passed" in (tmp_path / "test-latest.log").read_text()
    assert "pnpm install" in (tmp_path / "install-latest.log").read_text()


def test_suite_broken_detects_a_runner_that_runs_nothing():
    from proofline.orchestrator import suite_broken
    out = " MISSING DEPENDENCY  Cannot find dependency 'jsdom'\nError: [vitest-pool]: Failed to start forks worker\n"
    hints = suite_broken({"code": 1, "passed": 0, "failed": 0, "errors": 0, "output": out})
    assert hints and "jsdom" in hints[0]
    assert suite_broken({"code": 1, "passed": 11, "failed": 1, "output": "x"}) is None
    assert suite_broken({"code": 0, "passed": 0, "output": ""}) is None
    assert suite_broken({"code": 124, "timed_out": True, "output": ""}) is None


def test_blocked_tasks_get_one_retry_when_time_is_left():
    import time as _t
    from types import SimpleNamespace
    from proofline.orchestrator import requeue_blocked
    ev = []
    st = {"tasks": [{"id": "T01", "status": "blocked", "notes": ["failed after 3 attempts; Dialect needs to be supplied"]},
                    {"id": "T02", "status": "passed"},
                    {"id": "T03", "status": "blocked", "auto_retries": 2, "notes": ["x"]}]}
    left = {"s": 3600}
    ctx = SimpleNamespace(state=st, cfg={"tasks": {"retry_blocked": 1, "max_minutes": 12}}, save=lambda: None,
                          stop_new_at=lambda: _t.time() + left["s"], ev=SimpleNamespace(emit=lambda k, **d: ev.append(k)))
    assert requeue_blocked(ctx) is True
    t1 = st["tasks"][0]
    assert t1["status"] == "pending" and t1["retries"] == 1 and "Dialect" in t1["retry_context"]
    assert st["tasks"][2]["status"] == "blocked" and ev == ["task.retry"]  # T03 already used its retries
    t1["status"] = "blocked"
    t1["auto_retries"] = 2
    assert requeue_blocked(ctx) is False  # retries used up
    st["tasks"][0]["auto_retries"] = 0
    left["s"] = 120  # too little time left before stop-new-tasks
    assert requeue_blocked(ctx) is False


def test_phantom_imports(tmp_path):
    from proofline.worker import phantom_imports
    (tmp_path / "backend" / "controllers").mkdir(parents=True)
    (tmp_path / "backend" / "index.js").write_text("")
    (tmp_path / "backend" / "controllers" / "articles.js").write_text("")
    tf = ["backend/controllers/articles.test.js"]
    out = "Error: Cannot find module '../app'\nError: Cannot find module './articles'\nError: Cannot find module '../index'"
    assert phantom_imports(tmp_path, out, tf, []) == ["../app"]
    assert phantom_imports(tmp_path, "Cannot find module '../app'", tf, ["backend/app.js"]) == []  # planned
    assert phantom_imports(tmp_path, "Cannot find module 'supertest'", tf, []) == []  # a package, not a local file


def test_test_file_name_is_always_a_test_file(tmp_path):
    from types import SimpleNamespace
    from proofline.toolchain import is_test_path
    from proofline.worker import guess_test_file
    (tmp_path / "backend" / "controllers").mkdir(parents=True)
    (tmp_path / "backend" / "controllers" / "articles.js").write_text("module.exports = {}")
    (tmp_path / "backend" / "controllers" / "users.test.js").write_text("test('x', () => {})")
    ctx = SimpleNamespace(root=tmp_path, tc={"framework": "vitest"})
    t = {"id": "T02", "test_file": "backend/controllers/articles.js", "files": ["backend/controllers/articles.js"], "new_files": []}
    got = guess_test_file(ctx, t, [])
    assert got == "backend/controllers/articles.t02.test.js" and is_test_path(got)
    t["test_file"] = "backend/controllers/users.test.js"  # an existing test: a sibling, never appended to
    assert guess_test_file(ctx, t, []) == "backend/controllers/users.t02.test.js"


def test_require_vitest_removed_when_globals_on(tmp_path):
    from proofline.worker import normalize_test_imports
    (tmp_path / "vitest.config.js").write_text("export default { test: { globals: true } }")
    t = tmp_path / "backend" / "tests" / "a.test.js"
    t.parent.mkdir(parents=True)
    t.write_text("const { describe, it, expect } = require('vitest');\nconst x = require('../x');\ndescribe('a', () => {});\n")
    assert normalize_test_imports(tmp_path, ["backend/tests/a.test.js"]) == ["backend/tests/a.test.js"]
    assert t.read_text() == "const x = require('../x');\ndescribe('a', () => {});\n"
    (tmp_path / "vitest.config.js").write_text("export default { test: {} }")
    t.write_text("const { it } = require('vitest');\n")
    assert normalize_test_imports(tmp_path, ["backend/tests/a.test.js"]) == []  # no globals: left alone


def test_blocked_tasks_keep_retrying_up_to_the_limit(monkeypatch, tmp_path):
    import time as _t
    from types import SimpleNamespace
    from proofline import config as cm
    from proofline.orchestrator import requeue_blocked
    assert cm.DEFAULTS["tasks"]["retry_blocked"] == 2
    from proofline import orchestrator
    (tmp_path / "spec").mkdir()
    monkeypatch.setattr(orchestrator, "_plan", lambda ctx, reqs, extra="", max_tasks=None: [
        {"title": "a", "req_ids": ["R1"], "files": ["a.py"], "new_files": [], "test_file": "", "steps": "s", "deps": []},
        {"title": "b", "req_ids": ["R1"], "files": ["a.py"], "new_files": [], "test_file": "", "steps": "s", "deps": [1]}])
    st = {"tasks": [{"id": "T01", "status": "blocked", "req_ids": ["R1"], "notes": ["n"]}], "requirements": []}
    ctx = SimpleNamespace(state=st, cfg={"tasks": {"retry_blocked": 2, "max_minutes": 12}}, save=lambda: None,
                          run_dir=tmp_path,
                          stop_new_at=lambda: _t.time() + 3600, ev=SimpleNamespace(emit=lambda k, **d: None))
    rounds = 0
    while requeue_blocked(ctx):
        rounds += 1
        if st["tasks"][0]["status"] == "pending":
            st["tasks"][0]["status"] = "blocked"  # failed again
    assert rounds == 2 and st["tasks"][0]["status"] == "superseded" and st["tasks"][0]["auto_retries"] == 2


def test_resume_adopts_a_corrected_freeze_time():
    import time as _t
    import datetime as _dt
    from types import SimpleNamespace
    from proofline.orchestrator import adopt_config_freeze
    ev = []
    later = (_dt.datetime.now() + _dt.timedelta(hours=1)).strftime("%H:%M")
    st = {"phase": "spec", "started_at": _t.time() - 120, "hard_stop": _t.time() - 60}
    ctx = SimpleNamespace(state=st, cfg={"run": {"hard_stop": later, "stop_new_tasks_min": 10, "final_gate_min": 6,
                                                 "force_finalize_min": 3}},
                          ev=SimpleNamespace(emit=lambda k, **d: ev.append(k)))
    assert adopt_config_freeze(ctx) is True and st["hard_stop"] > _t.time() + 3000 and ev == ["run.freeze_updated"]
    assert adopt_config_freeze(ctx) is False  # already current
    st["phase"] = "done"
    st["hard_stop"] = 0
    assert adopt_config_freeze(ctx) is False  # a finished run is never reopened this way


def test_probe_reports_action_protocol(tmp_path, capsys):
    import argparse
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import yaml
    from proofline.cli import cmd_probe

    def server(good):
        # good: True, False (prose), "fail2" (500 on turn 2), "badold" (edit whose old is not in the file)
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                if "ACTION PROBE" not in body:
                    text = '{"ok": true, "n": 3}'
                elif not good:
                    text = "Sure, I will start by looking at calc.py."
                elif "[read calc.py" in body and good == "fail2":
                    self.send_response(500)
                    self.end_headers()
                    self.wfile.write(b"boom")
                    return
                elif "[read calc.py" in body:
                    old = "return a * b" if good == "badold" else "return a - b"
                    text = json.dumps({"action": "edit", "path": "calc.py", "old": old, "new": "return a + b"})
                else:
                    text = json.dumps({"action": "read", "path": "calc.py"})
                out = json.dumps({"choices": [{"message": {"content": text}}],
                                  "usage": {"prompt_tokens": 3, "completion_tokens": 1}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(out)
        s = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        return s
    good, bad, flaky, wrong = server(True), server(False), server("fail2"), server("badold")
    cfg = tmp_path / "proofline.yaml"
    cfg.write_text(yaml.safe_dump({
        "run": {"repo": str(tmp_path), "run_dir": str(tmp_path / "run")},
        "models": {"endpoints": [{"name": "good", "base_url": f"http://127.0.0.1:{good.server_port}/v1"},
                                 {"name": "bad", "base_url": f"http://127.0.0.1:{bad.server_port}/v1"},
                                 {"name": "flaky", "base_url": f"http://127.0.0.1:{flaky.server_port}/v1"},
                                 {"name": "wrong", "base_url": f"http://127.0.0.1:{wrong.server_port}/v1"}],
                   "roles": {"plan": ["good/m", "bad/m", "flaky/m", "wrong/m"], "edit": ["good/m", "bad/m", "flaky/m", "wrong/m"]},
                   "retries": 1, "timeout_s": 5}}))
    assert cmd_probe(argparse.Namespace(config=str(cfg))) == 0
    out = capsys.readouterr().out
    rows = {r["model"]: r for r in (json.loads(l) for l in out.splitlines() if l.startswith("{"))}
    assert rows["good/m"]["agent_loop"] is True
    assert rows["bad/m"]["agent_loop"] is False
    assert rows["flaky/m"]["agent_loop"] is False and rows["flaky/m"]["agent_loop_error"]
    assert rows["wrong/m"]["agent_loop"] is False
    assert "not for the agent loop: bad/m, flaky/m, wrong/m" in out
    for s in (good, bad, flaky, wrong):
        s.shutdown()


def test_probe_agent_loop_needs_only_the_llm():
    from types import SimpleNamespace
    from proofline.cli import _probe_agent_loop
    replies = [json.dumps({"action": "read", "path": "calc.py"}),
               json.dumps({"action": "edit", "path": "calc.py", "old": "return a - b", "new": "return a + b"})]
    llm = SimpleNamespace(chat=lambda role, msgs, max_tokens=None: SimpleNamespace(text=replies.pop(0)))
    assert _probe_agent_loop(llm) is True
