"""Small shared helpers: time, atomic files, hashing, subprocess with process-group timeouts."""
from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path


def now() -> float:
    return time.time()


def iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts if ts is not None else time.time()))


def clock(ts: float | None = None) -> str:
    """12-hour wall clock, e.g. 3:42:07 PM."""
    s = time.strftime("%I:%M:%S %p", time.localtime(ts if ts is not None else time.time()))
    return s.lstrip("0")


def atomic_write(path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def write_json(path, obj) -> None:
    atomic_write(path, json.dumps(obj, indent=2, ensure_ascii=False, default=str) + "\n")


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class CmdResult:
    code: int
    out: str
    duration: float
    timed_out: bool = False


def run(cmd: str, cwd, timeout: float = 600, env: dict | None = None) -> CmdResult:
    """Run a shell command in its own process group; kill the whole group on timeout."""
    start = time.time()
    full_env = dict(os.environ)
    full_env.setdefault("CI", "true")
    if env:
        full_env.update(env)
    p = subprocess.Popen(
        cmd, cwd=str(cwd), shell=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True, env=full_env,
    )
    try:
        out, _ = p.communicate(timeout=timeout)
        return CmdResult(p.returncode, out or "", time.time() - start)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, _ = p.communicate()
        return CmdResult(124, (out or "") + f"\n[proofline] command timed out after {timeout:.0f}s", time.time() - start, True)


_PRIORITY = ("error", "fail", "assert", "exception", "traceback", "expected", "received", "cannot", "undefined", "not found")


def trim_output(text: str, max_chars: int = 6000) -> str:
    """Keep the useful part of a long test log: failure lines first, then head and tail."""
    if len(text) <= max_chars:
        return text
    lines = text.splitlines()
    tail = lines[-80:]
    head = lines[:20]
    hot = [l for l in lines[20:-80] if any(k in l.lower() for k in _PRIORITY)][:60]
    out = "\n".join(head + ["... [trimmed] ..."] + hot + ["... [trimmed] ..."] + tail)
    if len(out) > max_chars:
        out = out[: max_chars // 3] + "\n... [trimmed] ...\n" + out[-(2 * max_chars) // 3:]
    return out


_SECRET = re.compile(r"(llm_[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{8,}|github_pat_[A-Za-z0-9_]{8,}"
                     r"|_authToken=\S+|Bearer\s+\S+|xox[a-z]-[A-Za-z0-9-]{8,})")


def redact(text: str) -> str:
    """Mask things that look like keys or tokens before text is written to a log someone may read or share."""
    return _SECRET.sub(lambda m: m.group(0)[:4] + "…[redacted]", text)


def log_command(log_dir, cmd: str, res, max_chars: int = 20000, max_bytes: int = 20_000_000):
    """Append one command, its exit code, duration and output (tail) to log_dir/commands.log; also keep the last
    output of each kind (install / test / other) in its own file. Never raises."""
    try:
        d = Path(log_dir)
        d.mkdir(parents=True, exist_ok=True)
        out = res.out if len(res.out) <= max_chars else "[… earlier output cut …]\n" + res.out[-max_chars:]
        head = (f"\n===== {time.strftime('%I:%M:%S %p')}  exit={res.code}  {res.duration:.1f}s"
                f"{'  TIMED OUT' if getattr(res, 'timed_out', False) else ''}\n$ {cmd}\n")
        text = redact(head + out.rstrip() + "\n")
        log = d / "commands.log"
        if log.exists() and log.stat().st_size > max_bytes:
            log.replace(d / "commands.1.log")
        with open(log, "a", encoding="utf-8") as f:
            f.write(text)
        low = cmd.lower()
        kind = "install" if "install" in low else "test" if any(k in low for k in ("test", "vitest", "jest", "pytest")) else "last"
        (d / f"{kind}-latest.log").write_text(text, encoding="utf-8")
    except Exception:
        pass
