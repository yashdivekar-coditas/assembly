"""Outer loop against a local bare remote, with GitHub and the models faked."""

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from assembly import activity, board, cli, floor, pipeline


@pytest.fixture
def remote(tmp_path, monkeypatch):
    sh = lambda *a, cwd=tmp_path: subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True).stdout
    sh("git", "init", "-q", "--bare", "-b", "main", "remote.git")
    sh("git", "clone", "-q", "remote.git", "repo")
    repo = tmp_path / "repo"
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init", cwd=repo)
    sh("git", "push", "-q", "origin", "main", cwd=repo)
    for k in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-gitconfig"))  # only the factory identity exists
    monkeypatch.setattr(activity, "ROOT", tmp_path / "activity")
    monkeypatch.setattr(cli, "RUNS", tmp_path / "runs")

    t = SimpleNamespace(sh=sh, repo=repo, remote=tmp_path / "remote.git", labels=[], comments=[], tasks=[],
                        reviews=["APPROVE\n- fine"])
    monkeypatch.setattr(cli.board, "get_issue", lambda r, n: {"title": "Add ok", "body": "make ok.txt"})
    monkeypatch.setattr(cli.board, "relabel", lambda r, n, add, rm=None: t.labels.append(add))
    monkeypatch.setattr(cli.board, "comment", lambda r, n, text: t.comments.append(text))
    monkeypatch.setattr(cli.board, "open_pr", lambda *a: "https://example/pr/1")

    def worker(wd, task, *a):
        t.tasks.append(task)
        (Path(wd) / "ok.txt").write_text(str(len(t.tasks)))
        return SimpleNamespace(status="finished", cost=0.0)

    monkeypatch.setattr(cli.runner, "run_worker", worker)
    monkeypatch.setattr(cli.runner, "complete", lambda m, p: t.reviews.pop(0) if len(t.reviews) > 1 else t.reviews[0])
    t.cfg = lambda **kw: pipeline.Config(**{"repo": "o/r", "repo_dir": str(repo), "gate_cmd": "test -f ok.txt",
                                            "worker_models": ["cheap"], "tries_per_model": 1, **kw})
    return t


def test_pr_mode_pushes_a_branch_and_opens_a_pr(remote):
    rec = cli.build_issue(remote.cfg(), 5)
    assert rec["ok"] and rec["changed"] and rec["approved"] and rec["pr"]
    assert remote.labels == [board.WORKING, board.PR_OPEN]
    assert "ok.txt" in remote.sh("git", "ls-tree", "--name-only", "assembly/5", cwd=remote.remote)


def test_push_main_merges_the_ticket_branch_with_atomic_commits_all_by_the_factory(remote, monkeypatch):
    def worker(wd, task, *a):  # a well-behaved worker commits its own step with plain `git commit`
        (Path(wd) / "ok.txt").write_text("x")
        remote.sh("git", "add", "ok.txt", cwd=wd)
        remote.sh("git", "commit", "-qm", "feat(ok): add ok file\n\nRefs #5", cwd=wd)
        return SimpleNamespace(status="finished", cost=0.0)

    monkeypatch.setattr(cli.runner, "run_worker", worker)
    rec = cli.build_issue(remote.cfg(push_main=True, git_name="forge-bot", git_email="forge-bot@example.org"), 5)
    assert rec["ok"] and rec["approved"] and rec["pushed"]
    files = remote.sh("git", "ls-tree", "-r", "--name-only", "main", cwd=remote.remote).split()
    assert "ok.txt" in files and "factory-logs/issue-5.jsonl" in files
    merge = remote.sh("git", "log", "-1", "--format=%P|%B", "main", cwd=remote.remote)
    assert len(merge.split("|")[0].split()) == 2 and "Closes #5" in merge  # a --no-ff merge commit
    subjects = remote.sh("git", "log", "--format=%s", "main^1..main^2", cwd=remote.remote).splitlines()
    assert subjects == ["chore(factory-logs): add agent log and prompts", "feat(ok): add ok file"]
    authors = set(remote.sh("git", "log", "--format=%an <%ae>|%cn", "main^1..main", cwd=remote.remote).split("\n")) - {""}
    assert authors == {"forge-bot <forge-bot@example.org>|forge-bot"}
    assert "feat(ok)" in remote.sh("git", "log", "--format=%s", "assembly/5", cwd=remote.remote)  # branch kept
    assert remote.labels == [board.WORKING, board.DONE]
    logged = remote.sh("git", "show", "main:factory-logs/issue-5.jsonl", cwd=remote.remote)
    assert '"kind": "prompt"' in logged  # the worker prompt is logged, not only the agent's output


def test_rejected_review_goes_back_to_the_worker(remote):
    remote.reviews[:] = ["REQUEST_CHANGES\n- handle the empty case", "APPROVE\n- fixed"]
    rec = cli.build_issue(remote.cfg(push_main=True), 5)
    assert rec["approved"] and rec["pushed"] and len(remote.tasks) == 2
    assert "handle the empty case" in remote.tasks[1]


def test_never_pushes_to_main_without_approval(remote):
    remote.reviews[:] = ["REQUEST_CHANGES\n- still wrong"]
    rec = cli.build_issue(remote.cfg(push_main=True), 6)
    assert not rec.get("pushed") and remote.labels[-1] == board.HUMAN
    assert "(#6)" not in remote.sh("git", "log", "--format=%s", "main", cwd=remote.remote)


def _main_moves_during_build(remote, monkeypatch):
    def worker(wd, task, *a):
        (Path(wd) / "ok.txt").write_text("x")
        other = remote.remote.parent / "other"
        remote.sh("git", "clone", "-q", str(remote.remote), str(other))
        (other / "other.txt").write_text("y")
        remote.sh("git", "add", "-A", cwd=other)
        remote.sh("git", "-c", "user.name=o", "-c", "user.email=o@o", "commit", "-qm", "other", cwd=other)
        remote.sh("git", "push", "-q", "origin", "main", cwd=other)
        return SimpleNamespace(status="finished", cost=0.0)

    monkeypatch.setattr(cli.runner, "run_worker", worker)


def test_rebases_onto_main_that_moved(remote, monkeypatch):
    _main_moves_during_build(remote, monkeypatch)
    rec = cli.build_issue(remote.cfg(push_main=True), 7)
    assert rec["pushed"]
    assert {"ok.txt", "other.txt"} <= set(remote.sh("git", "ls-tree", "--name-only", "main", cwd=remote.remote).split())


def test_regates_after_rebase_and_does_not_push_a_red_main(remote, monkeypatch):
    _main_moves_during_build(remote, monkeypatch)
    rec = cli.build_issue(remote.cfg(push_main=True, gate_cmd="test -f ok.txt && test ! -f other.txt"), 7)
    assert not rec.get("pushed") and remote.labels[-1] == board.HUMAN
    assert "(#7)" not in remote.sh("git", "log", "--format=%s", "main", cwd=remote.remote)


def test_one_crashing_ticket_does_not_stop_the_run(remote, monkeypatch):
    monkeypatch.setattr(cli.board, "ready_issues", lambda r: [{"number": 1, "title": "a", "body": ""},
                                                             {"number": 2, "title": "b", "body": ""}])
    built = []

    def build(cfg, n):
        built.append(n)
        if n == 1:
            raise RuntimeError("gh is down")
        return {"issue": n, "cost": 0.0, "seconds": 1, "pushed": "abc"}

    monkeypatch.setattr(cli, "build_issue", build)
    cli.run_ready(remote.cfg())
    assert built == [1, 2] and remote.labels == [board.HUMAN]


def test_human_answer_on_the_issue_reaches_the_worker():
    t = cli._ticket({"number": 3, "title": "T", "body": "b", "comments": [{"body": "Use 50, not 20."}]})
    assert "Discussion on the issue" in t and "Use 50, not 20." in t


def test_finish_refuses_while_loop_runs_or_outside_push_main(remote):
    with pytest.raises(SystemExit, match="ASSEMBLY_PUSH_MAIN"):
        cli.finish(remote.cfg(), "x")
    (cli.RUNS).mkdir(parents=True, exist_ok=True)
    (cli.RUNS / cli.LOOP_PID).write_text(str(__import__("os").getpid()))  # this process stands in for loop
    with pytest.raises(SystemExit, match="stop `assembly loop`"):
        cli.finish(remote.cfg(push_main=True), "x")


def test_finish_writes_factory_md_and_logs_then_reports_done(remote, monkeypatch):
    sent = []
    monkeypatch.setattr(floor, "done", lambda msg, links: sent.append((msg, links)))
    cfg = remote.cfg(push_main=True, git_name="forge-bot", git_email="forge-bot@example.org")
    cli.log(cli.build_issue(cfg, 5))
    cli.finish(cfg, "shipped")
    files = remote.sh("git", "ls-tree", "-r", "--name-only", "main", cwd=remote.remote).split()
    assert "FACTORY.md" in files and "factory-logs/runs.jsonl" in files
    md = remote.sh("git", "show", "main:FACTORY.md", cwd=remote.remote)
    assert "test -f ok.txt" in md and "#5" in md and "How it tested itself" in md
    assert remote.sh("git", "log", "-1", "--format=%an", "main", cwd=remote.remote).strip() == "forge-bot"
    assert sent == [("shipped", {"repo": "https://github.com/o/r"})]
