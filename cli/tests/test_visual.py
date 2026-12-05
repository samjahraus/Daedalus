"""Offline checks for visual blueprints: the risk bump, routing cap, gate order and captures.
Run: uv run python tests/test_visual.py"""
import io
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rich.console import Console  # noqa: E402

from daedalus import roles, state, ui, verify  # noqa: E402
from daedalus.repo import Refused, Repo  # noqa: E402

CORE = Path(__file__).resolve().parents[2] / "core" / ".daedalus"
PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00"
       b"\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")


def make_repo() -> Repo:
    d = Path(tempfile.mkdtemp())
    shutil.copytree(CORE, d / ".daedalus")
    capture = (f'{sys.executable} -c "import os,pathlib; '
               f'pathlib.Path(os.environ[\'DAEDALUS_CAPTURE_DIR\'],\'shot.png\').write_bytes({PNG!r})"')
    (d / ".daedalus" / "project.md").write_text(f"""---
confirmed: true
---

# Project

## Commands

```yaml
build: {sys.executable} -c "print('ok')"
capture: >-
  {capture}
verify:
  fast: [<build>]
  full: [<fast>]
  capture: [<capture>]
  visual: human
```
""", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=d, check=True)
    ui.console = Console(file=io.StringIO(), legacy_windows=False)
    return Repo.find(d)


def bp_with(repo: Repo, tags, risk="low", status="draft") -> state.Blueprint:
    from daedalus import scaffold
    path = scaffold.create(repo, "blueprint", "A visual change", risk=risk)
    text = path.read_text(encoding="utf-8").replace("tags: []", f"tags: [{', '.join(tags)}]")
    path.write_text(text, encoding="utf-8")
    return state.get(repo, "-".join(path.parent.name.split("-")[:2]))


def test_visual_tag_raises_risk_and_routes_to_the_cap():
    r = make_repo()
    b = bp_with(r, ["visual"], "low")
    assert b.declared_risk == "low" and b.risk == "high" and b.tags == ["visual"]
    plain = bp_with(r, [], "low")
    assert plain.risk == "low"
    c = roles.role_cfg(r, "worker", b)
    assert (c.get("model"), c.get("effort")) == ("gpt-6.2-astra", "low")
    assert roles.step_up_pending(r, b) is None              # already at the top tier


def test_gates_split_review_and_merge():
    r = make_repo()
    b = bp_with(r, ["visual"])
    assert "capture" in state.required_tiers(r, b)
    assert "visual" not in state.required_tiers(r, b, "review") and "capture" in state.required_tiers(r, b, "review")
    assert state.required_tiers(r, b, "merge") == []            # feature flow: one look at the built feature
    r.config["flow"] = "blueprint"
    assert state.required_tiers(r, b, "merge") == ["visual"]    # the per-blueprint gate
    plain = bp_with(r, [])
    assert "capture" not in state.required_tiers(r, plain)


def test_capture_tier_collects_images():
    r = make_repo()
    res = verify.run_tier(r, "capture", "BP-001", show=False)
    assert res.passed and len(res.captures) == 1 and res.captures[0].endswith("shot.png"), res
    assert Path(res.captures[0]).is_file()


def test_merge_waits_for_your_check_after_review():
    r = make_repo()
    r.config["flow"] = "blueprint"          # the per-blueprint gate (the feature flow looks once at the end)
    b = bp_with(r, ["visual"])
    log = b.log
    for to in ("approved", "in_progress", "implemented", "in_review", "accepted"):
        log({"type": "transition", "by": "cli", "from": b.status, "to": to})
        (b.path).write_text(b.path.read_text(encoding="utf-8").replace(f"status: {b.status}", f"status: {to}"),
                            encoding="utf-8")
        b = state.reload(b)
    assert state.next_step(r, b, {b.id: b.status})[1] == f"/verify {b.id} visual"
    try:
        state.transition(r, b.id, "merged", "you")
        raise AssertionError("merged without the visual check")
    except Refused as e:
        assert "visual" in str(e)
    msgs = state.record_verify(r, b.id, "visual", "fail", "x", "you", note="autumn too red")
    assert "back to in_progress" in " ".join(msgs) and state.get(r, b.id).status == "in_progress"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
