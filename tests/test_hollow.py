"""A green test is not enough: `done` is refused for thrown-away code, dead controls and components nobody shows."""
import subprocess
from types import SimpleNamespace

import pytest

from proofline import gates
from proofline.agent_tools import apply_edit_text, first_action_end
from proofline.config import DEFAULTS, deep_merge
from proofline.orchestrator import Ctx

PAGE = "export function Page() {\n  return (\n" + "".join(f"    <Section{i} />\n" for i in range(30)) + "  );\n}\n"


@pytest.fixture
def web(tmp_path):
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src/Page.tsx").write_text(PAGE)
    git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=repo, check=True,  # noqa: E731
                                    capture_output=True)
    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-qm", "init")
    ctx = Ctx(deep_merge(DEFAULTS, {"run": {"repo": str(repo), "run_dir": str(tmp_path / "run")}}))
    base = ctx.git.head()

    def check(changes, /, **t):
        for p, text in changes.items():
            (repo / p).write_text(text)
        return gates.hollow(ctx, {"title": "Add a tab", "steps": "", "files": ["src/Page.tsx"], "kind": "build", **t}, base)
    return SimpleNamespace(check=check)


def with_line(line, imp=""):
    return imp + PAGE.replace("    <Section0 />\n", f"    <Section0 />\n    {line}\n")


def test_deleting_a_page_is_refused_unless_the_task_asks(web):
    small = "export function Page() {\n  return (\n    <h2>Plan</h2>\n  );\n}\n"
    assert "30 existing lines were deleted" in web.check({"src/Page.tsx": small})[0]
    assert web.check({"src/Page.tsx": small}, title="Remove the old sections") == []
    assert web.check({"src/Page.tsx": small}, kind="remove") == []


def test_moved_code_is_not_lost(web):
    moved = "export function Body() {\n  return (\n" + "".join(f"      <Section{i} />\n" for i in range(30)) + "  );\n}\n"
    page = 'import { Body } from "./Body";\nexport function Page() {\n  return (\n    <Body />\n  );\n}\n'
    assert web.check({"src/Page.tsx": page, "src/Body.tsx": moved}) == []


@pytest.mark.parametrize("line,bad", [
    ("<Button onClick={() => {}}>Go</Button>", True), ("<Button onClick={async (e) => { }}>Go</Button>", True),
    ('<Button onClick={() => toast("not implemented")}>Go</Button>', True),
    ("<Button onClick={() => save({})}>Go</Button>", False), ("<Button onClick={save}>Go</Button>", False)])
def test_dead_controls(web, line, bad):
    assert bool(web.check({"src/Page.tsx": with_line(line)})) is bad


def test_new_component_must_be_shown_somewhere(web):
    tab = "export default function Tab() { return <p>plan</p>; }\n"
    assert "no page or component imports it" in web.check({"src/Tab.tsx": tab})[0]
    assert web.check({"src/Tab.tsx": tab}, files=[], new_files=["src/Tab.tsx"]) == []  # a later task shows it
    assert web.check({"src/Tab.tsx": tab, "src/Page.tsx": with_line("<Tab />", 'import Tab from "@/Tab";\n')}) == []


def test_ambiguous_edit_shows_each_place():
    why = apply_edit_text("a();\n};\nb();\n};\n", "};", "x", "f.ts")[1]
    assert "matches 2 places" in why and "   1| a();" in why and "   3| b();" in why


def test_first_action_end():
    one = '{"action": "edit", "path": "a", "old": "}", "new": "{\\"action\\": 1}"}'
    assert first_action_end(one) == len(one)
    assert first_action_end(one + '{"action": "test"}[test a: 1 passed]') == len(one)
    assert first_action_end("ok: " + one + " more") == len("ok: " + one)
    for k in range(1, len(one)):
        assert first_action_end(one[:k]) is None
    assert first_action_end("<think>" + one) is None
    assert first_action_end("<think>" + one + "</think>" + one + "x") == len("<think></think>") + 2 * len(one)
