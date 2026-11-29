"""Offline checks for the patch lane. Run: uv run python tests/test_patch.py"""
import io
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rich.console import Console  # noqa: E402

from daedalus import checks, roles, state, ui  # noqa: E402
from daedalus.repo import Repo  # noqa: E402

CORE = Path(__file__).resolve().parents[2] / "core" / ".daedalus"


def make_repo() -> Repo:
    d = Path(tempfile.mkdtemp())
    shutil.copytree(CORE, d / ".daedalus")
    (d / ".daedalus" / "project.md").write_text("---\nconfirmed: true\n---\n\n## Commands\n\n```yaml\nbuild: "
                                                f"{sys.executable} -c \"print(1)\"\nverify:\n  fast: [<build>]\n"
                                                "  full: [<fast>]\n```\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=d, check=True)
    ui.console = Console(file=io.StringIO(), legacy_windows=False)
    return Repo.find(d)


def test_patch_is_approved_valid_and_cheap():
    r = make_repo()
    b = roles.patch_blueprint(r, "Fix the typo in the usage line: 'delte' should be 'delete'")
    assert b.status == "approved" and b.is_patch and b.risk == "low" and not state.validate(b), state.validate(b)
    assert "'delte' should be 'delete'" in b.text
    w, rv = roles.role_cfg(r, "worker", b), roles.role_cfg(r, "reviewer", b)
    assert (w["model"], w["effort"], w["_tier"]) == ("gpt-6.2-sol", "low", "patch")
    assert (rv["model"], rv["effort"]) == ("sonnet", "low")
    assert "patch lane" in roles.route_summary(r, b) or "sonnet" in roles.route_summary(r, b)


def test_patch_steps_up_to_low_with_consent():
    r = make_repo()
    b = roles.patch_blueprint(r, "Rename a variable")
    b.log({"type": "transition", "by": "cli", "from": "approved", "to": "in_progress"})
    b.path.write_text(b.path.read_text(encoding="utf-8").replace("status: approved", "status: in_progress"),
                      encoding="utf-8")
    b = state.reload(b)
    for _ in range(2):
        b.log({"type": "verify", "by": "cli", "tier": "fast", "result": "fail", "commit": "x"})
    s = roles.step_up_pending(r, state.reload(b))
    assert s and (s["from"], s["to"]) == ("patch", "low")


def test_size_guard_sends_big_patches_back():
    r = make_repo()
    b = roles.patch_blueprint(r, "Tidy the helpers")
    for i in range(6):
        (r.top / f"f{i}.py").write_text("x = 1\n", encoding="utf-8")
    results = {c.name: c for c in checks.precheck(r, b.id)}
    assert "scope (INV-01)" not in results
    assert not results["patch size"].ok and "/create" in results["patch size"].detail
    for i in range(3):
        (r.top / f"f{i}.py").unlink()
    assert {c.name: c for c in checks.precheck(r, b.id)}["patch size"].ok


def test_visual_never_rides_the_patch_lane():
    r = make_repo()
    b = roles.patch_blueprint(r, "Adjust a colour")
    b.path.write_text(b.path.read_text(encoding="utf-8").replace("tags: []", "tags: [visual]"), encoding="utf-8")
    b = state.reload(b)
    assert not b.is_patch and b.risk == "high"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
