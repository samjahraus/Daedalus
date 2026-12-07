"""`daedalus doctor`: everything Daedalus needs on this machine, and the fix for anything missing.

Read-only by default. `--login` also proves the agent CLIs can make a call (one tiny request each, a fraction of a
cent). Nothing is installed for you: each fix is a command for you to run.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import harness
from .repo import Refused, Repo


@dataclass
class Check:
    name: str
    status: str          # ok | warn | fail | skip
    detail: str
    fix: str = ""


def _run(cmd: list[str], timeout: int = 20) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def _version(exe: str, flag: str = "--version") -> str:
    code, out = _run([exe, flag])
    return out.splitlines()[0][:60] if code == 0 and out else ""


def _tool(name: str, need: str, fix: str, required: bool = True) -> Check:
    exe = shutil.which(name)
    if not exe:
        return Check(name, "fail" if required else "warn", f"not on PATH ({need})", fix)
    return Check(name, "ok", _version(exe) or exe)


def roles_in_use(repo: Repo | None) -> set[str]:
    if not repo:
        return {"claude", "codex"}
    return {str((repo.role(r) or {}).get("cli")) for r in ("architect", "worker", "reviewer")}


def checks(repo: Repo | None, login: bool = False) -> list[Check]:
    out: list[Check] = []
    out.append(Check("daedalus", "ok", f"running on Python {sys.version.split()[0]} ({Path(sys.executable).parent})"))
    out.append(_tool("git", "status, diffs and code ids", "winget install Git.Git"))
    out.append(_tool("uv", "installs and updates daedalus", 'powershell -c "irm https://astral.sh/uv/install.ps1 | iex"',
                     required=False))
    clis = roles_in_use(repo)
    if "claude" in clis:
        c = _tool("claude", "the architect and reviewer", "irm https://claude.ai/install.ps1 | iex   (then: claude, /login)")
        out.append(c)
        if c.status == "ok" and login:
            code, text = _run(["claude", "-p", "--model", "haiku", "--output-format", "json"], timeout=90) \
                if False else _login_claude()
            out.append(Check("claude login", "ok" if code == 0 else "fail", text,
                             "" if code == 0 else "run `claude`, then /login"))
    if "codex" in clis:
        c = _tool("codex", "the worker", "npm install -g @openai/codex   (then: codex login)")
        out.append(c)
        if c.status == "ok":
            auth = Path.home() / ".codex" / "auth.json"
            out.append(Check("codex login", "ok" if auth.is_file() else "fail",
                             "signed in (auth.json present)" if auth.is_file() else "no ~/.codex/auth.json",
                             "" if auth.is_file() else "codex login"))
            if login and auth.is_file():
                code, text = _login_codex()
                out.append(Check("codex call", "ok" if code == 0 else "fail", text, "" if code == 0 else "codex login"))
    out.append(_rtk())
    probs = harness.agent_python_problems()
    out.append(Check("agents' setup", "fail" if probs else "ok",
                     "; ".join(probs) or "the project's python, and a daedalus that starts",
                     "see above" if probs else ""))
    if repo:
        uses_proxy = any(str((repo.role(r) or {}).get("proxy", "off")) != "off" for r in ("worker", "reviewer", "architect"))
        if uses_proxy:
            out.append(_tool("headroom", "a role has proxy: headroom or ab", "uv tool install headroom-ai"))
        out += _verify_programs(repo)
        out += _lean_keep(repo)
        out += _links(repo)
        pm = repo.root / "project.md"
        confirmed = pm.is_file() and re.search(r"(?m)^confirmed:\s*true", pm.read_text(encoding="utf-8"))
        out.append(Check("project.md", "ok" if confirmed else "warn",
                         "confirmed" if confirmed else "not confirmed yet",
                         "" if confirmed else "review .daedalus/project.md, then set confirmed: true"))
    return out


def _links(repo: Repo) -> list[Check]:
    """Linked repos are here, are git repos with a .daedalus/, name a url to clone from; every cross-repo reference
    resolves."""
    from . import links
    out = []
    for r in links.link_rows(repo):
        if not r["here"] or not r["git"] or not r["daedalus"]:
            out.append(Check(f"link {r['alias']}", "fail", r["path"], "; ".join(r["problems"])))
        elif r["problems"]:
            out.append(Check(f"link {r['alias']}", "warn", r["path"], "; ".join(r["problems"])))
        else:
            out.append(Check(f"link {r['alias']}", "ok", f"{r['path']} on {r['branch'] or '?'}"))
    probs = links.reference_problems(repo) if links.configured(repo) or _any_linked(repo) else []
    if probs:
        out.append(Check("cross-repo references", "fail", "; ".join(probs[:6]),
                         "fix blocked_by / for in those blueprints, or the links in config.yaml"))
    elif links.configured(repo):
        out.append(Check("cross-repo references", "ok", "every linked blueprint resolves"))
    return out


def _any_linked(repo: Repo) -> bool:
    from . import links, state
    return any(links.linked_refs(b) or b.lst("for") for b in state.all_blueprints(repo))


def _lean_keep(repo: Repo) -> list[Check]:
    """Every MCP server a project keeps in lean mode should exist in Claude's or Codex's config."""
    from . import harness, roles
    names = set()
    for r in ("architect", "worker", "reviewer"):
        names |= set(roles.lean_keep(repo, repo.role(r)).get("mcp") or [])
    if not names:
        return []
    known = set(harness.claude_mcp_servers(repo.top)) | set(harness.codex_mcp_servers())
    missing = sorted(names - known)
    if missing:
        return [Check("lean keep", "warn", "kept MCP servers not found: " + ", ".join(missing),
                      "add them with `claude mcp add` / `codex mcp add`, or fix the names under lean.keep")]
    return [Check("lean keep", "ok", "keeps " + ", ".join(sorted(names)))]


def _login_claude() -> tuple[int, str]:
    try:
        r = subprocess.run(["claude", "-p", "--model", "haiku", "--output-format", "json"], input="reply with ok",
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)
    import json
    try:
        data = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return 1, (r.stdout + r.stderr).strip()[:120] or "no answer"
    if data.get("is_error"):
        return 1, str(data.get("result", ""))[:120]
    return 0, f"answered (${data.get('total_cost_usd', 0):.4f})"


def _login_codex() -> tuple[int, str]:
    try:
        r = subprocess.run(["codex", "exec", "--sandbox", "read-only", "--skip-git-repo-check", "-c",
                            'model_reasoning_effort="low"', "-"], input="reply with ok", capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=180)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)
    return (0, "answered") if r.returncode == 0 else (1, (r.stderr or r.stdout).strip().splitlines()[-1][:120])


def _rtk() -> Check:
    on_path = shutil.which("rtk")
    managed = Path.home() / ".headroom" / "bin" / ("rtk.exe" if os.name == "nt" else "rtk")
    agents = Path.home() / ".codex" / "AGENTS.md"
    wanted = agents.is_file() and "rtk" in agents.read_text(encoding="utf-8", errors="replace")
    if on_path:
        return Check("rtk", "ok", _version(on_path) or on_path)
    if managed.is_file():
        return Check("rtk", "warn", f"installed at {managed} but not on PATH; Daedalus adds it for its own agents",
                     f'add {managed.parent} to your user PATH (Settings > Environment variables) for other tools')
    if wanted:
        return Check("rtk", "warn", "your ~/.codex/AGENTS.md tells agents to prefix commands with rtk, but it isn't "
                     "installed; Daedalus tells its agents not to", "install it (Headroom does: `headroom wrap codex`), "
                     "or remove the rtk block from ~/.codex/AGENTS.md")
    return Check("rtk", "skip", "not used")


def _verify_programs(repo: Repo) -> list[Check]:
    """The first program of every verify step exists (a build path that moved fails every run)."""
    out = []
    try:
        verify = (repo.project_commands().get("verify") or {})
    except Refused as e:
        return [Check("verify commands", "fail", str(e))]
    seen = set()
    for tier in verify:
        if tier in repo.config["human_tiers"]:
            continue
        try:
            steps = repo.tier_steps(tier)
        except Refused as e:
            out.append(Check(f"verify {tier}", "fail", str(e)))
            continue
        for name, cmd in steps:
            m = re.match(r'\s*"([^"]+)"|\s*(\S+)', cmd)
            prog = (m.group(1) or m.group(2)) if m else ""
            if not prog or prog in seen:
                continue
            seen.add(prog)
            # looked up on the PATH the verify commands actually get, not Daedalus's own
            found = Path(prog).is_file() if ("\\" in prog or "/" in prog) \
                else bool(shutil.which(prog, path=harness.project_env()["PATH"]))
            out.append(Check(f"verify: {name}", "ok" if found else "fail", prog,
                             "" if found else "fix the path in .daedalus/project.md, or install it"))
    return out


def render(results: list[Check]):
    from rich.table import Table
    from rich.text import Text
    t = Table(box=None, padding=(0, 1), show_header=False)
    t.add_column(no_wrap=True)
    t.add_column(no_wrap=True)
    t.add_column(overflow="fold")
    marks = {"ok": ("✓", "green"), "warn": ("!", "yellow"), "fail": ("✗", "red"), "skip": ("·", "dim")}
    for c in results:
        mark, style = marks[c.status]
        detail = Text(c.detail, style="dim" if c.status in ("ok", "skip") else "")
        if c.fix:
            detail.append(f"\n  fix: {c.fix}", style="bold")
        t.add_row(Text(mark, style=style), Text(c.name, style="bold"), detail)
    return t
