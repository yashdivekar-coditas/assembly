# INSTRUCTION.md

How to run Assembly, how to start a job, and how to follow the job through each stage.

Assembly takes a problem statement, turns it into GitHub issues, and builds each one with coding agents:
test-first, gated by the target repo's own checks, reviewed by a second model, then merged by the factory
under its own git identity. After the problem statement goes in, no person has to type, approve or commit
anything.

## 1. Run the factory

### Needs

- Python 3.12+ with [uv](https://docs.astral.sh/uv/), git, and the GitHub CLI `gh`
- What the target app needs. For a Node app: Node 22+, pnpm 10, Docker with Compose (for its database)
- A key for at least one OpenAI-compatible model provider

### Set up once

```bash
git clone https://github.com/<owner>/assembly && cd assembly
uv sync
cp .env.example .env
```

Fill in `.env`:

| Setting | What it is |
|---|---|
| `ASSEMBLY_STRONG_MODEL` | Plans the tickets |
| `ASSEMBLY_REVIEW_MODEL` | Reviews every change. Best from a different model family than the workers |
| `ASSEMBLY_WORKER_MODELS` | Coding agents, in order. A failing model hands over to the next one |
| `ASSEMBLY_FALLBACK_MODELS` | Used in order by the planner and reviewer when their provider fails |
| `OPENROUTER_API_KEY`, `NVIDIA_NIM_API_KEY` | Keys for `openrouter/...` and `nvidia_nim/...` models |
| `LLM_BASE_URL`, `LLM_API_KEY` | Any other OpenAI-compatible endpoint, for `openai/...` models |
| `ASSEMBLY_GIT_NAME`, `ASSEMBLY_GIT_EMAIL` | The factory's git identity. Every commit and merge uses it |
| `ASSEMBLY_PARALLEL` | Tickets built at once (default 2) |
| `FLOOR_URL`, `FLOOR_TOKEN` | Optional live status reporting to a Factory Floor board |
| `NODE_OPTIONS=--no-experimental-webstorage` | Needed on Node 25+ for repos whose web tests use jsdom |

Models from different providers can share one ladder, for example
`ASSEMBLY_WORKER_MODELS=openrouter/deepseek/deepseek-v4.1-flash,openai/glm-4.5-air,nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b`.

Give `gh` access to the account that owns the target repo:

```bash
export GH_TOKEN=$(gh auth token --user <github-user>)
```

### Register the target repo

The target repo needs GitHub Issues turned on. Register it with its **gate**: the command that decides whether
a change is good. Make it everything a fresh clone must pass, the same as the repo's CI:

```bash
uv run --env-file .env python -c "from assembly import projects; print(projects.add_existing('<owner>/<app>', 'pnpm install --frozen-lockfile && pnpm db:up && pnpm db:reset && pnpm typecheck && pnpm test && pnpm build'))"
```

The factory clones the repo into `workspace/` and creates its labels. Run the gate once there by hand: if it
fails on the untouched code, fix the environment before starting a job.

## 2. Start a job

Hand the factory the problem statement, then start the loop:

```bash
uv run --env-file .env assembly --project <owner>/<app> plan "$(cat problem.md)"
uv run --env-file .env assembly --project <owner>/<app> loop 2>&1 | tee -a runs/<app>.log
```

`plan` turns the statement into GitHub issues and exits. `loop` builds every ready issue in dependency order,
`ASSEMBLY_PARALLEL` at a time. It then keeps watching GitHub, so issues filed later (new user stories) are
built too. Leave it running for the whole job.

Instead of `plan`, you can type the statement into the workbench UI:

```bash
uv run --env-file .env assembly ui
```

Open http://127.0.0.1:8765, pick the project, paste the statement into the chat. The UI plans and builds the
first round, but does not watch for new issues; start `loop` for that, and stop the UI first, since both
report to Factory Floor. To keep the UI open only for watching, start it with Floor reporting off:
`FLOOR_URL= uv run --env-file .env assembly ui`.

As a safety net for Factory Floor, this sends the factory's saved status every 60 seconds, whatever happens
inside the loop:

```bash
uv run --env-file .env python -m assembly.floor
```

### Finish

When the work is done, or at the deadline, stop `loop` (Ctrl-C) and run:

```bash
uv run --env-file .env assembly --project <owner>/<app> finish "one-line summary"
```

This commits `FACTORY.md` (how the factory worked and the decisions it made) and `factory-logs/` to the base
branch as the factory, and sends `done` to Factory Floor.

### Stop and resume

Ctrl-C stops `loop` at once. Starting it again puts any half-built issue back in the queue and carries on.

## 3. Follow the job through each stage

| Stage | What happens | Where to see it |
|---|---|---|
| plan | The statement becomes GitHub issues, each a user-visible slice with acceptance criteria, dependencies and the decisions taken on unclear points | Issues labelled `assembly:ready`; each has a Decisions section |
| build | Each issue gets its own branch and git worktree. A coding agent writes the tests first, then the code, committing each step | Label `assembly:in-progress`; every agent action in the terminal and in `runs/activity/<owner>__<app>/<issue>.jsonl` |
| gate | The gate command runs on the agent's work. On failure the agent gets the output and tries again, then the next model takes over | `--- gate PASSED/FAILED (<model>) ---` in the terminal, followed by the whole gate output |
| review | A second model checks the diff against the ticket and the coding standards. Requested changes go back to the agent, and the gate runs again | `--- #N review by <model> ---` in the terminal, with the full verdict |
| push | The branch is rebased on the latest base (gate re-run if it moved), pushed, a PR opened with the gate output and review, and merged by the factory | The PR on GitHub, the issue closed, a merge commit on the base branch |
| wait-issues | The factory checks GitHub every minute and queues any new issue | `New issue #N: queued` in the terminal |
| finish | `FACTORY.md` and the logs are written and `done` is sent | `FACTORY.md` and `factory-logs/` on the base branch |

Nothing reaches GitHub before it passes the gate and the review: until then the work is only on the local
branch in `runs/worktrees/`.

The same stages, with the current ticket and agent count, show live on the workbench UI and on Factory Floor.

A ticket that keeps failing goes back to `assembly:ready` with a comment saying why, and the next attempt reads
it. Nothing waits on a person. If you want to steer, comment on the issue.

Every prompt, agent action, gate output and review is logged whole, with no truncation: in the terminal, in
`runs/activity/`, and in the target repo's `factory-logs/` at finish.
