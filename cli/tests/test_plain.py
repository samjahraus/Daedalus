"""Offline checks for plain words in the shell: the architect's answer is parsed into actions and Daedalus does
them (gates still come up as their usual choice), and drafting never copies a blueprint that already exists.
Run: uv run python tests/test_plain.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daedalus import dash, roles, state  # noqa: E402
from test_lean import make_repo  # noqa: E402


def three(r):
    return [roles.patch_blueprint(r, t).id for t in ("One", "Two", "Three")]


def test_parse_dispatch():
    reply, acts = roles.parse_dispatch('Opening both.\n\n```json\n{"actions": [{"do": "Open", "id": "bp-003"}, '
                                       '{"do": "create", "text": "Add moss"}]}\n```')
    assert reply == "Opening both."
    assert acts == [{"do": "open", "id": "BP-003", "text": ""}, {"do": "create", "id": "", "text": "Add moss"}]
    assert roles.parse_dispatch("Which one do you mean?") == ("Which one do you mean?", [])
    assert roles.parse_dispatch("Hm.\n```json\n{not json}\n```") == ("Hm.", [])     # broken: nothing on a guess


def fake(r, answer, text="anything", seen=None):
    """Run dash.plain with a scripted architect; returns (what was done, the message)."""
    done = []
    real = (roles.dispatch, dash.open_item, dash.execute, dash.create)
    def disp(repo, message, board, session=None, out=print):
        if seen is not None:
            seen.append((message, board, session))
        return {"reply": "", "actions": roles.parse_dispatch(answer)[1], "session": "s1"}
    roles.dispatch = disp
    dash.open_item = lambda repo, ident, ask, out, during_execute=False: (done.append(("open", ident)), "")[1]
    dash.execute = lambda repo, ident, ask, out, only=None: (done.append(("execute", ident)), "")[1]
    dash.create = lambda repo, msg, ask, out: (done.append(("create", msg)), "")[1]
    try:
        msg = dash.plain(r, text, lambda p: "", lambda *a: None)
    finally:
        roles.dispatch, dash.open_item, dash.execute, dash.create = real
    return done, msg


def test_actions_are_done_in_order():
    r = make_repo()
    a, b, c = three(r)
    done, _ = fake(r, f'```json\n{{"actions": [{{"do": "open", "id": "{a}"}}, {{"do": "open", "id": "{b}"}}, '
                      f'{{"do": "execute", "id": ""}}, {{"do": "create", "text": "Add moss to the bark"}}]}}\n```')
    assert done == [("open", a), ("open", b), ("execute", None), ("create", "Add moss to the bark")]


def test_unknown_ids_are_skipped_not_guessed():
    r = make_repo()
    three(r)
    done, msg = fake(r, '```json\n{"actions": [{"do": "open", "id": "BP-999"}]}\n```')
    assert done == [] and "no such item" in msg


def test_board_and_session_reach_the_architect():
    r = make_repo()
    a, _, _ = three(r)
    state.transition(r, a, "in_progress", "cli")
    state.transition(r, a, "escalated", "cli", "stopped by the human")
    seen = []
    dash._DISPATCH.clear()
    fake(r, "```json\n{\"actions\": []}\n```", "what's next?", seen)
    fake(r, "```json\n{\"actions\": []}\n```", "and the other one", seen)
    (m1, board, s1), (_, _, s2) = seen
    assert m1 == "what's next?" and a in board and "Blocked" in board
    assert f"Waiting on the human: {a}" in board
    assert s1 is None and s2 == "s1"                      # the follow-up resumes the same session


def test_next_opens_what_waits_on_you():
    r = make_repo()
    a, _, _ = three(r)
    done, msg = fake(r, '```json\n{"actions": [{"do": "next"}]}\n```')
    assert done == [] and "Nothing is waiting on you" in msg
    state.transition(r, a, "in_progress", "cli")
    state.transition(r, a, "escalated", "cli", "stopped by the human")
    done, _ = fake(r, '```json\n{"actions": [{"do": "next"}]}\n```')
    assert done == [("open", a)]


def test_drafting_skips_rows_that_name_existing_blueprints():
    r = make_repo()
    a, b, _ = three(r)
    path = r.root / "work" / "INTAKE-010.md"
    path.write_text(f"""---
id: INTAKE-010
status: approved
---

# INTAKE-010

## Proposed breakdown

| Kind | ID | Title | Items | Risk | Blocked by | Wave |
|---|---|---|---|---|---|---|
| blueprint | {a} | Approve the first one | 1 | low | - | 1 |
| blueprint | {b} | Show the second one | 1 | low | - | 1 |
| blueprint | (A, to draft) | Something genuinely new | 1 | low | {a} | 2 |
""", encoding="utf-8")
    before = {x.id for x in state.all_blueprints(r)}
    made = roles.scaffold_breakdown(r, path)
    assert [m.meta["title"] for m in made] == ["Something genuinely new"]
    assert len({x.id for x in state.all_blueprints(r)} - before) == 1


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
