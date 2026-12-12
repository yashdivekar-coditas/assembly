"""Outer loop: issue -> worktree -> build loop -> reviewer model -> PR merged into base, or back in the queue."""

import argparse
import contextlib
import json
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from . import activity, board, floor, pipeline, planner, projects, runner

RUNS = Path(__file__).resolve().parents[1] / "runs"

REVIEW_PROMPT = """You review a change written by another model. Check it against the ticket's acceptance criteria
and the engineering standards below. Request changes only for: a missed acceptance criterion, a bug, a security
hole, a test weakened or edited to pass, a change outside the ticket, or a clear breach of the standards (not taste).
First line: exactly APPROVE or REQUEST_CHANGES. Then a short bullet list of reasons.

{standards}

# Ticket
{ticket}

# Commits
{commits}

# Diff
{diff}
"""
# Per visit, not per ticket: a ticket still rejected goes back in the queue with the review and comes round again.
REVIEW_ROUNDS = 2
GITHUB_COMMENT_CHARS = 60_000  # GitHub refuses comments over 65,536 characters
CONFLICT_NOTE = """# origin/{base} moved while you worked (another ticket was merged)
Merging it into your branch left conflict markers in:
{files}
Resolve every conflict so that both your ticket and the newly merged work keep working: keep both sides'
behaviour, routes, tests and docs, never drop the other ticket's code. Then run the gate and commit (the commit
concludes the merge). Change nothing else."""

# Parallel builds share the operator's clone (worktree bookkeeping) and the base branch (one merge at a time).
GIT_LOCK, MERGE_LOCK = threading.Lock(), threading.Lock()


class Conflict(Exception):
    """The base moved and the ticket's commits no longer apply cleanly on top of it."""


def git(cwd: str, *args: str) -> str:
    return subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True, text=True).stdout


def worktree(cfg: pipeline.Config, name: str, branch: str) -> str:
    """A fresh worktree from the remote base (pattern from SWE-AF/Archon), committing as the factory."""
    wt = str(RUNS / "worktrees" / Path(cfg.repo_dir).name / name)
    with GIT_LOCK:  # parallel tickets share the clone's refs, config and worktree list
        git(cfg.repo_dir, "fetch", "origin", cfg.base)
        if Path(wt).exists():
            subprocess.run(["git", "-C", cfg.repo_dir, "worktree", "remove", "--force", wt], capture_output=True)
            shutil.rmtree(wt, ignore_errors=True)
        git(cfg.repo_dir, "worktree", "prune")
        git(cfg.repo_dir, "worktree", "add", "-B", branch, wt, f"origin/{cfg.base}")
        # Per-worktree identity: the worker's own commits and the factory's both carry the factory's name,
        # and the operator's clone and global config are left alone.
        git(cfg.repo_dir, "config", "extensions.worktreeConfig", "true")
        git(wt, "config", "--worktree", "user.name", cfg.git_name)
        git(wt, "config", "--worktree", "user.email", cfg.git_email)
        # Parallel tickets all append to README and decisions: keep both sides instead of conflicting.
        # Local to this clone (.git/info), so nothing is committed to the target repo.
        attrs = Path(cfg.repo_dir, git(cfg.repo_dir, "rev-parse", "--git-common-dir").strip(), "info", "attributes")
        if "*.md merge=union" not in (attrs.read_text() if attrs.exists() else ""):
            attrs.parent.mkdir(exist_ok=True)
            with open(attrs, "a") as f:
                f.write("*.md merge=union\n")
    return wt


def slot_env(wt: str, slot: int) -> None:
    """Parallel builds run the app side by side: each slot gets a .env from .env.example with its own ports.
    Only when .env is git-ignored, so it can never be committed."""
    example, env = Path(wt, ".env.example"), Path(wt, ".env")
    if not example.exists() or env.exists():
        return
    if subprocess.run(["git", "-C", wt, "check-ignore", "-q", ".env"]).returncode:
        return
    lines, moved = [], {}
    for line in example.read_text().splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip().upper().endswith("PORT") and value.strip().isdigit():
            moved[value.strip()] = str(int(value) + 10 * slot)
            line = f"{key}={moved[value.strip()]}"
        lines.append(line)
    text = "\n".join(lines) + "\n"
    for old, new in moved.items():  # URLs that embed a moved port, e.g. VITE_API_URL=http://localhost:3000
        text = text.replace(f":{old}", f":{new}")
    env.write_text(text)


def sync_base(cfg: pipeline.Config, wt: str) -> str | None:
    """Put the worktree's commits on top of the latest base, re-running the gate if it moved. Returns why not."""
    floor.update(stage="push")
    git(wt, "fetch", "origin", cfg.base)
    if subprocess.run(["git", "-C", wt, "merge-base", "--is-ancestor", f"origin/{cfg.base}", "HEAD"]).returncode:
        activity.emit("factory", f"origin/{cfg.base} moved; rebasing and running the gate again")
        try:
            git(wt, "rebase", f"origin/{cfg.base}")
        except subprocess.CalledProcessError as e:
            subprocess.run(["git", "-C", wt, "rebase", "--abort"], capture_output=True)
            raise Conflict(f"rebase onto origin/{cfg.base} failed:\n{e.stdout}{e.stderr}") from e
        ok, output = pipeline.gate(wt, cfg.gate_cmd, cfg.gate_timeout)
        if not ok:
            return f"the gate failed after rebasing onto origin/{cfg.base}:\n{output}"
    return None


def land(cfg: pipeline.Config, wt: str, merge: str | None = None) -> str | None:
    """Push the worktree's commits to the base as the factory. With `merge`, as a --no-ff merge of the ticket
    branch, so history groups each ticket's atomic commits and GitHub marks its PR merged. Returns why not."""
    try:
        if merge:
            branch = git(wt, "branch", "--show-current").strip()
            git(wt, "checkout", "-q", "--detach", f"origin/{cfg.base}")
            git(wt, "merge", "-q", "--no-ff", branch, "-m", merge)
        git(wt, "push", "-q", "origin", f"HEAD:{cfg.base}")
    except subprocess.CalledProcessError as e:
        return f"push to {cfg.base} was rejected:\n{e.stderr}"
    return None


def save_logs(wt: str, files: dict[str, Path]) -> None:
    """Agent logs and prompts live in the target repo under factory-logs/ (competition rule)."""
    d = Path(wt) / "factory-logs"
    d.mkdir(exist_ok=True)
    for name, src in files.items():
        if src.exists():
            shutil.copyfile(src, d / name)


def commit_all(wt: str, message: str) -> bool:
    """Commit whatever is left in the worktree. False when there was nothing to commit."""
    git(wt, "add", "-A")
    if not git(wt, "diff", "--cached", "--name-only").strip():
        return False
    git(wt, "commit", "-q", "-m", message)
    return True


def retry_later(cfg: pipeline.Config, number: int, why: str, record: dict) -> dict:
    """No human in the loop: explain on the issue (the next attempt reads its comments) and requeue it."""
    board.comment(cfg.repo, number, f"Assembly will try this again. {why[:GITHUB_COMMENT_CHARS]}\n\n"
                                    f"Attempts this visit: `{json.dumps(record['attempts'])}`")
    board.relabel(cfg.repo, number, board.READY, board.WORKING)
    activity.emit("error", f"Back in the queue: {why}")
    print(f"#{number} back in the queue because:\n{why}", flush=True)
    floor.update(now=f"#{number} back in the queue: {why.splitlines()[0]}")
    record["error"] = why.splitlines()[0]
    return record


def result(record: dict) -> str:
    return "merged" if record.get("pushed") else "back in the queue"


def build_issue(cfg: pipeline.Config, number: int, slot: int = 0) -> dict:
    activity.set_current(cfg.repo, number)  # per thread, so parallel tickets keep separate feeds
    try:
        return _build_issue(cfg, number, slot)
    except Exception as e:
        activity.emit("error", f"Build crashed: {e}")
        raise
    finally:
        activity.set_current(None)


def _ticket(issue: dict) -> str:
    """Issue text plus its discussion, so earlier failures and reviews (and any clarification) reach the next try."""
    talk = "\n\n".join(c["body"] for c in issue.get("comments") or [])
    return f"#{issue['number']} {issue['title']}\n\n{issue['body']}" + (
        f"\n\n# Discussion on the issue (newest last)\n{talk}" if talk else "")


def _build_issue(cfg: pipeline.Config, number: int, slot: int = 0) -> dict:
    issue = {"number": number, **board.get_issue(cfg.repo, number)}
    ticket = _ticket(issue)
    branch = board.branch_name(number, issue["title"])
    board.relabel(cfg.repo, number, board.WORKING, board.READY)
    floor.update(stage="build", status="working", now=f"#{number} {issue['title']}")
    wt = worktree(cfg, str(number), branch)
    slot_env(wt, slot)
    start = git(wt, "rev-parse", "HEAD").strip()
    activity.emit("factory", f"Started on branch {branch} from origin/{cfg.base}")

    t0 = time.time()
    attempts, note, review, approved = [], "", "", False
    for _ in range(REVIEW_ROUNDS):
        out = pipeline.build(wt, ticket, cfg, runner, note)
        attempts += out.attempts
        git(wt, "add", "-A")  # staged, so the diff below also covers what the worker did not commit
        changed = bool(git(wt, "diff", "--cached", "--name-only", start).strip())
        if not (out.ok and changed):
            break
        # Second check before any push, by a different agent with a fresh context and no stake in the code.
        floor.update(stage="review")
        activity.emit("factory", f"Reviewing the diff with {cfg.review_model}")
        prompt = REVIEW_PROMPT.format(
            standards=pipeline.STANDARDS + pipeline.skills(wt, "review"), ticket=ticket,
            commits=git(wt, "log", "--format=%s", f"{start}..HEAD"), diff=git(wt, "diff", "--cached", start))
        activity.emit("prompt", prompt)
        review = runner.complete(cfg.review_model, prompt).strip()
        activity.emit("agent", review)
        print(f"--- #{number} review by {cfg.review_model} ---\n{review}", flush=True)
        approved = review.splitlines()[0].strip().upper().startswith("APPROVE") if review else False
        if approved:
            break
        note = f"# A reviewer requested changes to your previous attempt (still in the working tree)\n{review}"
    record = {"repo": cfg.repo, "issue": number, "title": issue["title"], "ok": out.ok, "changed": changed,
              "model": out.model, "cost": sum(a["cost"] for a in attempts), "seconds": round(time.time() - t0),
              "attempts": attempts, "approved": approved}

    if not (out.ok and changed):
        why = "No changes were made." if out.ok else f"The gate never passed. Last output:\n```\n{out.gate_output}\n```"
        return retry_later(cfg, number, why, record)
    if not approved:
        return retry_later(cfg, number, f"The reviewer requested changes:\n{review}", record)

    # The worker commits each step itself; anything it left uncommitted becomes one last commit.
    commit_all(wt, f"chore: commit remaining changes\n\nFiles changed for this ticket that no earlier commit included.\n\nRefs #{number}")
    save_logs(wt, {f"issue-{number}.jsonl": activity.path(cfg.repo, number)})
    commit_all(wt, f"chore(factory-logs): add agent log and prompts\n\nRefs #{number}")

    for _ in range(3):  # each round: another parallel ticket may land first and conflict with this one
        try:
            with MERGE_LOCK:  # one ticket at a time rebases, re-gates and lands, so its push is never stale
                if why := sync_base(cfg, wt):
                    return retry_later(cfg, number, why, record)
                return land_ticket(cfg, wt, issue, branch, out, review, record)
        except Conflict as e:
            activity.emit("factory", f"{e}\nMerging origin/{cfg.base} in and asking the worker to resolve it")
            if why := resolve_conflicts(cfg, wt, ticket, record):
                return retry_later(cfg, number, why, record)
    return retry_later(cfg, number, f"origin/{cfg.base} kept moving under this ticket", record)


def resolve_conflicts(cfg: pipeline.Config, wt: str, ticket: str, record: dict) -> str | None:
    """Merge the moved base into the ticket branch and let a worker fix the conflicts, outside the merge lock
    so other tickets keep landing. The gate decides, as always. Returns why not."""
    if not subprocess.run(["git", "-C", wt, "merge", "--no-edit", f"origin/{cfg.base}"], capture_output=True).returncode:
        return None  # merged cleanly after all
    files = git(wt, "diff", "--name-only", "--diff-filter=U").split()
    out = pipeline.build(wt, ticket, cfg, runner, CONFLICT_NOTE.format(base=cfg.base, files="\n".join(files)))
    record["attempts"] += out.attempts
    record["cost"] += sum(a["cost"] for a in out.attempts)
    left = subprocess.run(["git", "-C", wt, "grep", "-lE", "^(<<<<<<<|>>>>>>>) "], capture_output=True, text=True).stdout
    if not out.ok or left:
        subprocess.run(["git", "-C", wt, "merge", "--abort"], capture_output=True)
        return f"Could not resolve conflicts with origin/{cfg.base} in {files}" + (f" (markers left in {left})" if left else "")
    commit_all(wt, f"merge: resolve conflicts with {cfg.base}\n\nRefs #{record['issue']}")  # no-op if the worker committed
    return None


def land_ticket(cfg: pipeline.Config, wt: str, issue: dict, branch: str, out, review: str, record: dict) -> dict:
    """Reviewed PR, then merged by the factory itself: no human approves or merges anything."""
    number = issue["number"]
    git(wt, "push", "-q", "--force", "-u", "origin", branch)
    body = (f"Closes #{number}\n\nBuilt by Assembly with `{out.model}` in {len(record['attempts'])} attempt(s), "
            f"${record['cost']:.4f}.\n\n## Gate `{cfg.gate_cmd}`\n```\n{out.gate_output[-GITHUB_COMMENT_CHARS // 2:]}\n```\n\n"
            f"## Review by `{cfg.review_model}`: approved\n{review}")
    record["pr"] = board.open_pr(cfg.repo, cfg.base, branch, issue["title"], body)
    activity.emit("factory", f"PR opened and approved: {record['pr']}. Merging into {cfg.base}")
    # A local --no-ff merge pushed by the factory, not `gh pr merge`: GitHub would author that merge commit as
    # the token's human account. GitHub marks the PR merged once its head lands on the base.
    if why := land(cfg, wt, merge=f"Merge #{number}: {issue['title']}\n\nCloses #{number}\nPR: {record['pr']}"):
        return retry_later(cfg, number, why, record)
    record["pushed"] = git(wt, "rev-parse", "HEAD").strip()
    board.comment(cfg.repo, number, f"Merged into `{cfg.base}` as {record['pushed']} via {record['pr']}.")
    board.relabel(cfg.repo, number, board.DONE, board.WORKING)
    with contextlib.suppress(subprocess.CalledProcessError):  # "Closes #N" only works when base is the default
        board.gh("issue", "close", str(number), "--repo", cfg.repo)
    activity.emit("factory", f"Merged into {cfg.base}: {record['pushed']}")
    return record


def log(record: dict) -> None:
    RUNS.mkdir(exist_ok=True)
    with open(RUNS / "runs.jsonl", "a") as f:
        f.write(json.dumps(record) + "\n")
    print(json.dumps(record, indent=2))


def _build_and_log(cfg: pipeline.Config, n: int, slot: int, report) -> None:
    try:
        rec = build_issue(cfg, n, slot)
    except Exception as e:  # one broken ticket must not stop a hands-off run: requeue it
        report(f"#{n} crashed: {e}")
        with contextlib.suppress(subprocess.CalledProcessError):
            board.relabel(cfg.repo, n, board.READY, board.WORKING)
        return
    log(rec)
    report(f"#{n}: {result(rec)} · ${rec['cost']:.4f} · {rec['seconds']}s")


def run_ready(cfg: pipeline.Config, report=print) -> int:
    """Build ready issues whose dependencies are closed, up to cfg.parallel at once, until none is left to start.
    A slot that frees up looks again, so tickets unblocked by a merge start straight away. Returns how many."""
    tried, running, waiting = 0, {}, set()  # running: future -> (issue, slot)
    with ThreadPoolExecutor(cfg.parallel) as pool:
        while True:
            busy = {n for n, _ in running.values()}
            free = sorted(set(range(cfg.parallel)) - {s for _, s in running.values()})
            for issue in sorted(board.ready_issues(cfg.repo), key=lambda i: i["number"]) if free else []:
                n = issue["number"]
                if n in busy or not free:
                    continue
                deps = board.depends_on(issue["body"])
                if any(board.get_issue(cfg.repo, d)["state"] != "CLOSED" for d in deps):
                    if n not in waiting:
                        report(f"#{n} waits on {deps} to be merged")
                        waiting.add(n)
                    continue
                slot = free.pop(0)
                report(f"Building #{n} {issue['title']}" + (f" (slot {slot})" if cfg.parallel > 1 else ""))
                running[pool.submit(_build_and_log, cfg, n, slot, report)] = (n, slot)
                tried += 1
            floor.update(agents_active=len(running))
            if not running:
                return tried
            for f in wait(running, return_when=FIRST_COMPLETED).done:
                f.result()  # _build_and_log never raises; this just surfaces a bug in it
                del running[f]


FACTORY_MD = """# FACTORY.md

Written by the factory itself at the end of the run (`assembly finish`). {message}

## How the factory works

1. **Plan.** A planner model reads the problem statement and the repo's own docs and splits the work into GitHub
   issues sliced by behaviour, each with EARS acceptance criteria and the decisions it took where the spec was
   unclear.
2. **Pick up.** Every minute it looks for new GitHub issues (stories added mid-run) and queues them. Up to
   {parallel} independent tickets are built at the same time, each in its own worktree with its own ports; a
   ticket starts as soon as the tickets it depends on are merged.
3. **Build.** Each issue gets its own branch `<feat|fix>/<issue>-<slug>` in a fresh git worktree and a fresh-context coding
   agent (OpenHands SDK) on an OpenAI-compatible endpoint, briefed with the repo's docs and the factory's
   engineering standards (test-first vertical slices, smallest complete change, clean code, atomic commits).
   Worker models, cheapest first: {workers}.
4. **Gate.** Success is decided by a command, never by the agent: `{gate}`. A failure goes back to the worker
   with the output, then up the model ladder. No step or time limits; the agent's stuck detector ends loops.
5. **Review.** A second agent (`{reviewer}`, fresh context, did not write the code) reviews every diff against
   the acceptance criteria and the standards. A change request goes back to the worker.
6. **Merge.** The worker commits each step as a Conventional Commit referencing the issue. The factory rebases
   the branch on `{base}` (running the whole gate again if `{base}` moved), opens a PR with the gate output and
   the review, and merges it itself with `--no-ff`, so each issue is one merge commit holding its atomic
   commits. Everything is committed as `{git_name}`. No human approves or merges anything.
7. **Never gives up.** A ticket that fails the gate or the review goes back in the queue with the reason posted
   on its issue; the next attempt reads those comments, so each try starts from what the last one learned.
8. **Report.** A heartbeat to Factory Floor every minute on its own thread; agent logs and prompts in `factory-logs/`.

## How it tested itself

Every merge into `{base}` passed `{gate}` in its worktree, including every test that was already in the repo,
and was approved by the reviewer. Workers write a failing test for each acceptance criterion before the code
and never edit existing tests to make them pass.

## Results

| Issue | Result | Model | Attempts | Time |
|---|---|---|---|---|
{rows}

Usage per model (running totals): {usage}

Human interventions: {humans}

## Decisions

{decisions}

## Where it got stuck

{stuck}
"""
LOOP_PID = "loop.pid"


def _alive(pid_file: Path) -> bool:
    try:
        os.kill(int(pid_file.read_text()), 0)
        return True
    except (OSError, ValueError):
        return False


def finish(cfg: pipeline.Config, message: str) -> None:
    """Commit FACTORY.md and all logs to the base branch as the factory, then tell Factory Floor we're done."""
    if _alive(RUNS / LOOP_PID):  # its next `working` heartbeat would clear our finish time
        raise SystemExit("stop `assembly loop` first (Ctrl-C), then run finish")
    floor.update(stage="finish", now="Writing FACTORY.md and logs")
    wt = worktree(cfg, "finish", "assembly/finish")
    lines = (RUNS / "runs.jsonl").read_text().splitlines() if (RUNS / "runs.jsonl").exists() else []
    records = [r for r in map(json.loads, lines) if r.get("repo") == cfg.repo]
    logs = {p.name.replace(".jsonl", "") for p in activity.path(cfg.repo, 0).parent.glob("*.jsonl")}
    save_logs(wt, {f"issue-{n}.jsonl" if n != "0" else "planner.jsonl": activity.path(cfg.repo, int(n)) for n in logs})
    (Path(wt) / "factory-logs" / "runs.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    decisions = Path(wt) / "factory-logs" / "decisions.md"
    (Path(wt) / "FACTORY.md").write_text(FACTORY_MD.format(
        message=message, workers=", ".join(f"`{m}`" for m in cfg.worker_models), gate=cfg.gate_cmd,
        reviewer=cfg.review_model, git_name=cfg.git_name, base=cfg.base, parallel=cfg.parallel,
        rows="\n".join(f"| #{r['issue']} {r.get('title', '')} | {result(r)} | {r['model'] or '-'} | "
                       f"{len(r['attempts'])} | {r['seconds']}s |" for r in records) or "| - | - | - | - | - |",
        usage=", ".join(f"`{m}` {u['prompt_tokens']}+{u['completion_tokens']} tokens in {u['calls']} calls"
                        for m, u in floor.state["usage"].items()) or "none recorded",
        humans=floor.state["human_interventions"],
        decisions=f"From `factory-logs/decisions.md`:\n\n{decisions.read_text()}" if decisions.exists()
        else "Planner decisions are in each issue's Decisions section.",
        stuck="\n".join(f"- #{r['issue']}: {r['error']}" for r in records if r.get("error"))
        or "Every ticket landed on its first visit."))
    commit_all(wt, "docs: add FACTORY.md and the factory logs\n\nHow the factory worked, tested itself and where it "
                   "got stuck, with every agent log and prompt.")
    if why := sync_base(cfg, wt) or land(cfg, wt):
        raise SystemExit(f"could not push FACTORY.md: {why}")
    floor.done(message, {"repo": f"https://github.com/{cfg.repo}"})


def report_progress(cfg: pipeline.Config) -> None:
    """Progress bar on Factory Floor: the factory's issues that are closed, out of all of them."""
    ours = [i for i in board.all_issues(cfg.repo) if {l["name"] for l in i["labels"]} & set(board.LABELS)]
    floor.update(progress={"done": sum(i["state"] == "CLOSED" for i in ours), "total": len(ours)})


def loop(cfg: pipeline.Config) -> None:
    """Hands-off mode: queue new GitHub issues as they arrive and build everything ready, forever."""
    RUNS.mkdir(exist_ok=True)
    (RUNS / LOOP_PID).write_text(str(os.getpid()))
    # A killed or restarted run leaves issues mid-build (or handed to a human by older versions): requeue them.
    for i in board.all_issues(cfg.repo):
        stale = {l["name"] for l in i["labels"]} & {board.WORKING, board.HUMAN}
        if i["state"] == "OPEN" and stale:
            print(f"Requeued #{i['number']} {i['title']}")
            board.relabel(cfg.repo, i["number"], board.READY, stale.pop())
    while True:
        tried = 0
        try:
            # shortcut: trusts every issue author, fine for the private competition repo; add an author
            # allowlist before pointing loop at a public repo (issue text drives an agent on this machine).
            for i in board.new_issues(cfg.repo):
                print(f"New issue #{i['number']} {i['title']}: queued")
                board.relabel(cfg.repo, i["number"], board.READY)
            report_progress(cfg)
            tried = run_ready(cfg, report=lambda text: (print(text), report_progress(cfg)))
            floor.update(stage="wait-issues", agents_active=0, status="working", now="Waiting for new GitHub issues")
        except Exception as e:  # GitHub or network hiccup: report it and try again next minute
            print(f"loop error: {e}")
            floor.update(status="blocked", now=f"loop error, retrying in 60s: {e}")
        if not tried:  # requeued tickets go round again at once; only an idle factory waits for new issues
            time.sleep(60)


def main() -> None:
    p = argparse.ArgumentParser(prog="assembly")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("plan", help="turn a prompt into ready GitHub issues").add_argument("prompt")
    sub.add_parser("build", help="build one issue into a PR").add_argument("issue", type=int)
    sub.add_parser("run", help="build every ready issue whose dependencies are closed")
    sub.add_parser("loop", help="hands-off: pick up new issues every minute and build everything ready")
    sub.add_parser("finish", help="commit FACTORY.md and logs, then send done").add_argument("message")
    sub.add_parser("ui", help="open the workbench (projects, board, live agent feed) in the browser")
    p.add_argument("--project", help="owner/name from projects.json; default: ASSEMBLY_REPO etc. from the env")
    a = p.parse_args()
    if a.cmd == "ui":
        import webbrowser
        from . import web
        # The UI builds too, so it reports like the CLI. shortcut: running `loop` at the same time means two
        # heartbeat senders sharing runs/floor.json; run one of them at a time.
        floor.start()  # no-op without FLOOR_URL
        threading.Timer(1, webbrowser.open, ["http://127.0.0.1:8765"]).start()
        return web.serve()
    if a.project and not projects.get(a.project):
        raise SystemExit(f"unknown project {a.project}; add it in the UI first")
    try:
        cfg = pipeline.Config.from_env(projects.get(a.project))
    except ValueError as e:
        raise SystemExit(str(e))
    if a.cmd != "finish":
        floor.start()  # no-op without FLOOR_URL
    if a.cmd == "plan":
        print("created issues:", planner.plan(cfg, a.prompt))
    elif a.cmd == "build":
        log(build_issue(cfg, a.issue))
    elif a.cmd == "loop":
        loop(cfg)
    elif a.cmd == "finish":
        finish(cfg, a.message)
    else:
        run_ready(cfg)


if __name__ == "__main__":
    main()
