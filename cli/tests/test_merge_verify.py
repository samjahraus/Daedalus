"""Offline checks for the fixes from running engine BP-016: a merge that creates a nav node commits it, a verify that
passes after someone else's fix moves the blueprint on, a failure outside the change doesn't cost the worker, the
runner line, and every module imports. Run: uv run python tests/test_merge_verify.py"""
import importlib
import json
import pkgutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import daedalus  # noqa: E402
from daedalus import roles, state, verify  # noqa: E402
from test_links import blueprint, committed_repo, git  # noqa: E402


def test_every_module_imports():
    """A syntax error anywhere (a "\\n" written as a real newline) fails here, not in Sam's terminal."""
    names = [m.name for m in pkgutil.iter_modules(daedalus.__path__)]
    assert "cli" in names and "links" in names
    for name in names:
        if name != "__main__":         # that one runs the CLI
            importlib.import_module(f"daedalus.{name}")


def test_merge_commits_a_new_node_and_the_nav_it_changed():
    r = committed_repo()
    nodes = r.root / "nav" / "nodes"
    nodes.mkdir(parents=True, exist_ok=True)
    (nodes / "core.md").write_text("---\nid: core\ngenerated:\n  files: [lib.rs]\n  depends_on: []\n  used_by: []\n"
                                   "  verified_at: 0000000\n---\n\n# core\n\n**Purpose:** x\n\n**Gotchas:**\n",
                                   encoding="utf-8")
    (r.root / "nav" / "NAVIGATION.md").write_text("# Nav\n\n| Node | Purpose | Entry | Deps |\n|---|---|---|---|\n"
                                                  "| [core](nodes/core.md) | x | | none |\n", encoding="utf-8")
    git(r.top, "add", "-A")
    git(r.top, "commit", "-q", "-m", "nav")
    b = blueprint(r, "BP-016", "accepted")
    (r.top / "slang").mkdir()
    (r.top / "slang" / "build.rs").write_text("fn main() {}\n", encoding="utf-8")
    b.log({"type": "files", "by": "worker", "files": ["slang/build.rs"]})
    (b.dir / "nav-delta.yaml").write_text(
        "nodes: []\nnew_nodes:\n  - id: kalopsia-slang\n    purpose: The Slang build as a helper.\n"
        "    files: [slang/**]\n", encoding="utf-8")
    msg = roles.merge(r, "BP-016", push=False)
    assert "Committed" in msg, msg
    committed = git(r.top, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert ".daedalus/nav/nodes/kalopsia-slang.md" in committed, committed
    assert ".daedalus/nav/NAVIGATION.md" in committed, committed
    assert ".daedalus/nav/nodes/core.md" in committed, "nav sync rewrote it; it goes in too"
    assert "slang/build.rs" in committed
    assert not git(r.top, "status", "--porcelain", "--", ".daedalus/nav"), "no nav change left behind"


def bounced(r):
    b = blueprint(r, "BP-020", "implemented")
    (b.dir / "worklog.md").write_text("# worklog\n", encoding="utf-8")
    (b.dir / "nav-delta.yaml").write_text("nodes: []\n", encoding="utf-8")
    state.record_verify(r, "BP-020", "full", "fail", r.code_id(), "cli")
    b = state.get(r, "BP-020")
    assert b.status == "in_progress"
    return b


def test_a_pass_after_someone_elses_fix_moves_it_on():
    r = committed_repo()
    bounced(r)
    (r.top / "lib.rs").write_text("pub fn op() { /* fixed by hand */ }\n", encoding="utf-8")
    code = r.code_id()
    state.record_verify(r, "BP-020", "full", "pass", code, "cli")
    out = []
    verify.advance_after_fix(r, "BP-020", code, out.append)
    assert state.get(r, "BP-020").status == "implemented", out
    assert "implemented again" in out[0]


def test_no_advance_while_a_check_is_pending():
    r = committed_repo()
    bounced(r)
    verify.advance_after_fix(r, "BP-020", r.code_id(), lambda m: None)
    assert state.get(r, "BP-020").status == "in_progress", "full hasn't passed on this code"


def test_a_failure_outside_the_change_doesnt_cost_the_worker():
    r = committed_repo()
    nodes = r.root / "nav" / "nodes"
    nodes.mkdir(parents=True, exist_ok=True)
    for nid, files, used in (("core", "lib.rs", "[]"), ("io", "crates/io/**", "[]")):
        (nodes / f"{nid}.md").write_text(f"---\nid: {nid}\ngenerated:\n  files: [{files}]\n  depends_on: []\n"
                                         f"  used_by: {used}\n---\n\n# {nid}\n", encoding="utf-8")
    b = blueprint(r, "BP-021", "implemented")
    (r.top / "lib.rs").write_text("pub fn op() { /* the change */ }\n", encoding="utf-8")
    b.log({"type": "files", "by": "worker", "files": ["lib.rs"]})
    log = r.cache / "fail.log"

    class Res:
        errors = []
        passed = False
    Res.log = log
    log.write_text("thread 'reads' panicked at crates/io/tests/read.rs:12:5:\nfile not found\n", encoding="utf-8")
    out = verify.outside_files(r, b, Res)
    assert out == ["crates/io/tests/read.rs"], out
    msgs = state.record_verify(r, "BP-021", "full", "fail", r.code_id(), "cli", suspect=out)
    assert state.get(r, "BP-021").status == "implemented", "not sent back"
    assert "likely the environment" in msgs[0]
    e = [x for x in state.get(r, "BP-021").events() if x.get("type") == "verify"][-1]
    assert e["suspect"] == "environment"
    # a failure in the changed file is the worker's
    log.write_text("error[E0425]: cannot find value\n  --> lib.rs:1:15\n", encoding="utf-8")
    assert verify.outside_files(r, state.get(r, "BP-021"), Res) is None
    # a failure naming no file is the worker's too, as before
    log.write_text("something broke\n", encoding="utf-8")
    assert verify.outside_files(r, state.get(r, "BP-021"), Res) is None
    # suspect failures don't count toward the retry cap
    state.record_verify(r, "BP-021", "full", "fail", r.code_id(), "cli")
    assert state.get(r, "BP-021").status == "in_progress"
    fails = [x for x in state.get(r, "BP-021").attempt() if x.get("type") == "verify" and x.get("result") == "fail"
             and not x.get("suspect")]
    assert len(fails) == 1


def test_a_downstream_failure_stays_the_workers():
    r = committed_repo()
    nodes = r.root / "nav" / "nodes"
    nodes.mkdir(parents=True, exist_ok=True)
    (nodes / "core.md").write_text("---\nid: core\ngenerated:\n  files: [lib.rs]\n  depends_on: []\n"
                                   "  used_by: [app]\n---\n\n# core\n", encoding="utf-8")
    (nodes / "app.md").write_text("---\nid: app\ngenerated:\n  files: [app/**]\n  depends_on: [core]\n"
                                  "  used_by: []\n---\n\n# app\n", encoding="utf-8")
    b = blueprint(r, "BP-022", "implemented")
    b.log({"type": "files", "by": "worker", "files": ["lib.rs"]})
    log = r.cache / "fail2.log"
    log.write_text("error[E0061]: wrong number of arguments\n  --> app/main.rs:3:5\n", encoding="utf-8")

    class Res:
        errors = []
        passed = False
    Res.log = log
    assert verify.outside_files(r, b, Res) is None, "app uses core: the change may have broken it"


def test_runner_line_says_it_can_be_overridden():
    r = committed_repo()
    b = blueprint(r, "BP-023", "approved")
    assert "work --cli/--model" in roles.route_summary(r, b)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
