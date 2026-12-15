"""Browser check: start the app, open it in a real browser like a person would, click through same-origin
links, take screenshots, and record console errors, page crashes and failed requests.

Config (`browser:` in factory.yaml): serve (command that starts the app, or empty if already running), url,
paths, max_pages, login ({path, fields: {selector: value}, submit}), ready_timeout_s.
Results go to <repo>/factory-logs/browser/ (report.json + PNGs). Needs `pip install playwright`; the browser is
the Playwright Chromium if installed, else any cached Chromium build, else the system Chrome.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import time
import urllib.request
from pathlib import Path
from urllib.parse import urljoin, urlparse

from .util import write_json


def _wait_up(url: str, timeout: float, proc=None) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if proc is not None and proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(url, timeout=3) as r:
                if r.status < 500:
                    return True
        except urllib.error.HTTPError as e:
            if e.code < 500:
                return True
        except Exception:
            pass
        time.sleep(1)
    return False


def _launch(pw):
    try:
        return pw.chromium.launch(headless=True)
    except Exception as first:
        cache = Path.home() / "Library/Caches/ms-playwright"
        if not cache.exists():
            cache = Path.home() / ".cache/ms-playwright"
        cands = sorted(cache.glob("chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium")) + \
            sorted(cache.glob("chromium-*/chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing")) + \
            sorted(cache.glob("chromium-*/chrome-linux*/chrome"))
        for exe in reversed(cands):
            try:
                return pw.chromium.launch(headless=True, executable_path=str(exe))
            except Exception:
                continue
        try:
            return pw.chromium.launch(headless=True, channel="chrome")
        except Exception:
            raise first


def _descendants(pid: int) -> list[int]:
    """Every process below pid (dev servers often start children in their own process groups)."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return []
    kids: dict[int, list[int]] = {}
    for line in out.splitlines():
        try:
            c, pp = map(int, line.split())
        except ValueError:
            continue
        kids.setdefault(pp, []).append(c)
    seen, todo = [], [pid]
    while todo:
        for c in kids.get(todo.pop(), []):
            if c not in seen:
                seen.append(c)
                todo.append(c)
    return seen


def stop_tree(proc):
    """Stop the served app completely: its process group and every descendant, TERM then KILL."""
    pids = _descendants(proc.pid)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except Exception:
            pass
        for pid in pids:
            try:
                os.kill(pid, sig)
            except Exception:
                pass
        try:
            proc.wait(8 if sig == signal.SIGTERM else 3)
        except Exception:
            pass
        pids = [p for p in pids if _alive(p)]
        if not pids and proc.poll() is not None:
            break


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _start(b: dict, root, out: Path, res: dict):
    """Start the app if it is not already up. Returns (process, log file, whether it answers)."""
    proc, log = None, None
    if b.get("serve") and not _wait_up(b["url"], 2):
        log = open(out / "serve.log", "w")
        proc = subprocess.Popen(b["serve"], shell=True, cwd=str(root), stdout=log, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, start_new_session=True, env=dict(os.environ, CI="1", BROWSER="none"))
    up = _wait_up(b["url"], float(b.get("ready_timeout_s") or 120), proc)
    if not up:
        res["problems"].append(f"the app did not answer at {b['url']}" + (" (serve exited)" if proc and proc.poll() is not None else ""))
    return proc, log, up


def _login(page, b: dict, res: dict):
    lg = b.get("login") or {}
    if not lg.get("path"):
        return
    # the API often starts a few seconds after the web server: retry, and say so if it never works
    login_url = urljoin(b["url"], lg["path"])
    signed_in = False
    for attempt in range(int(lg.get("tries") or 5)):
        page.goto(login_url, wait_until="networkidle", timeout=30000)
        for sel, val in (lg.get("fields") or {}).items():
            page.fill(sel, str(os.path.expandvars(val)))
        page.click(lg.get("submit") or "button[type=submit]")
        try:
            page.wait_for_url(lambda u: urlparse(u).path != urlparse(login_url).path, timeout=8000)
            signed_in = True
            break
        except Exception:
            time.sleep(3)
    page.wait_for_load_state("networkidle", timeout=30000)
    if not signed_in:
        res["problems"].append(f"login failed: still on {lg['path']} after {attempt + 1} tries")


class _Stop(Exception):
    """The journey cannot go on after this failed check."""


class Journey:
    """What a journey script gets: the signed-in page, the app's address, and check()/need() to record results."""

    def __init__(self, page, base: str, res: dict):
        self.page, self.base, self.res = page, base, res

    def check(self, name: str, ok, detail: str = "") -> bool:
        self.res["checks"].append({"name": name, "ok": bool(ok), "detail": "" if ok else str(detail)[:600]})
        if not ok:
            self.res["problems"].append(f"{name}: {detail}"[:700] if detail else name)
        return bool(ok)

    def need(self, name: str, ok, detail: str = ""):
        if not self.check(name, ok, detail):
            raise _Stop(name)


def journey(cfg: dict, root, out_dir) -> dict:
    """Use the running app the way its user would, with the Playwright script at `browser.journey` (a Python file with
    journey(t), see Journey). It belongs to the person who runs the factory: no model writes or changes it. Never raises."""
    b = cfg.get("browser") or {}
    res = {"ok": False, "checks": [], "problems": [], "api_errors": [], "skipped": None}
    if not b.get("url") or not b.get("journey"):
        res["skipped"] = "browser.journey not set"
        return res
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    proc = log = None
    try:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            res["skipped"] = "playwright is not installed (pip install playwright)"
            return res
        import runpy
        script = runpy.run_path(os.path.expanduser(b["journey"]))["journey"]
        proc, log, up = _start(b, root, out, res)
        if not up:
            return res
        with sync_playwright() as pw:
            br = _launch(pw)
            page = br.new_page(viewport={"width": 1400, "height": 1000})
            page.set_default_timeout(15000)
            _login(page, b, res)

            def failed(r):
                if r.status >= 400 and r.request.resource_type in ("fetch", "xhr"):
                    try:
                        body = r.text()[:300]
                    except Exception:
                        body = ""
                    res["api_errors"].append(f"{r.request.method} {urlparse(r.url).path} -> HTTP {r.status} {body}")
            page.on("response", failed)
            page.on("pageerror", lambda e: res["api_errors"].append(f"error in the page: {e}"[:300]))
            try:
                if not res["problems"]:
                    script(Journey(page, b["url"].rstrip("/"), res))
            except _Stop:
                pass
            except Exception as e:
                res["problems"].append(f"the journey stopped: {type(e).__name__}: {e}"[:500])
            try:
                page.screenshot(path=str(out / "journey.png"), full_page=True)
            except Exception:
                pass
            br.close()
        res["ok"] = bool(res["checks"]) and not res["problems"]
        return res
    except Exception as e:
        res["problems"].append(f"the journey crashed: {type(e).__name__}: {e}"[:400])
        return res
    finally:
        if proc:
            stop_tree(proc)
        if log:
            log.close()
        try:
            write_json(out / "journey.json", res)
        except Exception:
            pass


def check(cfg: dict, root, out_dir) -> dict:
    """Run the browser check. Never raises: problems come back in the result."""
    b = cfg.get("browser") or {}
    res = {"ok": False, "url": b.get("url"), "pages": [], "problems": [], "skipped": None}
    if not b.get("url"):
        res["skipped"] = "browser.url not set"
        return res
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    proc, log = None, None
    try:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            res["skipped"] = "playwright is not installed (pip install playwright)"
            return res
        proc, log, up = _start(b, root, out, res)
        if not up:
            return res
        origin = "{0.scheme}://{0.netloc}".format(urlparse(b["url"]))
        with sync_playwright() as pw:
            br = _launch(pw)
            page = br.new_page(viewport={"width": 1280, "height": 800})
            errors: list[str] = []
            page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}"[:300])
                    if m.type == "error" and not m.text.startswith("Failed to load resource") else None)  # 5xx: see response
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"[:300]))
            page.on("response", lambda r: errors.append(f"HTTP {r.status} {r.url}"[:300])
                    if r.status >= 500 and r.url.startswith(origin) else None)
            _login(page, b, res)
            queue = [urljoin(b["url"], p) for p in (b.get("paths") or ["/"])]
            seen: set[str] = set()
            maxp = int(b.get("max_pages") or 8)
            while queue and len(seen) < maxp:
                u = queue.pop(0).split("#")[0]
                if u in seen:
                    continue
                seen.add(u)
                before = len(errors)
                rec = {"url": u, "title": "", "status": None, "errors": [], "screenshot": None}
                try:
                    resp = page.goto(u, wait_until="networkidle", timeout=30000)
                    rec["status"] = resp.status if resp else None
                    rec["title"] = page.title()
                    shot = out / f"page-{len(seen):02d}.png"
                    page.screenshot(path=str(shot), full_page=True)
                    rec["screenshot"] = shot.name
                    rec["text_chars"] = len(page.inner_text("body") or "")
                    for h in page.eval_on_selector_all("a[href]", "els => els.map(e => e.href)"):
                        if h.startswith(origin) and h.split("#")[0] not in seen:
                            queue.append(h)
                except Exception as e:
                    rec["errors"].append(f"navigation: {e}"[:300])
                rec["errors"] += errors[before:]
                if rec.get("status") and rec["status"] >= 400:
                    rec["errors"].append(f"page answered HTTP {rec['status']}")
                if rec.get("text_chars") == 0:
                    rec["errors"].append("blank page")
                res["pages"].append(rec)
            br.close()
        res["problems"] += [f"{p['url']}: {e}" for p in res["pages"] for e in p["errors"]]
        res["ok"] = bool(res["pages"]) and not res["problems"]
        return res
    except Exception as e:
        res["problems"].append(f"browser check crashed: {type(e).__name__}: {e}"[:400])
        return res
    finally:
        if proc:
            stop_tree(proc)
        if log:
            log.close()
        try:
            write_json(out / "report.json", res)
        except Exception:
            pass
