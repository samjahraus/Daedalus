"""Offline checks for git through Daedalus: the merge commit takes only the blueprint's files, pushes, cleanup.
Run: uv run python tests/test_git.py"""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daedalus import events, gitops, roles, state  # noqa: E402
from test_lean import make_repo  # noqa: E402


def git(r, *args):
    return subprocess.run(["git", *args], cwd=r.top, check=True, capture_output=True, text=True).stdout.strip()


def repo_with_wip():
    r = make_repo()
    git(r, "config", "user.email", "test@example.invalid")
    git(r, "config", "user.name", "test")
    git(r, "checkout", "-q", "-b", "main")
    (r.top / "wip.py").write_text("a = 1\n", encoding="utf-8")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "start")
    (r.top / "wip.py").write_text("a = 2  # the human's own change\n", encoding="utf-8")
    (r.top / "notes.txt").write_text("mine, not the blueprint's\n", encoding="utf-8")
    return r


def accepted_blueprint(r, title="Add the app"):
    b = roles.patch_blueprint(r, title)
    before = roles.dirty_now(r)
    (r.top / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (r.top / "wip.py").write_text("a = 3  # worker edit on top\n", encoding="utf-8")

    class Run(events.Run):
        def files(self):
            return {"app.py": "write", "wip.py": "edit"}      # what the agent reported editing

    class Res:
        run = Run("codex")
        transcript = None
        metrics = None
    roles.card(r, b, "worker", Res(), "done", True, before)
    prev = "approved"
    for to in ("in_progress", "implemented", "in_review", "accepted"):
        b.log({"type": "transition", "by": "cli", "from": prev, "to": to})
        prev = to
    b.path.write_text(b.path.read_text(encoding="utf-8").replace("status: approved", "status: accepted"),
                      encoding="utf-8")
    return state.reload(b)


def test_files_event_and_mixed():
    r = repo_with_wip()
    b = accepted_blueprint(r)
    files, mixed = gitops.blueprint_files(r, b)
    assert "app.py" in files and "wip.py" in files and "notes.txt" not in files
    assert mixed == ["wip.py"]
    assert any(f.startswith(".daedalus/work/") for f in files)


def test_merge_commits_only_the_blueprints_files():
    r = repo_with_wip()
    b = accepted_blueprint(r)
    msg = roles.merge(r, b.id, push=False)
    assert "Committed" in msg, msg
    names = git(r, "show", "--name-only", "--format=%s", "HEAD").splitlines()
    assert names[0] == f"{b.id}: Add the app" and "app.py" in names and "wip.py" in names
    assert "notes.txt" not in names and "Daedalus-Blueprint: " + b.id in git(r, "log", "-1", "--format=%B")
    assert "notes.txt" in git(r, "status", "--porcelain")          # the human's file is untouched
    assert state.reload(b).status == "merged"


def test_merge_commits_a_new_route():
    r = repo_with_wip()
    b = accepted_blueprint(r)
    delta = f"blueprint: {b.id}\nnodes: []\nnew_nodes: []\nroute:\n  task_type: add-app\n  steps: [app.py]\n"
    (b.dir / "nav-delta.yaml").write_text(delta, encoding="utf-8")
    msg = roles.merge(r, b.id, push=False)
    assert "Committed" in msg, msg
    assert ".daedalus/nav/routes/add-app.md" in git(r, "show", "--name-only", "--format=", "HEAD").splitlines()


def test_merge_can_leave_mixed_files_out():
    r = repo_with_wip()
    b = accepted_blueprint(r)
    roles.merge(r, b.id, push=False, leave_out=["wip.py"])
    names = git(r, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert "app.py" in names and "wip.py" not in names
    assert "wip.py" in git(r, "status", "--porcelain")


def test_push_and_status_line():
    r = repo_with_wip()
    bare = Path(tempfile.mkdtemp()) / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    git(r, "remote", "add", "origin", str(bare))
    assert "not pushed yet" in gitops.status_line(r)
    assert "new branch" in gitops.push(r)
    b = accepted_blueprint(r)
    roles.merge(r, b.id, push=False)
    assert "1 commit to push" in gitops.status_line(r)
    msg = roles.merge.__doc__ and gitops.push(r)
    assert "pushed main to origin (1 commit)" == msg
    assert gitops.push(r) == "main is up to date on origin"
    r.config["git"] = {"push": "never"}
    try:
        gitops.push(r)
        raise AssertionError("push should be refused")
    except Exception as e:  # noqa: BLE001
        assert "git.push: never" in str(e)


def test_merge_pushes_on_request():
    r = repo_with_wip()
    bare = Path(tempfile.mkdtemp()) / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    git(r, "remote", "add", "origin", str(bare))
    b = accepted_blueprint(r)
    msg = roles.merge(r, b.id, push=True)
    assert "pushed main to origin" in msg, msg


def test_cleanup_lists_then_does():
    r = repo_with_wip()
    git(r, "branch", "bp/BP-009-old")
    (r.cache / "runs").mkdir(parents=True, exist_ok=True)
    old = r.cache / "runs" / "old.jsonl"
    old.write_text("{}", encoding="utf-8")
    t = time.time() - 30 * 86400
    os.utime(old, (t, t))
    (r.cache / "runs" / "new.jsonl").write_text("{}", encoding="utf-8")
    plan = gitops.cleanup_plan(r)
    assert ("branch", "bp/BP-009-old") in plan and any(k == "cache" for k, _ in plan)
    assert "bp/BP-009-old" in git(r, "branch")                       # listing changes nothing
    done = gitops.cleanup(r)
    assert "deleted branch bp/BP-009-old" in done and not old.exists() and (r.cache / "runs" / "new.jsonl").exists()
    assert "bp/BP-009-old" not in git(r, "branch")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
