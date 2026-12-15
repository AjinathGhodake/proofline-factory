import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from proofline.agent_context import compact, nearest_test, opening_message
from proofline.config import DEFAULTS
from proofline.repo import list_files


class Ctx:
    def __init__(self, root):
        self.root = Path(root)
        self.cfg = {"exec": {}, "tasks": dict(DEFAULTS["tasks"]), "context": {}}
        self.tc = {"test": "pytest -q", "test_one": "pytest -q {files}", "lang": "python", "framework": "pytest"}
        self.state = {"requirements": [{"id": "R1", "text": "Subtract two numbers", "acceptance": ["3-1 is 2"]}]}

    def files(self):
        return list_files(self.root)


def _write(root, rel, text=""):
    p = Path(root) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def _git(root):
    subprocess.run("git init -q && git add -A", shell=True, cwd=root, check=True)


@pytest.fixture
def web_repo(tmp_path):
    r = tmp_path / "web"
    _write(r, "package.json", "{}")
    _write(r, "apps/web/package.json", "{}")
    _write(r, "apps/web/src/test/render.tsx", "export function renderRoutes() {}\n")
    _write(r, "apps/web/src/pages/orders/OrdersPage.tsx", "export const OrdersPage = () => null\n")
    _write(r, "apps/web/src/pages/orders/orders.helpers.ts", "export const h = 1\n")
    _write(r, "apps/web/src/pages/orders/OrdersPage.test.tsx",
           "import { renderRoutes } from '@/test/render'\nimport { h } from './orders.helpers'\n"
           "import { OrdersPage } from './OrdersPage'\nimport { x } from 'react'\n")
    _write(r, "apps/web/src/pages/voyages/VoyageDetailPage.tsx", "export const V = () => null\n")
    _write(r, "apps/web/src/components/Button.test.tsx", "import { b } from './Button'\n")
    _write(r, "apps/api/src/orders.test.ts", "import { a } from './orders'\n")
    _write(r, "apps/api/src/orders.ts", "export const a = 1\n")
    _git(r)
    return SimpleNamespace(root=r, ctx=Ctx(r))


@pytest.fixture
def ctx_stub(tmp_path):
    _write(tmp_path, "calc.py", "def add(a, b):\n    return a + b\n")
    _write(tmp_path, "tests/test_calc.py", "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    _git(tmp_path)
    c = Ctx(tmp_path)
    c.state["guidance_all"] = ["global hint"]
    return c


def task(**kw):
    return {"id": "T1", "title": "Add subtract", "steps": "add subtract() to calc.py", "req_ids": ["R1"],
            "files": ["calc.py"], "new_files": [], **kw}


def test_nearest_test_prefers_page_test_and_resolves_alias(web_repo):
    path, helpers = nearest_test(web_repo.ctx, "apps/web/src/pages/voyages/VoyageDetailPage.tsx")
    assert path == "apps/web/src/pages/orders/OrdersPage.test.tsx"
    assert "apps/web/src/test/render.tsx" in helpers
    assert "apps/web/src/pages/orders/orders.helpers.ts" in helpers
    assert len(helpers) <= 3


def test_nearest_test_stays_in_package(web_repo):
    path, _ = nearest_test(web_repo.ctx, "apps/api/src/orders.ts")
    assert path == "apps/api/src/orders.test.ts"


def test_nearest_test_none(tmp_path):
    _write(tmp_path, "a.py", "x = 1\n")
    _git(tmp_path)
    assert nearest_test(Ctx(tmp_path), "a.py") == ("", [])


def test_opening_message_has_history_and_guidance(ctx_stub):
    t = task(history=[{"attempt_no": 1, "models": ["a/m"], "steps": 12, "changed": ["calc.py"],
                       "last_gate": "acceptance test red: 0 passed, 1 failed"}],
             guidance=["use renderRoutes from @/test/render"])
    msg = opening_message(ctx_stub, t, "tests/test_sub_t01.py")
    assert "attempt 1" in msg and "acceptance test red" in msg and "renderRoutes" in msg
    assert "global hint" in msg
    assert "tests/test_sub_t01.py" in msg and '"action"' in msg
    assert "tests/test_calc.py" in msg and "$" not in msg.replace("$(", "")


def sys_msg():
    return {"role": "system", "content": "sys"}


def opening():
    return {"role": "user", "content": "open " * 50}


def turn(i, n):
    return [{"role": "assistant", "content": '{"action": "read"}'},
            {"role": "user", "content": f"[read f{i}.py 1-200 of 534]\n" + "x" * n}]


def test_compact_keeps_head_and_tail_and_stubs_middle():
    msgs = [sys_msg(), opening()] + [m for i in range(20) for m in turn(i, 4000)]
    out = compact(msgs, budget_tokens=6000, keep_last=6)
    assert out[:2] == msgs[:2] and out[-6:] == msgs[-6:]
    assert any("[elided; repeat the action" in m["content"] for m in out[2:-6])
    assert "[read f0.py 1-200 of 534] [elided; repeat the action if you need it again]" in out[2 + 1]["content"]
    assert sum(len(m["content"]) for m in out) // 4 <= 6000
    assert len(out) == len(msgs)


def test_compact_noop_under_budget():
    msgs = [sys_msg(), opening()] + turn(0, 100)
    assert compact(msgs, budget_tokens=6000) == msgs


def test_nearest_test_root_layout_sees_top_level_tests(tmp_path):
    _write(tmp_path, "pyproject.toml", "")
    _write(tmp_path, "proofline/x.py", "x = 1\n")
    _write(tmp_path, "tests/test_x.py", "from proofline import x\n")
    _git(tmp_path)
    assert nearest_test(Ctx(tmp_path), "proofline/x.py")[0] == "tests/test_x.py"


def test_opening_message_shows_retry_context(ctx_stub):
    t = task(retry_context="This task was tried before and did not pass. What went wrong last time: zebra broke.")
    assert "zebra broke" in opening_message(ctx_stub, t, "tests/test_sub_t01.py")


def test_opening_message_separates_files_to_create(ctx_stub):
    t = task(files=["calc.py"], new_files=["pkg/plan.py"])
    m = opening_message(ctx_stub, t, "tests/test_sub.py")
    look = next(ln for ln in m.splitlines() if ln.startswith("FILES TO LOOK AT FIRST"))
    new = next(ln for ln in m.splitlines() if ln.startswith("FILES THIS TASK CREATES"))
    assert "calc.py" in look and "pkg/plan.py" not in look
    assert "pkg/plan.py" in new and "do not exist yet" in new


def test_helper_imported_as_js_is_found_as_ts(tmp_path):
    _write(tmp_path, "package.json", "{}")
    _write(tmp_path, "api/package.json", "{}")
    _write(tmp_path, "api/src/app.ts", "export const a = 1\n")
    _write(tmp_path, "api/test/helpers.ts", "export const useApp = 1\n")
    _write(tmp_path, "api/test/auth.test.ts", 'import { useApp } from "./helpers.js"\n')
    _git(tmp_path)
    assert nearest_test(Ctx(tmp_path), "api/src/app.ts") == ("api/test/auth.test.ts", ["api/test/helpers.ts"])


def test_project_docs_reach_the_agent_and_respect_the_cap(tmp_path):
    from proofline.agent_context import project_docs
    _write(tmp_path, "README.md", "Read docs/ first.\n")
    _write(tmp_path, "docs/domain.md", "Net revenue = freight - cleaning.\n" + "x" * 3000)
    _write(tmp_path, "calc.py", "a = 1\n")
    _git(tmp_path)
    c = Ctx(tmp_path)
    c.cfg["context"] = dict(DEFAULTS["context"])
    t = {"id": "T01", "title": "x", "steps": "y", "req_ids": ["R1"], "files": ["calc.py"], "new_files": []}
    assert "Net revenue = freight - cleaning." in opening_message(c, t, "tests/test_x.py")
    c.cfg["context"]["docs_max_chars"] = 500
    assert "[cut: read docs/domain.md for the rest]" in project_docs(c) and len(project_docs(c)) < 700


def test_compaction_moves_in_blocks_so_the_prompt_start_is_stable():
    def conv(n):
        return [{"role": "system", "content": "s"}, {"role": "user", "content": "o"}] + [
            {"role": "assistant" if i % 2 == 0 else "user", "content": f"[h{i}]\n" + "x" * 4000} for i in range(n)]
    a, b = compact(conv(40), 28000), compact(conv(42), 28000)
    stubs = lambda ms: [i for i, m in enumerate(ms) if m["content"].endswith("again]")]  # noqa: E731
    assert stubs(a) and stubs(a) == stubs(b)


def test_old_file_rewrites_are_shortened_too():
    import json
    big = json.dumps({"action": "write", "path": "a.ts", "content": "y" * 8000})
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "o"}]
    for i in range(20):
        msgs += [{"role": "assistant", "content": big}, {"role": "user", "content": f"[write a.ts {i}]"}]
    out = compact(msgs, 10000)
    assert sum(len(m["content"]) for m in out) // 4 <= 10000
    old = json.loads(out[2]["content"])
    assert old["path"] == "a.ts" and "left out" in old["content"] and out[-2]["content"] == big
