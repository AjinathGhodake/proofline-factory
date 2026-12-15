"""factory.yaml loading, defaults and the run clock."""
from __future__ import annotations

import copy
import datetime as dt
import os
from pathlib import Path

import yaml

from .util import sha256_bytes

DEFAULTS = {
    "run": {
        "repo": None,               # path to the forked repo (working copy)
        "brief": None,              # path to the problem statement file
        "hard_stop": None,          # "16:30" local wall clock; overrides budget_minutes
        "budget_minutes": 120,
        "stop_new_tasks_min": 30,   # minutes before hard stop: start no new task
        "final_gate_min": 25,       # minutes before hard stop: final gate + report
        "force_finalize_min": 8,    # minutes before hard stop: watchdog forces the report
        "push": False,
        "remote": "origin",
        "run_dir": None,            # default ~/.proofline/runs/<repo name>
        "author_name": "Proofline Factory",   # the factory commits under its own git name
        "author_email": "proofline-factory@users.noreply.github.com",
        "no_verify": True,          # skip repo git hooks (they can hang a hands-off run)
    },
    "models": {
        "endpoints": [],            # [{name, base_url, api_key_env|api_key_file|api_key, headers, extra_body, path, timeout_s, retries, start_cmd, start_log, start_wait_s}]
        "strict_roles": False,      # True: a role uses only its own list; False: every other listed model backs it up
        "roles": {},                # {plan: ["endpoint/model", ...], edit: [...], review: [...]}
        "max_concurrency": 2,
        "timeout_s": 180,
        "temperature": 0.1,
        "max_tokens": 4096,
        "min_max_tokens": 1024,
        "context_tokens": 32768,
        "retries": 4,
        "retries_before_fallback": 2,  # attempts on a model that has a fallback after it (429: none, moves on at once)
        "max_call_s": 900,          # cap on one streamed reply
    },
    "exec": {
        "mode": "host",             # host | docker
        "image": None,              # docker mode image, e.g. python:3.12 or node:24
        "docker_context": "desktop-linux",
        "install": "auto",
        "test": "auto",
        "test_one": "auto",         # template with {files}
        "lint": "auto",
        "lint_blocking": False,
        "install_timeout_s": 900,
        "test_timeout_s": 600,
    },
    "cr": {
        "file_globs": ["CHANGE_REQUEST*", "CHANGE-REQUEST*", "change_request*", "change-request*",
                       "CR*.md", "CR*.txt", "docs/change*", "docs/CR*", "requirements/change*"],
        "inbox": "~/proofline-inbox",
        "git_ref": None,            # e.g. "upstream/main" or "origin/main"
        "git_remotes": [],          # [{name, url}] remotes to add/fetch
        "urls": [],
        "gh_repo": None,            # "owner/repo" to watch issues
        "poll_s": 10,
        "wait_for_cr": True,        # when tasks finish early, keep polling for the CR
        "expect_count": 1,          # stop waiting once this many CRs are applied
    },
    "tasks": {
        "max_attempts": 3,
        "retry_blocked": 2,         # when the queue is empty and time is left, each blocked task is retried up to N times
        "review_tests": True,       # let the model correct its own contradictory acceptance test (once, guarded)
        "max_minutes": 12,
        "max_tasks": 12,
        "full_suite_every": 1,      # run the full suite after every N passed tasks (1 = always)
        "full_suite_max_s": 120,    # if baseline is slower than this, use every 3
        "diff_cap_lines": 800,
        "max_lost_lines": 20,       # agent worker: a task that shrinks an existing source file by this much is refused
        "whole_file_max_lines": 150,
        "worker": "agent",          # agent (one JSON action per turn, gates on done) | pipeline (the older fixed ladder)
        "context_tokens": 40000,    # agent worker: older tool results are dropped from the conversation above this size
        "review_rounds": 3,         # agent worker: an independent model (roles.review) must accept the change; at most this
                                    # many reviews per attempt, then it passes with the objection on record. 0 = off
        "max_steps": 30,            # agent worker: model turns per task attempt
        "agent_commands": ["git status", "git diff", "git log", "tsc --noEmit", "pnpm exec tsc", "npx tsc",
                           "python -m py_compile"],   # extra command prefixes the agent's `run` action may use
    },
    "deps": {                       # a test that fails only because a package is missing: add it as a dev dependency
        "auto_install": True,
        "max_per_run": 3,
        "allow": [],                # extra names on top of the built-in test-helper allowlist ("@scope/*" works)
    },
    "report": {
        "title": "Proofline run report", "team": "",
        "floor": {                  # live scoreboard: POST {type: pipeline|heartbeat|stage_change|done} JSON events
            "url": None,            # e.g. http://SERVER:8787/v1/events ; empty = off
            "token_env": "FACTORY_TOKEN",
            "token_file": None,     # or a 0600 file holding only the team token
            "interval_s": 60,
            "repo_url": None,       # defaults to the git remote, credentials stripped
            "deploy_url": None,
        },
    },
    "ask": {"wait_s": 0},           # >0: after the spec, ask a person to confirm the assumptions, wait this long
    "browser": {                    # final-gate browser check; off unless url is set
        "url": None,                # e.g. http://localhost:5173
        "serve": None,              # command that starts the app (API + web); empty if it is already running
        "paths": ["/"],
        "max_pages": 8,
        "login": None,              # {path: /login, fields: {"input[name=email]": "$APP_USER"}, submit: "button[type=submit]"}
        "ready_timeout_s": 120,
        "journey": None,            # a Playwright script (Python, journey(t)) that uses the app as its user would; the run is
                                    # not PASS until it works, and each failure becomes a new task
        "journey_rounds": 3,        # at most this many such tasks
    },
    "context": {
        # the project's own docs, read by the planner, the agent and the reviewer
        "docs_globs": ["README.md", "README.rst", "docs/*.md", "docs/*.rst"],
        "docs_max_chars": 24000,
        # project rules for agents shipped inside dependencies (llms.txt). Added to every UI edit prompt.
        "rules_globs": ["node_modules/@*/*/agents/llms.txt", "node_modules/*/agents/llms.txt",
                        "*/*/node_modules/@*/*/agents/llms.txt", "*/*/node_modules/*/agents/llms.txt",
                        "*/node_modules/@*/*/agents/llms.txt"],
        "rules_max_chars": 14000,
        # per-component guides (agents/components/<name>.md); the ones the task names or the files use are added
        "component_docs_globs": ["node_modules/@*/*/agents/components", "*/node_modules/@*/*/agents/components",
                                 "*/*/node_modules/@*/*/agents/components"],
        "component_docs_max": 4,
        "component_doc_max_chars": 4000,
        "ui_exts": [".tsx", ".jsx", ".vue", ".svelte", ".css", ".scss"],
    },
}


def deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class ConfigError(Exception):
    pass


def load(path) -> dict:
    path = Path(path).expanduser().resolve()
    raw = path.read_bytes()
    cfg = deep_merge(DEFAULTS, yaml.safe_load(raw) or {})
    cfg["_path"] = str(path)
    cfg["_hash"] = sha256_bytes(raw)
    base = path.parent
    r = cfg["run"]
    if not r.get("repo"):
        raise ConfigError("run.repo is required")
    r["repo"] = str((base / os.path.expanduser(r["repo"])).resolve())
    if r.get("brief"):
        r["brief"] = str((base / os.path.expanduser(r["brief"])).resolve())
    if not r.get("run_dir"):
        r["run_dir"] = str(Path("~/.proofline/runs").expanduser() / Path(r["repo"]).name)
    else:
        r["run_dir"] = str((base / os.path.expanduser(r["run_dir"])).resolve())
    if cfg["cr"].get("inbox"):
        cfg["cr"]["inbox"] = str((base / os.path.expanduser(cfg["cr"]["inbox"])).resolve())
    m = cfg["models"]
    names = {e["name"] for e in m["endpoints"]}
    if not names:
        raise ConfigError("models.endpoints is empty")
    for role, refs in m["roles"].items():
        for ref in refs:
            if "/" not in ref or ref.split("/", 1)[0] not in names:
                raise ConfigError(f"models.roles.{role}: '{ref}' must be '<endpoint>/<model>' with a known endpoint")
    for need in ("plan", "edit"):
        if not m["roles"].get(need):
            first = next(iter(m["roles"].values()), None)
            if not first:
                raise ConfigError("models.roles needs at least 'plan' and 'edit'")
            m["roles"][need] = list(first)
    return cfg


def hard_stop_ts(cfg: dict, started_at: float) -> float:
    hs = cfg["run"].get("hard_stop")
    if hs:
        hh, mm = [int(x) for x in str(hs).split(":")[:2]]
        start = dt.datetime.fromtimestamp(started_at)
        stop = start.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if stop.timestamp() <= started_at:
            raise ConfigError(f"run.hard_stop {hs} is already in the past")
        return stop.timestamp()
    return started_at + float(cfg["run"]["budget_minutes"]) * 60
