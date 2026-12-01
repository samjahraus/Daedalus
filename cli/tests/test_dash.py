"""Offline checks for the question format and the dashboard wizard. Run: uv run python tests/test_dash.py"""
import io
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rich.console import Console  # noqa: E402

from daedalus import dash, questions as Q, ui  # noqa: E402

DOC = """---
id: BP-009
status: draft
---

# BP-009

## Goal

x

## Open questions

1. Should Autumn turn leaves at random or by age?
   - A: At random, one leaf at a time (recommended): matches the removed Age Tint
   - B: By age, young leaves last
2. Which colour for autumn
   on English ivy?

## Impact

none
"""


def quiet():
    ui.console = Console(file=io.StringIO(), width=100, color_system=None, legacy_windows=False)


def test_parse_options_and_wrapped_text():
    qs = Q.parse(DOC)
    assert [q.number for q in qs] == [1, 2]
    assert qs[0].recommended.key == "A" and "(recommended)" not in qs[0].recommended.label
    assert qs[1].text == "Which colour for autumn on English ivy?" and qs[1].options == []
    assert Q.parse("## Open questions\n\nNone.\n") == []
    assert Q.parse("## Open questions\n\n<!-- 1. not a question -->\nNone.\n") == []


def test_reply_rules():
    q = Q.parse(DOC)[0]
    assert Q.reply_for(q, "").startswith("A: At random")
    assert Q.reply_for(q, "b") == "B: By age, young leaves last"
    assert Q.reply_for(q, "z") is None
    assert Q.reply_for(q, "neither, by sunlight") == "neither, by sunlight"


def test_answers_move_to_decisions_and_clear_the_section():
    p = Path(tempfile.mkdtemp()) / "bp.md"
    p.write_text(DOC, encoding="utf-8")
    for q in Q.parse(DOC):
        Q.answer(p, Q.parse(p.read_text(encoding="utf-8"))[0], Q.reply_for(q, "") or "bronze-purple")
    text = p.read_text(encoding="utf-8")
    assert Q.parse(text) == []
    assert "## Open questions\n\nNone." in text and "## Impact" in text
    dec = text.split("## Decisions", 1)[1]
    assert "**A: At random" in dec and "**bronze-purple**" in dec
    assert text.index("## Decisions") < text.index("## Open questions")


def test_blocked_section_and_resolve():
    p = Path(tempfile.mkdtemp()) / "worklog.md"
    p.write_text("# Worklog\n\n## Blocked\n\nThe API is missing on 5.6.\n\n1. What now?\n   - A: Guard it (recommended)\n"
                 "   - B: Drop it\n", encoding="utf-8")
    text = p.read_text(encoding="utf-8")
    assert Q.blocked_text(text) == "The API is missing on 5.6."
    assert Q.parse(text, "Blocked")[0].recommended.label == "Guard it"
    Q.resolve_blocked(p)
    assert "## Blocked (answered" in p.read_text(encoding="utf-8")


def test_wizard_enter_letter_and_own_words():
    quiet()
    said = []
    opts = [("A", "Approve and execute now", True), ("B", "Later", False)]
    answers = iter(["", "x", "b", "make it blue please"])
    ask = lambda prompt: next(answers)       # noqa: E731
    assert dash.wizard("Go?", opts, ask, said.append) == "A"
    assert dash.wizard("Go?", opts, ask, said.append) == "B" and said            # "x" re-asked, then "b"
    assert dash.wizard("Go?", opts, ask, said.append) == "make it blue please"
    no_custom = iter(["something long", "a"])     # words at a fixed choice: its do-nothing option, and on to Daedalus
    dash.QUEUED.clear()
    assert dash.wizard("Merge?", opts, lambda p: next(no_custom), said.append, custom=None) == "B"
    assert "something long" in dash.QUEUED.pop()


def test_ask_questions_records_in_another_file():
    quiet()
    tmp = Path(tempfile.mkdtemp())
    log, bp = tmp / "worklog.md", tmp / "blueprint.md"
    log.write_text("## Blocked\n\nwhy\n\n1. Pick?\n   - A: one (recommended)\n   - B: two\n", encoding="utf-8")
    bp.write_text("# BP\n\n## Goal\n\nx\n\n## Open questions\n\nNone.\n", encoding="utf-8")
    n = dash.ask_questions(log, "Blocked", lambda p: "", lambda *_: None, record_in=bp)
    assert n == 1 and Q.parse(log.read_text(encoding="utf-8"), "Blocked") == []
    assert "Pick? **A: one**" in bp.read_text(encoding="utf-8")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
