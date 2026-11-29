"""Offline checks for drafting a breakdown, from what the first IvyFlow quality run turned up: long titles, risk
and visual from the risk cell, letter ids in Blocked by, the epic of the work it builds on, and unfinished drafts.
Run: uv run python tests/test_draft.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daedalus import roles, state  # noqa: E402
from daedalus.repo import set_field  # noqa: E402
from test_lean import make_repo  # noqa: E402

INTAKE = """---
id: INTAKE-009
status: open
---

# INTAKE-009

## Proposed breakdown

| Kind | ID | Title | Items | Risk | Blocked by | Wave |
|---|---|---|---|---|---|---|
| blueprint | (A, to draft) | Boston ivy leaf type entry: import `T_BostonIvy_*`, `MI_IvyFlowLeafBostonIvy` (red autumn colours), its `FAtlasLeafType` entry, cook config | 2 | high (visual, new shipped content) | {dep} | 2 |
| blueprint | (B, to draft) | Leaf Type switch: the setting, the segmented details row, default mesh and material when Leaf Mesh is empty, presets, tests | 2 | high (saved data, visual) | A | 3 |
| (none) | - | Atlas v2 art pass, only if question 2 picks B | 1 | - | - | before 2 |

## Decisions
"""


def test_scaffold_reads_the_whole_row():
    r = make_repo()
    dep = roles.patch_blueprint(r, "Earlier atlas work")
    set_field(dep.path, "epic", "EP-01")
    path = r.root / "work" / "INTAKE-009.md"
    path.write_text(INTAKE.replace("{dep}", dep.id), encoding="utf-8")
    a, b = roles.scaffold_breakdown(r, path)
    assert a.meta["title"] == "Boston ivy leaf type entry" and b.meta["title"] == "Leaf Type switch"
    assert a.risk == "high" and "visual" in a.tags and "visual" in b.tags
    assert a.lst("blocked_by") == [dep.id] and b.lst("blocked_by") == [a.id]
    assert b.lst("intake") == ["INTAKE-009#2"]
    assert "T_BostonIvy_*" in roles.SCOPES[a.id] and "cook config" in roles.SCOPES[a.id]


def test_short_title():
    assert roles.short_title("Add an edit command") == "Add an edit command"
    long = "Leaf Type switch: the setting, the segmented details row, default mesh and material when empty"
    assert roles.short_title(long) == "Leaf Type switch"
    no_colon = "A very long title without any colon that keeps going and going well past the limit for titles"
    t = roles.short_title(no_colon)
    assert len(t) <= 73 and t.endswith("...")


def test_unfinished_drafts_are_finished_before_approval():
    from daedalus import dash
    r = make_repo()
    path = r.root / "work" / "INTAKE-009.md"
    path.write_text(INTAKE.replace("{dep}", "-"), encoding="utf-8")
    made = roles.scaffold_breakdown(r, path)
    asked, finished = [], []
    real_finish, real_wizard = roles.finish_drafts, dash.wizard
    roles.finish_drafts = lambda repo, bps, out=print: finished.extend(b.id for b in bps)
    dash.wizard = lambda title, options, ask, out, body="", custom=None: (asked.append(title), "B")[1]
    try:
        msg = dash.review_drafts(r, made, lambda p: "", lambda *a: None)
    finally:
        roles.finish_drafts, dash.wizard = real_finish, real_wizard
    assert asked == ["2 of 2 drafts aren't finished"] and not finished and "unfinished" in msg
    assert all(state.reload(b).status == "draft" for b in made)


def test_a_draft_call_gets_a_bigger_step_budget():
    r = make_repo()
    seen = {}
    real = roles._call

    def fake_call(repo, role, cfg, prompt, pack_path, interactive, bp, dry_run, out=print):
        seen["steps"], seen["prompt"] = cfg.get("max_steps"), prompt
        return None
    roles._call = fake_call
    try:
        roles._architect(r, "Draft them.", "t", steps=70)
    finally:
        roles._call = real
    assert seen["steps"] == 70 and "Budget: about 70 tool steps" in seen["prompt"]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
