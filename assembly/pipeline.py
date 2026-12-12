"""Inner build loop for one ticket: worker pass -> gate -> retry with the error -> escalate model -> human.

Pattern from Archon's `until_bash` loops: fresh context each pass, the loop ends only when a command passes.
No GitHub here, so it can be tested with a fake runner.
"""

import os
import re
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path

from . import activity, floor

# Distilled from the tdd and code-review skills (mattpocock/skills, MIT), ponytail (MIT) and a clean-code guide.
STANDARDS = Path(__file__).with_name("standards.md").read_text()
# Local, git-ignored skill files: skills/*.md for everyone, skills/<worker|review>/*.md for that role,
# skills/<node|python>/*.md for that stack. Anything else (e.g. skills/unused/) is never sent.
SKILLS = Path(__file__).resolve().parents[1] / "skills"
SKILLS_HEADER = ("# Team skills\nApply these as rules for this ticket; the repo's own docs still win. Skip any step "
                 "that asks a user or opens a plan mode. Your only tools are terminal, file_editor and finish: where "
                 "these files say Read, Grep, Glob, Edit or Write, use file_editor or the terminal instead.")


def skills(workdir: str, role: str) -> str:
    """Every worker step re-sends these, so each role only gets what it uses."""
    d = Path(workdir)
    stack = "node" if (d / "package.json").exists() else "python" if any(
        (d / f).exists() for f in ("pyproject.toml", "requirements.txt", "setup.py")) else ""
    dirs = [SKILLS, SKILLS / role] + ([SKILLS / stack] if stack else [])
    files = [p for folder in dirs for p in sorted(folder.glob("*.md"))]  # a missing folder just yields nothing
    body = "\n\n".join(f"## {p.stem}\n" + re.sub(r"\A---\n.*?\n---\n", "", p.read_text(), flags=re.S)
                       for p in files)  # front matter is for Claude Code, not the worker
    return f"\n\n{SKILLS_HEADER}\n\n{body}" if body else ""
WORKER_RULES = """You are a worker in an automated software factory. Implement ONLY the ticket below in the current repository.
- First read the repo's convention docs (AGENTS.md, CLAUDE.md, CONTRIBUTING.md, README.md, whichever exist)
  and one existing module like the one you are changing; follow their patterns.
- Keep the change limited to the acceptance criteria, and add tests that prove each criterion.
- Another agent may be building a different ticket in a sibling worktree at the same time, sharing the
  database: if a test fails on data your change cannot have touched, run it again before changing code.
- If a package ships agent docs (node_modules/*/*/agents/; in a pnpm workspace also apps/*/node_modules and
  packages/*/node_modules, so run `find . -path '*/agents/llms.txt' -not -path '*/.pnpm/*'` after installing),
  read them first and obey them: global.md, then
  rules.md (and setup.md before installing or wiring it), then agents/components/<name>.md for every
  component you use; older packages ship agents/llms.txt instead. Use its components as they are: never
  restyle them, copy their source, or add another component kit.
- For UI changes, add or extend a browser (Playwright) test if the repo has Playwright set up.
- If the ticket is unclear, pick the most reasonable reading on purpose and append the question, your
  decision and why to factory-logs/decisions.md (create it if missing).
- Update README.md when you add behaviour a user or developer needs to know about.
- Commit each small working step yourself as described under Commits below; the ticket number is in its title.
- The factory decides success by running `{gate}` in this directory. Run it yourself before you finish.

"""


@dataclass
class Config:
    repo: str  # owner/name on GitHub
    repo_dir: str  # local clone of repo
    gate_cmd: str
    base: str = "main"
    strong_model: str = "openrouter/deepseek/deepseek-v4-pro"
    review_model: str = "openrouter/z-ai/glm-5"
    worker_models: list[str] = field(default_factory=lambda: ["openrouter/deepseek/deepseek-v4-flash"])
    tries_per_model: int = 2  # per visit; a ticket that fails goes back in the queue and is tried again later
    max_iterations: int | None = None  # agent steps per pass; None = unlimited (stuck detection still applies)
    gate_timeout: int | None = None  # seconds; None = unlimited
    parallel: int = 2  # tickets built at once; the shared LLM endpoint asks for 1-2 agents per team
    # The factory's own git identity, kept apart from the operator's so history shows only the factory committed.
    git_name: str = "assembly-factory"
    git_email: str = "assembly-factory@users.noreply.github.com"

    @classmethod
    def from_env(cls, project: dict | None = None) -> "Config":
        """Models come from the environment; repo settings from a projects.json entry if given, else env."""
        env = dict(os.environ)
        if project:
            env.update(ASSEMBLY_REPO=project["repo"], ASSEMBLY_REPO_DIR=project["repo_dir"],
                       ASSEMBLY_GATE_CMD=project.get("gate_cmd", ""), ASSEMBLY_BASE=project.get("base", "main"))
        missing = [k for k in ("ASSEMBLY_REPO", "ASSEMBLY_REPO_DIR") if not env.get(k)]
        if missing:  # ValueError, not SystemExit: the UI calls this from request threads
            raise ValueError(f"missing env: {', '.join(missing)} (see .env.example)")
        d = cls(env["ASSEMBLY_REPO"], os.path.expanduser(env["ASSEMBLY_REPO_DIR"]), env.get("ASSEMBLY_GATE_CMD", ""))
        d.base = env.get("ASSEMBLY_BASE", d.base)
        d.strong_model = env.get("ASSEMBLY_STRONG_MODEL", d.strong_model)
        d.review_model = env.get("ASSEMBLY_REVIEW_MODEL", d.review_model)
        if env.get("ASSEMBLY_WORKER_MODELS"):
            d.worker_models = [m.strip() for m in env["ASSEMBLY_WORKER_MODELS"].split(",") if m.strip()]
        d.tries_per_model = int(env.get("ASSEMBLY_TRIES_PER_MODEL", d.tries_per_model))
        d.max_iterations = int(env["ASSEMBLY_MAX_ITERATIONS"]) if env.get("ASSEMBLY_MAX_ITERATIONS") else None
        d.gate_timeout = int(env["ASSEMBLY_GATE_TIMEOUT"]) if env.get("ASSEMBLY_GATE_TIMEOUT") else None
        d.parallel = max(1, int(env.get("ASSEMBLY_PARALLEL", d.parallel)))
        d.git_name = env.get("ASSEMBLY_GIT_NAME", d.git_name)
        d.git_email = env.get("ASSEMBLY_GIT_EMAIL", d.git_email)
        return d


@dataclass
class Outcome:
    ok: bool = False
    model: str | None = None
    attempts: list[dict] = field(default_factory=list)
    gate_output: str = ""

    @property
    def cost(self) -> float:
        return sum(a["cost"] for a in self.attempts)


GATE_PROMPT_CHARS = 40_000  # ~10K tokens of gate output in a retry prompt, inside a 131K context
GATE_LOCK = threading.Lock()  # parallel tickets share one database and Docker: one gate run at a time


def gate(workdir: str, cmd: str, timeout: int | None) -> tuple[bool, str]:
    # gate_cmd comes from the operator's own config, so shell=True is acceptable here.
    try:
        with GATE_LOCK:
            p = subprocess.run(cmd, shell=True, cwd=workdir, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"gate timed out after {timeout}s"
    return p.returncode == 0, f"exit code {p.returncode}\n" + p.stdout + p.stderr


def build(workdir: str, ticket: str, cfg: Config, runner, note: str = "") -> Outcome:
    """`note` is extra feedback for the first attempt, e.g. a reviewer's change request from the last round."""
    if not cfg.gate_cmd.strip():  # an empty shell command exits 0, so every attempt would "pass"
        raise ValueError("no gate (test) command set for this project")
    out = Outcome()
    output = gate_note = ""
    team = skills(workdir, "worker")
    for model in cfg.worker_models:  # escalation ladder: cheap first, stronger after repeated failure
        for _ in range(cfg.tries_per_model):
            task = WORKER_RULES.format(gate=cfg.gate_cmd) + STANDARDS + team + f"\n\n# Ticket\n{ticket}"
            task += "".join(f"\n\n{n}" for n in (note, gate_note) if n)
            activity.emit("factory", f"Attempt {len(out.attempts) + 1} with {model}")
            activity.emit("prompt", task)
            floor.update(stage="build")
            r = runner.run_worker(workdir, task, model, cfg.max_iterations)
            if r.status.startswith("error"):  # provider down, out of credit or crashed: next model, not a retry
                out.attempts.append({"model": model, "status": r.status, "cost": r.cost, "gate_passed": False})
                activity.emit("error", f"{model} failed ({r.status}); moving to the next model")
                print(f"model {model} failed ({r.status}); moving to the next model", flush=True)
                output = f"The worker crashed: {r.status}"
                break
            activity.emit("factory", f"Worker stopped ({r.status}). Running gate: {cfg.gate_cmd}")
            floor.update(stage="gate")
            ok, output = gate(workdir, cfg.gate_cmd, cfg.gate_timeout)
            if r.status != "finished":  # crashed or stuck proves nothing, even if the old tests still pass
                ok, output = False, f"The worker did not finish (status: {r.status})\n\n{output}"
            out.attempts.append({"model": model, "status": r.status, "cost": r.cost, "gate_passed": ok})
            activity.emit("factory", f"Gate {'PASSED' if ok else 'FAILED'} · ${out.cost:.4f} so far")
            activity.emit("output", output)  # the whole gate output is logged
            print(f"--- gate {'PASSED' if ok else 'FAILED'} ({model}) ---\n{output}", flush=True)
            if ok:
                out.ok, out.model, out.gate_output = True, model, output
                return out
            # Only the prompt is trimmed, to fit the model's context (install + e2e output can be huge);
            # failures are at the end. The full output is in the log above.
            gate_note = f"# The previous attempt failed the gate. End of its output:\n```\n{output[-GATE_PROMPT_CHARS:]}\n```"
    out.gate_output = output
    return out  # bounded loop ran out: caller hands it to a human (plan D9), never auto-approves
