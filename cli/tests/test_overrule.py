"""Offline check: only you can accept over a changes_requested review, and only with a note.
Run: uv run python tests/test_overrule.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daedalus import scaffold, state  # noqa: E402
from daedalus.repo import Refused  # noqa: E402
from test_navdelta import make_repo  # noqa: E402


def test_only_you_overrule_with_a_note():
    r = make_repo()
    path = scaffold.create(r, "blueprint", "Overrule check")
    path.write_text(path.read_text(encoding="utf-8").replace("status: draft", "status: changes_requested"),
                    encoding="utf-8")
    bp = state.get(r, "-".join(path.parent.name.split("-")[:2]))
    assert bp.status == "changes_requested"
    for by, note, why in (("reviewer", "fine", "only you"), ("cli", "fine", "only you"), ("you", "  ", "note")):
        try:
            state.check_preconditions(r, bp, "accepted", by, note)
            raise AssertionError(f"{by} accepted without the rule")
        except Refused as e:
            assert why in str(e), e
    state.check_preconditions(r, bp, "accepted", "you", "one bin 0.2 leaf under; I accept it")
    assert "changes_requested" in state.TRANSITIONS["accepted"][0]



def test_you_accept_fixed_points_from_in_review_with_a_note():
    r = make_repo()
    path = scaffold.create(r, "blueprint", "Fixed after review")
    path.write_text(path.read_text(encoding="utf-8").replace("status: draft", "status: in_review"), encoding="utf-8")
    (path.parent / "review-1.md").write_text("---\nverdict: changes_requested\n---\n", encoding="utf-8")
    bp = state.get(r, "-".join(path.parent.name.split("-")[:2]))
    for by, note, why in (("cli", "fine", "verdict"), ("you", "", "note")):
        try:
            state.check_preconditions(r, bp, "accepted", by, note)
            raise AssertionError(f"{by} accepted without the rule")
        except Refused as e:
            assert why in str(e), e
    state.check_preconditions(r, bp, "accepted", "you", "review-1's points fixed; no second review")


if __name__ == "__main__":
    test_only_you_overrule_with_a_note()
    test_you_accept_fixed_points_from_in_review_with_a_note()
    print("ok")
