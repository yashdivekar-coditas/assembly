# INSTRUCTION.md

How to run Assembly, start a job, and follow it through each stage. A command line is all you need; the
workbench UI is optional.

## 1. Set up once

Needs Python 3.12+ with [uv](https://docs.astral.sh/uv/), git, the GitHub CLI `gh`, and whatever the target app
needs (for a Node app: Node 22+, pnpm 10, Docker for its database, Playwright's chromium).

```bash
git clone https://github.com/<owner>/assembly && cd assembly
uv sync
cp .env.example .env
```

Fill in `.env`:

- `LLM_BASE_URL` and `LLM_API_KEY`: any OpenAI-compatible endpoint. Switching models is one line each:
  `ASSEMBLY_STRONG_MODEL` (planner), `ASSEMBLY_REVIEW_MODEL` (second check), `ASSEMBLY_WORKER_MODELS`
  (coding agents, cheapest first). For an OpenAI-compatible URL, prefix the model with `openai/`.
- `ASSEMBLY_GIT_NAME` and `ASSEMBLY_GIT_EMAIL`: the factory's own git identity. Every commit uses it.
- `FLOOR_URL` and `FLOOR_TOKEN` (optional): live status reporting.
- `ASSEMBLY_PARALLEL` (default 2): how many tickets are built at once.

Give `gh` access to the target repo: `export GH_TOKEN=<token>` (or `gh auth login`).

## 2. Start a job

Register the target repo with its gate, the command that decides success. It should be everything a fresh
clone must pass. The factory clones the (private) repo itself into `workspace/`:

```bash
uv run --env-file .env python -c "from assembly import projects; print(projects.add_existing('<owner>/<app>', 'pnpm install && pnpm db:up && pnpm db:reset && pnpm typecheck && pnpm test && pnpm build && pnpm e2e'))"
```

Or use the UI: **+ Add project** → existing repo.

Hand it the problem statement, then let it run hands-off:

```bash
uv run --env-file .env assembly --project <owner>/<app> plan "$(cat problem.md)"
uv run --env-file .env assembly --project <owner>/<app> loop 2>&1 | tee run.log
```

Or open the workbench (`uv run --env-file .env assembly ui`, http://127.0.0.1:8765), pick the project and type
the problem statement; it plans and builds the same way.

When the work is done, stop `loop` (Ctrl-C) and finish. This writes `FACTORY.md` and the logs to the base
branch and sends `done`:

```bash
uv run --env-file .env assembly --project <owner>/<app> finish "one-line summary"
```

## 3. Follow the job through each stage

| Stage | What happens | Where to see it |
|---|---|---|
| plan | The problem becomes GitHub issues, sliced by behaviour, with acceptance criteria and written-down decisions | Issues labelled `assembly:ready` |
| build | Each issue gets a branch and worktree; a coding agent implements it test-first, committing each step | Label `assembly:in-progress`; the terminal shows every agent step |
| gate | The gate command runs; a failure goes back to the agent with the output, then to a stronger model | `--- gate PASSED/FAILED ---` in the terminal, with the whole output |
| review | A second model reviews the diff against the ticket and the standards | `--- #N review ---` in the terminal |
| push | Rebased on the latest base (gate re-run if it moved), a PR opened with gate output and review, merged by the factory | The PR on GitHub, label `assembly:done`, a merge commit on the base |
| wait-issues | Watches for new GitHub issues every minute and builds them | `New issue #N` in the terminal |

A ticket that fails the gate or the review goes back to `assembly:ready` with a comment saying why; the next
attempt reads it. Nothing waits on a human, but you can steer by commenting on an issue.

Every prompt, agent action and gate output is kept whole: in the terminal, in `runs/activity/`, and in the
target repo's `factory-logs/` with each merge. Decisions on unclear points go to `factory-logs/decisions.md`
and each issue's Decisions section.
