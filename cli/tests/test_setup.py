"""Offline checks for `daedalus setup`. Run: uv run python tests/test_setup.py"""
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daedalus import setup as su  # noqa: E402
from daedalus.repo import Refused, Repo  # noqa: E402

CORE = Path(__file__).resolve().parents[2] / "core" / ".daedalus"


def test_new_project():
    d = Path(tempfile.mkdtemp())
    res = su.run(d, su.core_dir(), out=lambda *a: None)
    assert not res["existing"] and (d / ".git").is_dir() and (d / ".daedalus" / "DAEDALUS.md").is_file()
    assert "name: " + d.name in (d / ".daedalus" / "project.md").read_text(encoding="utf-8")
    for f in ("AGENTS.md", "CLAUDE.md"):
        assert (d / f).read_text(encoding="utf-8").startswith("## Daedalus")
    assert Repo.find(d).top == d.resolve()


def test_existing_project_keeps_its_files():
    d = Path(tempfile.mkdtemp())
    subprocess.run(["git", "init", "-q"], cwd=d, check=True)
    (d / "src").mkdir()
    for i in range(6):
        (d / "src" / f"m{i}.py").write_text("x = 1\n", encoding="utf-8")
    (d / "AGENTS.md").write_text("# Ours\n\nKeep this.\n", encoding="utf-8")
    res = su.run(d, CORE, out=lambda *a: None)
    assert res["existing"] and res["sources"] == 6
    text = (d / "AGENTS.md").read_text(encoding="utf-8")
    assert text.startswith("# Ours\n\nKeep this.\n") and "## Daedalus" in text
    assert "Empty until `/init`" in (d / ".daedalus" / "project.md").read_text(encoding="utf-8")   # init fills it


def test_refusals():
    d = Path(tempfile.mkdtemp())
    su.run(d, CORE, out=lambda *a: None)
    for target in (d, d / "sub"):
        (d / "sub").mkdir(exist_ok=True)
        try:
            su.plan(target)
            raise AssertionError(f"should refuse {target}")
        except Refused as e:
            assert "already has .daedalus" in str(e) or "repo root" in str(e)
    no_git = Path(tempfile.mkdtemp())
    su.run(no_git, CORE, git_init=False, out=lambda *a: None)
    assert not (no_git / ".git").exists()


def test_pointer_block_from_core():
    b = su.pointer_block(CORE)
    assert b.startswith("## Daedalus") and "DAEDALUS.md" in b and "```" not in b


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
