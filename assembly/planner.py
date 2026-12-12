"""Prompt -> ordered GitHub issues. Ticket shape borrowed from SWE-AF's PlannedIssue (Apache-2.0)."""

import json
import re
import subprocess
from pathlib import Path

from . import activity, board, floor, runner

PROMPT = """You are the planner of an automated software factory. Split the request below into tickets.
Every ticket costs a full agent run and a review, so fewer, complete tickets are better:
- Each ticket is a complete, working slice: the code plus the tests that prove it.
- Slice by user-visible behaviour (an endpoint, a screen, a flow), never by layer: no ticket that only adds a
  model, schema, repository, service or routes. Each ticket's agent re-reads the repo from scratch, so a
  feature that fits in one ticket must be one ticket.
- Never make a ticket that only writes tests, only runs tests, or only checks lint/formatting.
- Add a dependency only when a ticket truly needs another ticket's code. A dependent ticket waits until the
  other ticket's PR is merged, so tickets that touch different files must not depend on each other.
- Follow the conventions in the repository docs below (layering, error handling, naming, test style).
- Where the request is unclear or silent (validation, limits, error cases, naming), decide on purpose and
  write each decision and why into "decisions", so the choice is visible and testable.

Return ONLY a JSON array, no prose. Each element:
{{"name": "kebab-slug", "title": "...", "description": "what to do and why, self-contained",
  "acceptance_criteria": ["WHEN <trigger> THE SYSTEM SHALL <response>", ...],
  "decisions": ["<unclear point>: <what we chose> because <why>", ...],
  "depends_on": ["name of an earlier ticket", ...],
  "files_to_create": [...], "files_to_modify": [...], "testing_strategy": "which tests prove it"}}
Order tickets so dependencies come first.

# Request
{request}

# Repository files
{files}

# Repository docs (conventions)
{docs}
"""
DOC_FILES = ("AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md", "README.md")


def repo_docs(repo_dir: str) -> str:
    """The repo's own convention docs, so tickets follow its patterns instead of the model's defaults."""
    parts = []
    # UI packages may ship agent rules (e.g. which components exist, never restyle them).
    # pnpm workspaces install a package under the app that uses it (apps/web/node_modules/...), not the root.
    found = sorted(p for name in ("global.md", "rules.md", "llms.txt")
                   for where in ("", "*/*/") for p in Path(repo_dir).glob(f"{where}node_modules/*/*/agents/{name}"))
    paths, seen = [Path(repo_dir) / n for n in DOC_FILES], set()
    for p in found:  # the same package symlinked into several apps is read once
        if p.resolve() not in seen:
            seen.add(p.resolve())
            paths.append(p)
    for p in paths:
        if p.is_file():
            parts.append(f"## {p.relative_to(repo_dir)}\n{p.read_text(errors='replace')}")
    return "\n\n".join(parts) or "(none)"


def parse_tickets(text: str) -> list[dict]:
    m = re.search(r"\[.*\]", text, re.S)  # weak models wrap JSON in prose or code fences
    if not m:
        raise ValueError(f"planner returned no JSON array:\n{text}")
    tickets = json.loads(m.group(0))
    for t in tickets:
        if not t.get("name") or not t.get("title"):
            raise ValueError(f"ticket missing name/title: {t}")
        for k in ("acceptance_criteria", "decisions", "depends_on", "files_to_create", "files_to_modify"):
            v = t.get(k) or []
            t[k] = [v] if isinstance(v, str) else v
    return tickets


def render(t: dict, deps: list[int]) -> str:
    lines = [t.get("description", ""), "", "## Acceptance criteria", *[f"- [ ] {a}" for a in t["acceptance_criteria"]]]
    if t.get("decisions"):
        lines += ["", "## Decisions (spec was unclear)", *[f"- {d}" for d in t["decisions"]]]
    files = t["files_to_create"] + t["files_to_modify"]
    if files:
        lines += ["", "## Files", *[f"- `{f}`" for f in files]]
    if t.get("testing_strategy"):
        lines += ["", "## Tests", t["testing_strategy"]]
    if deps:
        lines += ["", "Depends on: " + ", ".join(f"#{d}" for d in deps)]
    lines += ["", f"<!-- assembly:depends_on={','.join(map(str, deps))} -->"]
    return "\n".join(lines)


def plan(cfg, request: str) -> list[int]:
    floor.update(stage="plan", status="working", now="Planning tickets from the request")
    files = subprocess.run(["git", "-C", cfg.repo_dir, "ls-files"], capture_output=True, text=True, check=True).stdout
    prompt = PROMPT.format(request=request, files=files, docs=repo_docs(cfg.repo_dir))
    log = (cfg.repo, 0)  # the planner's prompt and answer go to factory-logs/planner.jsonl at finish
    activity.emit("prompt", prompt, log)
    answer = runner.complete(cfg.strong_model, prompt)
    activity.emit("agent", answer, log)
    tickets = parse_tickets(answer)
    board.ensure_labels(cfg.repo)
    numbers: dict[str, int] = {}
    for t in tickets:
        deps = [numbers[d] for d in t["depends_on"] if d in numbers]  # unknown/forward deps dropped
        numbers[t["name"]] = board.create_issue(cfg.repo, t["title"], render(t, deps), [board.READY])
    return list(numbers.values())
