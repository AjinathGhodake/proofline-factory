import os
import subprocess
import sys
from pathlib import Path

import pytest

from proofline.agent_tools import ACTIONS, Action, Toolbox, parse_action
from proofline.config import DEFAULTS
from proofline.protocol import ParseError
from proofline.repo import list_files
from proofline.util import run as run_cmd

SUB_TEST = "import calc\n\n\ndef test_sub():\n    assert calc.subtract(3, 1) == 2\n"
ADD_TEST = "from calc import add\n\n\ndef test_add_new():\n    assert add(1, 2) == 3\n"
PYTEST = f"{sys.executable} -m pytest -q -rfE -p no:cacheprovider"


class Git:
    def __init__(self, root):
        self.root = root

    def head(self):
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.root, capture_output=True, text=True).stdout.strip()


class Ctx:
    def __init__(self, root):
        self.root = root
        self.cfg = {"exec": {"test": PYTEST, "test_one": PYTEST + " {files}", "lint": "auto", "test_timeout_s": 120},
                    "tasks": dict(DEFAULTS["tasks"])}
        self.tc = {"test": PYTEST, "test_one": PYTEST + " {files}", "lint": "", "lang": "python"}
        self.state = {"baseline": {"failing": []}, "stale_tests": []}
        self.git = Git(root)

    def sh(self, cmd, timeout):
        return run_cmd(cmd, self.root, timeout)

    def files(self):
        return list_files(self.root)


def make_repo(root: Path):
    root.mkdir()
    (root / "calc.py").write_text("def add(a, b):\n    return a + b\n\n\ndef ident(a):\n    return a\n")
    (root / "conftest.py").write_text("")
    (root / "big.py").write_text("".join(f"x{i} = {i}\n" for i in range(450)))
    (root / "tests").mkdir()
    (root / "tests" / "test_calc.py").write_text("from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    for cmd in (["git", "init", "-q", "-b", "main"], ["git", "add", "-A"], ["git", "commit", "-qm", "init"]):
        subprocess.run(cmd, cwd=root, check=True, env=env)


@pytest.fixture
def tb(tmp_path):
    make_repo(tmp_path / "repo")
    ctx = Ctx(tmp_path / "repo")
    return Toolbox(ctx, {"id": "T1", "new_files": []}, ctx.git.head(), "tests/test_sub.py")


@pytest.fixture
def tb_red(tb):
    tb.run(Action("write", {"path": tb.test_file, "content": SUB_TEST}))
    tb.run(Action("test", {}))
    assert tb.red_seen
    return tb


def test_actions_listed():
    assert ACTIONS == ("read", "grep", "ls", "edit", "write", "test", "run", "plan", "done", "stuck")


def test_default_agent_commands():
    assert "git status" in DEFAULTS["tasks"]["agent_commands"]


def test_parse_action_takes_first_object():
    a = parse_action('Sure.\n{"action":"read","path":"a.py"}\n{"action":"ls","dir":"."}')
    assert a.name == "read" and a.args["path"] == "a.py" and "did not run" in a.note


def test_parse_action_rejects_unknown():
    with pytest.raises(ParseError, match="one of: read"):
        parse_action('{"action":"delete_everything"}')


def test_parse_action_rejects_missing_action_and_garbage():
    with pytest.raises(ParseError):
        parse_action('{"path":"a.py"}')
    with pytest.raises(ParseError):
        parse_action("no json here")


def test_read_pages_and_numbers(tb):
    o = tb.run(Action("read", {"path": "big.py"}))
    assert o.header == "[read big.py 1-200 of 450]" and "   1| " in o.text
    o = tb.run(Action("read", {"path": "big.py", "start": 201}))
    assert o.header == "[read big.py 201-400 of 450]"


def test_read_missing_and_fenced(tb):
    assert not tb.run(Action("read", {"path": "nope.py"})).ok
    assert not tb.run(Action("read", {"path": "../x"})).ok


def test_grep_and_ls(tb):
    o = tb.run(Action("grep", {"pattern": "def add"}))
    assert "calc.py:1:" in o.text and o.ok
    o = tb.run(Action("ls", {"dir": "."}))
    assert "calc.py" in o.text and "tests/" in o.text


def test_code_edit_refused_before_red_test(tb):
    o = tb.run(Action("edit", {"path": "calc.py", "old": "def add", "new": "def add"}))
    assert not o.ok and "failing test first" in o.text


def test_red_requires_loaded_test(tb):
    tb.run(Action("write", {"path": tb.test_file, "content": "import nope\n"}))
    o = tb.run(Action("test", {}))
    assert not tb.red_seen and "did not load" in o.text
    tb.run(Action("write", {"path": tb.test_file, "content": SUB_TEST}))
    tb.run(Action("test", {}))
    assert tb.red_seen and tb.red_snapshot[tb.test_file] == SUB_TEST


def test_green_first_run_marks_already(tb):
    tb.run(Action("write", {"path": tb.test_file, "content": ADD_TEST}))
    tb.run(Action("test", {}))
    assert tb.already_green and not tb.red_seen


def test_edit_then_green(tb_red):
    new = "def subtract(a, b):\n    return a - b\n\n\ndef ident(a):"
    o = tb_red.run(Action("edit", {"path": "calc.py", "old": "def ident(a):", "new": new}))
    assert o.ok and "calc.py" in tb_red.changed
    o = tb_red.run(Action("test", {}))
    assert o.ok and "1 passed" in o.text


def test_edit_ambiguous_old_is_refused(tb_red):
    o = tb_red.run(Action("edit", {"path": "calc.py", "old": "return a", "new": "return b"}))
    assert not o.ok and "2 places" in o.text


def test_edit_miss_shows_nearest_region(tb_red):
    o = tb_red.run(Action("edit", {"path": "calc.py", "old": "def ad(a, b):", "new": "x"}))
    assert not o.ok and "def add(a, b):" in o.text


def test_other_test_files_refused_unless_allowed(tb_red):
    o = tb_red.run(Action("write", {"path": "tests/test_calc.py", "content": ""}))
    assert not o.ok and "test file" in o.text
    tb_red.t["allow_test_edits"] = True
    assert tb_red.run(Action("write", {"path": "tests/test_calc.py", "content": "# ok\n"})).ok


def test_stale_test_may_be_written(tb_red):
    tb_red.ctx.state["stale_tests"] = ["tests/test_calc.py"]
    assert tb_red.run(Action("write", {"path": "tests/test_calc.py", "content": "# ok\n"})).ok


def test_paths_and_commands_are_fenced(tb_red):
    for p in ("../x.py", "/etc/passwd", ".env", "pnpm-lock.yaml"):
        assert not tb_red.run(Action("write", {"path": p, "content": "x"})).ok
    for c in ("git status; rm -rf .", "git diff && echo", "git log | head", "git status > f", "echo `id`", "echo $(id)", "rm -rf ."):
        assert not tb_red.run(Action("run", {"cmd": c})).ok
    assert tb_red.run(Action("run", {"cmd": "git status"})).ok


def test_plan_is_stored(tb):
    tb.run(Action("plan", {"todo": ["write test", "add subtract"]}))
    assert tb.todo == ["write test", "add subtract"]


def test_run_output_is_trimmed(tb):
    tb.ctx.cfg["tasks"]["agent_commands"] = ["python3 spam.py"]
    (Path(tb.ctx.root) / "spam.py").write_text("print('x' * 9000)\n")
    o = tb.run(Action("run", {"cmd": "python3 spam.py"}))
    assert "[trimmed]" in o.text


@pytest.mark.parametrize("c", [
    "git status & touch pwned", "git status &", "git status (id)", "git status {a,b}", "git status *",
    "git status\ntouch pwned", "git status ?", "git status 'a;b'",
])
def test_run_refuses_more_shell_syntax(tb_red, c):
    assert not tb_red.run(Action("run", {"cmd": c})).ok
    assert not (Path(tb_red.ctx.root) / "pwned").exists()


@pytest.mark.parametrize("c", [
    "git diff --output=out.txt", "git log --output out.txt", "git diff --no-index /etc/passwd calc.py",
    "tsc --noEmit --outFile x.js", "tsc --noEmit --outDir=../x", "git diff /etc/passwd", "git log ../x", "git log -o log_file=/tmp/x",
    "git diff --stat=/tmp/x",
])
def test_run_refuses_path_escaping_flags(tb_red, c):
    o = tb_red.run(Action("run", {"cmd": c}))
    assert not o.ok and ("not allowed" in o.text or "inside the repo" in o.text)
    assert not (Path(tb_red.ctx.root) / "out.txt").exists()


def test_git_folder_is_off_limits(tb_red):
    for act in (Action("write", {"path": ".git/hooks/pre-commit", "content": "x"}),
                Action("write", {"path": ".git/config", "content": "x"}),
                Action("read", {"path": ".git/config"}),
                Action("edit", {"path": ".git/config", "old": "a", "new": "b"})):
        assert not tb_red.run(act).ok


def test_test_action_path_is_fenced(tb_red):
    for p in ("calc.py", "tests/test_x.py; rm -rf .", "tests/$(id)_test.py", "../tests/test_x.py", "tests/te st.py"):
        o = tb_red.run(Action("test", {"path": p}))
        assert not o.ok and "test file path" in o.text or "inside the repo" in o.text
    assert tb_red.run(Action("test", {"path": "tests/test_calc.py"})).ok


def test_read_refuses_env_files(tb):
    (Path(tb.ctx.root) / ".env").write_text("SECRET=1\n")
    o = tb.run(Action("read", {"path": ".env"}))
    assert not o.ok and "SECRET" not in o.text


def test_symlink_escape_is_refused(tb, tmp_path):
    (tmp_path / "outside.txt").write_text("TOPSECRET\n")
    (tmp_path / "outdir").mkdir()
    (tmp_path / "outdir" / "f.txt").write_text("TOPSECRET\n")
    root = Path(tb.ctx.root)
    (root / "link.txt").symlink_to(tmp_path / "outside.txt")
    (root / "linkdir").symlink_to(tmp_path / "outdir")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    assert not tb.run(Action("read", {"path": "link.txt"})).ok
    assert not tb.run(Action("ls", {"dir": "linkdir"})).ok
    assert not tb.run(Action("grep", {"pattern": "TOPSECRET", "path": "linkdir"})).ok
    assert "0 matches" in tb.run(Action("grep", {"pattern": "TOPSECRET"})).text
    tb.red_seen = True
    assert not tb.run(Action("write", {"path": "linkdir/new.py", "content": "x"})).ok
    assert not (tmp_path / "outdir" / "new.py").exists()


def test_grep_and_ls_refuse_unsafe_paths(tb):
    for a in (Action("grep", {"pattern": "def", "path": "../x"}), Action("grep", {"pattern": "def", "dir": "/etc"}),
              Action("ls", {"dir": "../x"}), Action("ls", {"dir": "/etc"})):
        o = tb.run(a)
        assert not o.ok and "relative path" in o.text


def test_read_honours_end_and_caps(tb):
    o = tb.run(Action("read", {"path": "big.py", "start": 10, "end": 14}))
    assert o.header == "[read big.py 10-14 of 450]"
    o = tb.run(Action("read", {"path": "big.py", "start": 1, "end": 400}))
    assert o.header == "[read big.py 1-200 of 450]"


def test_grep_honours_glob_and_fences(tb):
    o = tb.run(Action("grep", {"pattern": "add", "glob": "*.py"}))
    assert "\ncalc.py:1" in o.text and "tests/test_calc.py" in o.text
    o = tb.run(Action("grep", {"pattern": "add", "glob": "tests/**/*.py"}))
    assert "tests/test_calc.py" in o.text and "\ncalc.py:" not in o.text
    o = tb.run(Action("grep", {"pattern": "add", "glob": "*.py", "path": "tests"}))
    assert "tests/test_calc.py" in o.text and "\ncalc.py:" not in o.text
    o = tb.run(Action("grep", {"pattern": "add", "path": "../x"}))
    assert not o.ok


def test_rewriting_the_acceptance_test_clears_already_green(tb):
    tb.run(Action("write", {"path": tb.test_file, "content": ADD_TEST}))
    tb.run(Action("test", {}))
    assert tb.already_green
    tb.run(Action("write", {"path": tb.test_file, "content": SUB_TEST}))
    assert not tb.already_green
    tb.run(Action("test", {}))
    assert tb.red_seen and not tb.already_green


def test_apply_edit_text_shared_rule():
    from proofline.agent_tools import apply_edit_text
    src = "def f():\n    return 1\n"
    assert apply_edit_text(src, "return 1", "return 2")[0] == "def f():\n    return 2\n"
    assert apply_edit_text(src, "def f():\nreturn 1", "def f():\n    return 2")[0] is not None  # indent drift
    assert apply_edit_text(src, "  \n", "x")[0] is None
    assert "not found" in apply_edit_text(src, "return 9", "x", "a.py")[1]
    assert "matches 2 places" in apply_edit_text("a\na\n", "a", "b")[1]


@pytest.mark.parametrize("path", [".GIT/config", ".Git/hooks/x", ".git./config", ".git​/config", ".git /config",
                                  "GIT~1/config", "sub/../.GIT/config"])
def test_git_folder_fence_ignores_case_and_ignorables(tb_red, path):
    cfg = Path(tb_red.ctx.root) / ".git" / "config"
    before = cfg.read_text()
    for act in (Action("write", {"path": path, "content": "[core]\n\tfsmonitor = touch pwned\n"}),
                Action("edit", {"path": path, "old": "[core]", "new": "[core]\n\tfsmonitor = touch pwned"}),
                Action("read", {"path": path})):
        o = tb_red.run(act)
        assert not o.ok and (".git folder is off limits" in o.text or "relative path" in o.text), o.text
    assert cfg.read_text() == before
    assert not (Path(tb_red.ctx.root) / ".GIT" / "hooks" / "x").exists()


def test_git_folder_fence_catches_aliases_of_the_real_folder(tb_red):
    import os as _os
    root = Path(tb_red.ctx.root)
    _os.symlink(root / ".git", root / "gitlink")
    o = tb_red.run(Action("write", {"path": "gitlink/hooks/post-commit", "content": "x"}))
    assert not o.ok and "off limits" in o.text
    assert not (root / ".git" / "hooks" / "post-commit").exists()


@pytest.mark.parametrize("c", ["tsc --noEmit --tsBuildInfoFile .git/config", "tsc --noEmit --outFile=.GIT/x",
                               "tsc --noEmit --tsBuildInfoFile=.Git/hooks/post-commit", "git log -- .git./config",
                               "git log -o log_file=.git/x", "git log --override-ini=log_file=.GIT/x",
                               "git log -o 'addopts=--log-file .git/x'"])
def test_run_refuses_git_folder_arguments(tb_red, c):
    o = tb_red.run(Action("run", {"cmd": c}))
    assert not o.ok and ("off limits" in o.text or "is not allowed" in o.text), o.text


@pytest.mark.parametrize("path", ["pkg", "pkg/", "x" * 300 + ".py"])
def test_write_os_errors_become_observations(tb_red, path):
    (Path(tb_red.ctx.root) / "pkg").mkdir()
    o = tb_red.run(Action("write", {"path": path, "content": "x = 1\n"}))
    assert not o.ok and "Error" in o.text, o.text


MISSING = [("../src/plan.js", ["src/plan.ts"], "Error: Cannot find module '../src/plan.js' imported from /x/tests/t.test.ts"),
           ("@/components/Plan", ["apps/web/src/components/Plan.tsx"], 'Error: Failed to resolve import "@/components/Plan" from "src/a.test.tsx"'),
           ("plan", ["pkg/plan.py"], "ModuleNotFoundError: No module named 'pkg.plan'")]


@pytest.mark.parametrize("_spec,planned,out", MISSING)
def test_test_failing_only_on_a_file_this_task_creates_is_red(tb, monkeypatch, _spec, planned, out):
    """The task creates the module, so its absence is the missing behaviour: refusing it as red deadlocks the task
    (no code edit before a red test, no loadable test before the code)."""
    from proofline import agent_tools
    tb.t["new_files"] = planned
    tb.run(Action("write", {"path": tb.test_file, "content": SUB_TEST}))
    monkeypatch.setattr(agent_tools.gates, "run_tests", lambda c, f=None: {"passed": 0, "failed": 0, "errors": 1, "code": 1, "output": out})
    o = tb.run(Action("test", {}))
    assert tb.red_seen and tb.red_snapshot[tb.test_file] == SUB_TEST
    assert planned[0] in o.text and "Create it now" in o.text
    assert tb.run(Action("write", {"path": planned[0], "content": "x = 1\n"})).ok


def test_missing_module_the_task_does_not_create_is_still_not_red(tb, monkeypatch):
    from proofline import agent_tools
    tb.t["new_files"] = ["src/plan.ts"]
    tb.run(Action("write", {"path": tb.test_file, "content": SUB_TEST}))
    for out in (MISSING[1][2], "Error: Cannot find module '../src/other.js'",
                MISSING[0][2] + "\nError: Cannot find package 'left-pad' imported from x"):
        monkeypatch.setattr(agent_tools.gates, "run_tests", lambda c, f=None, o=out: {"passed": 0, "failed": 0, "errors": 1, "code": 1, "output": o})
        o = tb.run(Action("test", {}))
        assert not tb.red_seen and "did not load" in o.text, out
    assert "src/plan.ts" in o.text  # says what the task does create


def test_name_missing_from_an_existing_python_module_is_red(tb):
    tb.run(Action("write", {"path": tb.test_file, "content": "from calc import subtract\n\n\ndef test_s():\n    assert subtract(3, 1) == 2\n"}))
    o = tb.run(Action("test", {}))
    assert tb.red_seen and "subtract" in o.text


def test_reading_a_file_this_task_creates_says_so(tb):
    tb.t["new_files"] = ["pkg/plan.py"]
    o = tb.run(Action("read", {"path": "pkg/plan.py"}))
    assert not o.ok and "this task creates it" in o.text


def test_extra_action_note_counts_actions_not_text():
    a = parse_action('{"action":"write","path":"a.ts","content":"dispatch({\\"action\\": \\"x\\"}) {\\"action\\": 1}"}')
    assert a.note == ""
    a = parse_action('{"action":"ls","dir":"a"}ok{"action":"ls","dir":"b"}{"action":"done"}')
    assert a.name == "ls" and "2 more" in a.note and "did not run" in a.note


def test_edit_that_changes_nothing_is_refused(tb_red):
    o = tb_red.run(Action("edit", {"path": "calc.py", "old": "def add", "new": "def add"}))
    assert not o.ok and "changes nothing" in o.text


def test_edit_shows_the_changed_lines(tb_red):
    o = tb_red.run(Action("edit", {"path": "calc.py", "old": "def add", "new": "def sub(a, b):\n    return a - b\n\n\ndef add"}))
    assert o.ok and "| def sub(a, b):" in o.text and "| def add" in o.text and o.text.startswith(o.header)
