"""Detect how to install, test and lint the target repo; parse test output from common frameworks."""
from __future__ import annotations

import json
import re
import shlex
import shutil
from pathlib import Path

TEST_PATH = re.compile(
    r"(^|/)(tests?|__tests__)(/|$)|(^|/)spec/.+_spec\.rb$|(^|/)test_[^/]+\.py$|_test\.(py|go)$|"
    r"\.(test|spec)\.[cm]?[jt]sx?$|(^|/)[^/]*Tests?\.(java|kt|cs)$|(^|/)src/test/|(^|/)conftest\.py$")


def is_test_path(p: str) -> bool:
    return bool(TEST_PATH.search(p))


def _read(root: Path, name: str) -> str:
    try:
        return (root / name).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def detect(root, ex: dict) -> dict:
    """Returns a toolchain dict. Any field set in exec config (not 'auto') wins."""
    root = Path(root)
    docker = ex.get("mode") == "docker"
    tc = {"lang": "unknown", "framework": "unknown", "install": "", "test": "", "test_one": "", "lint": "",
          "py": "python" if docker else ".venv/bin/python"}
    if (root / "package.json").exists():
        pkg = {}
        try:
            pkg = json.loads(_read(root, "package.json"))
        except json.JSONDecodeError:
            pass
        deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
        script = (pkg.get("scripts") or {}).get("test", "")
        fw = ("vitest" if "vitest" in script or "vitest" in deps else
              "jest" if "jest" in script or "jest" in deps else
              "mocha" if "mocha" in script or "mocha" in deps else
              "node:test" if "node --test" in script else "npm")
        if (root / "pnpm-lock.yaml").exists():
            inst = "npx -y pnpm install --frozen-lockfile || npx -y pnpm install"
        elif (root / "yarn.lock").exists():
            inst = "npx -y yarn install --frozen-lockfile || npx -y yarn install"
        elif (root / "package-lock.json").exists():
            inst = "npm ci --no-audit --no-fund || npm install --no-audit --no-fund"
        else:
            inst = "npm install --no-audit --no-fund"
        one = {"vitest": "npx vitest run {files}", "jest": "npx jest --ci {files}", "mocha": "npx mocha {files}",
               "node:test": "node --test {files}"}.get(fw, "npm test --silent -- {files}")
        has_eslint = any(k.startswith("eslint") for k in deps) or any((root / f).exists() for f in (
            ".eslintrc", ".eslintrc.js", ".eslintrc.json", ".eslintrc.cjs", "eslint.config.js", "eslint.config.mjs"))
        tc.update(lang="node", framework=fw, install=inst,
                  test="npm test --silent" if script else one.replace(" {files}", ""), test_one=one,
                  lint="npx eslint {files}" if has_eslint else "",
                  typecheck="npm run typecheck --silent" if (pkg.get("scripts") or {}).get("typecheck") else "")
        pkgs = _workspace_packages(root)
        if pkgs and (root / "pnpm-lock.yaml").exists():
            # pnpm monorepo: run each package's own test script (it may load env, start setup), filtered to the files.
            fws = {d: _pkg_framework(root / d) for d in pkgs}
            if fw == "npm":
                fw = next((f for f in fws.values() if f != "npm"), "npm")
            tc.update(framework=fw, test="CI=1 pnpm test" if script else "CI=1 pnpm -r --if-present test",
                      test_one="{pnpm_pkgs}", workspace=[d for d in pkgs if fws[d] != "npm"] or pkgs)
            if any('"typecheck"' in _read(root / d, "package.json") for d in pkgs):
                tc["typecheck"] = "pnpm -r --no-bail --if-present run typecheck"  # every package, also after one fails
    elif any((root / f).exists() for f in ("pyproject.toml", "requirements.txt", "setup.py", "setup.cfg", "Pipfile")) \
            or list(root.glob("*.py")):
        py = tc["py"]
        if docker:
            parts = ["pip install -q pytest"]
            if (root / "requirements.txt").exists():
                parts.append("pip install -q -r requirements.txt")
            for extra in ("requirements-dev.txt", "requirements_dev.txt", "requirements-test.txt"):
                if (root / extra).exists():
                    parts.append(f"pip install -q -r {extra}")
            if (root / "pyproject.toml").exists() or (root / "setup.py").exists():
                parts.append("(pip install -q -e . || pip install -q .)")
        else:
            uvp = f"uv pip install -q -p {py}"
            parts = ["uv venv -q --allow-existing .venv", f"{uvp} pytest"]
            if (root / "requirements.txt").exists():
                parts.append(f"{uvp} -r requirements.txt")
            for extra in ("requirements-dev.txt", "requirements_dev.txt", "requirements-test.txt"):
                if (root / extra).exists():
                    parts.append(f"{uvp} -r {extra}")
            if (root / "pyproject.toml").exists() or (root / "setup.py").exists():
                parts.append(f"({uvp} -e . || {uvp} .)")
        base = f"{py} -m pytest -q -rfE -p no:cacheprovider"
        lint = f"{py} -m ruff check {{files}}" if "ruff" in _read(root, "pyproject.toml") else ""
        tc.update(lang="python", framework="pytest", install=" && ".join(parts), test=base,
                  test_one=base + " {files}", lint=lint)
    elif (root / "pom.xml").exists():
        tc.update(lang="java", framework="maven", install="mvn -q -B -DskipTests install",
                  test="mvn -q -B test", test_one="mvn -q -B test -Dtest={classes} -Dsurefire.failIfNoSpecifiedTests=false")
    elif (root / "build.gradle").exists() or (root / "build.gradle.kts").exists():
        gw = "./gradlew" if (root / "gradlew").exists() else "gradle"
        tc.update(lang="java", framework="gradle", install=f"{gw} assemble -q", test=f"{gw} test --console=plain",
                  test_one=f"{gw} test --console=plain --tests {{classes}}")
    elif (root / "go.mod").exists():
        tc.update(lang="go", framework="go", install="go mod download", test="go test ./...",
                  test_one="go test {pkgs}", lint="go vet ./...")
    for k in ("install", "test", "test_one", "lint", "typecheck"):
        v = ex.get(k)
        if v and v != "auto":
            tc[k] = v
        elif v == "":
            tc[k] = ""
    return tc


def _workspace_packages(root: Path) -> list[str]:
    """Package dirs of a pnpm/npm workspace (relative), from pnpm-workspace.yaml or package.json workspaces."""
    globs = []
    ws = root / "pnpm-workspace.yaml"
    if ws.exists():
        globs = re.findall(r"^\s*-\s*['\"]?([^'\"\n#]+?)['\"]?\s*$", ws.read_text(encoding="utf-8", errors="replace"), re.M)
    else:
        try:
            w = json.loads(_read(root, "package.json")).get("workspaces") or []
            globs = w.get("packages", []) if isinstance(w, dict) else w
        except (json.JSONDecodeError, AttributeError):
            globs = []
    out = []
    for g in globs:
        if g.startswith("!"):
            continue
        for d in sorted(root.glob(g.rstrip("/"))):
            if (d / "package.json").exists() and "node_modules" not in d.parts:
                out.append(str(d.relative_to(root)))
    return out


def _pkg_framework(d: Path) -> str:
    try:
        pkg = json.loads((d / "package.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "npm"
    deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
    script = (pkg.get("scripts") or {}).get("test", "")
    return "vitest" if "vitest" in script or "vitest" in deps else "jest" if "jest" in script or "jest" in deps else "npm"


def test_one_cmd(tc: dict, files: list[str]) -> str:
    tpl = tc.get("test_one") or tc.get("test") or ""
    if tpl == "{pnpm_pkgs}":
        ws = sorted(tc.get("workspace") or [], key=len, reverse=True)
        owners: dict[str, list[str]] = {}
        for f in files:
            d = next((w for w in ws if f.startswith(w.rstrip("/") + "/")), None)
            if d:  # vitest/jest filters match paths relative to the package, not the repo
                owners.setdefault(d, []).append(f[len(d.rstrip("/")) + 1:])
        if not owners:
            return tc.get("test") or ""
        cmds = [f"CI=1 pnpm --filter ./{d} run test " + " ".join(shlex.quote(x) for x in fs) for d, fs in owners.items()]
        if len(cmds) == 1:
            return cmds[0]
        return "rc=0; " + " ".join(f"{c} || rc=1;" for c in cmds) + " exit $rc"
    if "{classes}" in tpl:
        classes = ",".join(Path(f).stem for f in files)
        return tpl.replace("{classes}", classes)
    if "{pkgs}" in tpl:
        pkgs = " ".join(sorted({"./" + str(Path(f).parent) for f in files}))
        return tpl.replace("{pkgs}", pkgs)
    if "{files}" in tpl:
        return tpl.replace("{files}", " ".join(shlex.quote(f) for f in files))
    return tpl


def wrap(cmd: str, root, ex: dict, container: str | None) -> tuple[str, dict]:
    """Return (command, extra env). Docker mode runs inside a long-lived container with the repo mounted."""
    if ex.get("mode") == "docker" and container:
        return f"docker exec -w /w {container} sh -c {shlex.quote(cmd)}", {"DOCKER_CONTEXT": ex.get("docker_context") or "desktop-linux"}
    return cmd, {}


def have(binary: str) -> bool:
    return shutil.which(binary) is not None


# --------------------------------------------------------------- result parsing

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def parse_results(out: str, code: int) -> dict:
    r = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0, "failing": [], "parsed": False, "code": code}
    out = ANSI.sub("", out)
    # vitest, one summary per package when a workspace runs them (pnpm may prefix lines with "<pkg> test: ")
    vt = re.findall(r"^(?:\S+ [\w:.-]+: )?\s*Tests\s+(\d+ (?:failed|passed|skipped|todo).*\(\d+\))\s*$", out, re.M)
    if vt:
        for line in vt:
            for n, k in re.findall(r"(\d+) (failed|passed|skipped|todo)", line):
                r[{"todo": "skipped"}.get(k, k)] += int(n)
        r["failing"] = sorted(set(x.strip() for x in re.findall(
            r"^(?:\S+ [\w:.-]+: )?\s*(?:×|✗|FAIL)\s+(.+?)(?:\s+\d+ms)?$", out, re.M)))[:200]
        r["parsed"] = True
        return r
    tail = "\n".join(out.splitlines()[-60:])
    # pytest summary: "3 failed, 10 passed, 1 skipped in 0.5s"
    m = re.findall(r"(\d+) (passed|failed|errors?|skipped|xfailed|xpassed|deselected)", tail)
    if m and re.search(r"(passed|failed|error).* in [\d.]+s", tail):
        for n, k in m:
            k = "errors" if k.startswith("error") else k
            if k in r:
                r[k] += int(n)
        r["failing"] = sorted(set(re.findall(r"^(?:FAILED|ERROR)\s+(\S+)", out, re.M)))
        r["parsed"] = True
        return r
    if "no tests ran" in tail:
        r["parsed"] = True
        return r
    # jest: "Tests:       1 failed, 4 passed, 5 total"
    m = re.search(r"^Tests:\s+(.*)$", tail, re.M)
    if m:
        for n, k in re.findall(r"(\d+) (failed|passed|skipped|todo)", m.group(1)):
            r[{"todo": "skipped"}.get(k, k)] += int(n)
        r["failing"] = sorted(set(x.strip() for x in re.findall(r"^\s*● (.+?)$", out, re.M) if "›" in x or True))[:200]
        r["parsed"] = True
        return r
    # vitest: "Tests  1 failed | 4 passed (5)"
    m = re.search(r"^\s*Tests\s+(.*\(\d+\))\s*$", tail, re.M)
    if m:
        for n, k in re.findall(r"(\d+) (failed|passed|skipped|todo)", m.group(1)):
            r[{"todo": "skipped"}.get(k, k)] += int(n)
        r["failing"] = sorted(set(x.strip() for x in re.findall(r"^\s*(?:×|✗|FAIL)\s+(.+?)(?:\s+\d+ms)?$", out, re.M)))[:200]
        r["parsed"] = True
        return r
    # mocha
    mp, mf = re.search(r"(\d+) passing", tail), re.search(r"(\d+) failing", tail)
    if mp or mf:
        r["passed"] = int(mp.group(1)) if mp else 0
        r["failed"] = int(mf.group(1)) if mf else 0
        r["failing"] = sorted(set(re.findall(r"^\s+\d+\) (.+)$", out, re.M)))[:200]
        r["parsed"] = True
        return r
    # node:test TAP
    mp, mf = re.search(r"^# pass (\d+)", tail, re.M), re.search(r"^# fail (\d+)", tail, re.M)
    if mp or mf:
        r["passed"] = int(mp.group(1)) if mp else 0
        r["failed"] = int(mf.group(1)) if mf else 0
        r["failing"] = sorted(set(re.findall(r"^not ok \d+ - (.+)$", out, re.M)))[:200]
        r["parsed"] = True
        return r
    # maven / gradle surefire
    ms = re.findall(r"Tests run: (\d+), Failures: (\d+), Errors: (\d+), Skipped: (\d+)", out)
    if ms:
        t, f, e, s = (int(x) for x in ms[-1])
        r.update(passed=t - f - e - s, failed=f, errors=e, skipped=s, parsed=True)
        r["failing"] = sorted(set(re.findall(r"^\[ERROR\]\s+(\w[\w.]*[.#]\w+)", out, re.M)))[:200]
        return r
    # go
    if re.search(r"^(ok|FAIL|---)\s", out, re.M):
        r["failing"] = sorted(set(re.findall(r"--- FAIL: (\S+)", out)))
        r["failed"] = len(r["failing"])
        r["passed"] = len(re.findall(r"--- PASS: ", out)) or len(re.findall(r"^ok\s", out, re.M))
        r["parsed"] = True
        return r
    return r
