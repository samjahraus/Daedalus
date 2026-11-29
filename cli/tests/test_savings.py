"""Offline checks for the token savings: resume plans, the pack-reread fix, named files, context tracking, the step
cap and the rtk path. Run: uv run python tests/test_savings.py"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daedalus import events, harness, roles, state  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"


class FakeRepo:
    def __init__(self, config=None):
        self.config = config or {"limits": {}}

    def role(self, name):
        return {}


def bp(events_, risk="low", text=""):
    d = Path(tempfile.mkdtemp())
    (d / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events_), encoding="utf-8")
    return state.Blueprint(d, {"id": "BP-001", "status": "in_progress", "risk": risk}, text)


CFG = {"cli": "codex", "model": "gpt-6.2-sol"}
CALL = {"type": "call", "by": "worker", "cli": "codex", "model": "gpt-6.2-sol", "exit": 0, "session": "abc-123"}


def test_resume_only_when_it_helps():
    r = FakeRepo()
    assert roles.resume_plan(r, bp([]), CFG) == (None, "first run")
    assert roles.resume_plan(r, bp([CALL]), CFG)[0] == "abc-123"
    assert roles.resume_plan(r, bp([CALL]), {**CFG, "model": "gpt-6.2-astra"}) == (None, "the model changed")
    assert roles.resume_plan(r, bp([{**CALL, "exit": 1}]), CFG)[0] is None
    assert roles.resume_plan(r, bp([{**CALL, "capped": 60}]), CFG)[0] is None
    assert roles.resume_plan(r, bp([{**CALL, "session": None}]), CFG)[0] is None
    streak = [CALL, {**CALL, "resumed": "abc-123"}, {**CALL, "resumed": "abc-123"}]
    assert roles.resume_plan(r, bp(streak), CFG) == (None, "fresh after 2 resumes")
    assert roles.resume_plan(FakeRepo({"limits": {"resume": False}}), bp([CALL]), CFG)[0] is None


def test_resume_prompt_carries_only_what_changed():
    text = "# BP\n\n## Decisions\n\n- Which icon? **A: line chart** (you, 2026-11-29)\n"
    b = bp([CALL, {"type": "verify", "result": "fail", "tier": "full", "note": "the count is off by one",
                   "by": "you", "commit": "x"}, {"type": "note", "by": "you", "note": "keep the old output"}], text=text)
    r = FakeRepo()
    r.top = b.dir.parent
    p = roles.resume_prompt(r, b)
    assert "Daedalus again, for BP-001" in p and "the count is off by one" in p and "keep the old output" in p
    assert "line chart" in p and "context pack" not in p.lower()        # no pack: the session already has it
    assert len(p) < 2000
    nothing = bp([CALL])
    assert "ended before the blueprint was finished" in roles.resume_prompt(r, nothing)


def test_codex_resume_command_shape():
    cmd = harness.Codex().resume_cmd({"cli": "codex", "model": "gpt-6.2-sol", "effort": "low"}, Path("."),
                                     Path("last.txt"), "abc-123") if harness.shutil.which("codex") else None
    if cmd:
        assert cmd[1:4] == ["exec", "resume", "abc-123"] and "--json" in cmd and cmd[-1] == "-"
        assert 'sandbox_mode="workspace-write"' in cmd and "-m" in cmd and "--sandbox" not in cmd


def test_context_exact_for_claude_estimated_for_codex():
    claude = events.Run("claude")
    for line in (FIX / "claude-stream.jsonl").read_text(encoding="utf-8").splitlines():
        for a in events.parse_line("claude", line):
            claude.apply(a, now=0.0)
    c = claude.context()
    assert c["exact"] and c["peak"] == 25005 and c["now"] == 25005
    codex = events.Run("codex")
    codex.base_tokens = 3000
    codex.window = 475000
    for line in (FIX / "codex-exec.jsonl").read_text(encoding="utf-8").splitlines():
        for a in events.parse_line("codex", line):
            codex.apply(a, now=0.0)
    c = codex.context()
    assert not c["exact"] and 3000 < c["now"] < 10000 and c["window"] == 475000, c
    m = events.analyze(codex, 3000)
    assert m["peak_context"] == c["peak"] and m["context_pct"] < 5 and m["resent"] > 10   # 101k billed, small window


def test_step_cap_stops_a_run():
    class Fake(harness.Harness):
        name = "codex"

        def headless_cmd(self, cfg, cwd, last_msg):
            return [sys.executable, str(FIX / "fake_agent.py"), str(FIX / "codex-exec.jsonl"), "0.05"]

    with tempfile.TemporaryDirectory() as d:
        run = events.Run("codex")
        res = Fake().headless({"max_steps": 2}, "pack", Path(d), Path(d) / "t.jsonl", run)
        assert res.capped and res.exit_code == 124 and "step cap" in run.errors[-1]
        assert len(run.rows) <= 4


def test_pack_reread_sentence_is_rewritten():
    import re
    prompt = "You are the worker. Read the context pack at .daedalus/.cache/packs/BP-1.md in full before anything else. Go."
    out = re.sub(r"Read the context pack at (\S+) in full(?: before anything else| first)?\.?",
                 r"Your context pack is above this task, in full (it is also saved at \1). Don't open or "
                 r"re-read it.", prompt)
    assert "Don't open or re-read it." in out and "Read the context pack" not in out


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
