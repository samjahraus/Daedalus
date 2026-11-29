"""Optional context-compression proxy (Headroom) per role, and the A/B that measures it.

A role's `proxy:` is `off` (default), `headroom` (always on) or `ab`. Under `ab` each blueprint is assigned to one
arm for its whole life, from a stable hash of its id, so retries and review cycles never mix arms. Routing is set
on the agent's child process only (an env var for Claude, `-c` overrides for Codex); nothing global is changed.
If the proxy can't be reached, the call is refused rather than silently run without it, which would spoil the data.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .repo import Refused, Repo

DEFAULTS = {"port": 8787, "host": "127.0.0.1", "start": "auto", "args": ["--mode", "cache"], "startup_s": 30}


@dataclass
class Arm:
    name: str            # "headroom" | "off"
    reason: str          # "config" | "ab" | "flag"
    url: str = ""        # proxy base URL when on

    @property
    def on(self) -> bool:
        return self.name != "off"


def settings(repo: Repo) -> dict:
    return {**DEFAULTS, **((repo.config.get("proxy") or {}).get("headroom") or {})}


def ab_arm(bp_id: str) -> str:
    """Stable half/half split by blueprint id."""
    return "headroom" if int(hashlib.sha1(bp_id.upper().encode()).hexdigest(), 16) % 2 else "off"


def choose(repo: Repo, role_cfg: dict, bp_id: str | None, override: str | None = None) -> Arm:
    mode = str(override or role_cfg.get("proxy") or "off").lower()
    reason = "flag" if override else "config"
    if mode in ("off", "none", "false", ""):
        return Arm("off", reason)
    if mode == "ab":
        name = ab_arm(bp_id) if bp_id else "off"
        reason = "ab"
    elif mode in ("on", "headroom"):
        name = "headroom"
    else:
        raise Refused(f"unknown proxy '{mode}' (use off, headroom or ab)")
    if name == "off":
        return Arm("off", reason)
    s = settings(repo)
    return Arm("headroom", reason, f"http://{s['host']}:{s['port']}")


# ---------- the proxy process ----------

def _get(url: str, timeout: float = 2.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = r.read()
            try:
                return r.status, json.loads(body or b"null")
            except ValueError:
                return r.status, None
    except (urllib.error.URLError, OSError, ValueError):
        return None, None


def healthy(url: str) -> bool:
    for path in ("/livez", "/health"):
        code, _ = _get(url + path)
        if code == 200:
            return True
    return False


def ensure(repo: Repo, arm: Arm, out=print) -> None:
    """Make sure the proxy answers; start it when `start: auto`. A proxy Daedalus starts keeps running (other
    tools may share it); `daedalus proxy stop` stops it."""
    if not arm.on or healthy(arm.url):
        return
    s = settings(repo)
    if s["start"] != "auto":
        raise Refused(f"the Headroom proxy isn't answering at {arm.url}. Start it (headroom proxy --port "
                      f"{s['port']}), or run with --proxy off.")
    exe = s.get("bin") or shutil.which("headroom")
    if not exe:
        raise Refused("this call is on the Headroom arm, but 'headroom' isn't on PATH. Install it, set "
                      "proxy.headroom.bin, or run with --proxy off.")
    log = repo.cache / "headroom-proxy.log"
    cmd = [str(exe), "proxy", "--host", str(s["host"]), "--port", str(s["port"]), *[str(a) for a in s["args"]]]
    out(f"  starting the Headroom proxy on {arm.url} (log: .daedalus/.cache/{log.name})")
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "DETACHED_PROCESS", 0)
    with log.open("a", encoding="utf-8") as fh:
        proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                creationflags=flags, start_new_session=os.name != "nt")
    (repo.cache / "headroom-proxy.pid").write_text(str(proc.pid), encoding="utf-8")
    deadline = time.time() + float(s["startup_s"])
    while time.time() < deadline:
        if proc.poll() is not None:
            raise Refused(f"the Headroom proxy exited with {proc.returncode}; see .daedalus/.cache/{log.name}")
        if healthy(arm.url):
            return
        time.sleep(0.5)
    raise Refused(f"the Headroom proxy didn't answer within {s['startup_s']}s; see .daedalus/.cache/{log.name}")


def stop(repo: Repo) -> str:
    pid_file = repo.cache / "headroom-proxy.pid"
    if not pid_file.is_file():
        return "no proxy started by daedalus here (a proxy you started yourself is yours to stop)"
    pid = int(pid_file.read_text(encoding="utf-8").strip() or 0)
    pid_file.unlink()
    if os.name == "nt":
        r = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, text=True)
        return f"stopped the proxy (pid {pid})" if r.returncode == 0 else f"pid {pid} wasn't running"
    try:
        os.kill(pid, 15)
        return f"stopped the proxy (pid {pid})"
    except OSError:
        return f"pid {pid} wasn't running"


def status(repo: Repo) -> str:
    s = settings(repo)
    url = f"http://{s['host']}:{s['port']}"
    ok = healthy(url)
    roles = {r: (c or {}).get("proxy", "off") for r, c in (repo.config.get("roles") or {}).items()}
    on = ", ".join(f"{r}={m}" for r, m in roles.items() if str(m) != "off") or "none (every role is off)"
    saved = tokens_saved(url) if ok else None
    return (f"Headroom proxy at {url}: {'answering' if ok else 'not running'}"
            + (f", {saved:,} tokens saved since it started" if saved is not None else "")
            + f"\nroles using it: {on}")


def tokens_saved(url: str) -> int | None:
    """The proxy's running total of tokens saved, from /stats. None when it doesn't report one."""
    code, data = _get(url + "/stats", timeout=3.0)
    if code != 200 or not isinstance(data, dict):
        return None
    return _find_number(data, ("tokens_saved", "total_tokens_saved", "saved_tokens"))


def _find_number(obj, keys: tuple[str, ...], depth: int = 0):
    """Shallowest numeric value under one of `keys` (the /stats shape varies by version)."""
    if depth > 4 or not isinstance(obj, dict):
        return None
    for k in keys:
        v = obj.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return int(v)
    for v in obj.values():
        if isinstance(v, dict):
            hit = _find_number(v, keys, depth + 1)
            if hit is not None:
                return hit
    return None


# ---------- routing the child ----------

def codex_uses_chatgpt_auth(home: Path | None = None) -> bool:
    """Whether Codex signs in with ChatGPT rather than an API key (reads key names only, never values)."""
    p = (home or Path.home() / ".codex") / "auth.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(data.get("tokens")) or str(data.get("auth_mode", "")).lower() == "chatgpt"


def codex_args(arm: Arm) -> list[str]:
    if not arm.on:
        return []
    base = f"{arm.url}/v1"
    args = ["-c", 'model_provider="headroom"',
            "-c", 'model_providers.headroom.name="Headroom (daedalus)"',
            "-c", f'model_providers.headroom.base_url="{base}"',
            "-c", "model_providers.headroom.supports_websockets=true"]
    if codex_uses_chatgpt_auth():
        args += ["-c", "model_providers.headroom.requires_openai_auth=true"]
    return args


def claude_env(arm: Arm) -> dict:
    return {"ANTHROPIC_BASE_URL": arm.url} if arm.on else {}
