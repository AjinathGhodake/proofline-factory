# INSTRUCTION.md: run Proofline, start a job, follow it

Proofline is a command-line factory. You give it a cloned repository and a problem statement; it plans, writes tests first, implements, checks itself, commits and pushes to `main`, and reports as it goes. After you start it, you only watch.

## 1. Install (once)

Needs Python 3.11+, [uv](https://docs.astral.sh/uv/), git, and the target project's own toolchain (for a TypeScript monorepo: Node 22+, pnpm 10, Docker for its database).

```sh
git clone <this repo> proofline && cd proofline
uv sync --extra dev                    # includes Playwright for the browser check
.venv/bin/python -m pytest -q          # all green = the factory itself works on this machine
```

## 2. Configure

```sh
cp factory.example.yaml factory.yaml
```

Edit `factory.yaml`:

| Key | What to put |
|---|---|
| `run.repo` | Path to the cloned target repository (`gh repo clone owner/repo ../target`) |
| `run.brief` | A file with the problem statement, pasted verbatim |
| `run.hard_stop` | Local time the code freezes, e.g. `"16:30"` |
| `models.endpoints` | Any OpenAI-compatible URL; the key comes from the env var `api_key_env` or the 0600 file `api_key_file` |
| `models.endpoints[].start_cmd` | Optional: a command that starts a local model server; run only the first time a call falls back to that endpoint |
| `models.roles` | `endpoint/model` for `plan` and `edit`: a fallback chain (first = preferred; on rate limits or errors it moves on; endpoints without a key are skipped) |
| `exec.install` | `auto`, or the project's setup, e.g. `pnpm install && docker compose up -d && pnpm db:reset` |
| `cr.gh_repo` | `owner/repo`: new GitHub issues opened during the run become new stories |
| `report.floor.url` | The status board URL (`http://SERVER:8787/v1/events`); the token goes in `FACTORY_TOKEN` |
| `browser.url`, `browser.serve` | Where the web app answers and the command that starts it, for the browser check |
| `ask.wait_s` | How long the factory waits for a person to answer its questions (0 = it decides alone and writes it down) |
| `tasks.worker` | `agent` (default: the model works a task in turns, one JSON action each, up to `tasks.max_steps`) or `pipeline` (the older fixed ladder) |

Check it, and check the model:

```sh
.venv/bin/python -m proofline doctor factory.yaml   # repo, toolchain, endpoints, git push access
.venv/bin/python -m proofline probe factory.yaml    # can the model return JSON and make edits?
.venv/bin/python -m proofline browse factory.yaml   # starts the app, clicks through it, screenshots
```

## 3. Start a job

```sh
export SHARED_API_KEY=...   # the model key
export FACTORY_TOKEN=...    # the status board token (optional)
./run.sh factory.yaml --fresh
```

`run.sh` closes stdin (nothing typed reaches the factory), starts a separate watchdog, and restarts the orchestrator automatically if it crashes. From here: hands off.

## 4. Follow the job through each stage

The stages, in order, are the ones the status board shows:

| Stage | What happens | Where to look |
|---|---|---|
| `baseline` | Installs dependencies, runs the existing tests (twice, to spot flaky ones). This is the bar. | `factory-logs/baseline.json` |
| `spec` | The brief becomes numbered requirements with acceptance criteria; anything unclear becomes a written assumption. With `ask.wait_s` set, it then asks you to confirm those (status `waiting_on_human`). | `<run_dir>/spec/requirements.v1.md`, `<run_dir>/QUESTIONS.md` |
| `plan` | Requirements become small tasks tied to files. | `<run_dir>/spec/tasks.json` |
| `build` | Per task: write a test that fails, edit until it passes, gates, commit, checkpoint + push. New GitHub issues are diffed into the requirements and planned between tasks. | `git log`, tags `proofline/cp-N` |
| `final-gate` | Full suite vs the baseline; repair once or roll back to the last green checkpoint. Then the browser check: start the app, click through it like a person, screenshot each page, record console errors and failed requests. | tag `proofline/final`, `factory-logs/browser/` |
| `report` | Writes `FACTORY.md`, the README section and `factory-logs/`, commits, pushes, sends `done`. | `factory-logs/RUN_REPORT.html` |

Watch from another terminal (read-only):

```sh
.venv/bin/python -m proofline status factory.yaml     # phase, tasks, stories, last heartbeat
tail -f ~/.proofline/runs/<repo>/events.jsonl          # every event, hash-chained
ls ~/.proofline/runs/<repo>/transcripts/               # every prompt and reply
```

When the factory asks a question it prints it and writes `<run_dir>/QUESTIONS.md`. Answer from another terminal (counted as a human intervention); with no answer in time, it keeps its assumptions on purpose and says so in `FACTORY.md`:

```sh
.venv/bin/python -m proofline answer factory.yaml "Prices are in USD; only admins can delete"
```

To tell the factory anything else while it runs, use the UI box "Tell the factory something" (or drop a text file in `cr.inbox`): a new story, a change, an instruction about a task ("T03: break it into smaller steps", "retry T08 and mock the clock", "drop T18"), a hint ("use the existing renderRoutes helper"), or a question. The factory reads each message for intent within seconds and shows how it read it next to the message. Questions are answered at once in `<run_dir>/REPLIES.md` and the UI. Everything else is applied when the current task ends; a retry or split of a task that has passed by then is not applied, and the reply says to send it as a change to the story instead. `proofline answer` text is read the same way, so a question sent through it is answered rather than taken as the answer.

If a person has to step in any other way (restart the machine, fix Wi-Fi), log it honestly; it shows on the board and in the report:

```sh
.venv/bin/python -m proofline note factory.yaml human.intervention what="restarted after Wi-Fi drop"
```

## 5. After the run

```sh
open <repo>/factory-logs/RUN_REPORT.html
sh <repo>/factory-logs/verify.sh    # re-checks the event chain and the manifest, then re-runs the tests
```

Everything the factory did is in the target repo: commits authored by `Proofline Factory`, `FACTORY.md`, the README section, and `factory-logs/` (events, model calls, prompts and replies, requirement history).
