"""Local workbench: projects, a Jira-style board drawn from GitHub issues, and a live per-ticket agent feed.

GitHub stays the system of record; this only reads it through gh and shows what the agent is doing.
"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import activity, board, cli, floor, pipeline, planner, projects

PAGE = Path(__file__).with_name("ui.html")
COLUMNS = [("Ready", board.READY), ("In progress", board.WORKING), ("PR open", board.PR_OPEN),
           ("Needs human", board.HUMAN)]
chats: dict[str, list[dict]] = {}  # per-project factory chat
job = threading.Lock()  # shortcut: one job at a time across projects (16 GB laptop); upgrade to a queue later
busy: dict = {"label": None}
_cache: dict[str, tuple[float, object]] = {}


def say(repo: str, who: str, text: str) -> None:
    chats.setdefault(repo, []).append({"t": time.strftime("%H:%M:%S"), "who": who, "text": text})


def cached(key: str, ttl: float, fn):
    """gh calls cost ~1s and count against the 5000/h API limit, so polls share results for a few seconds."""
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    value = fn()
    _cache[key] = (time.time(), value)
    return value


def columns(issues: list[dict]) -> dict[str, list[dict]]:
    cols = {"Backlog": []} | {name: [] for name, _ in COLUMNS} | {"Done": []}
    for i in issues:
        labels = {l["name"] for l in i["labels"]}
        if i["state"] == "CLOSED":
            if labels & set(board.LABELS):
                cols["Done"].append(i)
            continue
        for name, label in reversed(COLUMNS):  # most advanced label wins if several are set
            if label in labels:
                cols[name].append(i)
                break
        else:
            cols["Backlog"].append(i)  # open issue the factory hasn't been given yet
    return cols


def start(repo: str, label: str, fn) -> bool:
    if not job.acquire(blocking=False):
        return False
    busy["label"] = label

    def go():
        try:
            fn()
        except Exception as e:
            say(repo, "factory", f"Error: {e}")
        finally:
            busy["label"] = None
            _cache.clear()
            job.release()

    threading.Thread(target=go, daemon=True).start()
    return True


def plan_and_run(cfg: pipeline.Config, prompt: str) -> None:
    say(cfg.repo, "factory", "Planning tickets…")
    nums = planner.plan(cfg, prompt)
    say(cfg.repo, "factory", f"Created issues {', '.join(f'#{n}' for n in nums)}. Building the ready ones…")
    _cache.clear()
    for _ in range(30):  # GitHub's issue list lags a few seconds behind creation; an early look finds nothing
        if set(nums) <= {i["number"] for i in board.ready_issues(cfg.repo)}:
            break
        time.sleep(2)
    cli.run_ready(cfg, report=lambda text: (say(cfg.repo, "factory", text), cli.report_progress(cfg)))
    floor.update(stage="wait-issues", agents_active=0, status="working", now="Waiting for new GitHub issues")
    say(cfg.repo, "factory", "Done.")


def build_one(cfg: pipeline.Config, n: int) -> None:
    say(cfg.repo, "factory", f"Building #{n}…")
    floor.update(agents_active=1)
    rec = cli.build_issue(cfg, n)
    cli.log(rec)
    cli.report_progress(cfg)
    floor.update(stage="wait-issues", agents_active=0, now="Waiting for new GitHub issues")
    say(cfg.repo, "factory", f"#{n}: {cli.result(rec)}" + (f" ({rec['pr']})" if rec.get("pr") else ""))


def issue_view(repo: str, n: int) -> dict:
    d = cached(f"issue:{repo}:{n}", 10, lambda: {**board.issue_detail(repo, n), "prs": board.prs_for(repo, n)})
    # Full prompts are for factory-logs/; the feed shows their start so they don't flood it.
    feed = activity.read(repo, n)
    return {**d, "activity": feed}


def serve(port: int = 8765) -> None:
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class H(BaseHTTPRequestHandler):
        def _send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.end_headers()
            self.wfile.write(data)

        def _trusted(self) -> bool:
            # Blocks other websites (CSRF) and DNS rebinding: this server can create repos and run commands.
            origin = self.headers.get("Origin")
            return self.headers.get("Host", "") in hosts and (origin is None or origin in {f"http://{h}" for h in hosts})

        def _project(self, repo):
            p = projects.get(repo)
            if not p:
                raise ValueError(f"unknown project {repo}")
            return pipeline.Config.from_env(p)

        def do_GET(self):
            if not self._trusted():
                return self._send(403, {"error": "forbidden"})
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                if url.path == "/":
                    return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
                if url.path == "/api/projects":
                    return self._send(200, {"projects": projects.load(), "busy": busy["label"]})
                if url.path == "/api/repos":
                    return self._send(200, cached("repos", 60, projects.my_repos))
                if url.path == "/api/board":
                    repo = self._project(q.get("p")).repo
                    cols = cached(f"board:{repo}", 5, lambda: columns(board.all_issues(repo)))
                    return self._send(200, {"columns": cols, "chat": chats.get(repo, [])})
                if url.path == "/api/issue":
                    return self._send(200, issue_view(self._project(q.get("p")).repo, int(q["n"])))
            except Exception as e:
                return self._send(500, {"error": str(e)})
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if not self._trusted() or "application/json" not in self.headers.get("Content-Type", ""):
                return self._send(403, {"error": "forbidden"})
            try:
                b = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                return self._send(*self._post(urlparse(self.path).path, b))
            except Exception as e:
                return self._send(400, {"error": str(e)})

        def _post(self, path: str, b: dict):
            private = b.get("private", True) is not False
            gate = str(b.get("gate", ""))
            if path == "/api/projects":
                mode = b.get("mode")
                if mode == "existing":
                    return 200, projects.add_existing(str(b["repo"]), gate)
                if mode == "new":
                    return 200, projects.create_new(str(b["name"]), private, gate)
                if mode == "local":
                    return 200, projects.add_local(str(b["path"]), str(b["name"]), private, gate)
                if mode == "update":
                    return 200, projects.update(str(b["repo"]), b.get("gate_cmd"), b.get("base"))
                return 400, {"error": f"unknown mode {mode}"}
            cfg = self._project(b.get("p"))
            if path in ("/api/ready", "/api/chat", "/api/build"):
                floor.human()  # a person typed or approved something: counted for Factory Floor
            if path == "/api/ready":
                board.relabel(cfg.repo, int(b["n"]), board.READY)
                _cache.clear()
                return 200, {"ok": True}
            if not cfg.gate_cmd:
                return 400, {"error": "set this project's gate (test) command first"}
            if path == "/api/chat":
                prompt = str(b.get("prompt", "")).strip()
                if not prompt:
                    return 400, {"error": "empty prompt"}
                if not start(cfg.repo, f"Planning in {cfg.repo}", lambda: plan_and_run(cfg, prompt)):
                    return 409, {"error": f"busy: {busy['label']}"}
                say(cfg.repo, "you", prompt)
                return 202, {"ok": True}
            if path == "/api/build":
                n = int(b["n"])
                if not start(cfg.repo, f"Building #{n} in {cfg.repo}", lambda: build_one(cfg, n)):
                    return 409, {"error": f"busy: {busy['label']}"}
                return 202, {"ok": True}
            return 404, {"error": "not found"}

        def log_message(self, *a):  # keep the terminal quiet; the UI shows activity
            pass

    # 127.0.0.1 only: the UI can create repos and run agents on this machine.
    print(f"Assembly workbench: http://127.0.0.1:{port}")
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
