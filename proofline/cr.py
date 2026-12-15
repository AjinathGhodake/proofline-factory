"""Change-request detection. Pluggable sources polled in a background thread:
inbox folder, new commits on a git ref touching CR-like files, URLs (ETag/hash), GitHub issues."""
from __future__ import annotations

import fnmatch
import hashlib
import json
import queue
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

from . import messages
from .util import sha256_bytes

TEXT_SUFFIX = {".md", ".txt", ".rst", ".markdown", ".json", ".yaml", ".yml", ""}


class CRWatcher(threading.Thread):
    def __init__(self, ctx):
        super().__init__(daemon=True, name="cr-watcher")
        self.ctx = ctx
        self.c = ctx.cfg["cr"]
        self.q: queue.Queue = queue.Queue()
        self.stop_evt = threading.Event()
        st = ctx.state.setdefault("cr_watch", {})
        self.seen: set[str] = set(st.get("seen", []))
        self.inbox = Path(self.c["inbox"]) if self.c.get("inbox") else None
        if self.inbox:
            self.inbox.mkdir(parents=True, exist_ok=True)
        if "inbox_baseline" not in st:  # files already there at run start are not change requests
            st["inbox_baseline"] = [self._key_file(p) for p in self._inbox_files()]
            st["git_last"] = self._ref_sha()
            ctx.save()
        self.seen |= set(st["inbox_baseline"])
        self.git_last = st.get("git_last")
        self.etags: dict[str, str] = st.get("etags", {})
        self.url_hash: dict[str, str] = st.get("url_hash", {})
        self.gh_seen: set = set(st.get("gh_seen", []))
        self.gh_started = False

    # ---------------------------------------------------------------- helpers
    def _inbox_files(self):
        if not self.inbox or not self.inbox.exists():
            return []
        return sorted(p for p in self.inbox.iterdir() if p.is_file() and not p.name.startswith("."))

    @staticmethod
    def _key_file(p: Path) -> str:
        return f"inbox:{p.name}:{sha256_bytes(p.read_bytes())[:16]}"

    def _git(self, *args, timeout=60) -> str:
        p = subprocess.run(["git", *args], cwd=self.ctx.root, capture_output=True, text=True, timeout=timeout, errors="replace")
        return p.stdout if p.returncode == 0 else ""

    def _ref_sha(self) -> str | None:
        ref = self.c.get("git_ref")
        if not ref:
            return None
        return self._git("rev-parse", "--verify", "-q", ref).strip() or None

    def _matches(self, path: str) -> bool:
        name = Path(path).name
        return any(fnmatch.fnmatch(path, g) or fnmatch.fnmatch(name, g) for g in self.c.get("file_globs", []))

    def _found(self, key: str, source: str, text: str, ref: str = ""):
        if key in self.seen or not text.strip():
            return
        self.seen.add(key)
        cr = {"key": key, "source": source, "ref": ref, "text": text.strip()[:20000], "arrived_at": time.time(),
              "hash": sha256_bytes(text.encode())[:16]}
        with self.ctx.lock:  # persisted before it is queued: a crash cannot lose it
            self.ctx.state.setdefault("cr_pending", []).append(cr)
            self._persist()
            self.ctx.save()
        self.ctx.ev.emit("cr.detected", source=source, ref=ref, chars=len(text), hash=cr["hash"])
        if source == "inbox":  # a person's message: read it now so they see how it was read; act between tasks
            try:
                r = messages.route(self.ctx, cr["text"])
            except Exception as e:
                r = messages.fallback_route(f"{type(e).__name__}: {e}")
            with self.ctx.lock:
                cr["route"] = r  # the same dict as in cr_pending
                self.ctx.save()
            if r.get("kind") == "question":  # changes no state: answered at once, never queued
                try:
                    ans, outcome = messages.answer_question(self.ctx, cr["text"]), "answered"
                except Exception as e:  # never leave a question stuck in cr_pending or abort the poll
                    err = f"{type(e).__name__}: {e}"
                    ans, outcome = messages.couldnt_answer(self.ctx, cr["text"], err), f"could not answer: {err}"[:300]
                messages.record(self.ctx, cr, r, outcome, ans)
                self.ctx.save()
                return
        self.q.put(cr)

    def _persist(self):
        with self.ctx.lock:
            st = self.ctx.state.setdefault("cr_watch", {})
            st.update(seen=sorted(self.seen), git_last=self.git_last, etags=dict(self.etags),
                      url_hash=dict(self.url_hash), gh_seen=sorted(self.gh_seen))

    # ---------------------------------------------------------------- sources
    def poll_inbox(self):
        for p in self._inbox_files():
            try:
                self._found(self._key_file(p), "inbox", p.read_text(encoding="utf-8", errors="replace"), p.name)
            except OSError:
                pass

    def poll_git(self):
        if not self.c.get("git_ref"):
            return
        for r in self.c.get("git_remotes") or []:
            if r.get("url") and r.get("name") and not self._git("remote", "get-url", r["name"]).strip():
                self._git("remote", "add", r["name"], r["url"])
        remote = self.c["git_ref"].split("/", 1)[0]
        self._git("fetch", "-q", remote, timeout=90)
        sha = self._ref_sha()
        if not sha or sha == self.git_last:
            return
        if subprocess.run(["git", "merge-base", "--is-ancestor", sha, "HEAD"], cwd=self.ctx.root,
                          capture_output=True).returncode == 0:
            self.git_last = sha  # our own push moved the ref: not a change request
            return
        prev = self.git_last
        self.git_last = sha
        rng = f"{prev}..{sha}" if prev else sha
        changed = [l for l in self._git("diff", "--name-only", rng).splitlines() if l] if prev else \
            [l for l in self._git("show", "--name-only", "--pretty=format:", sha).splitlines() if l]
        cands = [f for f in changed if self._matches(f)]
        if not cands:  # ambiguous arrival: a new text doc counts (a false positive is cheaper than a miss)
            cands = [f for f in changed if Path(f).suffix.lower() in (".md", ".txt") and "readme" not in f.lower()]
        for f in cands:
            text = self._git("show", f"{sha}:{f}")
            self._found(f"git:{f}:{sha_short(text)}", "git", text, f"{self.c['git_ref']}:{f}")

    def poll_urls(self):
        for url in self.c.get("urls") or []:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "proofline"})
                if self.etags.get(url):
                    req.add_header("If-None-Match", self.etags[url])
                with urllib.request.urlopen(req, timeout=15) as r:
                    body = r.read().decode("utf-8", "replace")
                    et = r.headers.get("ETag")
                if et:
                    self.etags[url] = et
                h = sha_short(body)
                first = url not in self.url_hash
                if self.url_hash.get(url) != h:
                    self.url_hash[url] = h
                    if not first or self.c.get("url_first_is_cr"):
                        self._found(f"url:{url}:{h}", "url", body, url)
            except Exception:
                continue

    def poll_gh(self):
        repo = self.c.get("gh_repo")
        if not repo:
            return
        try:
            out = subprocess.run(["gh", "issue", "list", "-R", repo, "--state", "open", "--json", "number,title,body",
                                  "--limit", "20"], capture_output=True, text=True, timeout=30).stdout
            items = json.loads(out or "[]")
        except Exception:
            return
        if not self.gh_started and not self.ctx.state["cr_watch"].get("gh_baselined"):
            self.gh_seen |= {i["number"] for i in items}
            with self.ctx.lock:
                self.ctx.state["cr_watch"]["gh_baselined"] = True
        self.gh_started = True
        for i in items:
            if i["number"] not in self.gh_seen:
                self.gh_seen.add(i["number"])
                self._found(f"gh:{repo}#{i['number']}", "github-issue", f"{i['title']}\n\n{i.get('body') or ''}", f"{repo}#{i['number']}")

    def poll_once(self):
        for fn in (self.poll_inbox, self.poll_git, self.poll_urls, self.poll_gh):
            try:
                fn()
            except Exception as e:  # a broken source must never kill the run
                self.ctx.ev.emit("cr.source_error", source=fn.__name__, error=str(e)[:200])
        self._persist()

    def run(self):
        while not self.stop_evt.is_set():
            self.poll_once()
            self.stop_evt.wait(float(self.c.get("poll_s", 10)))

    def stop(self):
        self.stop_evt.set()

    def drain(self) -> list[dict]:
        out = []
        while True:
            try:
                out.append(self.q.get_nowait())
            except queue.Empty:
                return out


def sha_short(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]
