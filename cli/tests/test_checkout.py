"""Offline checks for blueprints sharing one checkout, from the IvyFlow run: the diff starts where the blueprint's
work started (not where the branch left main), another open blueprint's files aren't counted as this one's, and a
second blueprint doesn't start until the first one is merged. Run: uv run python tests/test_checkout.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daedalus import checks, dash, roles, state  # noqa: E402
from test_git import git, repo_with_wip  # noqa: E402


def start(r, b):
    state.transition(r, b.id, "in_progress", "cli")
    return state.reload(b)


def implement(r, b):
    (b.dir / "worklog.md").write_text("# Worklog\n", encoding="utf-8")
    (b.dir / "nav-delta.yaml").write_text("nodes: []\nnew_nodes: []\n", encoding="utf-8")
    state.transition(r, b.id, "implemented", "worker")


def test_diff_starts_where_the_work_started():
    r = repo_with_wip()
    git(r, "checkout", "-q", "-b", "feature")
    (r.top / "earlier.py").write_text("x = 1\n", encoding="utf-8")
    git(r, "add", "earlier.py")
    git(r, "commit", "-q", "-m", "earlier work on the branch")
    b = start(r, roles.patch_blueprint(r, "A change"))
    head = git(r, "rev-parse", "HEAD")
    assert checks.diff_base(r, b) == head
    assert "earlier.py" not in r.changed_files(checks.diff_base(r, b))     # it was there before the blueprint


def test_other_open_blueprints_files_are_theirs():
    r = repo_with_wip()
    a = start(r, roles.patch_blueprint(r, "First"))
    (r.top / "a.py").write_text("a = 1\n", encoding="utf-8")
    a.log({"type": "files", "by": "worker", "files": ["a.py"], "already_dirty": []})
    b = start(r, roles.patch_blueprint(r, "Second"))
    (r.top / "b.py").write_text("b = 1\n", encoding="utf-8")
    (r.top / "both.py").write_text("c = 1\n", encoding="utf-8")
    b.log({"type": "files", "by": "worker", "files": ["b.py", "both.py"], "already_dirty": []})
    a.log({"type": "files", "by": "worker", "files": ["both.py"], "already_dirty": []})
    own_a, shared_a = checks.own_files(r, state.reload(a), checks.diff_base(r, a))
    assert "a.py" in own_a and "b.py" not in own_a and shared_a == ["both.py"]
    own_b, _ = checks.own_files(r, state.reload(b), checks.diff_base(r, b))
    assert "b.py" in own_b and "a.py" not in own_b


def test_files_already_changed_at_the_start_are_not_its_work():
    """IvyFlow BP-010: 100 untracked art files made before the run were counted as the worker's, out of scope."""
    r = repo_with_wip()
    (r.top / "art").mkdir()
    (r.top / "art" / "shape.png").write_bytes(b"made by another tool")
    (r.top / "art" / "touched.png").write_bytes(b"before")
    b = start(r, roles.patch_blueprint(r, "A change"))
    (r.top / "art" / "touched.png").write_bytes(b"the worker changed it")
    (r.top / "new.py").write_text("n = 1\n", encoding="utf-8")
    own, _ = checks.own_files(r, state.reload(b), checks.diff_base(r, b))
    assert "art/shape.png" not in own                  # there before, unchanged: not its work
    assert "art/touched.png" in own and "new.py" in own


def test_reopened_blueprint_keeps_its_earlier_edits():
    """IvyFlow BP-048: reopened in place after the review cap, its merge left out files it changed before the reopen."""
    r = repo_with_wip()
    b = start(r, roles.patch_blueprint(r, "A change"))
    (r.top / "early.py").write_text("e = 1\n", encoding="utf-8")       # first attempt's work, untouched after
    first = next(e for e in b.events() if e.get("already_changed") is not None)
    b.log({"type": "transition", "by": "cli", "from": "approved", "to": "in_progress", "base": first["base"],
           "already_changed": r.file_stamps(r.changed_files(None))})    # the reopen, as state.transition logs it
    (r.top / "late.py").write_text("l = 1\n", encoding="utf-8")
    own, _ = checks.own_files(r, state.reload(b), checks.diff_base(r, b))
    assert "early.py" in own and "late.py" in own


def test_subagent_workers_files_are_recorded_when_marked_implemented():
    """IvyFlow BP-054/055: two blueprints open at once, both built by subagent workers that log no files, were
    each blamed for the other's edits. Marking implemented snapshots what the blueprint changed."""
    r = repo_with_wip()
    a = start(r, roles.patch_blueprint(r, "First"))
    (r.top / "a.py").write_text("a = 1\n", encoding="utf-8")
    implement(r, a)
    b = start(r, roles.patch_blueprint(r, "Second"))
    (r.top / "b.py").write_text("b = 1\n", encoding="utf-8")
    implement(r, b)
    a, b = state.reload(a), state.reload(b)
    assert [e["files"] for e in state.files_events(a)] == [["a.py"]]
    own_b, _ = checks.own_files(r, b, checks.diff_base(r, b))
    assert "b.py" in own_b and "a.py" not in own_b
    own_a, _ = checks.own_files(r, a, checks.diff_base(r, a))
    assert "a.py" in own_a and "b.py" not in own_a


def test_a_harness_runs_record_beats_the_mark_snapshot():
    """A diff snapshot can hold your own edits made during the run; a harness run's exact record wins."""
    r = repo_with_wip()
    b = start(r, roles.patch_blueprint(r, "A change"))
    (r.top / "mine.py").write_text("m = 1\n", encoding="utf-8")
    (r.top / "yours.py").write_text("y = 1\n", encoding="utf-8")   # you, while the worker ran
    implement(r, b)
    b.log({"type": "files", "by": "worker", "files": ["mine.py"], "already_dirty": []})
    files = {f for e in state.files_events(state.reload(b)) for f in e["files"]}
    assert files == {"mine.py"}


def test_one_blueprint_at_a_time_in_one_checkout():
    r = repo_with_wip()
    a = start(r, roles.patch_blueprint(r, "First"))
    b = roles.patch_blueprint(r, "Second")
    status_of = {x.id: x.status for x in state.all_blueprints(r)}
    assert dash.checkout_holder(r, b, status_of) == a.id and not dash.runnable(r, b, status_of)
    assert "after " + a.id in dash.describe(r, b, status_of, None)["why"]
    r.config["limits"]["one_at_a_time"] = False
    assert dash.runnable(r, b, status_of)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
