"""Per-ticket activity feed: what the factory and the agent are doing, as JSON lines on disk.

Written by the CLI or the UI process, read by the UI. On disk so it survives restarts and works for CLI runs too.
"""

import json
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "runs" / "activity"
_local = threading.local()  # which ticket this thread is building


def path(repo: str, number: int) -> Path:
    return ROOT / repo.replace("/", "__") / f"{number}.jsonl"


def set_current(repo: str | None, number: int | None = None) -> None:
    _local.ticket = (repo, number) if repo else None


def current() -> tuple[str, int] | None:
    return getattr(_local, "ticket", None)


def emit(kind: str, text: str, ticket: tuple[str, int] | None = None) -> None:
    """kind: factory | prompt | action | output | agent | error. No-op when no ticket is being built."""
    ticket = ticket or current()
    if not ticket:
        return
    p = path(*ticket)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a") as f:  # everything is logged whole: prompts, commands, outputs, gate runs
        f.write(json.dumps({"t": time.strftime("%H:%M:%S"), "kind": kind, "text": text}) + "\n")


def read(repo: str, number: int) -> list[dict]:
    p = path(repo, number)
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]
