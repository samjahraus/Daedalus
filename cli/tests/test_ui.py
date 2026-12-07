"""Offline checks for the event model and the views. Run: uv run python tests/test_ui.py"""
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rich.console import Console  # noqa: E402

from daedalus import events, ui  # noqa: E402
from daedalus.verify import Finding  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"
TOP = Path(r"C:\Work\demo")


def load(name: str, harness: str, scope=None) -> events.Run:
    run = events.Run(harness, "worker", TOP, scope)
    for line in (FIX / name).read_text(encoding="utf-8").splitlines():
        for act in events.parse_line(harness, line):
            run.apply(act, now=0.0)
    return run


def render(obj, width=110) -> str:
    con = Console(file=io.StringIO(), width=width, force_terminal=False, color_system=None, legacy_windows=False)
    con.print(obj)
    return con.file.getvalue()


def test_unwrap_command():
    assert events.unwrap_command("\"C:\\\\WINDOWS\\\\System32\\\\WindowsPowerShell\\\\v1.0\\\\powershell.exe\" "
                                 "-Command 'Get-Content -LiteralPath note2.txt'") == "Get-Content -LiteralPath note2.txt"
    assert events.unwrap_command("powershell.exe -Command 'echo ''hi'''") == "echo 'hi'"
    assert events.unwrap_command("bash -lc 'ls -la'") == "ls -la"
    assert events.unwrap_command("git status") == "git status"


def test_codex_real_stream():
    run = load("codex-exec.jsonl", "codex")
    verbs = [(r.verb, r.status) for r in run.rows]
    assert verbs == [("run", "fail"), ("run", "ok"), ("write", "ok"), ("run", "ok")], verbs
    assert run.rows[0].target.startswith("rtk proxy")
    assert "exit 1" in run.rows[0].extra
    assert run.rows[2].target == "note2.txt"          # made relative to the repo
    assert run.said == "done"
    u = run.usage()
    assert u["in"] == 101209 and u["out"] == 136 and u["cached"] == 95616, u
    assert run.files() == {"note2.txt": "write"}
    run.close(0)
    assert run.ok is True


def test_claude_stream():
    run = load("claude-stream.jsonl", "claude", scope=lambda p: "" if p.startswith("Source/") else "outside scope")
    assert run.model == "claude-opus-5-5"
    verbs = [(r.verb, r.target, r.status) for r in run.rows]
    assert verbs == [("read", "Source/Passes.cpp", "ok"), ("edit", "Source/Passes.cpp", "ok"),
                     ("edit", "Other/Elsewhere.cpp", "ok"),
                     ("run", "Build.bat SSDM_DevEditor Win64 Development", "fail")], verbs
    edit = run.rows[1]
    assert (edit.added, edit.removed) == (4, 2)
    assert run.rows[1].flag == "" and run.rows[2].flag == "outside scope"
    assert "Exit code 6" in run.rows[3].extra
    assert [x["done"] for x in run.todo] == [True, False, False]
    assert run.finished and run.ok and abs(run.cost - 0.4213) < 1e-9 and run.turns == 6
    u = run.usage()
    assert u["out"] == 420 and u["cached"] == 140000 and u["in"] == 143037, u
    assert u["context"] == 25005


def test_claude_usage_while_streaming_counts_each_message_once():
    run = events.Run("claude")
    lines = (FIX / "claude-stream.jsonl").read_text(encoding="utf-8").splitlines()[:4]   # m1 seen twice
    for line in lines:
        for a in events.parse_line("claude", line):
            run.apply(a)
    assert run.usage()["out"] == 90, run.usage()


def test_claude_auth_failure_is_an_error():
    line = ('{"type":"result","subtype":"success","is_error":true,"result":"Failed to authenticate: OAuth session '
            'expired","total_cost_usd":0,"usage":{"input_tokens":0,"output_tokens":0}}')
    run = events.Run("claude")
    for a in events.parse_line("claude", line):
        run.apply(a)
    assert run.ok is False and "authenticate" in run.errors[0]


def test_run_panel_and_card_render():
    run = load("claude-stream.jsonl", "claude", scope=lambda p: "" if p.startswith("Source/") else "outside scope")
    text = render(ui.RunView(run, "BP-001  Stages 1-4", "worker · claude · opus · high", "in_progress").__rich__())
    for want in ("BP-001", "working", "Source/Passes.cpp", "+4", "outside scope", "plan 1/3", "Rebuild", "$0.42",
                 "fixed and wrote the worklog"):
        assert want in text, (want, text)
    card = render(ui.summary_card("BP-001", "BP-001: implemented", True, run,
                                  [("Source/Passes.cpp", "edit", 4, 2, ""),
                                   ("Other/Elsewhere.cpp", "edit", 1, 1, "outside scope (types)")],
                                  "", "/verify BP-001 full", ["replay: daedalus replay BP-001"]))
    for want in ("implemented", "Other/Elsewhere.cpp", "outside scope (types)", "next  /verify BP-001 full",
                 "1 failed"):
        assert want in card, (want, card)


def test_many_rows_collapse():
    run = events.Run("codex")
    for i in range(30):
        run.apply(events.Act("step", key=str(i), verb="read", target=f"f{i}.cpp"))
        run.apply(events.Act("step_done", key=str(i), ok=True))
    text = render(ui.RunView(run, "t", "w", max_rows=12).__rich__())
    assert "18 earlier steps" in text and "f29.cpp" in text and "f5.cpp" not in text


def test_stage_strip_and_gates():
    assert "implemented" in ui.stage_strip("implemented").plain
    assert ui.stage_strip("in_review", compact=True).plain == "●●●●◉··"
    assert ui.stage_strip("escalated", compact=True).plain == "·······"
    g = ui.gate_text(["fast", "full", "visual"],
                     {"fast": {"result": "pass", "commit": "abc"}, "full": {"result": "pass", "commit": "old"}},
                     "abc").plain
    assert g == "fast ✓  full ↻  visual ·", g


def test_board_renders():
    sections = [("NEEDS YOU", [{"mark": "*", "id": "BP-001", "title": "Stages 1-4 pass bodies", "status": "implemented",
                                "risk": "high", "hint": "/verify BP-001 visual",
                                "strip": ui.stage_strip("implemented", True),
                                "gates": ui.gate_text(["fast"], {}, None), "spend": ui.spend_text([])}]),
                ("IN FLIGHT", [])]
    text = render(ui.board(sections, "C:/Kalopsia/SSDM   1 open blueprint"))
    assert "NEEDS YOU  1" in text and "→ /verify BP-001 visual" in text and "IN FLIGHT" not in text


def test_verify_view_render():
    quiet = Console(file=io.StringIO(), legacy_windows=False)
    v = ui.VerifyView("full", [("build", "Build.bat"), ("drift", "check_drift.ps1"), ("shader_compile", "x")], quiet)
    v.start(0)
    v.line(0, "Compiling SSDMPasses.cpp", [Finding("error", "SSDMPasses.cpp", "181", "C2065: 'Foo'")])
    v.end(0, 6)
    text = render(v.__rich__())
    assert "build" in text and "exit 6" in text and "1 errors" in text and "SSDMPasses.cpp:181" in text


def test_harness_streams_to_transcript_and_run(tmp=None):
    import tempfile
    from daedalus import harness

    class Fake(harness.Harness):
        name = "codex"

        def headless_cmd(self, cfg, cwd, last_msg):
            return [sys.executable, str(FIX / "fake_agent.py"), str(FIX / "codex-exec.jsonl")]

    with tempfile.TemporaryDirectory() as d:
        transcript = Path(d) / "BP-001-worker-x.jsonl"
        seen = []
        run = events.Run("codex", "worker", TOP)
        res = Fake().headless({}, "the pack", Path(d), transcript, run, on_act=seen.append)
        assert res.exit_code == 0 and not res.interrupted
        assert len(transcript.read_text(encoding="utf-8").splitlines()) == 13
        assert [r.verb for r in run.rows] == ["run", "run", "write", "run"]
        assert res.usage == {"in": 101209, "out": 136, "cached": 95616}
        assert res.last_message == "done" and any(a.kind == "say" for a in seen)


def test_analyze_codex():
    run = load("codex-exec.jsonl", "codex", )
    m = events.analyze(run, pack_tokens=2300)
    assert m["steps"] == 4 and m["orientation"] == 2 and m["edited"], m     # two commands before the write
    assert m["commands"] == 3 and m["failed_commands"] == 1
    assert m["tool_out_tokens"] > 0 and m["biggest"][0]["step"].startswith("run rtk"), m["biggest"]
    assert m["cache_pct"] == 94 and m["pack_tokens"] == 2300


def test_analyze_claude_with_raw_build_flag():
    run = events.Run("claude", "worker", TOP, None,
                     lambda c: "raw build (build.bat): use daedalus verify" if "build.bat" in c.lower() else "")
    for line in (FIX / "claude-stream.jsonl").read_text(encoding="utf-8").splitlines():
        for act in events.parse_line("claude", line):
            run.apply(act, now=0.0)
    m = events.analyze(run)
    assert m["orientation"] == 1 and m["raw_builds"] == 1 and m["turns"] == 6, m
    line = ui.metrics_line(m).plain
    assert "1 step before the first edit" in line and "1 raw build" in line, line
    text = render(ui.RunView(run, "t", "w").__rich__(), width=140)
    assert "raw build (build.bat)" in text


def test_metrics_views_render():
    calls = [{"type": "call", "by": "worker", "cli": "codex", "ts": "2026-11-28T18:31:00", "duration_s": 12,
              "tokens": {"in": 184200, "out": 3120, "cached": 171000},
              "metrics": {"steps": 9, "orientation": 14, "edited": True, "tool_out_tokens": 5200, "failed_commands": 3,
                          "raw_builds": 2, "tokens_in": 184200, "tokens_out": 3120, "cache_pct": 93,
                          "biggest": [{"step": "run Build.bat SSDM_DevEditor", "tokens": 4100}]}}]
    import daedalus.cli as cli
    ins = cli._insights("BP-001", calls)
    assert any("14 steps" in i for i in ins) and any("ran the build itself 2" in i for i in ins)
    assert any("3 failed commands" in i for i in ins)
    text = render(ui.metrics_detail("BP-001", "Stages", calls, ins), width=140)
    assert "Build.bat SSDM_DevEditor" in text and "93%" in text and "worth a look" in text
    rows = [{"id": "BP-001", "status": "implemented", "calls": 1, "in": 184200, "out": 3120, "cost": 0,
             "cache_pct": 93, "orientation": 14, "tool_out": 5200, "failed": 3, "raw": 2, "verify_fails": 1,
             "reviews": 0}]
    text = render(ui.metrics_overview(rows, ins, {"calls": 1, "in": 184200, "out": 3120, "cache_pct": 93}), width=140)
    assert "184.2k" in text and "orient" in text and "1 agent calls" in text



def test_plain_progress_never_parses_markup():
    import io
    from rich.console import Console
    buf = io.StringIO()
    ui.plain(Console(file=buf, width=200), r"regex [/\] and [bold] stay literal")
    assert r"[/\]" in buf.getvalue() and "[bold]" in buf.getvalue(), buf.getvalue()

if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
