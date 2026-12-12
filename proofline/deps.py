"""Missing test dependencies. When a test run fails only because a package is not installed (and the model cannot
fix that by editing code), the factory adds it as a dev dependency itself, then the caller reruns the tests.
Guarded: only names on an allowlist of well-known test helpers (extendable in config), at most a few per run,
and only if the registry has the package. The factory commits the manifest change like any other edit."""
from __future__ import annotations

import re
from pathlib import Path

# "Cannot find module 'x'", "Cannot find package 'x' imported from", vitest's "Cannot find dependency 'x'",
# "Failed to load url x (resolved id: x)", "Failed to resolve import "x" from"
_MISSING = [re.compile(p) for p in (
    r"Cannot find (?:module|package|dependency) ['\"]([^'\"]+)['\"]",
    r"Failed to resolve import ['\"]([^'\"]+)['\"]",
    r"Failed to load url ([^\s(]+) \(resolved id",
)]
_NAME = re.compile(r"^(@[a-z0-9][a-z0-9._~-]*/)?[a-z0-9][a-z0-9._~-]*$")

DEFAULT_ALLOW = [
    "supertest", "@types/supertest", "jsdom", "happy-dom", "msw", "nock", "sinon", "dotenv", "cross-env",
    "@testing-library/*", "@vitest/*", "vitest", "@playwright/test", "@types/*", "jest-environment-jsdom",
    "whatwg-fetch", "node-fetch", "undici",
]


def package_root(spec: str) -> str:
    """'lodash/fp' -> 'lodash', '@scope/pkg/sub' -> '@scope/pkg'."""
    parts = spec.split("/")
    return "/".join(parts[:2]) if spec.startswith("@") else parts[0]


def missing_packages(output: str) -> list[str]:
    found = []
    for rx in _MISSING:
        for m in rx.finditer(output or ""):
            spec = m.group(1).strip()
            if spec.startswith((".", "/", "~", "node:", "#", "virtual:")) or "\\" in spec:
                continue  # a local file or a built-in: a code problem, not a missing package
            name = package_root(spec)
            if _NAME.match(name) and name not in found:
                found.append(name)
    return found


def allowed(name: str, allow: list[str]) -> bool:
    for a in allow:
        if a.endswith("/*") and name.startswith(a[:-1]):
            return True
        if name == a:
            return True
    return False


def _owner_dir(ctx, files: list[str] | None) -> str | None:
    ws = ctx.tc.get("workspace") or []
    for f in files or []:
        for d in sorted(ws, key=len, reverse=True):
            if f == d or f.startswith(d.rstrip("/") + "/"):
                return d
    return None


def add_command(ctx, name: str, files: list[str] | None) -> str:
    root = Path(ctx.root)
    d = _owner_dir(ctx, files)
    if (root / "pnpm-lock.yaml").exists():
        return f"pnpm add -D {name}" + (f" --filter ./{d}" if d else " -w")
    if (root / "yarn.lock").exists():
        return f"npx -y yarn add -D {name}" if not d else f"npx -y yarn workspace $(node -p \"require('./{d}/package.json').name\") add -D {name}"
    return f"npm install -D --no-audit --no-fund {name}" + (f" -w {d}" if d else "")


def fix_missing(ctx, output: str, files: list[str] | None) -> list[str]:
    """Install allowed missing test packages. Returns the names installed (empty when nothing was done)."""
    cfg = ctx.cfg.get("deps") or {}
    if not cfg.get("auto_install", True) or ctx.tc.get("lang") != "node":
        return []
    st = ctx.state.setdefault("auto_installed", [])
    tried = ctx.state.setdefault("auto_install_tried", [])
    limit = int(cfg.get("max_per_run", 3))
    allow = list(DEFAULT_ALLOW) + list(cfg.get("allow") or [])
    done = []
    for name in missing_packages(output):
        if name in st or name in tried or len(st) >= limit:
            continue
        tried.append(name)
        if not allowed(name, allow):
            ctx.ev.emit("deps.not_allowed", package=name,
                        note="missing package is not on the auto-install allowlist; left to the model or a human")
            continue
        chk = ctx.sh(f"npm view {name} name", 60)
        if chk.code != 0 or name not in chk.out:
            ctx.ev.emit("deps.not_found", package=name)
            continue
        cmd = add_command(ctx, name, files)
        r = ctx.sh(cmd, float(ctx.cfg["exec"].get("install_timeout_s", 600)))
        ctx.ev.emit("deps.auto_install", package=name, cmd=cmd, code=r.code, seconds=round(r.duration, 1))
        if r.code == 0:
            st.append(name)
            done.append(name)
    if done:
        ctx.save()
    return done
