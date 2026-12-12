# Assembly — Factory v2 prototype

First working cut of [v2/plan.md](../v2/plan.md): *assemble, don't build from scratch.* Our own thin orchestrator (D1) drives the OpenHands SDK as the runner (D2), with GitHub Issues as the board (D4) and cheap models through OpenRouter, using an escalation ladder (D6).

```
assembly plan "<prompt>"  → strong model splits it into tickets → GitHub issues (label assembly:ready, deps in body)
assembly run              → for each ready issue whose deps are closed:
                              worktree per ticket → OpenHands worker (fresh context, no step cap, stuck detector)
                              → gate command (tests) → retry with the error → next model up
                              → reviewer model (a different one) → rebase, re-gate if base moved
                              → PR "Closes #N" → --no-ff merge into base by the factory itself
                              any failure: reason posted on the issue, back in the queue (no human in the loop)
assembly build <N>        → the same for one issue
assembly loop             → hands-off: every minute, queue new issues and build everything ready
assembly finish "<msg>"   → FACTORY.md + factory-logs/ onto base as the factory, then Factory Floor `done`
```

| File | Job |
|---|---|
| `assembly/runner.py` | The **only** file that imports OpenHands. Swap it to use OpenCode etc. |
| `assembly/pipeline.py` | Build loop for one ticket: worker → gate → retry → escalate. No GitHub, so it's unit-tested |
| `assembly/board.py` | GitHub Issues/PRs through `gh` |
| `assembly/planner.py` | Prompt → tickets (SWE-AF `PlannedIssue` shape, EARS acceptance criteria) |
| `assembly/cli.py` | Outer loop: worktree, review, PR + merge, requeue, labels, `runs/runs.jsonl` cost log, `loop`, `finish` + FACTORY.md |
| `assembly/standards.md` | Engineering standards every worker and reviewer is briefed with: test-first vertical slices, smallest complete change, clean code, atomic Conventional Commits. Distilled in our own words from mattpocock/skills (MIT), ponytail (MIT) and a clean-code guide |
| `assembly/floor.py` | Factory Floor reporting: pipeline, 60s heartbeat thread, `done`; usage and human interventions as running totals |
| `assembly/projects.py` | Projects (`projects.json`): add an existing repo, create a new one, or push a local folder to a new repo |
| `assembly/activity.py` | Per-ticket live feed (`runs/activity/…`): factory steps, every agent command and its output, cost |
| `assembly/web.py` + `ui.html` | The workbench: projects sidebar, Jira-style board drawn from GitHub issues, ticket panel with PR/checks/live feed |
| `vendor/` | Reference clones (git-ignored): SWE-AF, Archon, OpenHands SDK, OpenSpec, LoopForge |

Labels: `assembly:ready` → `assembly:in-progress` → `assembly:done` (PR reviewed and merged by the factory), or back to `assembly:ready` with a comment saying why when the gate fails, nothing changed, the reviewer asks for changes or the rebase fails. Nothing waits on a human; `loop` also requeues issues left in progress by a killed run.

## Run it

```bash
uv sync
cp .env.example .env   # fill in LLM_API_KEY, the models and GH_TOKEN; repo settings now come from projects
uv run --env-file .env assembly ui      # http://127.0.0.1:8765 → + Add project → type a prompt, watch cards move
# or headless, for a project added in the UI:
uv run --env-file .env assembly --project owner/name plan "Add a /health endpoint that returns the git SHA"
uv run --env-file .env assembly --project owner/name run
uv run pytest          # build-loop and planner-parsing tests, no network
```

### Competition mode (hands-off)

Set `FLOOR_URL`/`FLOOR_TOKEN` and a gate that runs install, database reset, types, tests and build (see `.env.example`). Then:

```bash
uv run --env-file .env assembly --project owner/name plan "$(cat problem.md)"   # tickets with written-down decisions
uv run --env-file .env assembly --project owner/name loop                       # build, review, push to main; new issues every minute
uv run --env-file .env assembly --project owner/name finish "summary"           # FACTORY.md + factory-logs/ on main, then `done`
```

- Every push to `main` passed the gate (all pre-existing tests included) and was approved by a reviewer model that did not write the code; if `main` moved, the factory rebases and runs the gate again.
- Commits use the factory's own git identity (`ASSEMBLY_GIT_NAME`/`ASSEMBLY_GIT_EMAIL`), never yours.
- Agent logs and prompts go to `factory-logs/` in the target repo; unclear specs are decided on purpose and written to the issue's Decisions section and `factory-logs/decisions.md`.
- It never gives up: a failed ticket gets a comment saying why and goes back in the queue, and the next attempt reads the issue's comments. You can still steer it by commenting on the issue.
- `assembly/floor.py` sends the pipeline at start, a heartbeat every 60s on its own thread, and an extra one on every stage or status change. Usage per model and human interventions (UI chat, build, ready clicks) are running totals in `runs/floor.json`.

### Rehearse on a fresh copy

`scripts/trial.sh <source owner/name> <new owner/name> <problem.md> "<gate>"` copies the source repo's default branch into a new private repo, registers it, resets the Floor totals, plans the problem statement and starts `loop`. Stop with Ctrl-C, then run `finish`.

### Team skills (local only)

Markdown files in `skills/` (git-ignored, never published) are added to every worker and reviewer prompt: `skills/*.md` always, `skills/node/*.md` or `skills/python/*.md` only for that stack. Front matter is stripped; the total is capped at 40K characters.

Workers run **directly on this machine** inside the worktree (`runs/worktrees/…`), not in Docker. Only point it at repos you trust.

## Not built yet (from the plan)

OpenSpec specs and change-request re-planning (D5, step 6) · tests written first and locked from workers · Docker workspace · wall-time and token caps outside the runner · CI watch and PR-comment re-triggers · webhook trigger · auto-merge tiering by path risk (step 7) · Ollama 64K-context guard.

## Reuse and licences

Patterns, not code, so far: ticket shape from SWE-AF (Apache-2.0), fresh-context loop-until-command-passes from Archon (MIT). Keep their notices if code is copied in.
