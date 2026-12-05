"""Offline checks for plain words in the shell: the architect's answer is parsed into actions and Daedalus does
them (gates still come up as their usual choice), and drafting never copies a blueprint that already exists.
Run: uv run python tests/test_plain.py"""
import re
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
    def disp(repo, message, board, session=None, out=print, last=""):
        if message.startswith("(Not the human"):          # its look at the results: nothing more to do
            return {"reply": "", "actions": [], "asks": [], "session": "s1"}
        if seen is not None:
            seen.append((message, board, session))
        reply, acts = roles.parse_dispatch(answer)
        return {"reply": reply, "actions": acts, "asks": roles.parse_asks(answer), "session": "s1"}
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
    assert done == [("open", a), ("open", b), ("create", "Add moss to the bark"), ("execute", None)]  # runs last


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


def drafts(r, *titles):
    from daedalus import scaffold
    out = []
    for t in titles:
        p = scaffold.create(r, "blueprint", t)
        out.append(state.get(r, "-".join(p.parent.name.split("-")[:2])))
    return out


def no_wizard(*a, **k):
    raise AssertionError("asked when the human's words already said it")


def acts(*items):
    import json
    return "```json\n" + json.dumps({"actions": [dict(zip(("do", "id", "text"), i)) for i in items]}) + "\n```"


def test_your_words_are_the_go_ahead_drop_and_restore():
    r = make_repo()
    a, b, c = drafts(r, "Leaf Type switch", "Leaf Type switch (draft)", "Something else")
    assert dash.duplicate_of(r, b).id == a.id and dash.duplicate_of(r, a) is None and dash.duplicate_of(r, c) is None
    assert f"(copy of {a.id})" in dash.board_text(r)
    real = dash.wizard
    dash.wizard = no_wizard
    try:
        _, msg = fake(r, acts(("drop", b.id, ""), ("drop", c.id, "")))
        assert state.reload(b).status == "abandoned" and state.reload(c).status == "abandoned"
        assert state.reload(a).status == "draft" and f"✓ {b.id} dropped" in msg
        _, msg = fake(r, acts(("restore", c.id, "")))
        assert state.reload(c).status == "draft" and "back as a draft" in msg
    finally:
        dash.wizard = real


def test_approve_in_plain_words():
    r = make_repo()
    a, b = drafts(r, "Leaf Type switch", "Leaf Type switch (draft)")
    real = (dash.wizard, state.validate)
    dash.wizard = no_wizard
    try:
        _, msg = fake(r, acts(("approve", a.id, "")))
        assert "✗" in msg and state.reload(a).status == "draft"          # incomplete: refused, with the reason
        state.validate = lambda bp: []
        _, msg = fake(r, acts(("approve", a.id, ""), ("approve", b.id, "")))
        assert state.reload(a).status == "approved" and f"✓ {a.id} approved" in msg
        assert state.reload(b).status == "draft" and "copy of" in msg      # a copy is never approved
        _, msg = fake(r, acts(("merge", a.id, ""), ("check", a.id, "pass")))
        assert msg.count("✗") == 2                                         # not accepted: nothing to merge or check
    finally:
        dash.wizard, state.validate = real


def test_incomplete_wizard_never_loops():
    r = make_repo()
    a, b = drafts(r, "Leaf Type switch", "Leaf Type switch (draft)")
    picks, finished = [], []
    real = (dash.wizard, roles.finish_drafts, dash.ask_questions)
    def wiz(title, options, ask, out, body="", custom=None):
        picks.append((title, [(k, l, rec) for k, l, rec in options]))
        return "B" if len(picks) == 1 else "C"
    dash.wizard, dash.ask_questions = wiz, lambda *x, **k: 0
    roles.finish_drafts = lambda repo, bps, out: finished.append(bps[0].id)
    try:
        dash.open_blueprint(r, state.reload(a), lambda p: "", lambda *x: None)        # not a copy, incomplete
        first, second = picks
        assert first[0] == "It isn't complete yet" and ("B", "Ask the architect to finish it", True) in first[1]
        assert finished == [a.id]
        assert all("finish" not in l for _, l, _ in second[1]) and second[1][0] == ("A", "Drop it", True)
        picks.clear()
        dash.open_blueprint(r, state.reload(b), lambda p: "", lambda *x: None)        # a copy: drop comes first
        assert picks[0][0] == "A copy of other work" and picks[0][1][0] == ("A", "Drop it", True)
    finally:
        dash.wizard, roles.finish_drafts, dash.ask_questions = real


def test_an_approved_copy_never_runs_unless_you_say_its_different():
    r = make_repo()
    a = roles.patch_blueprint(r, "Atlas leaf pipeline")
    b = roles.patch_blueprint(r, "Atlas leaf pipeline (approved)")
    status_of = {x.id: x.status for x in state.all_blueprints(r)}
    assert not dash.runnable(r, b, status_of) and dash.describe(r, b, status_of, None)["label"] == "Copy"
    real = dash.wizard
    dash.wizard = lambda title, options, ask, out, body="", custom=None: "B" if title.startswith("A copy") else "B"
    try:
        dash.open_blueprint(r, state.reload(b), lambda p: "", lambda *x: None)
    finally:
        dash.wizard = real
    b = state.reload(b)
    assert dash.duplicate_of(r, b) is None and dash.runnable(r, b, status_of)


def test_finish_an_accepted_blueprint_passes_the_check_and_merges():
    r = make_repo()
    a, b = three(r)[:2]
    bp, prev = state.get(r, a), "approved"
    for to in ("in_progress", "implemented", "in_review", "accepted"):
        bp.log({"type": "transition", "by": "cli", "from": prev, "to": to})
        prev = to
    bp.path.write_text(bp.path.read_text(encoding="utf-8").replace("status: approved", "status: accepted"),
                       encoding="utf-8")
    passed, merged = [], []
    real = (state.pending_tiers, state.record_verify, roles.merge, dash.wizard)
    state.pending_tiers = lambda repo, bp, *x: [] if passed else ["visual"]
    state.record_verify = lambda repo, i, tier, verdict, *x, **k: (passed.append((i, tier, verdict)), [])[1]
    roles.merge = lambda repo, i, out, push=None: (merged.append(i), f"✓ {i} merged")[1]
    dash.wizard = no_wizard
    try:
        _, msg = fake(r, acts(("finish", a, "")))
    finally:
        state.pending_tiers, state.record_verify, roles.merge, dash.wizard = real
    assert passed == [(a, "visual", "pass")] and merged == [a]
    assert f"✓ {a} visual check passed" in msg and f"✓ {a} merged" in msg


def test_nothing_to_run_says_why():
    r = make_repo()
    drafts(r, "Leaf Type switch")
    msg = dash.execute(r, None, lambda p: "", lambda *a: None)
    assert msg.startswith("nothing can run yet:") and "draft" in msg.lower(), msg


def test_everything_for_you_comes_together_at_the_end():
    r = make_repo()
    a, b, c = drafts(r, "Leaf Type switch", "Leaf Type switch (draft)", "Something else")
    real = (dash.wizard, state.validate)
    dash.wizard = no_wizard
    state.validate = lambda bp: []
    try:
        _, msg = fake(r, f"Dropping the copy.\n```json\n" + '{"actions": [{"do": "drop", "id": "%s"}], '
                      '"ask": ["What Autumn Color values did you settle on?"]}\n```' % b.id)
        box = dash.for_you(r, msg).renderable.plain
    finally:
        dash.wizard, state.validate = real
    assert f"✓ {b.id} dropped" in box                                       # what happened
    assert "? What Autumn Color values did you settle on?" in box            # the architect's question
    assert f'"approve {a.id}"' in box and f'"approve {c.id}"' in box         # each item waiting, with what to say
    assert b.id not in box.split("Waiting on you")[1]                        # the dropped one isn't waiting
    assert "What Autumn Color" in dash.for_you(r, "").renderable.plain       # kept until answered
    assert "What Autumn Color" in dash.board_text(r)                          # and Daedalus knows it asked


def test_daedalus_looks_at_what_happened_and_finishes_the_job():
    r = make_repo()
    a, = drafts(r, "Leaf Type switch")
    calls, real = [], (roles.dispatch, roles.finish_drafts, dash.wizard)

    def disp(repo, message, board, session=None, out=print, last=""):
        calls.append((message, last))
        if len(calls) == 1:
            return {"reply": "Approving it.", "actions": [{"do": "approve", "id": a.id, "text": ""}], "asks": [],
                    "session": "s1"}
        if len(calls) == 2:      # it sees the refusal and fills the draft in, as "start it" covers
            return {"reply": "", "actions": [{"do": "finish", "id": a.id, "text": ""}], "asks": [], "session": "s1"}
        return {"reply": "Filled in; approve it when you've read it.", "actions": [], "asks": [], "session": "s1"}
    roles.dispatch, dash.wizard = disp, no_wizard
    roles.finish_drafts = lambda repo, bps, out: None
    try:
        msg = dash.plain(r, "start the leaf type switch", lambda p: "", lambda *x: None)
    finally:
        roles.dispatch, roles.finish_drafts, dash.wizard = real
    assert len(calls) == 3 and calls[1][0].startswith("(Not the human") and "✗ approve" in calls[1][1]
    assert "✗ approve" in msg and "Filled in" in dash.for_you(r, "").renderable.plain


def test_answer_walks_every_question_as_a_wizard():
    r = make_repo()
    a, = drafts(r, "Leaf Type switch")
    a.path.write_text(a.path.read_text(encoding="utf-8").replace(
        "## Open questions", "## Open questions\n\n1. Which default leaf?\n   - A: English (recommended)\n"
        "   - B: Boston\n2. Keep the old presets?\n", 1), encoding="utf-8")
    roles.add_asks(r, [f"{a.id}: What tint did you settle on?", "BP-999: unrelated"])
    shown, replies = [], iter(["", "yes, keep them", "0.4 warm"])
    real = dash.wizard

    def wiz(title, options, ask, out, body="", custom=None):
        shown.append((title, body, custom))
        return real(title, options, lambda p: next(replies), out, body=body, custom=custom)
    dash.wizard = wiz
    try:
        msg = dash.answer_item(r, a.id, lambda p: "", lambda *x: None)
    finally:
        dash.wizard = real
    assert [t for t, _, _ in shown] == [f"Question {i} of 3  ·  {a.dir.name}" for i in (1, 2)] + ["Question 3 of 3"]
    assert all(c for _, _, c in shown)                                       # always room to type
    assert "answered: Which default leaf? → A: English" in msg and "→ yes, keep them" in msg and "→ 0.4 warm" in msg
    from daedalus import questions
    assert not questions.parse(state.reload(a).text)                         # the blueprint's own are answered
    assert [q.text for q in roles.open_asks(r)] == ["BP-999: unrelated"]     # only the ones about it


def test_inline_options_become_choices():
    r = make_repo()
    roles.add_asks(r, ["BP-002: Should the guide list Blade Start? A: yes, add a row (recommended, artists see "
                       "it). B: no, leave it out."])
    q, = roles.open_asks(r)
    assert q.text == "BP-002: Should the guide list Blade Start?"
    assert [(o.key, o.recommended) for o in q.options] == [("A", True), ("B", False)]
    assert q.options[0].label == "yes, add a row" and q.options[1].label == "no, leave it out"


def test_answers_in_your_own_words_and_reopening_accepted_work():
    r = make_repo()
    a, b = three(r)[:2]
    roles.add_asks(r, [f"{a}: Should the guide list it? A: yes (recommended). B: no.", f"{b}: one?", f"{b}: two?"])
    real = dash.wizard
    dash.wizard = no_wizard
    try:
        _, msg = fake(r, acts(("answered", a, "A"), ("answered", b, "yes"), ("answered", b, "3: no"),
                              ("reopen", a, "add the guide row")))
    finally:
        dash.wizard = real
    assert f"✓ recorded: {a}: Should the guide list it? → A: yes" in msg
    assert "2 questions are open" in msg and f"→ no" in msg                  # ambiguous asks for the number
    assert [q.text for q in roles.open_asks(r)] == [f"{b}: one?"]
    assert "only an accepted blueprint" in msg                                 # a draft can't be reopened
    bp, prev = state.get(r, a), "approved"
    for to in ("in_progress", "implemented", "in_review", "accepted"):
        bp.log({"type": "transition", "by": "cli", "from": prev, "to": to})
        prev = to
    bp.path.write_text(bp.path.read_text(encoding="utf-8").replace("status: approved", "status: accepted"),
                       encoding="utf-8")
    _, msg = fake(r, acts(("reopen", a, "add the guide row")))
    assert state.reload(bp).status == "in_progress" and "back to the worker" in msg


def test_answering_later_stops_the_walk():
    r = make_repo()
    roles.add_asks(r, ["BP-001: one?", "BP-001: two?"])
    real = dash.wizard
    dash.wizard = lambda title, options, ask, out, body="", custom=None: "later"
    try:
        msg = dash.answer_item(r, "", lambda p: "", lambda *x: None)
    finally:
        dash.wizard = real
    assert "2 still open" in msg and len(roles.open_asks(r)) == 2


def test_typing_at_a_fixed_choice_goes_to_daedalus():
    dash.QUEUED.clear()
    pick = dash.wizard("Merge it?", [("A", "Merge and commit", True), ("B", "Not yet", False)],
                       lambda p: "merge it but leave the docs out", lambda *x: None, custom=None)
    assert pick == "B" and "leave the docs out" in dash.QUEUED[0] and "Merge it?" in dash.QUEUED[0]
    dash.QUEUED.clear()


def test_background_run_reports_once_when_done():
    import json
    r = make_repo()
    log = r.cache / "background.log"
    log.write_text("▶ BP-001\nNEEDS YOU: BP-001 is accepted; your visual check comes before the merge\n",
                   encoding="utf-8")
    (r.cache / "background.json").write_text(json.dumps(
        {"pid": 999999, "what": "execute BP-001", "started": 0, "log": str(log), "reported": False}), encoding="utf-8")
    box = dash.for_you(r, "").renderable.plain
    assert "execute BP-001 finished" in box and "NEEDS YOU: BP-001 is accepted" in box
    again = dash.for_you(r, "")
    assert again is None or "finished" not in again.renderable.plain        # reported once
    assert dash.start_background(r, None).startswith("nothing can run yet")  # says why instead of starting


def test_a_plain_answer_lands_at_the_end_too():
    r = make_repo()
    fake(r, "BP-001 needs your visual check on the showcase map.")
    assert "visual check on the showcase map" in dash.for_you(r, "").renderable.plain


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


def test_siblings_with_one_title_but_different_goals_are_not_copies():
    r = make_repo()
    a, b, c = drafts(r, "Tighten the guide", "Tighten the guide", "Tighten the guide")
    for x, goal in ((a, "Appearance and Custom leaves read shorter."), (b, "Climbing and Tagging read shorter."),
                    (c, "Appearance and Custom leaves read shorter.")):
        x.path.write_text(re.sub(r"(?ms)^## Goal\s*\n.*?(?=^## )", f"## Goal\n\n{goal}\n\n", x.path.read_text(encoding="utf-8"), count=1),
                          encoding="utf-8")
    a, b, c = (state.reload(x) for x in (a, b, c))
    assert dash.duplicate_of(r, b) is None
    assert dash.duplicate_of(r, c).id == a.id
