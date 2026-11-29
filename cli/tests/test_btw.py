"""Offline checks for requeue and /btw. Run: uv run python tests/test_btw.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daedalus import dash, roles, state  # noqa: E402
from daedalus.repo import Refused  # noqa: E402
from test_git import repo_with_wip  # noqa: E402


def stopped(r, title="A change"):
    b = roles.patch_blueprint(r, title)
    state.transition(r, b.id, "in_progress", "cli")
    state.transition(r, b.id, "escalated", "cli", "stopped by the human")
    return state.reload(b)


def test_requeue_when_unchanged():
    r = repo_with_wip()
    b = stopped(r)
    assert state.requeue_check(r, b)[0]
    assert "back to Planned" in state.requeue(r, b.id)
    b = state.reload(b)
    assert b.status == "approved" and not b.hand_edited
    assert b.events()[-1].get("requeue") is True


def test_requeue_refused_when_it_changed_or_has_work():
    r = repo_with_wip()
    b = stopped(r)
    b.path.write_text(b.path.read_text(encoding="utf-8").replace("## Goal", "## Goal\n\nSomething new."),
                      encoding="utf-8")
    ok, why = state.requeue_check(r, state.reload(b))
    assert not ok and "changed since you approved" in why
    c = stopped(r, "Another")
    (r.top / "work.py").write_text("x = 1\n", encoding="utf-8")
    c.log({"type": "files", "by": "worker", "files": ["work.py"], "already_dirty": []})
    ok, why = state.requeue_check(r, state.reload(c))
    assert not ok and "still in the checkout" in why
    try:
        state.requeue(r, c.id)
        raise AssertionError("should refuse")
    except Refused as e:
        assert "without you" in str(e)


def test_btw_turns_a_suggestion_into_the_normal_flow():
    r = repo_with_wip()
    calls, acted = [], []
    answers = iter([
        "The tint stacks on the grade, so a strong red reads muddy.\n\n## Suggestion\n\n"
        "1. Want a follow-up for this?\n   - A: Create a blueprint: add a Tint Strength slider (recommended)\n"
        "   - E: Nothing for now\n",
    ])
    real_btw, real_wizard, real_create = roles.btw, dash.wizard, dash.create
    roles.btw = lambda repo, text, bp=None, session=None, out=print: (
        calls.append((text, session)), {"text": next(answers), "session": "s1", "role": "architect"})[1]
    dash.wizard = lambda title, options, ask, out, body="", custom=None: "A"
    dash.create = lambda repo, msg, ask, out: (acted.append(msg), "created")[1]
    try:
        msg = dash.btw(r, "I don't like how strong Tint looks", lambda p: "", lambda *a: None)
    finally:
        roles.btw, dash.wizard, dash.create = real_btw, real_wizard, real_create
    assert calls == [("I don't like how strong Tint looks", None)]
    assert acted == ["add a Tint Strength slider"] and msg == "created"


def test_btw_follow_ups_keep_the_session():
    r = repo_with_wip()
    seen = []
    real = roles.btw
    roles.btw = lambda repo, text, bp=None, session=None, out=print: (
        seen.append(session), {"text": "Plain answer.", "session": "abc", "role": "architect"})[1]
    replies = iter(["and the wind?", ""])
    try:
        msg = dash.btw(r, "how does growth work?", lambda p: next(replies), lambda *a: None)
    finally:
        roles.btw = real
    assert seen == [None, "abc"] and msg == "btw: 2 turns"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
