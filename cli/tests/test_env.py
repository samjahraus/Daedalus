"""Offline checks that a broken setup is caught before it burns a run: the agents never get Daedalus's own python,
a run stops early when commands keep failing on missing modules or programs, and the worker refuses to start when
a verify program is missing.
Run: uv run python tests/test_env.py"""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daedalus import events, harness, roles  # noqa: E402
from daedalus.repo import Refused  # noqa: E402

FIX = Path(__file__).parent / "fixtures"


def cmd_lines(outputs):
    """codex exec lines: one failed command per output."""
    lines = []
    for i, out in enumerate(outputs, 1):
        item = {"id": f"item_{i}", "type": "command_execution", "command": f"python step{i}.py",
                "aggregated_output": out, "exit_code": 1, "status": "failed"}
        lines.append(json.dumps({"type": "item.started", "item": {**item, "aggregated_output": "", "exit_code": None,
                                                                   "status": "in_progress"}}))
        lines.append(json.dumps({"type": "item.completed", "item": item}))
    return lines


def run_fake(outputs):
    class Fake(harness.Harness):
        name = "codex"

        def headless_cmd(self, cfg, cwd, last_msg):
            return [sys.executable, str(FIX / "fake_agent.py"), str(script), "0.02"]

    with tempfile.TemporaryDirectory() as d:
        script = Path(d) / "lines.jsonl"
        script.write_text("\n".join(cmd_lines(outputs)) + "\n", encoding="utf-8")
        run = events.Run("codex")
        res = Fake().headless({"max_steps": 60}, "pack", Path(d), Path(d) / "t.jsonl", run)
    return res, run


def test_the_telling_line_is_kept_not_just_the_last():
    out = "Traceback (most recent call last):\n  File \"x.py\", line 1\nModuleNotFoundError: No module named 'numpy'\n" \
          "During handling...\nSystemExit: 1"
    assert "No module named 'numpy'" in events.fail_line(out)
    assert events.fail_line("a\nb\nfinal") == "final"


def test_repeated_missing_modules_stop_the_run_early():
    res, run = run_fake(["ModuleNotFoundError: No module named 'numpy'", "x\nNo module named 'PIL'\ny",
                         "'magick' is not recognized as an internal or external command", "never reached"] + ["ok"] * 20)
    assert res.capped and res.capped_by == "setup" and "environment is broken" in run.errors[-1], run.errors
    assert len(run.rows) < 8


def test_ordinary_failures_dont_stop_it():
    res, run = run_fake(["AssertionError: expected 3", "error C2065: undeclared identifier", "1 test failed"])
    assert not res.capped


def test_daedalus_own_python_stops_at_once():
    real = events.own_install
    events.own_install = harness._own_install = lambda: r"c:\tools\daedalus\.venv"
    try:
        res, run = run_fake([r"C:\tools\daedalus\.venv\Scripts\python.exe: No module named pip", "ok", "ok"])
    finally:
        events.own_install = harness._own_install = real
    assert res.capped_by == "setup" and len(run.rows) == 1


def test_agents_never_get_daedalus_own_virtualenv():
    real = dict(os.environ)
    venv = str(Path(tempfile.gettempdir()) / "some-daedalus-venv")
    os.environ["VIRTUAL_ENV"] = venv
    os.environ["PATH"] = os.path.join(venv, "Scripts") + os.pathsep + real.get("PATH", "")
    try:
        env = harness.project_env({"X": "1"})
        assert "VIRTUAL_ENV" not in env and env["X"] == "1"
        assert not any(p.lower().startswith(venv.lower()) for p in env["PATH"].split(os.pathsep))
    finally:
        os.environ.clear()
        os.environ.update(real)


def test_worker_refuses_when_a_verify_program_is_missing():
    from daedalus import doctor
    real = doctor._verify_programs
    doctor._verify_programs = lambda repo: [doctor.Check("verify: build", "fail", "C:/gone/Build.bat")]
    try:
        roles.setup_check(None)
        raise AssertionError("should have refused")
    except Refused as e:
        assert "C:/gone/Build.bat" in str(e) and "doctor" in str(e)
    finally:
        doctor._verify_programs = real


def test_slow_tiers_wait_until_the_review_accepts():
    from daedalus import state

    class B:
        risk, tags = "high", ["visual"]

        def lst(self, k):
            return []

    class R:
        config = {"verify_gates": {"high": ["fast", "full", "package", "visual"]}, "human_tiers": ["visual"],
                  "final_tiers": ["package"], "flow": "blueprint"}      # per-blueprint gates

        def project_commands(self):
            return {"verify": {}}

    assert state.required_tiers(R(), B(), "review") == ["full"]          # every verify round: just these
    assert state.required_tiers(R(), B(), "final") == ["package"]        # once, after the reviewer accepts
    assert state.required_tiers(R(), B(), "merge") == ["visual"]         # yours
    R.config["final_tiers"] = []
    assert state.required_tiers(R(), B(), "review") == ["full", "package"]   # opt out: back before review
    R.config["on_demand_tiers"] = ["package"]
    B.lst = lambda self, k: ["package"] if k == "verify" else []
    assert "package" not in state.required_tiers(R(), B())                   # only when you ask, even if listed


def test_a_blueprint_never_runs_a_release_check():
    from test_lean import make_repo
    from daedalus import cli
    r = make_repo()
    b = roles.patch_blueprint(r, "Anything")
    r.config["on_demand_tiers"] = ["package"]
    ran = []
    real = (cli.verify.verify_blueprint, cli.Repo.find)
    cli.verify.verify_blueprint = lambda repo, i, tiers, ask=None, out=None: ran.append(tiers)
    cli.Repo.find = staticmethod(lambda *a, **k: r)
    try:
        cli.run(cli.Ctx(r, False), ["verify", b.id, "package", "full"], ask=input)
    finally:
        cli.verify.verify_blueprint, cli.Repo.find = real[0], staticmethod(real[1])
    assert ran == [["full"]], ran                                   # package skipped, the rest still runs
    assert "package" in roles.deferred_note(r) and "deferred" in roles.deferred_note(r)


def test_a_usage_limit_says_so_not_a_missing_worklog():
    from test_lean import make_repo
    from daedalus import events, harness, state
    r = make_repo()
    b = roles.patch_blueprint(r, "Anything")
    state.transition(r, b.id, "approved", "you") if b.status == "draft" else None

    def fake_call(repo, role, cfg, prompt, pack_path, interactive, bp, dry_run, out=print):
        run = events.Run("codex")
        run.errors.append("You've hit your usage limit. Try again at Dec 2nd, 2026 1:08 AM.")
        return harness.RunResult(1, 20.0, run=run)
    real = (roles._call, roles.setup_check)
    roles._call, roles.setup_check = fake_call, lambda repo: None
    try:
        msg = roles.work(r, b.id, out=lambda *a: None)
    finally:
        roles._call, roles.setup_check = real
    assert "couldn't run" in msg and "usage limit" in msg and "worklog" not in msg, msg


def test_a_quiet_step_says_its_still_running():
    import io
    import time
    from rich.console import Console
    from daedalus import ui
    buf = io.StringIO()
    v = ui.VerifyView("package", [("strict_package", "verify_package.ps1")], con=Console(file=buf, width=100))
    v.HEARTBEAT_S, v.QUIET_S = 1, 0
    with v:
        v.start(0)
        time.sleep(2.6)
        v.end(0, 0)
    assert "still running" in buf.getvalue() and "no output for" in buf.getvalue(), buf.getvalue()


def test_a_worklog_line_in_the_windows_codepage_is_resaved_as_utf8():
    """PowerShell's Add-Content writes the ANSI codepage: a '·' became byte 0xB7 and every later read crashed."""
    from daedalus.roles import fix_encoding
    d = Path(tempfile.mkdtemp())
    log = d / "worklog.md"
    log.write_bytes("# Worklog\nfast passed · full pending\n".encode("utf-8")
                    + "## Blocked\nscan · five paths\n".encode("cp1252"))
    assert fix_encoding(d) == ["worklog.md"]
    text = log.read_text(encoding="utf-8")
    assert "fast passed · full pending" in text and "scan · five paths" in text
    assert fix_encoding(d) == []      # already UTF-8: left alone


def test_a_search_whose_output_names_the_install_is_not_a_setup_failure():
    own = r"c:\tools\daedalus\.venv"
    searched = events.Row("1", "run", "rg -n tradeoff .daedalus/.cache", status="fail",
                          extra=r"runs\x.jsonl: C:\Tools\Daedalus\.venv\Scripts\python.exe")
    ran = events.Row("2", "run", r"C:\Tools\Daedalus\.venv\Scripts\python.exe -m pytest", status="fail")
    assert harness.setup_failure(searched, own) == ""
    assert harness.setup_failure(ran, own) == "own"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")

