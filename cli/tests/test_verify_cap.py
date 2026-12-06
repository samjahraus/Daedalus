"""Offline check: the verify retry cap counts a tier's failures since its last pass, not every failure.
Run: uv run python tests/test_verify_cap.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daedalus import scaffold, state  # noqa: E402
from test_navdelta import make_repo  # noqa: E402


def test_a_pass_resets_the_count():
    r = make_repo()
    path = scaffold.create(r, "blueprint", "Cap check")
    path.write_text(path.read_text(encoding="utf-8").replace("status: draft", "status: in_progress"),
                    encoding="utf-8")
    bp = state.get(r, "-".join(path.parent.name.split("-")[:2]))
    bp.log({"type": "transition", "by": "cli", "from": "approved", "to": "in_progress"})
    cap = r.limit("max_verify_retries")
    for _ in range(cap - 1):                                  # cap - 1 failures, a pass, cap - 1 more
        state.record_verify(r, bp.id, "fast", "fail", "x", "cli")
    state.record_verify(r, bp.id, "fast", "pass", "x", "cli")
    for _ in range(cap - 1):
        state.record_verify(r, bp.id, "fast", "fail", "x", "cli")
    assert state.get(r, bp.id).status == "in_progress"
    msgs = state.record_verify(r, bp.id, "fast", "fail", "x", "cli")
    assert state.get(r, bp.id).status == "escalated", msgs


if __name__ == "__main__":
    test_a_pass_resets_the_count()
    print("ok")
