"""Offline checks that contexts stay small: the live context cap, the handover after it, fresh retries after a big
run, and the architect pack's budget. Run: uv run python tests/test_context.py"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daedalus import events, harness, pack as packs, roles, state  # noqa: E402
from test_lean import make_repo  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"


class Fake(harness.Harness):
    name = "codex"

    def headless_cmd(self, cfg, cwd, last_msg):
        return [sys.executable, str(FIX / "fake_agent.py"), str(FIX / "codex-exec.jsonl"), "0.02"]


def test_context_cap_stops_a_run():
    with tempfile.TemporaryDirectory() as d:
        run = events.Run("codex")
        run.base_tokens = 5000
        res = Fake().headless({"max_context": 5100}, "pack", Path(d), Path(d) / "t.jsonl", run)
        assert res.capped and res.capped_by == "context" and res.exit_code == 124 and "context cap" in run.errors[-1]
    with tempfile.TemporaryDirectory() as d:
        res = Fake().headless({"max_context": 10_000_000}, "pack", Path(d), Path(d) / "t.jsonl", events.Run("codex"))
        assert not res.capped


def test_handover_after_a_cap():
    r = make_repo()
    b = roles.patch_blueprint(r, "Add a flag")
    assert roles.handover(r, b) == ""
    (r.top / "app.py").write_text("x = 1\n", encoding="utf-8")
    b.log({"type": "call", "by": "worker", "cli": "codex", "model": "gpt-6.2-sol", "exit": 124, "session": "s",
           "capped": 237000, "capped_by": "context", "last_said": "flag parsed, tests next"})
    h = roles.handover(r, b)
    assert "filled its context" in h and "`app.py`" in h and "tests next" in h and len(h) < 1200
    # a capped run is never resumed: the next run is fresh, with the handover
    assert roles.resume_plan(r, state.reload(b), {"cli": "codex", "model": "gpt-6.2-sol"})[0] is None


def test_retry_starts_fresh_after_a_big_run():
    r = make_repo()
    b = roles.patch_blueprint(r, "Add a flag")
    cfg = {"cli": "codex", "model": "gpt-6.2-sol"}
    call = {"type": "call", "by": "worker", "cli": "codex", "model": "gpt-6.2-sol", "exit": 0, "session": "s"}
    b.log({**call, "metrics": {"context_pct": 20}})
    assert roles.resume_plan(r, state.reload(b), cfg)[0] == "s"
    b.log({**call, "metrics": {"context_pct": 48}})
    got = roles.resume_plan(r, state.reload(b), cfg)
    assert got[0] is None and "48%" in got[1]
    r.config["limits"]["resume_max_context_pct"] = 60
    assert roles.resume_plan(r, state.reload(b), cfg)[0] == "s"


def test_architect_pack_shrinks_lists_over_budget():
    r = make_repo()
    for i in range(45):
        roles.patch_blueprint(r, f"Change number {i} with a fairly long title to fill the list up")
    blocks = lambda c: [("open blueprints", roles._open_list(r, c))]     # noqa: E731
    full = packs.build(r, "architect", extra=blocks(False)).render()
    r.config["pack_budgets"]["call"] = packs.estimate_tokens(blocks(False)[0][1]) // 2
    notes = []
    path = roles.architect_pack(r, None, "t-architect", blocks, notes.append)
    text = path.read_text(encoding="utf-8")
    assert len(text) < len(full) and "more: BP-" in text and "(nav:" not in text
    r.config["pack_budgets"]["call"] = 10
    roles.architect_pack(r, None, "t-architect", blocks, notes.append)
    assert notes and "over budget" in notes[-1]


def test_notes_reach_the_worker_and_reviewer():
    r = make_repo()
    b = roles.patch_blueprint(r, "Add a flag")
    assert packs.notes_block(b) is None
    b.log({"type": "note", "by": "architect", "note": "Do not patch the vendored parser"})
    b.log({"type": "note", "by": "cli", "note": "the worker hit the step cap"})
    b.log({"type": "note", "by": "you", "note": "Use the stock release instead"})
    for role in ("worker", "reviewer"):
        text = packs.build(r, role, state.reload(b)).render()
        assert "Do not patch the vendored parser" in text and "Use the stock release instead" in text, role
        assert "step cap" not in text, role
        assert text.index("Do not patch") < text.index("Use the stock release"), role
    assert "Do not patch" not in packs.build(r, "architect", state.reload(b)).render()
    # a resumed session gets layers 4 and up, so a note logged mid-run still reaches it
    assert "Use the stock release" in packs.build(r, "worker", state.reload(b)).render(min_layer=4)
    for i in range(packs.NOTES_MAX + 2):
        b.log({"type": "note", "by": "you", "note": f"note {i}"})
    block = packs.notes_block(state.reload(b))
    assert "older notes left out" in block and f"note {packs.NOTES_MAX + 1}" in block and "Do not patch" not in block


def test_spikes_skip_the_project_tiers():
    from daedalus import scaffold
    r = make_repo()
    path = scaffold.create(r, "spike", "Try a renderer", risk="med")
    sp = state.get(r, Path(path).parent.name.split("-")[0] + "-" + Path(path).parent.name.split("-")[1])
    assert sp.is_spike and state.required_tiers(r, sp) == [] and state.required_tiers(r, sp, "review") == []
    plain = roles.patch_blueprint(r, "Add a flag")
    plain.meta["risk"] = "med"
    assert state.required_tiers(r, plain) == sorted(set(r.config["verify_gates"].get("med", [])) - {"fast"})


def test_resume_prompt_carries_the_open_handoff():
    r = make_repo()
    b = roles.patch_blueprint(r, "Add a flag")
    (b.dir / "worklog.md").write_text("# Worklog\n\n<!-- ## Handoff\ntemplate text -->\n\n## Entry 1\n\n"
                                      "**Done:** parser\n\n## Handoff\n\n- Wire the flag into main, then test it\n",
                                      encoding="utf-8")
    b.log({"type": "call", "by": "worker", "cli": "codex", "model": "m", "exit": 0, "session": "s"})
    b.log({"type": "note", "by": "you", "note": "resuming"})
    p = roles.resume_prompt(r, state.reload(b))
    assert "Wire the flag into main" in p and "template text" not in p and "until the blueprint itself is done" in p
    (b.dir / "worklog.md").write_text("# Worklog\n\n## Entry 1\n\n**Done:** all\n", encoding="utf-8")
    assert roles.open_handoff(state.reload(b)) is None


def test_a_usage_limit_stop_is_not_implemented():
    assert roles.stopped_by_limit("Your usage limit was reached, so I stopped before doing any work.")
    assert roles.stopped_by_limit("Claude AI usage limit reached|1765000000")
    assert roles.stopped_by_limit("You've hit your limit. Resets 5pm.")
    assert not roles.stopped_by_limit("Built the flag parser and its tests; all pass.")
    assert not roles.stopped_by_limit("Done. " + "x" * 400 + " added a rate limit reached guard")
    assert not roles.stopped_by_limit(None)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
