"""Offline check: a nav delta owes an entry only for the listed nav nodes whose files the change touched.
Run: uv run python tests/test_navdelta.py"""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daedalus import scaffold, state  # noqa: E402
from daedalus.repo import Refused, Repo  # noqa: E402

CORE = Path(__file__).resolve().parents[2] / "core" / ".daedalus"


def make_repo() -> Repo:
    d = Path(tempfile.mkdtemp())
    shutil.copytree(CORE, d / ".daedalus")
    nodes = d / ".daedalus" / "nav" / "nodes"
    nodes.mkdir(parents=True, exist_ok=True)
    for node, files in (("core", "src/core.py"), ("docs", "docs/guide.md"), ("tools", "scripts/run.py")):
        (nodes / f"{node}.md").write_text(f"---\nid: {node}\ngenerated:\n  files: [{files}]\n---\n\n# {node}\n",
                                          encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=d, check=True)
    return Repo.find(d)


def test_untouched_listed_nodes_need_no_entry():
    r = make_repo()
    path = scaffold.create(r, "blueprint", "Change the core")
    path.write_text(path.read_text(encoding="utf-8").replace("nav: []", "nav: [core, docs, tools]"),
                    encoding="utf-8")
    bp = state.get(r, "-".join(path.parent.name.split("-")[:2]))
    (bp.dir / "worklog.md").write_text("# worklog\n", encoding="utf-8")
    bp.log({"type": "files", "by": "worker", "files": ["src/core.py", "docs/guide.md"]})
    (bp.dir / "nav-delta.yaml").write_text("nodes:\n  - id: core\n", encoding="utf-8")
    try:
        state.check_preconditions(r, bp, "implemented")
        raise AssertionError("docs was touched and has no entry")
    except Refused as e:
        assert "docs" in str(e) and "tools" not in str(e), e
    (bp.dir / "nav-delta.yaml").write_text("nodes:\n  - id: core\n  - id: docs\n", encoding="utf-8")
    state.check_preconditions(r, bp, "implemented")   # tools was listed but never touched


def test_unlabelled_acceptance_criteria_fail_validation():
    r = make_repo()
    path = scaffold.create(r, "blueprint", "Label check")
    bp = state.get(r, "-".join(path.parent.name.split("-")[:2]))
    text = bp.text.replace("- [ ] AC-1:", "- [ ] AC-1: the core loads").replace("- [ ] AC-2:", "")
    path.write_text(path.read_text(encoding="utf-8").replace(bp.text, text), encoding="utf-8")
    assert not any("labels" in e for e in state.validate(state.reload(bp)))
    path.write_text(path.read_text(encoding="utf-8").replace("AC-1: the core", "the core"), encoding="utf-8")
    assert any("labels" in e for e in state.validate(state.reload(bp)))


if __name__ == "__main__":
    test_untouched_listed_nodes_need_no_entry()
    test_unlabelled_acceptance_criteria_fail_validation()
    print("ok")
