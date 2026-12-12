"""Separate watchdog process: kills a hung orchestrator (the supervisor restarts it) and, at the
force-finalize time, stops it and writes the report from the last green checkpoint."""
from __future__ import annotations

import os
import signal
import threading
import time
from pathlib import Path

from . import floor
from .evidence import Evidence
from .orchestrator import finalize, finalizing_flag
from .util import read_json


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _stop(pid: int, grace: float = 15):
    if not pid or pid == os.getpid() or not _alive(pid):
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    end = time.time() + grace
    while time.time() < end and _alive(pid):
        time.sleep(0.5)
    if _alive(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def main(cfg: dict) -> int:
    rd = Path(cfg["run"]["run_dir"])
    stale_s = max(900.0, float(cfg["exec"]["test_timeout_s"]) + 300)
    ev = Evidence(rd, quiet=True)
    rep = floor.Reporter(cfg)

    def report_loop():  # on its own thread, so heartbeats keep going while the watchdog finalizes
        while True:
            rep.tick()
            if (read_json(rd / "state.json", {}) or {}).get("phase") == "done":
                return
            time.sleep(5)
    threading.Thread(target=report_loop, daemon=True, name="floor").start()
    while True:
        st = read_json(rd / "state.json", {}) or {}
        if st.get("phase") == "done":
            return 0
        hb = read_json(rd / "heartbeat.json", {}) or {}
        hard = st.get("hard_stop")
        force_min = float((st.get("margins") or {}).get("force_finalize_min", cfg["run"]["force_finalize_min"]))
        if hard and time.time() >= hard - force_min * 60:
            finalizing_flag(cfg).write_text(str(time.time()))
            ev.emit("watchdog.deadline", note="stopping the orchestrator to finalize")
            _stop(int(hb.get("pid") or 0))
            try:
                return finalize(cfg, "deadline")
            finally:
                finalizing_flag(cfg).unlink(missing_ok=True)
        if hb.get("ts") and time.time() - hb["ts"] > stale_s and _alive(int(hb.get("pid") or 0)):
            ev.emit("watchdog.kill_stale", pid=hb.get("pid"), silent_s=round(time.time() - hb["ts"]), note=hb.get("note"))
            _stop(int(hb["pid"]))
        time.sleep(5)
