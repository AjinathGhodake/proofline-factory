from types import SimpleNamespace

from proofline import deps
from proofline.util import CmdResult
from proofline.worker import env_hint

VITEST = ("FAIL backend/controllers/articles.test.js\nError: Cannot find module 'supertest'\n"
          " MISSING DEPENDENCY  Cannot find dependency 'jsdom'\n"
          "Error: Cannot find module './helpers/local'\nError: Cannot find package '@testing-library/user-event/dist' imported\n"
          "Failed to resolve import \"lodash-made-up\" from src/x.ts\n")


def test_missing_packages_parsing():
    assert deps.missing_packages(VITEST) == ["supertest", "jsdom", "@testing-library/user-event", "lodash-made-up"]
    assert deps.missing_packages("Cannot find module 'node:fs'") == []
    assert deps.allowed("@testing-library/react", deps.DEFAULT_ALLOW) and not deps.allowed("lodash-made-up", deps.DEFAULT_ALLOW)


def fake(tmp_path, lock, workspace=None, view_ok=True):
    (tmp_path / lock).write_text("")
    cmds, events = [], []

    def sh(cmd, timeout):
        cmds.append(cmd)
        if cmd.startswith("npm view"):
            name = cmd.split()[2]
            return CmdResult(0 if view_ok else 1, name + "\n" if view_ok else "E404", 0.1)
        return CmdResult(0, "added 1 package", 0.5)
    return SimpleNamespace(root=tmp_path, cfg={"exec": {"install_timeout_s": 60}}, state={}, sh=sh,
                           tc={"lang": "node", "workspace": workspace or []}, save=lambda: None,
                           ev=SimpleNamespace(emit=lambda k, **d: events.append((k, d)))), cmds, events


def test_fix_missing_installs_only_allowed_and_existing(tmp_path):
    ctx, cmds, events = fake(tmp_path, "pnpm-lock.yaml", ["apps/api", "apps/web"])
    got = deps.fix_missing(ctx, VITEST, ["apps/api/src/routes.test.ts"])
    assert got == ["supertest", "jsdom", "@testing-library/user-event"]
    assert "pnpm add -D supertest --filter ./apps/api" in cmds
    assert deps.fix_missing(ctx, VITEST, ["apps/api/x.test.ts"]) == []  # once per package, max 3 per run
    ctx2, cmds2, events2 = fake(tmp_path, "pnpm-lock.yaml")
    assert deps.fix_missing(ctx2, "Failed to resolve import \"lodash-made-up\" from src/x.ts", None) == []
    assert [k for k, _ in events2] == ["deps.not_allowed"] and cmds2 == []  # never even looked up


def test_fix_missing_skips_unknown_and_respects_off(tmp_path):
    ctx, cmds, events = fake(tmp_path, "package-lock.json", view_ok=False)
    assert deps.fix_missing(ctx, "Cannot find module 'supertest'", None) == []
    assert not any(c.startswith("npm install") for c in cmds)
    ctx2, cmds2, _ = fake(tmp_path / "x" if (tmp_path / "x").mkdir() is None else tmp_path, "package-lock.json")
    ctx2.cfg["deps"] = {"auto_install": False}
    assert deps.fix_missing(ctx2, "Cannot find module 'supertest'", None) == [] and cmds2 == []


def test_npm_workspace_add_command(tmp_path):
    ctx, cmds, _ = fake(tmp_path, "package-lock.json", ["backend", "frontend"])
    assert deps.add_command(ctx, "supertest", ["backend/a.test.js"]) == "npm install -D --no-audit --no-fund supertest -w backend"
    assert deps.add_command(ctx, "supertest", ["x.test.js"]) == "npm install -D --no-audit --no-fund supertest"


def test_env_hint():
    assert "ENVIRONMENT/CONFIG" in env_hint("Error: Dialect needs to be explicitly supplied as of v4.0.0")
    assert "ENVIRONMENT/CONFIG" in env_hint("connect ECONNREFUSED 127.0.0.1:5432")
    assert env_hint("AssertionError: expected 403 to be 422") == ""
