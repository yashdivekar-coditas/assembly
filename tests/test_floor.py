import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from assembly import floor


@pytest.fixture
def server(tmp_path, monkeypatch):
    """A fake Factory Floor that records every event and its auth header."""
    got = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            got.append((self.headers["Authorization"], body))
            self.send_response(202)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("FLOOR_URL", f"http://127.0.0.1:{srv.server_port}/v1/events")
    monkeypatch.setenv("FLOOR_TOKEN", "tok")
    monkeypatch.setattr(floor, "STATE", tmp_path / "floor.json")
    monkeypatch.setattr(floor, "GAP", 0)
    monkeypatch.setattr(floor, "state", floor.load())
    yield got
    srv.shutdown()


def test_pipeline_then_heartbeat_on_stage_change(server):
    floor.announce()
    floor.update(stage="build", now="#3 Add login")
    floor.update(stage="build", now="still #3")  # same stage and status: waits for the timer, no extra send
    assert server[0] == ("Bearer tok", {"type": "pipeline", "stages": floor.STAGES, "stage": "plan"})
    assert len(server) == 2 and server[1][1]["type"] == "heartbeat" and server[1][1]["stage"] == "build"
    assert server[1][1]["status"] == "working" and server[1][1]["now"] == "#3 Add login"
    assert all(len(s) <= 30 for s in floor.STAGES) and len(set(floor.STAGES)) == len(floor.STAGES) <= 20


def test_usage_and_interventions_are_running_totals_that_survive_restart(server, monkeypatch):
    floor.add_usage("m1", 100, 10, 0.5)
    floor.add_usage("m1", 50, 5, 0.25)
    floor.human()
    monkeypatch.setattr(floor, "state", floor.load())  # a restarted process
    floor.heartbeat()
    hb = server[-1][1]
    assert hb["usage"] == {"m1": {"prompt_tokens": 150, "completion_tokens": 15, "cost": 0.75, "calls": 2}}
    assert hb["human_interventions"] == 1


def test_ui_process_interventions_are_not_overwritten_by_the_loop_process(server, monkeypatch):
    loop_state = floor.load()
    floor.human()  # the UI process
    monkeypatch.setattr(floor, "state", loop_state)  # the loop process, loaded before the click
    floor.update(stage="review")
    assert server[-1][1]["human_interventions"] == 1 and floor.load()["human_interventions"] == 1


def test_done_event(server):
    floor.done("all stories shipped", {"repo": "https://github.com/o/r"})
    assert server[-1][1] == {"type": "done", "message": "all stories shipped", "links": {"repo": "https://github.com/o/r"}}
    assert floor.state["status"] == "done"


def test_never_raises_when_server_is_down(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOOR_URL", "http://127.0.0.1:9/v1/events")  # nothing listens on port 9
    monkeypatch.setattr(floor, "STATE", tmp_path / "floor.json")
    monkeypatch.setattr(floor, "GAP", 0)
    assert floor.send({"type": "heartbeat"}) is None


def test_no_url_means_no_reporting(monkeypatch):
    monkeypatch.delenv("FLOOR_URL", raising=False)
    assert floor.send({"type": "heartbeat"}) is None
