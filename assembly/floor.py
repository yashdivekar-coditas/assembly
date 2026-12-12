"""Factory Floor reporting (FLOOR_URL, FLOOR_TOKEN): pipeline at start, heartbeat every 60s, `done` at the end.
Never raises. Running totals live in runs/floor.json so restarts keep them; delete it after a rehearsal."""

import json
import os
import threading
import time
import urllib.request
from pathlib import Path

STATE = Path(__file__).resolve().parents[1] / "runs" / "floor.json"
STAGES = ["plan", "build", "gate", "review", "push", "wait-issues", "finish"]
GAP = 2.1  # seconds between sends: the floor allows 30 messages a minute
_lock = threading.Lock()
_last = [0.0]


def load() -> dict:
    s = {"stage": "plan", "status": "working", "now": "", "agents_active": 0, "human_interventions": 0, "usage": {}}
    try:
        s.update(json.loads(STATE.read_text()))
    except (OSError, ValueError):
        pass
    return s


state = load()


def _save() -> None:
    # The UI process counts interventions while `loop` reports: never write back a smaller count.
    # shortcut: read-then-write without a file lock; two clicks in the same instant can lose one count.
    state["human_interventions"] = max(state["human_interventions"], load()["human_interventions"])
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(state))
    except OSError:
        pass


def send(event: dict) -> int | None:
    """POST one event. Returns the HTTP status, or None if it could not be sent. Never raises."""
    url = os.environ.get("FLOOR_URL")
    if not url:
        return None
    with _lock:  # also spaces sends out to stay under the rate limit
        time.sleep(max(0.0, _last[0] + GAP - time.time()))
        _last[0] = time.time()
        try:
            # The floor sits behind Cloudflare, which answers Python's default User-Agent with 403 (error 1010).
            req = urllib.request.Request(url, data=json.dumps(event).encode(), method="POST", headers={
                "Content-Type": "application/json", "User-Agent": "assembly-factory/0.1",
                "Authorization": f"Bearer {os.environ.get('FLOOR_TOKEN', '')}"})
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status
        except Exception as e:  # 4xx/5xx, timeouts, DNS: report and carry on
            print(f"floor: {event.get('type')} not accepted: {e}")
            return None


def wire_usage(usage: dict) -> dict:
    """The floor's usage shape (read from its board code): {by_model: [...], llm_calls}."""
    return {"by_model": [{"model": m, "input_tokens": u["prompt_tokens"], "output_tokens": u["completion_tokens"],
                          "cost_usd": u["cost"], "llm_calls": u["calls"]} for m, u in usage.items()],
            "llm_calls": sum(u["calls"] for u in usage.values()),
            "cost_estimated": True}  # LiteLLM list prices; a free endpoint really costs $0


def heartbeat() -> int | None:
    state["human_interventions"] = max(state["human_interventions"], load()["human_interventions"])
    # Stages ride along on every heartbeat, so a lost `pipeline` event or a board reset can't get us rejected.
    event = {"type": "heartbeat", "stages": STAGES, **{k: v for k, v in dict(state).items() if v not in ("", None)}}
    event["usage"] = wire_usage(event.get("usage") or {})
    return send(event)


def update(**fields) -> None:
    """Change stage/status/now/agents_active. A stage or status change is sent at once, the rest on the timer."""
    if fields.get("now"):
        fields["now"] = fields["now"][:200]
    changed = any(k in ("stage", "status") and state.get(k) != v for k, v in fields.items())
    state.update(fields)
    _save()
    if changed:
        heartbeat()


def add_usage(model: str, prompt_tokens: int, completion_tokens: int, cost: float, calls: int = 1) -> None:
    u = state["usage"].setdefault(model, {"prompt_tokens": 0, "completion_tokens": 0, "cost": 0.0, "calls": 0})
    u["prompt_tokens"] += prompt_tokens
    u["completion_tokens"] += completion_tokens
    u["cost"] = round(u["cost"] + cost, 6)
    u["calls"] += calls
    _save()


def human() -> None:
    """A person typed, approved or fixed something. Reported honestly as a running total."""
    state["human_interventions"] = max(state["human_interventions"], load()["human_interventions"]) + 1
    _save()


def announce() -> None:
    send({"type": "pipeline", "stages": STAGES, "stage": state["stage"]})


def start() -> None:
    """Announce the pipeline and heartbeat every 60s on a daemon thread, outside the agent loop."""
    if not os.environ.get("FLOOR_URL"):
        return
    announce()

    def beat():
        while True:
            try:
                heartbeat()
            except Exception as e:  # a dead heartbeat thread would show STALLED for the rest of the run
                print(f"floor: heartbeat failed: {e}")
            time.sleep(60)

    threading.Thread(target=beat, daemon=True, name="floor-heartbeat").start()


def done(message: str, links: dict) -> None:
    state["status"] = "done"
    _save()
    send({"type": "done", "message": message, "links": links})


if __name__ == "__main__":
    # Standalone sender: `python -m assembly.floor` heartbeats whatever the running factory last saved to
    # runs/floor.json, so a stalled heartbeat thread inside `loop` can't make the floor show STALLED.
    if not os.environ.get("FLOOR_URL"):
        raise SystemExit("FLOOR_URL is not set: run it as `uv run --env-file .env python -m assembly.floor`")
    while True:
        state.update(load())
        if state.get("status") == "done":
            break
        try:
            code = heartbeat()
            print(time.strftime("%H:%M:%S"), f"heartbeat HTTP {code}:", state.get("stage"), "-", state.get("now"), flush=True)
        except Exception as e:
            print(f"floor: heartbeat failed: {e}", flush=True)
        time.sleep(60)
