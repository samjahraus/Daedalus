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


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
