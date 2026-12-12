"""GitHub Issues as the board (plan D4), through the gh CLI. Uses GH_TOKEN if set."""

import json
import re
import subprocess

READY, WORKING, PR_OPEN, HUMAN = "assembly:ready", "assembly:in-progress", "assembly:pr-open", "assembly:needs-human"
DONE = "assembly:done"  # PR reviewed and merged into the base by the factory
LABELS = {READY: "0e8a16", WORKING: "fbca04", PR_OPEN: "1d76db", HUMAN: "d93f0b", DONE: "5319e7"}
DEPS_RE = re.compile(r"<!-- assembly:depends_on=([\d,]*) -->")


def gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout.strip()


def ensure_labels(repo: str) -> None:
    for name, color in LABELS.items():
        gh("label", "create", name, "--color", color, "--force", "--repo", repo)


def create_issue(repo: str, title: str, body: str, labels: list[str]) -> int:
    url = gh("issue", "create", "--repo", repo, "--title", title, "--body", body, *[a for l in labels for a in ("--label", l)])
    return int(url.rstrip("/").rsplit("/", 1)[1])


def new_issues(repo: str) -> list[dict]:
    """Open issues the factory has never touched, e.g. stories the organisers add mid-run."""
    # shortcut: all_issues stops at 200 issues; page through them if a repo ever has more.
    return [i for i in all_issues(repo) if i["state"] == "OPEN" and not {l["name"] for l in i["labels"]} & set(LABELS)]


def get_issue(repo: str, number: int) -> dict:
    return json.loads(gh("issue", "view", str(number), "--repo", repo, "--json", "number,title,body,state,comments"))


def ready_issues(repo: str) -> list[dict]:
    return json.loads(gh("issue", "list", "--repo", repo, "--label", READY, "--state", "open", "--limit", "100",
                         "--json", "number,title,body"))


def all_issues(repo: str) -> list[dict]:
    return json.loads(gh("issue", "list", "--repo", repo, "--state", "all", "--limit", "200",
                         "--json", "number,title,state,labels,url"))


def issue_detail(repo: str, number: int) -> dict:
    return json.loads(gh("issue", "view", str(number), "--repo", repo, "--json",
                         "number,title,body,state,labels,url,comments"))


def branch_name(number: int, title: str) -> str:
    """`<type>/<issue>-<slug>`, e.g. `fix/1-404-for-unknown-project`: the intent reads from the branch alone."""
    kind = "fix" if re.match(r"\s*(fix|bug)", title, re.I) else "feat"
    skip = {kind, "a", "an", "the", "and", "to", "of", "for", "with", "in", "on", "when"}
    words = [w for w in re.findall(r"[a-z0-9]+", title.lower()) if w not in skip]
    slug = "-".join(words)
    if len(slug) > 40:  # cut at a word boundary
        slug = slug[:41].rsplit("-", 1)[0]
    return f"{kind}/{number}-{slug}"


def prs_for(repo: str, number: int) -> list[dict]:
    prs = json.loads(gh("pr", "list", "--repo", repo, "--state", "all", "--limit", "200", "--json",
                        "number,title,url,state,reviewDecision,statusCheckRollup,headRefName"))
    # shortcut: newest 200 PRs only, fine for a single run's repo; page through them for long-lived repos
    return [p for p in prs if re.fullmatch(rf"(assembly/{number}|[a-z]+/{number}-.*)", p["headRefName"])]


def depends_on(body: str) -> list[int]:
    m = DEPS_RE.search(body or "")
    return [int(n) for n in m.group(1).split(",") if n] if m else []


def relabel(repo: str, number: int, add: str, remove: str | None = None) -> None:
    args = ["issue", "edit", str(number), "--repo", repo, "--add-label", add]
    gh(*args, *(["--remove-label", remove] if remove else []))


def comment(repo: str, number: int, text: str) -> None:
    gh("issue", "comment", str(number), "--repo", repo, "--body", text)


def open_pr(repo: str, base: str, branch: str, title: str, body: str) -> str:
    try:
        return gh("pr", "create", "--repo", repo, "--base", base, "--head", branch, "--title", title, "--body", body)
    except subprocess.CalledProcessError:  # PR for this branch already exists; the push updated it
        return gh("pr", "view", branch, "--repo", repo, "--json", "url", "--jq", ".url")
