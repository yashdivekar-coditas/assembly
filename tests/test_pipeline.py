import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from assembly import pipeline, planner, board


class FakeRunner:
    """Fails the gate on the first pass, fixes it on the second; records which model it got."""

    def __init__(self, fix_on_call: int):
        self.calls, self.fix_on_call = [], fix_on_call

    def run_worker(self, workdir, task, model, max_iterations):
        self.calls.append((model, task))
        if len(self.calls) == self.fix_on_call:
            (workdir / "ok.txt").write_text("done")
        return SimpleNamespace(status="finished", cost=0.01)


def cfg(**kw):
    c = pipeline.Config("o/r", ".", gate_cmd="test -f ok.txt", worker_models=["cheap", "strong"], tries_per_model=2)
    c.__dict__.update(kw)
    return c


def test_retries_with_gate_feedback_then_passes(tmp_path):
    r = FakeRunner(fix_on_call=2)
    out = pipeline.build(tmp_path, "ticket", cfg(), r)
    assert out.ok and out.model == "cheap" and len(out.attempts) == 2
    assert "failed the gate" not in r.calls[0][1] and "failed the gate" in r.calls[1][1]
    assert abs(out.cost - 0.02) < 1e-9


def test_reviewer_feedback_survives_a_failed_gate(tmp_path):
    r = FakeRunner(fix_on_call=2)
    pipeline.build(tmp_path, "ticket", cfg(), r, note="# Reviewer: handle empty input")
    assert all("handle empty input" in task for _, task in r.calls) and "failed the gate" in r.calls[1][1]
    assert "Conventional Commit" not in r.calls[0][1] and "## Commits" in r.calls[0][1]  # standards are briefed


def test_escalates_to_next_model(tmp_path):
    out = pipeline.build(tmp_path, "ticket", cfg(), FakeRunner(fix_on_call=3))
    assert out.ok and out.model == "strong"


def test_gives_up_after_ladder(tmp_path):
    out = pipeline.build(tmp_path, "ticket", cfg(), FakeRunner(fix_on_call=99))
    assert not out.ok and len(out.attempts) == 4


@pytest.mark.parametrize("status", ["error: bad tool call", "stuck"])
def test_unfinished_worker_is_not_a_pass_even_if_gate_passes(tmp_path, status):
    (tmp_path / "ok.txt").write_text("already green")
    crash = SimpleNamespace(run_worker=lambda *a: SimpleNamespace(status=status, cost=0.0))
    out = pipeline.build(tmp_path, "ticket", cfg(), crash)
    assert not out.ok and len(out.attempts) == 4 and "did not finish" in out.gate_output


def test_empty_gate_is_refused(tmp_path):
    import pytest
    with pytest.raises(ValueError):
        pipeline.build(tmp_path, "ticket", cfg(gate_cmd="  "), FakeRunner(fix_on_call=1))


def test_gate_timeout(tmp_path):
    ok, msg = pipeline.gate(str(tmp_path), "sleep 5", timeout=1)
    assert not ok and "timed out" in msg


def test_parse_tickets_tolerates_prose_and_bare_strings():
    text = 'Sure!\n```json\n[{"name": "a", "title": "A", "acceptance_criteria": "WHEN x THE SYSTEM SHALL y"}]\n```'
    t = planner.parse_tickets(text)
    assert t[0]["acceptance_criteria"] == ["WHEN x THE SYSTEM SHALL y"] and t[0]["depends_on"] == []


def test_board_columns():
    from assembly import web
    lab = lambda *n: [{"name": x} for x in n]
    cols = web.columns([
        {"number": 1, "state": "OPEN", "labels": lab(board.READY)},
        {"number": 2, "state": "OPEN", "labels": lab(board.WORKING, board.READY)},
        {"number": 3, "state": "CLOSED", "labels": lab(board.PR_OPEN)},
        {"number": 4, "state": "OPEN", "labels": lab("bug")},  # not given to the factory yet
        {"number": 5, "state": "CLOSED", "labels": lab("bug")},  # closed and never ours: hidden
    ])
    assert [i["number"] for i in cols["Ready"]] == [1] and [i["number"] for i in cols["In progress"]] == [2]
    assert [i["number"] for i in cols["Done"]] == [3] and not cols["Needs human"]
    assert [i["number"] for i in cols["Backlog"]] == [4]


def test_activity_feed_only_records_while_building(tmp_path, monkeypatch):
    from assembly import activity
    monkeypatch.setattr(activity, "ROOT", tmp_path)
    activity.emit("factory", "ignored: no ticket")
    activity.set_current("o/r", 9)
    activity.emit("action", "ls")
    activity.set_current(None)
    assert [a["text"] for a in activity.read("o/r", 9)] == ["ls"] and activity.read("o/r", 1) == []


def test_projects_detect_gate_and_reject_bad_input(tmp_path, monkeypatch):
    import pytest
    from assembly import projects
    (tmp_path / "package.json").write_text('{"scripts": {"test": "jest"}}')
    assert projects.detect_gate(tmp_path) == "npm test"
    with pytest.raises(ValueError):
        projects.add_existing("--upload-pack=evil/x")  # would be read as a flag
    with pytest.raises(ValueError):
        projects.add_local(str(tmp_path), "x")  # not a git repo


def test_server_refuses_other_websites():
    import socket, threading, urllib.request, urllib.error
    from assembly import web
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    threading.Thread(target=web.serve, args=(port,), daemon=True).start()
    import time; time.sleep(0.3)

    def post(headers):
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/projects", data=b'{"mode":"x"}', method="POST",
                                     headers={"Content-Type": "application/json", **headers})
        try:
            return urllib.request.urlopen(req).status
        except urllib.error.HTTPError as e:
            return e.code

    assert post({"Origin": "https://evil.example"}) == 403
    assert post({"Host": "evil.example"}) == 403
    assert post({"Origin": f"http://127.0.0.1:{port}"}) == 400  # trusted, reaches validation ("unknown mode")


def test_render_roundtrips_dependencies():
    body = planner.render({"description": "d", "acceptance_criteria": [], "files_to_create": [],
                           "files_to_modify": []}, [3, 7])
    assert board.depends_on(body) == [3, 7] and board.depends_on("no marker") == []


def test_planner_decisions_are_written_into_the_issue():
    t = planner.parse_tickets('[{"name": "a", "title": "A", "decisions": "max length unclear: chose 200 because UI"}]')
    assert "## Decisions" in planner.render(t[0], []) and "chose 200 because UI" in planner.render(t[0], [])


def test_repo_docs_include_ui_package_agent_rules(tmp_path):
    rules = tmp_path / "node_modules" / "@acme" / "ui" / "agents" / "llms.txt"
    rules.parent.mkdir(parents=True)
    rules.write_text("Never restyle Button.")
    assert "Never restyle Button." in planner.repo_docs(str(tmp_path))


def test_new_issues_are_only_ones_the_factory_never_touched(monkeypatch):
    lab = lambda *n: [{"name": x} for x in n]
    monkeypatch.setattr(board, "all_issues", lambda r: [
        {"number": 1, "state": "OPEN", "labels": lab("story")},
        {"number": 2, "state": "OPEN", "labels": lab(board.HUMAN)},
        {"number": 3, "state": "CLOSED", "labels": []},
    ])
    assert [i["number"] for i in board.new_issues("o/r")] == [1]
