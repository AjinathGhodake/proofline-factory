"""One model client for any OpenAI-compatible endpoint: egress allowlist, adaptive concurrency,
backoff honoring Retry-After, per-model circuit breaker, fallback chain, response cache, call log."""
from __future__ import annotations

import hashlib
import json
import os
import random
import ssl
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from .protocol import find_block_repeat, find_loop, strip_think
from .util import atomic_write, redact


class LLMError(Exception):
    pass


class EgressBlocked(LLMError):
    pass


class DeadlineHit(LLMError):
    pass


def _ssl_ctx():
    ctx = ssl.create_default_context()
    if os.path.exists("/etc/ssl/cert.pem"):  # python.org builds ship no CA bundle
        try:
            ctx.load_verify_locations("/etc/ssl/cert.pem")
        except Exception:
            pass
    return ctx


class Limiter:
    def __init__(self, limit: int):
        self.max = max(1, int(limit))
        self.limit = self.max
        self.active = 0
        self.ok = 0
        self.cv = threading.Condition()

    def __enter__(self):
        with self.cv:
            while self.active >= self.limit:
                self.cv.wait()
            self.active += 1

    def __exit__(self, *a):
        with self.cv:
            self.active -= 1
            self.cv.notify_all()

    def throttle(self):
        with self.cv:
            self.limit = max(1, self.limit // 2)
            self.ok = 0

    def success(self):
        with self.cv:
            self.ok += 1
            if self.ok >= 10 and self.limit < self.max:
                self.limit += 1
                self.ok = 0
                self.cv.notify_all()


@dataclass
class Reply:
    text: str
    model: str
    latency: float
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached: bool = False


class RateLimited(Exception):
    """A rate limit on a model that has a fallback after it: move on at once instead of waiting."""

    def __init__(self, msg: str, cool_s: float):
        super().__init__(msg)
        self.cool_s = cool_s


def endpoint_key(ep: dict) -> str:
    """The key from api_key_env, else api_key_file (a 0600 file holding only the key), else api_key."""
    if ep.get("api_key_env") and os.environ.get(ep["api_key_env"]):
        return os.environ[ep["api_key_env"]].strip()
    if ep.get("api_key_file"):
        try:
            return Path(os.path.expanduser(ep["api_key_file"])).read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return ep.get("api_key", "") or ""


def fit(messages: list[dict], budget_tokens: int) -> list[dict]:
    """Trim the longest messages in the middle until the estimate (chars/4) fits."""
    msgs = [dict(m) for m in messages]
    budget = max(1500, budget_tokens)
    total = lambda: sum(len(m["content"]) for m in msgs) // 4
    for _ in range(30):
        if total() <= budget:
            break
        i = max(range(len(msgs)), key=lambda j: len(msgs[j]["content"]))
        c = msgs[i]["content"]
        keep = max(600, len(c) - (total() - budget) * 4 - 400)
        if keep >= len(c):
            break
        msgs[i]["content"] = c[: keep // 2] + "\n...[truncated to fit the context window]...\n" + c[-keep // 2 :]
    return msgs


class LLM:
    def __init__(self, cfg: dict, run_dir, evidence=None, deadline: float | None = None):
        self.m = cfg["models"]
        self.endpoints = {e["name"]: e for e in self.m["endpoints"]}
        self.allow = {urlparse(e["base_url"]).hostname for e in self.m["endpoints"]}
        self.roles = self.m["roles"]
        self.limiter = Limiter(self.m["max_concurrency"])
        self.breaker: dict[str, list] = {}
        self.run_dir = Path(run_dir)
        self.cache = self.run_dir / "cache"
        self.cache.mkdir(parents=True, exist_ok=True)
        self.tdir = self.run_dir / "transcripts"
        self.tdir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.run_dir / "llm_calls.jsonl"
        self.ev = evidence
        self.ctx = _ssl_ctx()
        self.deadline = deadline
        self.lock = threading.Lock()
        self.recent: list[tuple[float, bool]] = []
        self.n = len(list(self.tdir.glob("*.json")))
        self.last_had_reasoning = False
        self.last_loop_cut = 0
        self.beat = None  # set by the orchestrator: heartbeat callback during long calls
        self._start_lock = threading.Lock()
        self.slow: dict[str, int] = {}
        self._started: set[str] = set()

    # -- routing
    def has_key(self, ref: str) -> bool:
        """An endpoint that names a key variable which is not set is skipped, so optional fast tiers can sit in
        the chain and only take part when their key is present."""
        ep = self.endpoints.get(ref.split("/", 1)[0]) or {}
        if not ep.get("api_key_env") and not ep.get("api_key_file"):
            return True
        return bool(endpoint_key(ep))

    def models_for(self, role: str) -> list[str]:
        refs = list(self.roles.get(role) or self.roles.get("edit") or [])
        for r in self.roles.values():
            for x in r:
                if x not in refs:
                    refs.append(x)
        usable = [r for r in refs if self.has_key(r)]
        return usable or refs  # none has a key: keep them all, so the error says which key is missing

    def degraded(self) -> bool:
        cutoff = time.time() - 300
        rec = [ok for ts, ok in self.recent if ts >= cutoff]
        return len(rec) >= 6 and rec.count(False) / len(rec) > 0.5

    def note_outcome(self, ok: bool):
        """Callers report parse success too, so degraded mode reflects usable answers."""
        with self.lock:
            self.recent.append((time.time(), ok))
            self.recent = self.recent[-200:]

    def chat(self, role: str, messages: list[dict], max_tokens: int | None = None,
             temperature: float | None = None, tag: str = "") -> Reply:
        mt = int(max_tokens or self.m["max_tokens"])
        messages = fit(messages, int(self.m["context_tokens"] * 0.8) - mt)
        temp = self.m["temperature"] if temperature is None else temperature
        last = None
        for _round in range(3):
            tried = False
            refs = [r for r in self.models_for(role) if not (self.breaker.get(r) and self.breaker[r][1] > time.time())]
            for i, ref in enumerate(refs):
                tried = True
                try:
                    r = self._call(ref, messages, mt, temp, tag, has_fallback=i < len(refs) - 1)
                    self.breaker[ref] = [0, 0]
                    self._note_speed(ref, r, has_fallback=i < len(refs) - 1)
                    return r
                except (EgressBlocked, DeadlineHit):
                    raise
                except RateLimited as e:
                    last = LLMError(str(e))
                    self.breaker[ref] = [0, time.time() + e.cool_s]
                    if self.ev:
                        self.ev.emit("llm.rate_limited", model=ref, cool_s=round(e.cool_s), error=str(e)[:200])
                    continue
                except LLMError as e:
                    last = e
                    if str(e).startswith(("http 401", "http 402", "http 403")):  # wrong key or no credit left:
                        self.breaker[ref] = [0, time.time() + 3600]           # it will not fix itself mid-run
                        if self.ev:
                            self.ev.emit("llm.key_rejected", model=ref, error=str(e)[:200])
                        continue
                    b = self.breaker.setdefault(ref, [0, 0])
                    b[0] += 1
                    if b[0] >= 3:
                        b[1] = time.time() + 60
                        b[0] = 0
                        if self.ev:
                            self.ev.emit("llm.breaker_open", model=ref, error=str(e)[:200])
            if tried:
                break
            # every model's breaker is open: wait for the first to close instead of failing instantly
            wake = min(b[1] for b in self.breaker.values() if b[1])
            wait = max(1.0, wake - time.time())
            if self.deadline and time.time() + wait > self.deadline:
                raise DeadlineHit("run deadline reached while all models were unavailable")
            if self.ev:
                self.ev.emit("llm.waiting_for_models", seconds=round(wait))
            self._beat(f"waiting {wait:.0f}s for models")
            time.sleep(wait)
        raise LLMError(f"all models failed for role {role}: {last}")

    def _ensure_started(self, ep: dict):
        """An endpoint with start_cmd (e.g. a local model server) is started only when a call first falls back to it."""
        cmd = ep.get("start_cmd")
        if not cmd:
            return
        url = ep["base_url"].rstrip("/") + "/models"

        def up() -> bool:
            try:
                with urllib.request.urlopen(url, timeout=3):
                    return True
            except Exception:
                return False

        with self._start_lock:
            if up():
                return
            if ep["name"] not in self._started:
                import subprocess
                self._started.add(ep["name"])
                log = Path(os.path.expanduser(ep.get("start_log") or "~/.proofline/" + ep["name"] + "-server.log"))
                log.parent.mkdir(parents=True, exist_ok=True)
                subprocess.Popen(cmd, shell=True, stdout=open(log, "ab"), stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
                if self.ev:
                    self.ev.emit("llm.endpoint_started", endpoint=ep["name"], cmd=cmd[:200])
            end = time.time() + float(ep.get("start_wait_s", 180))
            while time.time() < end:
                if self.deadline and time.time() > self.deadline:
                    raise DeadlineHit("run deadline reached while starting a model server")
                if up():
                    return
                self._beat(f"starting {ep['name']} model server")
                time.sleep(3)

    def _note_speed(self, ref: str, r, has_fallback: bool):
        """A model that is slower than its endpoint's min_tok_s on `slow_calls` replies in a row (replies of at
        least 150 tokens) is skipped for `demote_s` seconds, so calls go to the next model in the chain; it is
        tried again afterwards. Never demotes the last usable model."""
        ep = self.endpoints.get(ref.split("/", 1)[0]) or {}
        floor = float(ep.get("min_tok_s") or self.m.get("min_tok_s") or 0)
        if not floor or getattr(r, "cached", False) or (r.completion_tokens or 0) < 150 or not r.latency:
            return
        speed = r.completion_tokens / r.latency
        slow = self.slow.setdefault(ref, 0)
        if speed >= floor:
            self.slow[ref] = 0
            return
        self.slow[ref] = slow + 1
        if self.slow[ref] >= int(ep.get("slow_calls") or self.m.get("slow_calls") or 2) and has_fallback:
            cool = float(ep.get("demote_s") or self.m.get("demote_s") or 300)
            self.breaker[ref] = [0, time.time() + cool]
            self.slow[ref] = 0
            if self.ev:
                self.ev.emit("llm.slow_demoted", model=ref, tok_s=round(speed, 1), floor=floor, cool_s=round(cool))

    def _beat(self, note: str):
        if self.beat:
            try:
                self.beat(note)
            except Exception:
                pass

    def _log(self, **rec):
        rec["ts"] = round(time.time(), 3)
        with self.lock:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=True) + "\n")

    def _read(self, resp, ep, t_start: float) -> tuple[str, dict]:
        """Read a streamed (SSE) or plain JSON completion. Socket timeout = idle timeout between chunks."""
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "event-stream" not in ctype:
            data = json.loads(resp.read().decode("utf-8", "replace"))
            if not isinstance(data, dict) or not data.get("choices"):
                raise LLMError(f"unexpected response shape: {str(data)[:200]}")
            msg = data["choices"][0].get("message") or {}
            text = msg.get("content") or ""
            cut = find_loop(text)
            if cut is None:
                cut = find_block_repeat(text)
            if cut is not None:
                self.last_loop_cut = len(text) - cut
                text = text[:cut]
            return text, data.get("usage") or {}
        parts, usage, last_beat = [], {}, time.time()
        cap = float(self.m.get("max_call_s") or 900)
        size, next_check = 0, 800
        try:
            return self._stream(resp, t_start, parts, usage, last_beat, cap, size, next_check)
        finally:
            self._live_clear()

    def _live_write(self, chars: int, started: float, parts=None):
        """Progress of the reply in flight, for `proofline ui`: tag, model, size and the redacted last ~400 characters
        of the reply; never keys or headers."""
        try:
            now = time.time()
            if now - getattr(self, "_live_last", 0.0) < 1.0:
                return
            self._live_last = now
            tag, model = getattr(self, "_live_ctx", ("", ""))
            atomic_write(self.run_dir / "live.json", json.dumps(
                {"tag": tag, "model": model, "started": round(started, 3), "chars": chars,
                 "est_tokens": chars // 4, "ts": round(now, 3),
                 "tail": redact("".join(parts[-300:])[-400:]) if parts else ""}))
        except Exception:
            pass

    def _live_clear(self):
        try:
            self._live_last = 0.0
            (self.run_dir / "live.json").unlink(missing_ok=True)
        except Exception:
            pass

    def _stream(self, resp, t_start, parts, usage, last_beat, cap, size, next_check):
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            try:
                d = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if not isinstance(d, dict):
                continue
            if d.get("usage"):
                usage = d["usage"]
            ch = (d.get("choices") or [{}])[0] or {}
            delta = ch.get("delta") or ch.get("message") or {}
            if delta.get("content"):
                parts.append(delta["content"])
                size += len(delta["content"])
                self._live_write(size, t_start, parts)
                if size >= next_check:  # stop a degenerate repetition loop instead of paying for it
                    next_check = size + 400
                    text = "".join(parts)
                    cut = find_loop(text)
                    if cut is None:
                        cut = find_block_repeat(text)
                    if cut is not None:
                        self.last_loop_cut = len(text) - cut
                        return text[:cut], {}
            now = time.time()
            if now - last_beat > 20:
                self._beat("streaming model reply")
                last_beat = now
            if now - t_start > cap:
                raise LLMError(f"reply took longer than {cap:.0f}s")
            if self.deadline and now > self.deadline:
                raise DeadlineHit("run deadline reached while streaming")
        return "".join(parts), usage

    def _call(self, ref, messages, max_tokens, temperature, tag, has_fallback: bool = False) -> Reply:
        ep_name, model = ref.split("/", 1)
        self._live_ctx = (tag, ref)
        ep = self.endpoints[ep_name]
        url = ep["base_url"].rstrip("/") + ep.get("path", "/chat/completions")
        host = urlparse(url).hostname
        if host not in self.allow:
            raise EgressBlocked(f"host {host} is not in the endpoint allowlist")
        if ep.get("no_think") and messages and messages[-1]["role"] == "user":  # Qwen3 soft switch
            messages = messages[:-1] + [{**messages[-1], "content": messages[-1]["content"] + "\n/no_think"}]
        body = {"model": model, "messages": messages, "max_tokens": max_tokens, "temperature": temperature}
        if ep.get("stream", True):
            body["stream"] = True
        body.update(ep.get("extra_body") or {})
        key = hashlib.sha256(json.dumps([url, body], sort_keys=True).encode()).hexdigest()
        cp = self.cache / f"{key}.json"
        try:
            cached = json.loads(cp.read_text()) if cp.exists() else None
        except (OSError, json.JSONDecodeError):
            cached = None
        if cached and cached.get("text"):
            self._log(model=ref, tag=tag, ok=True, cached=True, latency=0, prompt_tokens=0, completion_tokens=0)
            return Reply(cached["text"], ref, 0.0, cached=True)
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json",
                   "User-Agent": "proofline-factory/1.0",
                   **(ep.get("headers") or {})}
        api_key = endpoint_key(ep)
        if api_key:
            headers["Authorization"] = "Bearer " + api_key
        data_bytes = json.dumps(body).encode()
        self._ensure_started(ep)
        err = None
        attempts = int(ep.get("retries") or self.m["retries"])
        if has_fallback:  # a later model can take the call: do not spend minutes on this one
            attempts = min(attempts, int(ep.get("retries_before_fallback") or self.m.get("retries_before_fallback", 2)))
        timeout = float(ep.get("timeout_s") or self.m["timeout_s"])
        for attempt in range(attempts):
            if self.deadline and time.time() > self.deadline:
                raise DeadlineHit("run deadline reached")
            self._beat(f"model call {tag} attempt {attempt + 1}")
            t0 = time.time()
            wait = min(30.0, 2 ** attempt + random.random())
            try:
                with self.limiter:
                    req = urllib.request.Request(url, data=data_bytes, headers=headers, method="POST")
                    kw = {"context": self.ctx} if url.startswith("https") else {}
                    self.last_loop_cut = 0
                    with urllib.request.urlopen(req, timeout=timeout, **kw) as resp:
                        raw_text, usage = self._read(resp, ep, t0)
                self.last_had_reasoning = "<think>" in raw_text.lower()
                text = strip_think(raw_text)
                if not text.strip():
                    raise LLMError("empty content (the model may have spent max_tokens on reasoning)")
                text = text.encode("utf-8", "replace").decode("utf-8")
                lat = time.time() - t0
                self.limiter.success()
                self.note_outcome(True)
                atomic_write(cp, json.dumps({"text": text}, ensure_ascii=True))
                self.n += 1
                try:
                    (self.tdir / f"{self.n:04d}-{tag or 'call'}.json").write_text(
                        json.dumps({"model": ref, "tag": tag, "messages": messages, "reply": text}, ensure_ascii=True, indent=1))
                except OSError:
                    pass
                pt = int(usage.get("prompt_tokens") or 0) or sum(len(m["content"]) for m in messages) // 4
                ct = int(usage.get("completion_tokens") or 0) or len(text) // 4
                self._log(model=ref, tag=tag, ok=True, cached=False, latency=round(lat, 2), prompt_tokens=pt,
                          completion_tokens=ct, attempt=attempt + 1, estimated_tokens=not usage, transcript=f"{self.n:04d}-{tag or 'call'}.json",
                          **({"loop_cut_chars": self.last_loop_cut} if self.last_loop_cut else {}))
                return Reply(text, ref, lat, pt, ct)
            except DeadlineHit:
                raise
            except urllib.error.HTTPError as e:
                try:
                    detail = e.read()[:300].decode("utf-8", "replace")
                except Exception:
                    detail = ""
                err = f"http {e.code}: {detail}"
                if e.code == 429:
                    ra = e.headers.get("Retry-After") if e.headers else None
                    ra_s = None
                    if ra:
                        try:
                            ra_s = float(ra)
                            wait = min(60.0, ra_s)
                        except ValueError:
                            pass
                    if has_fallback:
                        self._log(model=ref, tag=tag, ok=False, error=err[:300], attempt=attempt + 1)
                        daily = any(k in detail.lower() for k in ("per-day", "per day", "daily", "quota"))
                        raise RateLimited(f"{ref}: {err}", 3600.0 if daily else max(120.0, ra_s or 0))
                    self.limiter.throttle()
                elif e.code in (400, 401, 402, 403, 404, 413, 422):
                    self._log(model=ref, tag=tag, ok=False, error=err, attempt=attempt + 1)
                    self.note_outcome(False)
                    raise LLMError(err)
            except Exception as e:  # network, timeouts, IncompleteRead, odd bodies: all retryable
                err = f"{type(e).__name__}: {e}"
            self.note_outcome(False)
            self._log(model=ref, tag=tag, ok=False, error=str(err)[:300], attempt=attempt + 1, latency=round(time.time() - t0, 2))
            if self.deadline and time.time() + wait > self.deadline:
                raise DeadlineHit("run deadline reached during backoff")
            time.sleep(wait)
        raise LLMError(f"{ref}: {err}")

    def stats(self) -> dict:
        s = {"calls": 0, "ok": 0, "failed": 0, "cached": 0, "prompt_tokens": 0, "completion_tokens": 0,
             "latency_sum": 0.0, "by_model": {}}
        if not self.log_path.exists():
            return s
        for line in self.log_path.read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            s["calls"] += 1
            bm = s["by_model"].setdefault(r["model"], {"ok": 0, "failed": 0, "tokens": 0})
            if r.get("ok"):
                s["ok"] += 1
                bm["ok"] += 1
                s["cached"] += 1 if r.get("cached") else 0
                s["prompt_tokens"] += r.get("prompt_tokens", 0)
                s["completion_tokens"] += r.get("completion_tokens", 0)
                bm["tokens"] += r.get("prompt_tokens", 0) + r.get("completion_tokens", 0)
                s["latency_sum"] += r.get("latency", 0)
            else:
                s["failed"] += 1
                bm["failed"] += 1
        return s
