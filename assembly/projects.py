"""Projects = GitHub repos the factory works on, each with a local clone and a gate command (projects.json)."""

import json
import re
import subprocess
from pathlib import Path

from . import board

ROOT = Path(__file__).resolve().parents[1]
STORE = ROOT / "projects.json"
WORKSPACE = ROOT / "workspace"  # clones of GitHub repos added through the UI
# No leading "-" so a name can never be read as a gh/git flag.
NAME_RE = re.compile(r"^[A-Za-z0-9_.][A-Za-z0-9_.-]*(/[A-Za-z0-9_.][A-Za-z0-9_.-]*)?$")


def load() -> list[dict]:
    return json.loads(STORE.read_text()) if STORE.exists() else []


def get(repo: str | None) -> dict | None:
    return next((p for p in load() if p["repo"] == repo), None)


def _put(project: dict) -> dict:
    STORE.write_text(json.dumps([p for p in load() if p["repo"] != project["repo"]] + [project], indent=2))
    return project


def _check_name(name: str) -> str:
    name = name.strip()
    if not NAME_RE.match(name):
        raise ValueError(f"not a valid repo name: {name!r}")
    return name


def detect_gate(d: Path) -> str:
    """Best guess at the repo's test command; the user can override it."""
    pkg = d / "package.json"
    if pkg.exists() and "test" in json.loads(pkg.read_text() or "{}").get("scripts", {}):
        return "npm test"
    if any((d / f).exists() for f in ("pyproject.toml", "pytest.ini", "setup.py")) or (d / "tests").is_dir():
        return "python -m pytest -q"
    if (d / "go.mod").exists():
        return "go test ./..."
    if (d / "Cargo.toml").exists():
        return "cargo test"
    return ""


def my_repos() -> list[dict]:
    return json.loads(board.gh("repo", "list", "--limit", "200", "--json", "nameWithOwner,isPrivate,description"))


def _register(repo: str, repo_dir: Path, gate: str) -> dict:
    base = board.gh("repo", "view", repo, "--json", "defaultBranchRef", "--jq", ".defaultBranchRef.name") or "main"
    board.ensure_labels(repo)
    return _put({"repo": repo, "repo_dir": str(repo_dir), "gate_cmd": gate.strip() or detect_gate(repo_dir),
                 "base": base})


def add_existing(repo: str, gate: str = "") -> dict:
    repo = _check_name(repo)
    if "/" not in repo:
        raise ValueError("use owner/name")
    d = WORKSPACE / repo.replace("/", "__")
    if not d.exists():
        WORKSPACE.mkdir(exist_ok=True)
        board.gh("repo", "clone", repo, str(d))
    return _register(repo, d, gate)


def create_new(name: str, private: bool = True, gate: str = "") -> dict:
    # shortcut: plain repo with a README, no starter template yet; add one with tests + CI + AGENTS.md next.
    url = board.gh("repo", "create", _check_name(name), "--private" if private else "--public", "--add-readme")
    return add_existing("/".join(url.rstrip("/").split("/")[-2:]), gate)


def add_local(path: str, name: str, private: bool = True, gate: str = "") -> dict:
    """Push an existing local git repo to a new GitHub repo; the folder itself becomes the clone."""
    d = Path(path).expanduser().resolve()
    git = lambda *a: subprocess.run(["git", "-C", str(d), *a], capture_output=True, text=True)
    if not d.is_dir() or git("rev-parse", "HEAD").returncode != 0:
        raise ValueError(f"{d} is not a git repo with at least one commit; commit your files there first")
    if git("remote", "get-url", "origin").returncode == 0:
        raise ValueError(f"{d} already has an origin remote; add that GitHub repo as an existing repo instead")
    board.gh("repo", "create", _check_name(name), "--private" if private else "--public",
             "--source", str(d), "--remote", "origin", "--push")
    url = git("remote", "get-url", "origin").stdout.strip().removesuffix(".git")
    return _register("/".join(re.split(r"[/:]", url)[-2:]), d, gate)


def update(repo: str, gate_cmd: str | None = None, base: str | None = None) -> dict:
    p = get(repo)
    if not p:
        raise ValueError(f"unknown project {repo}")
    if gate_cmd is not None:
        p["gate_cmd"] = gate_cmd.strip()
    if base:
        p["base"] = _check_name(base)
    return _put(p)
