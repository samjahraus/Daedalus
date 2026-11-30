"""One activity model for every harness. Each CLI's JSON lines are normalized into `Act`s, and a `Run` folds
them into what the live panel, /watch, /replay and the summary card show. Nothing here prints."""
from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Act:
    kind: str                 # start | say | think | step | step_done | todo | usage | done | error
    key: str = ""             # pairs a step with its completion
    verb: str = ""            # read | edit | write | delete | run | search | find | fetch | agent | tool | plan
    target: str = ""
    ok: bool | None = None
    text: str = ""
    added: int | None = None
    removed: int | None = None
    data: dict = field(default_factory=dict)


@dataclass
class Row:
    key: str
    verb: str
    target: str
    status: str = "run"       # run | ok | fail
    extra: str = ""
    added: int | None = None
    removed: int | None = None
    flag: str = ""            # e.g. "outside scope"
    out_chars: int = 0        # size of what the step returned into the agent's context
    t0: float = 0.0
    t1: float | None = None


# ---------- helpers ----------

_PS_WRAP = re.compile(r"""^"?[^"']*?(?:powershell|pwsh)(?:\.exe)?"?\s+(?:-NoProfile\s+)?-Command\s+(['"])(.*)\1\s*$""",
                      re.I | re.S)
_SH_WRAP = re.compile(r"""^(?:/bin/)?(?:ba|z)?sh\s+-l?c\s+(['"])(.*)\1\s*$""", re.S)


def unwrap_command(cmd: str) -> str:
    """Codex runs every command through a shell wrapper; show the command the agent meant."""
    s = cmd.strip()
    for pat in (_PS_WRAP, _SH_WRAP):
        m = pat.match(s)
        if m:
            inner = m.group(2)
            return inner.replace("''", "'") if m.group(1) == "'" else inner
    return s


def first_line(s: str, n: int = 160) -> str:
    for line in str(s or "").splitlines():
        if line.strip():
            return line.strip()[:n]
    return ""


def last_line(s: str, n: int = 160) -> str:
    for line in reversed(str(s or "").splitlines()):
        if line.strip():
            return line.strip()[:n]
    return ""


# a failed command whose output says the toolchain itself is missing, not the code under work
SETUP_FAIL_RE = re.compile(r"No module named|ModuleNotFoundError|is not recognized as (?:an internal|the name)|"
                           r"command not found|No Python at |python was not found", re.I)


def own_install() -> str:
    """Daedalus's own install folder (lowercase), whose python must never be what an agent runs; '' outside a venv."""
    import sys
    return str(Path(sys.prefix).resolve()).lower() if sys.prefix != sys.base_prefix else ""


def fail_line(s: str, n: int = 160) -> str:
    """The line of a failed command's output worth keeping: one that says the setup is broken (a missing module or
    program, Daedalus's own python) if there is one, which often isn't the last line, else the last line."""
    own = own_install()
    for line in str(s or "").splitlines():
        if SETUP_FAIL_RE.search(line) or (own and own in line.lower().replace("/", "\\")):
            return line.strip()[:n]
    return last_line(s, n)


def _lines(s) -> int:
    s = str(s or "")
    return s.count("\n") + (1 if s and not s.endswith("\n") else 0)


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(_text_of(c.get("text", "") if isinstance(c, dict) else c) for c in content)
    return str(content or "")


# ---------- Claude Code (stream-json) ----------

def _claude_tool(name: str, inp: dict) -> tuple[str, str, int | None, int | None]:
    inp = inp or {}
    path = inp.get("file_path") or inp.get("notebook_path") or inp.get("path") or ""
    if name == "Read":
        return "read", path, None, None
    if name == "Edit":
        return "edit", path, _lines(inp.get("new_string")), _lines(inp.get("old_string"))
    if name == "MultiEdit":
        edits = inp.get("edits") or []
        return ("edit", path, sum(_lines(e.get("new_string")) for e in edits),
                sum(_lines(e.get("old_string")) for e in edits))
    if name == "Write":
        return "write", path, _lines(inp.get("content")), None
    if name == "NotebookEdit":
        return "edit", path, None, None
    if name in ("Bash", "PowerShell"):
        return "run", first_line(inp.get("command"), 300), None, None
    if name == "Grep":
        return "search", f"{inp.get('pattern', '')}" + (f"  in {inp['path']}" if inp.get("path") else ""), None, None
    if name == "Glob":
        return "find", str(inp.get("pattern", "")), None, None
    if name == "WebFetch":
        return "fetch", str(inp.get("url", "")), None, None
    if name == "WebSearch":
        return "search", str(inp.get("query", "")), None, None
    if name in ("Task", "Agent"):
        return "agent", str(inp.get("description") or first_line(inp.get("prompt"), 80)), None, None
    if name.startswith("mcp__"):
        parts = name.split("__")
        return "tool", ".".join(parts[1:]), None, None
    return "tool", name, None, None


def claude_acts(ev: dict) -> list[Act]:
    t = ev.get("type")
    if t == "system":
        if ev.get("subtype") == "init":
            return [Act("start", data={"model": ev.get("model"), "session": ev.get("session_id"), "cwd": ev.get("cwd")})]
        return []
    if t == "assistant":
        msg = ev.get("message") or {}
        acts: list[Act] = []
        for block in msg.get("content") or []:
            bt = block.get("type")
            if bt == "text" and block.get("text", "").strip():
                acts.append(Act("say", text=block["text"].strip()))
            elif bt == "thinking" and block.get("thinking", "").strip():
                acts.append(Act("think", text=block["thinking"].strip()))
            elif bt == "tool_use":
                name = block.get("name", "")
                inp = block.get("input") or {}
                if name == "TodoWrite":
                    items = [{"text": x.get("content", ""), "done": x.get("status") == "completed",
                              "active": x.get("status") == "in_progress"} for x in inp.get("todos") or []]
                    acts.append(Act("todo", key=block.get("id", ""), data={"items": items}))
                    continue
                verb, target, add, rem = _claude_tool(name, inp)
                acts.append(Act("step", key=block.get("id", ""), verb=verb, target=target, added=add, removed=rem))
        if msg.get("usage") and msg.get("id"):
            acts.append(Act("usage", key=str(msg["id"]), data={"message_usage": msg["usage"]}))
        return acts
    if t == "user":
        acts = []
        content = (ev.get("message") or {}).get("content")
        for block in content if isinstance(content, list) else []:
            if block.get("type") == "tool_result":
                err = bool(block.get("is_error"))
                body = _text_of(block.get("content"))
                acts.append(Act("step_done", key=block.get("tool_use_id", ""), ok=not err,
                                text=fail_line(body) if err else "", data={"out_chars": len(body)}))
        return acts
    if t == "result":
        return [Act("done", ok=not ev.get("is_error"), text=str(ev.get("result") or ""),
                    data={"usage": ev.get("usage") or {}, "cost": ev.get("total_cost_usd"),
                          "turns": ev.get("num_turns"), "duration_ms": ev.get("duration_ms"),
                          "reason": ev.get("terminal_reason")})]
    return []


# ---------- Codex (exec --json) ----------

def codex_acts(ev: dict) -> list[Act]:
    t = ev.get("type", "")
    if t == "thread.started":
        return [Act("start", data={"session": ev.get("thread_id")})]
    if t == "turn.completed":
        return [Act("usage", data={"turn_usage": ev.get("usage") or {}})]
    if t == "turn.failed":
        return [Act("error", text=str((ev.get("error") or {}).get("message") or "turn failed"))]
    if t == "error":
        return [Act("error", text=str(ev.get("message") or "error"))]
    if not t.startswith("item."):
        return []
    item = ev.get("item") or {}
    it, key = item.get("type"), str(item.get("id", ""))
    started, completed = t == "item.started", t == "item.completed"
    if it == "agent_message":
        return [Act("say", text=str(item.get("text", "")).strip())] if completed and item.get("text") else []
    if it == "reasoning":
        return [Act("think", text=str(item.get("text", "")).strip())] if completed and item.get("text") else []
    if it == "command_execution":
        cmd = unwrap_command(str(item.get("command", "")))
        if started:
            return [Act("step", key=key, verb="run", target=first_line(cmd, 300))]
        if completed:
            code = item.get("exit_code")
            ok = code == 0 if code is not None else item.get("status") == "completed"
            return [Act("step", key=key, verb="run", target=first_line(cmd, 300)),
                    Act("step_done", key=key, ok=ok,
                        text="" if ok else f"exit {code}: {fail_line(item.get('aggregated_output'), 160)}",
                        data={"out_chars": len(str(item.get("aggregated_output") or ""))})]
        return []
    if it == "file_change":
        acts = []
        for i, ch in enumerate(item.get("changes") or []):
            verb = {"add": "write", "delete": "delete"}.get(ch.get("kind"), "edit")
            k = f"{key}:{i}"
            acts.append(Act("step", key=k, verb=verb, target=str(ch.get("path", ""))))
            if completed:
                acts.append(Act("step_done", key=k, ok=item.get("status") != "failed"))
        return acts
    if it == "mcp_tool_call":
        name = f"{item.get('server', '')}.{item.get('tool', '')}".strip(".")
        acts = [Act("step", key=key, verb="tool", target=name)]
        if completed:
            acts.append(Act("step_done", key=key, ok=item.get("status") != "failed"))
        return acts
    if it == "web_search":
        acts = [Act("step", key=key, verb="search", target=str(item.get("query", "")))]
        if completed:
            acts.append(Act("step_done", key=key, ok=True))
        return acts
    if it == "todo_list":
        items = [{"text": x.get("text", ""), "done": bool(x.get("completed"))} for x in item.get("items") or []]
        return [Act("todo", key=key, data={"items": items})]
    if it == "error":
        return [Act("error", text=str(item.get("message", "")))]
    return []


NORMALIZERS = {"claude": claude_acts, "codex": codex_acts}


def parse_line(harness: str, line: str) -> list[Act]:
    line = line.strip().lstrip("﻿")
    if not line.startswith("{"):
        return []
    try:
        ev = json.loads(line)
    except json.JSONDecodeError:
        return []
    fn = NORMALIZERS.get(harness)
    if fn is None:   # unknown or legacy transcript: guess from the shape
        fn = codex_acts if str(ev.get("type", "")).startswith(("item.", "thread.", "turn.")) else claude_acts
    return fn(ev)


# ---------- the run ----------

class Run:
    """Everything known about one agent call, folded from its acts. Safe to read from a render thread."""

    def __init__(self, harness: str = "", role: str = "", top: Path | None = None, scope=None, cmd_check=None):
        self.harness, self.role = harness, role
        self.top = top
        self.scope = scope            # rel path -> "" or a flag string
        self.cmd_check = cmd_check    # command -> "" or a flag string (raw build calls)
        self.rows: list[Row] = []
        self._by_key: dict[str, Row] = {}
        self.model = ""
        self.session = ""
        self.said = ""
        self.todo: list[dict] = []
        self.errors: list[str] = []
        self.finished = False
        self.ok: bool | None = None
        self.result_text = ""
        self.cost: float | None = None
        self.turns: int | None = None
        self._msg_usage: dict[str, dict] = {}
        self._turn_usage: list[dict] = []
        self.base_tokens = 0          # what the call starts with (the prompt and pack), for the Codex estimate
        self.window = 0               # the model's context window, when known
        self._final_usage: dict | None = None
        self.t0 = time.time()
        self.t1: float | None = None
        self.lock = threading.Lock()

    # ----- folding -----
    def rel(self, path: str) -> str:
        p = str(path).replace("\\", "/")
        if self.top:
            top = str(self.top).replace("\\", "/").rstrip("/") + "/"
            if p.lower().startswith(top.lower()):
                return p[len(top):]
        return p

    def apply(self, act: Act, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self.lock:
            k = act.kind
            if k == "start":
                self.model = act.data.get("model") or self.model
                self.session = act.data.get("session") or self.session
            elif k == "say":
                self.said = act.text
            elif k == "step":
                target = self.rel(act.target) if act.verb in ("read", "edit", "write", "delete") else act.target
                row = self._by_key.get(act.key) if act.key else None
                if row is None:
                    row = Row(act.key, act.verb, target, t0=now, added=act.added, removed=act.removed)
                    if self.scope and act.verb in ("edit", "write", "delete"):
                        row.flag = self.scope(target) or ""
                    elif self.cmd_check and act.verb == "run":
                        row.flag = self.cmd_check(target) or ""
                    self.rows.append(row)
                    if act.key:
                        self._by_key[act.key] = row
            elif k == "step_done":
                row = self._by_key.get(act.key)
                if row:
                    row.status = "ok" if act.ok else "fail"
                    row.t1 = now
                    row.out_chars += int(act.data.get("out_chars") or 0)
                    if act.text:
                        row.extra = act.text
            elif k == "todo":
                self.todo = act.data.get("items") or []
            elif k == "usage":
                if "message_usage" in act.data:
                    self._msg_usage[act.key] = act.data["message_usage"]
                elif "turn_usage" in act.data:
                    self._turn_usage.append(act.data["turn_usage"])
            elif k == "error":
                self.errors.append(act.text)
            elif k == "done":
                self.finished = True
                self.ok = act.ok
                self.result_text = act.text
                self.cost = act.data.get("cost")
                self.turns = act.data.get("turns")
                if act.data.get("usage"):
                    self._final_usage = act.data["usage"]
                if not act.ok and act.text:
                    self.errors.append(first_line(act.text, 300))
                for row in self.rows:          # anything still open when the agent stopped didn't finish
                    if row.status == "run":
                        row.status, row.t1 = "fail", now
                self.t1 = now

    def close(self, exit_code: int, now: float | None = None) -> None:
        with self.lock:
            self.t1 = self.t1 or (time.time() if now is None else now)
            if self.ok is None:
                self.ok = exit_code == 0 and not self.errors
            for row in self.rows:
                if row.status == "run":
                    row.status = "ok" if exit_code == 0 else "fail"
                    row.t1 = self.t1

    # ----- reading -----
    @property
    def elapsed(self) -> float:
        return (self.t1 or time.time()) - self.t0

    def _estimate_context(self) -> int:
        """Codex reports usage once per turn, so its context window is estimated: what the call started with,
        plus everything its steps returned and everything it said (about 4 characters per token)."""
        out = sum(r.out_chars for r in self.rows) + sum(len(r.target) for r in self.rows)
        return self.base_tokens + out // 4 + len(self.said) // 4 + 200 * len(self.rows)

    def context(self) -> dict:
        """{'now', 'peak', 'exact', 'window'}: the context window in use. Exact for Claude (it reports usage per
        message), an estimate for Codex."""
        with self.lock:
            msgs = list(self._msg_usage.values())
        if msgs:
            sizes = [_ctx(u) for u in msgs]
            return {"now": sizes[-1], "peak": max(sizes), "exact": True, "window": self.window}
        est = self._estimate_context() if (self.rows or self.base_tokens) else 0
        return {"now": est, "peak": est, "exact": False, "window": self.window}

    def usage(self) -> dict:
        """{'in', 'out', 'cached', 'context'}: billed tokens so far, plus the latest context size."""
        with self.lock:
            if self._final_usage:
                u = self._final_usage
                cached = int(u.get("cache_read_input_tokens") or 0)
                inp = int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0) + cached
                last = list(self._msg_usage.values())[-1] if self._msg_usage else u
                return {"in": inp, "out": int(u.get("output_tokens") or 0), "cached": cached,
                        "context": _ctx(last)}
            if self._msg_usage:
                vals = list(self._msg_usage.values())
                cached = sum(int(u.get("cache_read_input_tokens") or 0) for u in vals)
                inp = sum(int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)
                          for u in vals) + cached
                return {"in": inp, "out": sum(int(u.get("output_tokens") or 0) for u in vals), "cached": cached,
                        "context": _ctx(vals[-1])}
            if self._turn_usage:
                inp = sum(int(u.get("input_tokens") or 0) for u in self._turn_usage)
                return {"in": inp, "out": sum(int(u.get("output_tokens") or 0) for u in self._turn_usage),
                        "cached": sum(int(u.get("cached_input_tokens") or 0) for u in self._turn_usage),
                        "context": self._estimate_context()}
            return {}

    def files(self) -> dict[str, str]:
        """rel path -> strongest change verb seen (write > edit > delete), in first-touched order."""
        out: dict[str, str] = {}
        with self.lock:
            for r in self.rows:
                if r.verb in ("edit", "write", "delete") and r.status != "fail":
                    out.setdefault(r.target, r.verb)
        return out

    def commands(self) -> tuple[int, list[Row]]:
        with self.lock:
            runs = [r for r in self.rows if r.verb == "run"]
            return len(runs), [r for r in runs if r.status == "fail"]

    def snapshot(self) -> list[Row]:
        with self.lock:
            return list(self.rows)


def _ctx(u: dict) -> int:
    return (int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0)
            + int(u.get("cache_creation_input_tokens") or 0))


def legacy_claude_json(text: str) -> list[Act]:
    """Transcripts from before streaming hold one JSON result object (claude --output-format json)."""
    try:
        data = json.loads(text.split("\n--- stderr ---", 1)[0].strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        return []
    return claude_acts(data) if isinstance(data, dict) and data.get("type") == "result" else []


# ---------- what a run cost, and where it went ----------

CHARS_PER_TOKEN = 4


def analyze(run: Run, pack_tokens: int | None = None) -> dict:
    """Numbers for /metrics and the summary card. Token figures for tool output are estimates (chars / 4)."""
    rows = run.snapshot()
    u = run.usage()
    first_edit = next((i for i, r in enumerate(rows)
                       if r.verb in ("edit", "write", "delete") and not r.target.startswith(".daedalus/")), None)
    runs = [r for r in rows if r.verb == "run"]
    out_tok = [(r, r.out_chars // CHARS_PER_TOKEN) for r in rows if r.out_chars]
    biggest = sorted(out_tok, key=lambda x: -x[1])[:3]
    m = {
        "steps": len(rows),
        "turns": run.turns,
        "orientation": first_edit if first_edit is not None else len(rows),
        "edited": first_edit is not None,
        "reads": sum(1 for r in rows if r.verb in ("read", "search", "find", "fetch")),
        "commands": len(runs),
        "failed_commands": sum(1 for r in runs if r.status == "fail"),
        "raw_builds": sum(1 for r in runs if r.flag.startswith("raw build")),
        "scope_flags": sum(1 for r in rows if r.flag.startswith("outside scope")),
        "tool_out_tokens": sum(t for _, t in out_tok),
        "biggest": [{"step": f"{r.verb} {r.target}"[:160], "tokens": t} for r, t in biggest],
    }
    c = run.context()
    if c["peak"]:
        m.update(peak_context=c["peak"], context_exact=c["exact"])
        if c["window"]:
            m["context_window"] = c["window"]
            m["context_pct"] = round(100 * c["peak"] / c["window"])
    if u and c["peak"]:
        m["resent"] = round(u["in"] / max(1, c["peak"]), 1)     # how many times the context was sent, roughly
    if u:
        m.update(tokens_in=u["in"], tokens_out=u["out"], cached=u["cached"],
                 cache_pct=round(100 * u["cached"] / u["in"]) if u["in"] else 0, context=u.get("context", 0))
    if pack_tokens:
        m["pack_tokens"] = pack_tokens
    return m
