"""Harness adapters (D-15): one interface, one adapter per agent CLI.

Headless calls get the pack on stdin (Windows caps a command line at ~32k chars). Interactive calls get a
short prompt that points at the pack file, and take over the terminal until the session ends.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import events, proxy
from .repo import Refused


@dataclass
class RunResult:
    exit_code: int
    duration_s: float
    usage: dict = field(default_factory=dict)      # in / out / cached
    cost_usd: float | None = None
    transcript: Path | None = None
    last_message: str = ""
    interrupted: bool = False
    capped: bool = False          # stopped at the role's step cap or context cap
    capped_by: str = ""           # "steps" or "context"
    resumed: bool = False         # continued an earlier session instead of starting fresh
    run: events.Run | None = None
    metrics: dict | None = None


def _exe(name: str, cfg: dict | None = None) -> str:
    """The harness executable: the role's `bin:` when set (an exact path, never a PATH search), else PATH."""
    pinned = (cfg or {}).get("bin")
    if pinned:
        if not Path(str(pinned)).is_file():
            raise Refused(f"this role's bin '{pinned}' doesn't exist")
        return str(pinned)
    path = shutil.which(name)
    if not path:
        raise Refused(f"'{name}' isn't on PATH. Install it, set this role's bin, or change its cli in config.yaml.")
    return path


def _find_usage(obj) -> dict:
    """Sum token usage from any nested dicts that carry it (both CLIs' JSON shapes vary by version)."""
    total = {"in": 0, "out": 0, "cached": 0}
    found = False

    def walk(o):
        nonlocal found
        if isinstance(o, dict):
            keys = o.keys()
            if "input_tokens" in keys or "output_tokens" in keys:
                found = True
                total["in"] += int(o.get("input_tokens") or 0)
                total["out"] += int(o.get("output_tokens") or 0)
                total["cached"] += int(o.get("cache_read_input_tokens") or o.get("cached_input_tokens") or 0)
                return
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(obj)
    return total if found else {}


def _stream(proc: subprocess.Popen, stdin_text: str | None, transcript: Path, on_line) -> tuple[str, bool]:
    """Feed stdin, write every stdout line to the transcript as it arrives (so /watch can tail it) and hand it to
    on_line. Returns (stderr, interrupted). Ctrl-C stops the agent instead of leaving it running."""
    err_chunks: list[str] = []

    def pump_err():
        for line in iter(proc.stderr.readline, ""):
            err_chunks.append(line)
        proc.stderr.close()

    def feed():
        try:
            if stdin_text is not None and proc.stdin:
                proc.stdin.write(stdin_text)
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    threads = [threading.Thread(target=pump_err, daemon=True), threading.Thread(target=feed, daemon=True)]
    for t in threads:
        t.start()
    interrupted = False
    with transcript.open("w", encoding="utf-8") as fh:
        try:
            for line in iter(proc.stdout.readline, ""):
                fh.write(line)
                fh.flush()
                on_line(line)
            proc.wait()
        except KeyboardInterrupt:
            interrupted = True
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    for t in threads:
        t.join(timeout=5)
    err = "".join(err_chunks)
    if err.strip():
        transcript.with_suffix(".err.txt").write_text(err, encoding="utf-8")
    return err, interrupted


def rtk_dir() -> Path | None:
    """Headroom installs rtk in ~/.headroom/bin without putting it on PATH; agents told to use rtk then fail."""
    if shutil.which("rtk"):
        return None
    d = Path.home() / ".headroom" / "bin"
    return d if (d / ("rtk.exe" if os.name == "nt" else "rtk")).is_file() else None


def _clean_path() -> str:
    """PATH without Daedalus's own virtualenv: run through `uv run` (or an activated venv), the agents would
    otherwise get Daedalus's python, which has none of the project's packages and no pip."""
    import sys
    venvs = [v.lower().rstrip("\\/") for v in (os.environ.get("VIRTUAL_ENV"),
                                               sys.prefix if sys.prefix != sys.base_prefix else None) if v]
    parts = [p for p in os.environ.get("PATH", "").split(os.pathsep)
             if not any(p.lower().startswith(v) for v in venvs)]
    return os.pathsep.join(parts)


def project_env(extra: dict | None = None) -> dict:
    """The environment the project's own tools see (agents and verify commands): the human's, minus Daedalus's
    virtualenv."""
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "VIRTUAL_ENV_PROMPT", "UV_RUN_RECURSION_DEPTH")}
    env["PATH"] = _clean_path()
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")   # no __pycache__ litter showing up as out-of-scope changes
    env.update(extra or {})
    return env


def _child_env(extra: dict | None):
    env = project_env()
    rd = rtk_dir()
    if rd:
        env["PATH"] = str(rd) + os.pathsep + env["PATH"]
    shim = _self_shim()
    if shim:
        env["PATH"] = str(shim) + os.pathsep + env["PATH"]
    env.update(extra or {})
    return env


def _self_shim() -> Path | None:
    """A folder holding a `daedalus` launcher for the very Daedalus that's running, put first on the agents' PATH:
    when the worker calls `daedalus verify`, it gets the same version and install, never a stale or broken one that
    happens to be on PATH. Only Daedalus's own command goes in, not its python."""
    import hashlib
    import sys
    import tempfile
    exe = sys.executable
    d = Path(tempfile.gettempdir()) / "daedalus-self" / hashlib.sha1(exe.encode()).hexdigest()[:10]
    # On Windows both: cmd and PowerShell find `daedalus.cmd` through PATHEXT, but Git Bash ignores PATHEXT and
    # would fall through to whatever `daedalus` comes later on PATH (a stale tool install), so an extension-less
    # shell launcher sits beside it.
    posix_exe = exe.replace("\\", "/")
    files = [(d / "daedalus", f'#!/bin/sh\nexec "{posix_exe}" -m daedalus "$@"\n')]
    if os.name == "nt":
        files.append((d / "daedalus.cmd", f'@"{exe}" -m daedalus %*\r\n'))
    try:
        d.mkdir(parents=True, exist_ok=True)
        for f, body in files:
            if not f.is_file() or f.read_text(encoding="utf-8") != body:
                f.write_text(body, encoding="utf-8", newline="")
                if os.name != "nt":
                    f.chmod(0o755)
        return d
    except OSError:
        return None


_own_install = events.own_install


def agent_python_problems() -> list[str]:
    """A python on the agents' PATH that resolves into Daedalus's own install: it has none of the project's
    packages and no pip, so every script the worker runs fails."""
    path, own = project_env()["PATH"], _own_install()
    out = []
    for exe in ("python", "py", "python3"):
        found = shutil.which(exe, path=path)
        if found and own and str(Path(found).resolve()).lower().startswith(own):
            out.append(f"`{exe}` on the agents' PATH is Daedalus's own python ({found})")
    out += _agent_daedalus_problems(_child_env(None)["PATH"])
    return out


def _agent_daedalus_problems(path: str) -> list[str]:
    """The `daedalus` the agents call (`daedalus verify` from inside a run) has to start; a broken install fails
    every verify the worker tries. One quick --version call."""
    exe = shutil.which("daedalus", path=path)
    if not exe:
        return []
    try:
        p = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=30, env=_child_env(None),
                           encoding="utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired) as e:
        return [f"`daedalus` on the agents' PATH doesn't start ({e})"]
    if p.returncode != 0:
        why = events.fail_line(p.stderr or p.stdout, 160)
        return [f"`daedalus` on the agents' PATH ({exe}) doesn't start: {why}. Reinstall it from your own terminal: "
                f"uv tool install --editable --force <Daedalus>/cli"]
    return []

SETUP_FAIL_RE = events.SETUP_FAIL_RE
SETUP_FAIL_LIMIT = 3
SEARCH_CMD_RE = re.compile(r"(?:^|[\s'\"(|;&])(?:rg|grep|findstr|select-string|git\s+(?:log|grep|show))(?:\.exe)?\s", re.I)


def setup_failure(row, own: str) -> str:
    """'own' when a failed command ran Daedalus's own install (always a setup bug), 'setup' when its output says a
    module or program is missing, '' otherwise."""
    if row.verb != "run" or row.status != "fail":
        return ""
    text = f"{row.target} {row.extra}"
    # a search over Daedalus's run logs prints the install path harmlessly: only the command counts there
    where = row.target if SEARCH_CMD_RE.search(row.target) else text
    if own and own in where.lower().replace("/", "\\"):
        return "own"
    return "setup" if SETUP_FAIL_RE.search(text) else ""


def _popen(cmd: list[str], cwd: Path, env: dict | None = None) -> subprocess.Popen:
    return subprocess.Popen(cmd, cwd=cwd, env=_child_env(env), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace", bufsize=1)


class Harness:
    name = "base"

    def headless(self, cfg: dict, stdin_text: str, cwd: Path, transcript: Path, run: events.Run,
                 on_act=None) -> RunResult:
        """Run without a terminal. Every normalized act goes into `run`, then to on_act (the live view)."""
        resume = cfg.get("_resume")
        cmd = (self.resume_cmd(cfg, cwd, transcript.with_suffix(".last.txt"), resume) if resume
               else self.headless_cmd(cfg, cwd, transcript.with_suffix(".last.txt")))
        start = time.time()
        proc = _popen(cmd, cwd, self.child_env(cfg))
        cap = int(cfg.get("max_steps") or 0)
        ctx_cap = int(cfg.get("max_context") or 0)
        capped: list[str] = []
        own, judged, setup = _own_install(), set(), []

        def on_line(line: str):
            for act in events.parse_line(self.name, line):
                run.apply(act)
                if on_act:
                    on_act(act)
            if capped:
                return
            for r in list(run.rows):
                if r.key in judged or r.status == "run":
                    continue
                judged.add(r.key)
                kind = setup_failure(r, own)
                if kind:
                    setup.append(f"{r.target[:120]}: {r.extra[:200]}".strip())
                if kind == "own" or len(setup) >= SETUP_FAIL_LIMIT:
                    # the toolchain is broken, not the code: every further step would fail the same way
                    capped.append("setup")
                    run.errors.append("stopped: the environment is broken, not the work\n  " + "\n  ".join(setup))
                    proc.terminate()
                    return
            if cap and len(run.rows) > cap:
                capped.append("steps")    # going in circles costs a full context per step: stop and ask instead
                run.errors.append(f"stopped at the step cap ({cap} steps)")
                proc.terminate()
            elif ctx_cap and run.rows and run.context()["now"] > ctx_cap:
                # every later turn would re-send all of it, and the CLI's own compaction is costly and lossy:
                # stop here, and the next run starts fresh with a short handover
                capped.append("context")
                run.errors.append(f"stopped at the context cap (~{ctx_cap // 1000}k tokens)")
                proc.terminate()

        err, interrupted = _stream(proc, stdin_text, transcript, on_line)
        code = 130 if interrupted else (124 if capped else proc.returncode)
        if code != 0 and not run.errors and err.strip():
            run.errors.append(events.last_line(err, 300))
        run.close(code)
        res = RunResult(code, time.time() - start, transcript=transcript, interrupted=interrupted, run=run,
                        capped=bool(capped), capped_by=capped[0] if capped else "", resumed=bool(resume))
        u = run.usage()
        if u:
            res.usage = {"in": u["in"], "out": u["out"], "cached": u["cached"]}
        res.cost_usd = run.cost
        res.last_message = (run.result_text or run.said)[:4000]
        if run.ok is False and res.exit_code == 0:
            res.exit_code = 1
        return res

    def interactive(self, cfg: dict, prompt: str, cwd: Path) -> RunResult:
        raise NotImplementedError

    def child_env(self, cfg: dict) -> dict:
        """Environment additions for the agent's process only (proxy routing)."""
        return {}

    def headless_cmd(self, cfg: dict, cwd: Path, last_msg: Path) -> list[str]:
        raise NotImplementedError

    def resume_cmd(self, cfg: dict, cwd: Path, last_msg: Path, session: str) -> list[str]:
        """Continue an earlier session (same model) with a short follow-up on stdin."""
        raise NotImplementedError

    def interactive_cmd(self, cfg: dict, prompt: str, cwd: Path) -> list[str]:
        raise NotImplementedError

    def _interactive(self, cmd: list[str], cwd: Path, cfg: dict | None = None) -> RunResult:
        start = time.time()
        code = subprocess.call(cmd, cwd=cwd, env=_child_env(self.child_env(cfg or {})))
        return RunResult(code, time.time() - start)


LEAN_TOOLS = ["Read", "Edit", "Write", "Glob", "Grep", "Bash"]

# Auto mode by default: Claude's classifier approves safe actions and refuses risky ones, and Codex routes
# sandbox escalations to its automatic reviewer, so a headless run neither stalls on a prompt nobody can answer
# nor gets a blanket bypass. `permission_mode:` / `auto_review: false` on a role changes it.
PERMISSION_MODE = "auto"

# Codex features that add tools a Daedalus worker never uses (each tool's schema is sent every turn)
CODEX_LEAN_FEATURES = ["plugins", "apps", "browser_use", "computer_use", "image_generation"]


def codex_mcp_servers() -> list[str]:
    """MCP servers in the user's Codex config.toml (plugin servers go with the plugins feature)."""
    import tomllib
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        data = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return sorted(k for k in (data.get("mcp_servers") or {}) if re.fullmatch(r"[A-Za-z0-9_-]+", k))


def claude_mcp_servers(cwd: Path) -> dict[str, dict]:
    """MCP server definitions Claude has for this folder: ~/.claude.json (global, then this project's), then the
    repo's .mcp.json. claude.ai connectors aren't in any of these and can't be kept."""
    found: dict[str, dict] = {}
    try:
        d = json.loads((Path.home() / ".claude.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    found.update(d.get("mcpServers") or {})
    projects = d.get("projects") or {}
    for key in (str(cwd), str(cwd).replace("\\", "/")):
        found.update((projects.get(key) or {}).get("mcpServers") or {})
    try:
        found.update(json.loads((cwd / ".mcp.json").read_text(encoding="utf-8")).get("mcpServers") or {})
    except (OSError, ValueError):
        pass
    return found


class ClaudeCode(Harness):
    name = "claude"

    def child_env(self, cfg):
        return proxy.claude_env(cfg["_arm"]) if cfg.get("_arm") else {}

    def _common(self, cfg: dict) -> list[str]:
        args = []
        if cfg.get("model"):
            args += ["--model", str(cfg["model"])]
        if cfg.get("effort"):
            args += ["--effort", str(cfg["effort"])]
        return args

    def headless_cmd(self, cfg, cwd, last_msg):
        lean, allow = self._lean(cfg, Path(cwd), Path(last_msg).parent)
        cmd = [_exe("claude", cfg), "-p", "--output-format", "stream-json", "--verbose", *self._common(cfg),
               "--permission-mode", str(cfg.get("permission_mode", PERMISSION_MODE)), *lean]
        # headless can't ask, so name what it may run (file tools, kept MCP servers)
        allowed = [str(t) for t in cfg.get("allowed_tools") or []] + allow
        if allowed:
            cmd += ["--allowedTools", *allowed]
        return cmd

    def resume_cmd(self, cfg, cwd, last_msg, session):
        cmd = self.headless_cmd(cfg, cwd, last_msg)
        return cmd[:2] + ["--resume", str(session)] + cmd[2:]

    @staticmethod
    def _lean(cfg, cwd: Path, run_dir: Path) -> tuple[list[str], list[str]]:
        """(flags, tools to pre-approve). A lean session: no MCP servers, skills or slash commands, only the tools the role uses. The user's
        own setup (every MCP tool's schema, every skill's description) is otherwise sent on every turn: about
        37k tokens a turn measured on a reviewer run, against an 8k pack. Per-machine sections (cwd, git
        status) move out of the system prompt so it is the same across calls and stays cached."""
        if cfg.get("lean", True) is False:
            return [], []
        keep = cfg.get("_keep") or {}
        tools = list(dict.fromkeys([str(t) for t in cfg.get("tools") or LEAN_TOOLS]
                                   + [str(t) for t in keep.get("tools") or []]))
        args = ["--strict-mcp-config", "--exclude-dynamic-system-prompt-sections"]
        if not keep.get("skills"):
            args.append("--disable-slash-commands")
        servers = claude_mcp_servers(cwd)
        kept = {n: servers[n] for n in keep.get("mcp") or [] if n in servers}
        allow = []
        if kept:   # the project's `lean.keep.mcp`: only these servers, from a config Daedalus writes
            run_dir.mkdir(parents=True, exist_ok=True)
            path = run_dir / ("lean-mcp-" + "-".join(sorted(kept)) + ".json")
            path.write_text(json.dumps({"mcpServers": kept}, sort_keys=True, indent=1), encoding="utf-8")
            args += ["--mcp-config", str(path)]
            allow = [f"mcp__{n}" for n in sorted(kept)]
        return args + ["--tools", ",".join(tools)], allow

    def interactive_cmd(self, cfg, prompt, cwd):
        return [_exe("claude", cfg), *self._common(cfg), "--permission-mode",
                str(cfg.get("permission_mode", PERMISSION_MODE)), prompt]


    def interactive(self, cfg, prompt, cwd):
        return self._interactive(self.interactive_cmd(cfg, prompt, cwd), cwd, cfg)


class Codex(Harness):
    name = "codex"

    def _common(self, cfg: dict) -> list[str]:
        args = []
        if cfg.get("model"):
            args += ["-m", str(cfg["model"])]
        if cfg.get("effort"):
            args += ["-c", f'model_reasoning_effort="{cfg["effort"]}"']
        if cfg.get("_arm"):
            args += proxy.codex_args(cfg["_arm"])
        if cfg.get("auto_review", True) is not False:
            # what `--approve-for-me` does, as config so `exec resume` (which lacks the flag) gets it too
            args += ["-c", 'approval_policy="on-request"', "-c", 'approvals_reviewer="auto_review"']
        return args

    def _roots(self, cfg) -> list[str]:
        if str(cfg.get("sandbox", "workspace-write")) != "workspace-write":
            return []
        # tests create temp files (tempfile, pytest's tmp_path); the sandbox blocks the system temp dir otherwise
        roots = sorted({os.environ[k] for k in ("TEMP", "TMP", "TMPDIR") if os.environ.get(k)}
                       | {str(r) for r in cfg.get("writable_roots") or []})
        if not roots:
            return []
        toml = "[" + ", ".join("'" + r.replace("'", "") + "'" for r in roots) + "]"
        return ["-c", f"sandbox_workspace_write.writable_roots={toml}"]

    @staticmethod
    def _lean(cfg) -> list[str]:
        """No MCP servers or plugin tools in a worker run (Daedalus sends what it needs in the pack)."""
        if cfg.get("lean", True) is False:
            return []
        keep = cfg.get("_keep") or {}
        keep_mcp, keep_features = set(keep.get("mcp") or []), set(keep.get("codex_features") or [])
        args = []
        for f in CODEX_LEAN_FEATURES:
            if f not in keep_features:
                args += ["-c", f"features.{f}=false"]
        for name in codex_mcp_servers():
            if name not in keep_mcp:
                args += ["-c", f"mcp_servers.{name}.enabled=false"]
        return args

    def headless_cmd(self, cfg, cwd, last_msg):
        sandbox = str(cfg.get("sandbox", "workspace-write"))
        return [_exe("codex", cfg), "exec", "--json", "-C", str(cwd), "--sandbox", sandbox, *self._roots(cfg),
                "-o", str(last_msg), *self._common(cfg), *self._lean(cfg), "-"]

    def resume_cmd(self, cfg, cwd, last_msg, session):
        # `exec resume` takes no --sandbox or -C: the sandbox goes in as config, the session keeps its folder
        sandbox = str(cfg.get("sandbox", "workspace-write"))
        return [_exe("codex", cfg), "exec", "resume", str(session), "--json", "-c", f'sandbox_mode="{sandbox}"',
                *self._roots(cfg), "-o", str(last_msg), *self._common(cfg), *self._lean(cfg), "-"]

    def interactive_cmd(self, cfg, prompt, cwd):
        return [_exe("codex", cfg), "-C", str(cwd), *self._common(cfg), prompt]


    def interactive(self, cfg, prompt, cwd):
        return self._interactive(self.interactive_cmd(cfg, prompt, cwd), cwd, cfg)


class Manual(Harness):
    """Any other harness: print what to run and wait for the human to say it's done."""
    name = "manual"

    def headless(self, cfg, stdin_text, cwd, transcript, run, on_act=None):
        pack_note = transcript.with_suffix(".prompt.md")
        pack_note.write_text(stdin_text, encoding="utf-8")
        res = self.interactive(cfg, f"Give your agent the prompt in {pack_note}", cwd)
        run.close(res.exit_code)
        res.run = run
        return res

    def interactive(self, cfg, prompt, cwd):
        start = time.time()
        print(f"\n  Run this with your agent ({cfg.get('cli', 'manual')}), in {cwd}:\n\n    {prompt}\n")
        input("  Press Enter when the agent has finished... ")
        return RunResult(0, time.time() - start)

    def headless_cmd(self, cfg, cwd, last_msg):
        return ["(manual)"]

    def interactive_cmd(self, cfg, prompt, cwd):
        return ["(manual)", prompt]


ADAPTERS = {"claude": ClaudeCode, "codex": Codex}


def for_role(cfg: dict) -> Harness:
    return ADAPTERS.get(str(cfg.get("cli", "manual")), Manual)()
