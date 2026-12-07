"""Everything the CLI draws: the live run panel, the board, the verify view, summary cards and replays.

Rendering only reads state; it never decides anything. When stdout isn't a terminal every view falls back to
plain lines, so logs and pipes stay readable.
"""
from __future__ import annotations

import time

from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from .events import Act, Row, Run, first_line

console = Console(highlight=False)

STAGES = ["draft", "approved", "in_progress", "implemented", "in_review", "accepted", "merged"]
STAGE_LABEL = {"draft": "draft", "approved": "approved", "in_progress": "working", "implemented": "implemented",
               "in_review": "review", "accepted": "accepted", "merged": "merged"}
STATUS_STYLE = {"draft": "white", "approved": "cyan", "in_progress": "bright_cyan", "implemented": "bright_blue",
                "in_review": "magenta", "accepted": "green", "merged": "dim green",
                "changes_requested": "yellow", "escalated": "bold red", "abandoned": "dim"}
VERB_STYLE = {"read": "cyan", "edit": "yellow", "write": "green", "delete": "red", "run": "magenta",
              "search": "blue", "find": "blue", "fetch": "blue", "agent": "bright_magenta", "tool": "bright_blue"}
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


# ---------- small formatters ----------


def plain(con, text: str) -> None:
    """Agent and tool text (paths, regexes with brackets, callstacks): printed as is, never parsed as rich markup."""
    con.print(text, markup=False, highlight=False)

def tok(n: int | None) -> str:
    n = int(n or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


def clock(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def _spinner() -> Text:
    return Text(SPIN[int(time.time() * 10) % len(SPIN)], style="cyan")


def _stage_index(status: str) -> int:
    if status in STAGES:
        return STAGES.index(status)
    return {"changes_requested": 2, "escalated": -1, "abandoned": -1}.get(status, -1)


def stage_strip(status: str, compact: bool = False) -> Text:
    """draft ▸ approved ▸ [working] ▸ ... with the current stage lit. Compact: ●●◉···· for tables."""
    cur = _stage_index(status)
    style = STATUS_STYLE.get(status, "white")
    out = Text()
    if compact:
        for i, _ in enumerate(STAGES):
            if cur < 0:
                out.append("·", style="dim")
            elif i < cur:
                out.append("●", style="green")
            elif i == cur:
                out.append("◉", style=style)
            else:
                out.append("·", style="dim")
        return out
    for i, st in enumerate(STAGES):
        if i:
            out.append(" ▸ ", style="dim")
        label = STAGE_LABEL[st]
        if i == cur:
            label = {"changes_requested": "changes requested"}.get(status, label)
            out.append(f" {label} ", style=f"bold reverse {style}")
        elif cur >= 0 and i < cur:
            out.append(label, style="green")
        else:
            out.append(label, style="dim")
    if status in ("escalated", "abandoned"):
        out.append(f"   {status}", style=style)
    return out


def gate_text(tiers: list[str], last: dict[str, dict], code: str | None) -> Text:
    """fast ✓  full ✓  visual · ; a pass on other code shows as stale."""
    out = Text()
    for i, t in enumerate(tiers):
        if i:
            out.append("  ")
        e = last.get(t)
        if not e:
            out.append(f"{t} ·", style="dim")
        elif e.get("result") == "pass" and code and e.get("commit") not in (None, code):
            out.append(f"{t} ↻", style="yellow")
        elif e.get("result") == "pass":
            out.append(f"{t} ✓", style="green")
        else:
            out.append(f"{t} ✗", style="red")
    return out


def spend_text(calls: list[dict]) -> Text:
    cost = sum(e.get("cost_usd") or 0 for e in calls)
    tokens = sum((e.get("tokens") or {}).get("in", 0) + (e.get("tokens") or {}).get("out", 0) for e in calls)
    if cost:
        return Text(f"${cost:.2f}", style="dim")
    if tokens:
        return Text(f"{tok(tokens)} tok", style="dim")
    return Text("")


# ---------- the live run panel ----------

def _row_cells(r: Row, running_tick: bool = True) -> tuple:
    if r.status == "run":
        icon = _spinner() if running_tick else Text("…", style="cyan")
    elif r.status == "ok":
        icon = Text("✓", style="green")
    else:
        icon = Text("✗", style="red")
    verb = Text(r.verb, style=VERB_STYLE.get(r.verb, "white"))
    target = Text(r.target or "", style="white" if r.verb != "read" else "default", overflow="ellipsis",
                  no_wrap=True)
    extra = Text(no_wrap=True)
    if r.added or r.removed:
        if r.added:
            extra.append(f"+{r.added}", style="green")
        if r.removed:
            extra.append((" " if r.added else "") + f"−{r.removed}", style="red")
    if r.flag:
        extra.append(("  " if extra.plain else "") + f"⚠ {r.flag}", style="yellow")
    if r.status == "fail" and r.extra:
        extra.append(("  " if extra.plain else "") + r.extra[:60], style="red")
    if r.verb == "run":
        dur = (r.t1 or time.time()) - r.t0 if r.t0 else 0
        if r.status == "run" or dur >= 2:
            extra.append(("  " if extra.plain else "") + clock(dur), style="dim")
    return icon, verb, target, extra


def run_stats(run: Run, files: int | None = None, context: bool = True) -> Text:
    u = run.usage()
    out = Text(clock(run.elapsed), style="bold")
    if u:
        out.append(f"   {tok(u['in'])} in / {tok(u['out'])} out", style="")
        if u["in"]:
            out.append(f"   cache {100 * u['cached'] // max(1, u['in'])}%", style="dim")
        c = run.context() if context else None
        if c and c["now"]:
            mark = "" if c["exact"] else "~"
            if c["window"]:
                pct = 100 * c["now"] // max(1, c["window"])
                out.append(f"   context {mark}{tok(c['now'])}/{tok(c['window'])} ({pct}%)",
                           style="bold yellow" if pct >= 60 else "dim")
            else:
                out.append(f"   context {mark}{tok(c['now'])}", style="dim")
    if run.cost:
        out.append(f"   ${run.cost:.2f}", style="")
    nfiles = len([f for f in run.files() if not f.startswith(".daedalus/")]) if files is None else files
    if nfiles:
        out.append(f"   {nfiles} file{'s' if nfiles != 1 else ''} changed", style="")
    return out


class RunView:
    """Live panel for one headless agent call. Use as a context manager and pass on_act to the harness."""

    def __init__(self, run: Run, title: str, who: str, status: str | None = None, con: Console | None = None,
                 max_rows: int = 12, hint: str = "Ctrl-C stops the run", say: bool = True):
        self.run, self.title, self.who, self.status = run, title, who, status
        self.say = say       # False when the caller prints the agent's answer itself (no second copy)
        self.con = con or console
        self.max_rows = max_rows
        self.hint = hint
        self.live: Live | None = None
        self._printed: set[int] = set()

    # ----- lifecycle -----
    def __enter__(self):
        if self.con.is_terminal:
            self.live = Live(self, console=self.con, refresh_per_second=8, transient=False)
            self.live.start()
        else:
            plain(self.con, f"{self.title}  ({self.who})")
        return self

    def __exit__(self, *exc):
        if self.live:
            self.live.update(self, refresh=True)
            self.live.stop()
        else:
            for r in self.run.snapshot():
                self._plain_row(r, final=True)
        return False

    def on_act(self, act: Act) -> None:
        if self.live:
            return   # the live panel re-reads the run on every refresh
        if act.kind == "say" and self.say:
            plain(self.con, f"  » {first_line(act.text, 200)}")
        elif act.kind == "step_done":
            for r in self.run.snapshot():
                if r.key == act.key:
                    self._plain_row(r)
        elif act.kind == "error":
            plain(self.con, f"  ! {act.text}")

    def _plain_row(self, r: Row, final: bool = False) -> None:
        if id(r) in self._printed or (r.status == "run" and not final):
            return
        self._printed.add(id(r))
        mark = {"ok": "ok", "fail": "FAIL", "run": ".."}[r.status]
        delta = f" +{r.added or 0} -{r.removed or 0}" if (r.added or r.removed) else ""
        flag = f"  [{r.flag}]" if r.flag else ""
        plain(self.con, f"  {mark:>4} {r.verb:<6} {r.target}{delta}{flag}" + (f"  {r.extra}" if r.extra else ""))

    # ----- drawing -----
    def __rich__(self):
        run = self.run
        parts = []
        if self.status:
            parts.append(stage_strip(self.status))
        head = Table.grid(expand=True)
        head.add_column(ratio=1, no_wrap=True, overflow="ellipsis")
        head.add_column(justify="right", no_wrap=True)
        head.add_row(Text(self.who, style="dim"), run_stats(run))
        parts.append(head)
        parts.append(Rule(style="dim"))
        rows = run.snapshot()
        feed = Table.grid(padding=(0, 1), expand=True)
        feed.add_column(width=1, no_wrap=True)
        feed.add_column(width=6, no_wrap=True)
        feed.add_column(ratio=1, no_wrap=True, overflow="ellipsis")
        feed.add_column(justify="right", no_wrap=True)
        hidden = max(0, len(rows) - self.max_rows)
        if hidden:
            feed.add_row("", "", Text(f"… {hidden} earlier step{'s' if hidden != 1 else ''}", style="dim"), "")
        for r in rows[-self.max_rows:]:
            feed.add_row(*_row_cells(r, not run.finished))
        if not rows:
            feed.add_row(_spinner() if not run.finished else "", "", Text("waiting for the agent's first step",
                                                                         style="dim"), "")
        parts.append(feed)
        if run.todo:
            done = sum(1 for x in run.todo if x.get("done"))
            cur = next((x for x in run.todo if x.get("active")), None) or next(
                (x for x in run.todo if not x.get("done")), None)
            line = Text(f"plan {done}/{len(run.todo)}", style="bold")
            if cur:
                line.append(f"  ▸ {cur.get('text', '')}", style="")
            parts.append(line)
        if run.said and self.say:
            parts.append(Rule(style="dim"))
            said = " ".join(run.said.split())
            parts.append(Text(f"“{said[:300]}{'…' if len(said) > 300 else ''}”", style="italic"))
        for e in run.errors[-2:]:
            parts.append(Text(f"! {e[:200]}", style="red"))
        border = "cyan" if not run.finished and run.t1 is None else ("green" if run.ok else "red")
        return Panel(Group(*parts), title=Text(self.title, style="bold"), title_align="left",
                     subtitle=Text(self.hint if run.t1 is None else "finished", style="dim"),
                     subtitle_align="right", border_style=border, padding=(0, 1))


# ---------- the summary card ----------

def metrics_line(m: dict) -> Text:
    """orientation 6 steps · tool output ~12.0k tok (largest: read X ~4.1k) · 1 raw build"""
    out = Text()

    def sep():
        if out.plain:
            out.append("   ·   ", style="dim")
    if m.get("steps"):
        o = m.get("orientation", 0)
        out.append(f"{o} step{'s' if o != 1 else ''} before the first edit" if m.get("edited")
                   else f"{m['steps']} steps, no code edit", style="yellow" if o > ORIENT_WARN else "")
    if m.get("tool_out_tokens"):
        sep()
        out.append(f"tool output ~{tok(m['tool_out_tokens'])} tok")
        if m.get("biggest"):
            b = m["biggest"][0]
            out.append(f" (largest: {b['step'][:50]} ~{tok(b['tokens'])})", style="dim")
    if m.get("raw_builds"):
        sep()
        out.append(f"{m['raw_builds']} raw build{'s' if m['raw_builds'] != 1 else ''}", style="yellow")
    if m.get("pack_tokens"):
        sep()
        out.append(f"pack ~{tok(m['pack_tokens'])}", style="dim")
    if m.get("peak_context"):
        sep()
        mark = "" if m.get("context_exact") else "~"
        txt = f"peak context {mark}{tok(m['peak_context'])}"
        if m.get("context_pct") is not None:
            txt += f" ({m['context_pct']}% of the window)"
        if m.get("resent"):
            txt += f", sent ~{m['resent']:.0f} times"
        out.append(txt, style="yellow" if (m.get("context_pct") or 0) >= 60 or (m.get("resent") or 0) > 25 else "dim")
    return out


ORIENT_WARN = 10          # steps before the first edit that suggest the pack or nav node is missing something


def summary_card(title: str, outcome: str, ok: bool | None, run: Run | None, files: list[tuple],
                 blocked: str = "", next_step: str | None = None, notes: list[str] | None = None,
                 metrics: dict | None = None) -> Panel:
    """files: (path, verb, added, removed, flag) rows, already merged from the run and git."""
    style = "green" if ok else "red" if ok is False else "yellow"
    parts = [Text(outcome, style=f"bold {style}")]
    if run:
        stats = run_stats(run, files=len(files), context=False)
        if run.turns:
            stats.append(f"   {run.turns} turns", style="dim")
        n, failed = run.commands()
        if n:
            stats.append(f"   {n} command{'s' if n != 1 else ''}" + (f", {len(failed)} failed" if failed else ""),
                         style="dim")
        parts.append(stats)
    if metrics:
        line = metrics_line(metrics)
        if line.plain:
            parts.append(line)
    if files:
        t = Table.grid(padding=(0, 1))
        t.add_column(width=6, no_wrap=True)
        t.add_column(no_wrap=True, overflow="ellipsis", max_width=80)
        t.add_column(no_wrap=True)
        for path, verb, add, rem, flag in files[:20]:
            delta = Text()
            if add:
                delta.append(f"+{add}", style="green")
            if rem:
                delta.append((" " if add else "") + f"−{rem}", style="red")
            if flag:
                delta.append(("  " if delta.plain else "") + f"⚠ {flag}", style="yellow")
            t.add_row(Text(verb, style=VERB_STYLE.get(verb, "white")), Text(path), delta)
        if len(files) > 20:
            t.add_row("", Text(f"… and {len(files) - 20} more", style="dim"), "")
        parts += [Rule("files", style="dim", align="left"), t]
    if run:
        _, failed = run.commands()
        for r in failed[-3:]:
            line = Text(f"✗ {r.target}", style="red", no_wrap=True, overflow="ellipsis")
            if r.extra:
                line.append(f"   {first_line(r.extra, 80)}", style="dim red")
            parts.append(line)
        if len(failed) > 3:
            parts.append(Text(f"  … {len(failed) - 3} more failed commands in the replay", style="dim"))
        for e in run.errors[-2:]:
            parts.append(Text(f"! {first_line(e, 200)}", style="red", no_wrap=True, overflow="ellipsis"))
    if blocked:
        parts += [Rule("blocked", style="red", align="left"), Text(blocked.strip()[:600])]
    for n in notes or []:
        parts.append(Text(n, style="dim"))
    if next_step:
        parts.append(Text.assemble(("next  ", "dim"), (next_step, "bold")))
    return Panel(Group(*parts), title=Text(title, style="bold"), title_align="left", border_style=style,
                 padding=(0, 1))


def print_replay(run: Run, title: str, who: str, con: Console | None = None) -> None:
    """A finished run, every step, no live refresh."""
    con = con or console
    view = RunView(run, title, who, con=con, max_rows=10_000, hint="replay")
    con.print(view.__rich__())


# ---------- the board ----------

SECTION_STYLE = {"NEEDS YOU": "bold yellow", "IN FLIGHT": "bold cyan", "READY": "bold green", "OTHER": "bold dim"}
MARK_STYLE = {"!": "bold red", "?": "yellow", "*": "yellow", "+": "green"}


def board(sections: list[tuple[str, list[dict]]], header: str = "") -> Group:
    """sections: (title, items); item keys: mark, id, title, status, risk, hint, strip, gates, spend."""
    parts = []
    if header:
        parts.append(Text(header, style="dim"))
    for title, items in sections:
        if not items:
            continue
        parts.append(Text(f"{title}  {len(items)}", style=SECTION_STYLE.get(title, "bold")))
        t = Table.grid(padding=(0, 2), expand=True)
        t.add_column(width=1, no_wrap=True)
        t.add_column(width=10, no_wrap=True)
        t.add_column(ratio=1, no_wrap=True, overflow="ellipsis", min_width=20)
        t.add_column(no_wrap=True)
        t.add_column(no_wrap=True)
        t.add_column(no_wrap=True, justify="right")
        for it in items:
            st = it.get("status", "")
            risk = it.get("risk", "")
            status_cell = Text.assemble(it.get("strip") or Text(""), " ",
                                        (st.replace("_", " "), STATUS_STYLE.get(st, "white")))
            title_cell = Text(it.get("title", ""))
            if risk:
                title_cell.append(f"  {risk}", style="red" if risk == "high" else "yellow" if risk == "med" else "dim")
            t.add_row(Text(it.get("mark", ""), style=MARK_STYLE.get(it.get("mark", ""), "")),
                      Text(it["id"], style="bold"), title_cell, status_cell, it.get("gates") or Text(""),
                      it.get("spend") or Text(""))
            if it.get("hint"):
                hint = it["hint"]
                cmd = hint.startswith("/")
                t.add_row("", "", Text("→ " + hint, style="bold" if cmd else "dim"), "", "", "")
        parts.append(t)
        parts.append(Text(""))
    return Group(*parts)


# ---------- verify ----------

class VerifyView:
    """One row per command in a tier: spinner, duration, line count, last line; findings below as they appear."""

    def __init__(self, tier: str, steps: list[tuple[str, str]], con: Console | None = None):
        self.tier, self.steps = tier, steps
        self.con = con or console
        self.state = [{"status": "wait", "t0": 0.0, "t1": None, "lines": 0, "tail": "", "code": None}
                      for _ in steps]
        self.findings: list = []
        self.live: Live | None = None

    def __enter__(self):
        if self.con.is_terminal:
            self.live = Live(self, console=self.con, refresh_per_second=8, transient=False)
            self.live.start()
        return self

    def __exit__(self, *exc):
        if self.live:
            self.live.update(self, refresh=True)
            self.live.stop()
        return False

    HEARTBEAT_S = 300     # without a live panel: a "still running" line this often, so a long build never looks dead
    QUIET_S = 30          # with one: after this long without output, the row says so

    def start(self, i: int) -> None:
        now = time.time()
        self.state[i].update(status="run", t0=now, last=now)
        if not self.live:
            plain(self.con, f"  [{i + 1}/{len(self.steps)}] {self.steps[i][0]}: {self.steps[i][1][:100]}")
            import threading

            def beat():
                s = self.state[i]
                while s["status"] == "run":
                    time.sleep(1)
                    t = time.time()
                    if s["status"] == "run" and t - s.get("beat", s["t0"]) >= self.HEARTBEAT_S:
                        s["beat"] = t
                        quiet = t - s["last"]
                        plain(self.con, f"        still running ({clock(t - s['t0'])}"
                                       + (f", no output for {clock(quiet)})" if quiet >= self.QUIET_S else ")"))
            threading.Thread(target=beat, daemon=True).start()

    def line(self, i: int, text: str, found: list) -> None:
        s = self.state[i]
        s["last"] = time.time()
        s["lines"] += 1
        if text.strip():
            s["tail"] = " ".join(text.split())[:120]
        for f in found:
            self.findings.append(f)
            if not self.live:
                plain(self.con, f"        {f.severity}: {f.render()}")

    def end(self, i: int, code: int) -> None:
        s = self.state[i]
        s.update(status="ok" if code == 0 else "fail", t1=time.time(), code=code)
        if not self.live:
            plain(self.con, f"        {'ok' if code == 0 else 'FAIL'} (exit {code}, {clock(s['t1'] - s['t0'])}, "
                           f"{s['lines']} lines)")

    def __rich__(self):
        t = Table.grid(padding=(0, 2), expand=True)
        t.add_column(width=1, no_wrap=True)
        t.add_column(no_wrap=True)
        t.add_column(no_wrap=True, justify="right")
        t.add_column(no_wrap=True, justify="right")
        t.add_column(ratio=1, no_wrap=True, overflow="ellipsis")
        for (name, _), s in zip(self.steps, self.state):
            st = s["status"]
            icon = (_spinner() if st == "run" else Text("✓", style="green") if st == "ok"
                    else Text("✗", style="red") if st == "fail" else Text("·", style="dim"))
            dur = clock((s["t1"] or time.time()) - s["t0"]) if s["t0"] else ""
            lines = f"{s['lines']} lines" if s["lines"] else ""
            quiet = time.time() - s.get("last", s["t0"] or time.time()) if st == "run" else 0
            tail = ((f"no output for {clock(quiet)}, still running" + (f" · last: {s['tail']}" if s["tail"] else "")
                     if quiet >= self.QUIET_S else s["tail"]) if st == "run"
                    else (f"exit {s['code']}" if st == "fail" else ""))
            t.add_row(icon, Text(name, style="bold" if st == "run" else ""), Text(dur, style="dim"),
                      Text(lines, style="dim"), Text(tail, style="dim" if st == "run" else "red"))
        parts = [t]
        errs = [f for f in self.findings if f.severity == "error"]
        warns = [f for f in self.findings if f.severity == "warning"]
        if self.findings:
            parts.append(Rule(f"{len(errs)} errors, {len(warns)} warnings", style="red" if errs else "yellow",
                              align="left"))
            for f in (errs + warns)[:8]:
                parts.append(Text(f"{'✗' if f.severity == 'error' else '⚠'} {f.render()}"[:200],
                                  style="red" if f.severity == "error" else "yellow"))
            if len(self.findings) > 8:
                parts.append(Text(f"… {len(self.findings) - 8} more in the summary", style="dim"))
        done = all(s["status"] in ("ok", "fail", "wait") for s in self.state) and any(
            s["status"] != "wait" for s in self.state)
        failed = any(s["status"] == "fail" for s in self.state) or bool(errs)
        border = "cyan" if not done else ("red" if failed else "green")
        return Panel(Group(*parts), title=Text(f"verify {self.tier}", style="bold"), title_align="left",
                     border_style=border, padding=(0, 1))


# ---------- /metrics ----------

def _pct(n) -> Text:
    if n is None:
        return Text("")
    return Text(f"{n}%", style="red" if n < 50 else "yellow" if n < 80 else "green")


def _table(cols: list[tuple[str, str]], rows: list[list]) -> Table:
    """A borderless table that drops columns with nothing in them, so narrow terminals keep what matters."""
    cells = [[c if isinstance(c, Text) else Text(str(c)) for c in r] for r in rows]
    keep = [i for i in range(len(cols)) if i == 0 or any(r[i].plain.strip() for r in cells)]
    t = Table(box=None, padding=(0, 1), header_style="bold dim")
    for i in keep:
        t.add_column(cols[i][0], justify=cols[i][1], no_wrap=True)
    for r in cells:
        t.add_row(*[r[i] for i in keep])
    return t


def metrics_overview(rows: list[dict], insights: list[str], totals: dict) -> Group:
    """rows: one per blueprint (see cli.metrics_data)."""
    cols = [("", "left"), ("status", "left"), ("calls", "right"), ("in", "right"), ("out", "right"),
            ("cache", "right"), ("spend", "right"), ("orient", "right"), ("tool out", "right"), ("failed", "right"),
            ("raw", "right"), ("verify ✗", "right"), ("reviews", "right")]
    body = []
    for r in rows:
        body.append([Text(r["id"], style="bold"),
                     Text(r["status"].replace("_", " "), style=STATUS_STYLE.get(r["status"], "")),
                     str(r["calls"] or ""), tok(r["in"]) if r["in"] else "", tok(r["out"]) if r["out"] else "",
                     _pct(r["cache_pct"]), Text(f"${r['cost']:.2f}" if r["cost"] else "", style="dim"),
                     Text(str(r["orientation"]) if r["orientation"] is not None else "",
                          style="yellow" if (r["orientation"] or 0) > ORIENT_WARN else ""),
                     tok(r["tool_out"]) if r["tool_out"] else "",
                     Text(str(r["failed"] or ""), style="red" if r["failed"] else ""),
                     Text(str(r["raw"] or ""), style="yellow" if r["raw"] else ""),
                     Text(str(r["verify_fails"] or ""), style="red" if r["verify_fails"] else ""),
                     str(r["reviews"] or "")])
    t = _table(cols, body)
    parts = [t]
    if totals.get("calls"):
        parts.append(Text(f"\n{totals['calls']} agent calls   {tok(totals['in'])} in / {tok(totals['out'])} out   "
                          f"cache {totals['cache_pct']}%" + (f"   ${totals['cost']:.2f}" if totals.get("cost") else ""),
                          style="bold"))
    if totals.get("accepted"):
        n = totals["accepted"]
        line = f"per accepted blueprint: {tok(totals['accepted_tokens'] // n)} tokens"
        if totals.get("accepted_cost"):
            line += f", ${totals['accepted_cost'] / n:.2f}"
        parts.append(Text(line + f"  ({n} accepted or merged)", style="bold"))
    parts.append(Text("orient = steps before the worker's first code edit (latest run). tool out = estimated tokens "
                      "that command output and file reads put into context. raw = builds run outside daedalus verify.",
                      style="dim"))
    if insights:
        parts.append(Rule("worth a look", style="yellow", align="left"))
        parts += [Text(f"• {i}") for i in insights]
    return Group(*parts)


def metrics_detail(bp_id: str, title: str, calls: list[dict], insights: list[str]) -> Group:
    cols = [("when", "left"), ("role", "left"), ("harness", "left"), ("time", "right"), ("in", "right"),
            ("out", "right"), ("cache", "right"), ("spend", "right"), ("steps", "right"), ("orient", "right"),
            ("tool out", "right"), ("failed", "right"), ("raw", "right")]
    body = []
    for c in calls:
        m = c.get("metrics") or {}
        tk = c.get("tokens") or {}
        tin = m.get("tokens_in", tk.get("in", 0))
        cache = m.get("cache_pct") if m else (round(100 * tk.get("cached", 0) / tk["in"]) if tk.get("in") else None)
        harness = " ".join(str(x) for x in (c.get("cli"), c.get("model"), c.get("effort")) if x)
        body.append([str(c.get("ts", ""))[5:16].replace("T", " "), c.get("by", ""), Text(harness, style="dim"),
                     clock(c.get("duration_s") or 0), tok(tin), tok(m.get("tokens_out", tk.get("out", 0))),
                     _pct(cache), Text(f"${c['cost_usd']:.2f}" if c.get("cost_usd") else "", style="dim"),
                     str(m.get("steps", "")),
                     Text(str(m.get("orientation", "")) if m else "",
                          style="yellow" if m.get("orientation", 0) > ORIENT_WARN else ""),
                     tok(m["tool_out_tokens"]) if m.get("tool_out_tokens") else "",
                     Text(str(m.get("failed_commands") or ""), style="red" if m.get("failed_commands") else ""),
                     Text(str(m.get("raw_builds") or ""), style="yellow" if m.get("raw_builds") else "")])
    t = _table(cols, body)
    parts = [Text(f"{bp_id}  {title}", style="bold"), t]
    latest = next((c for c in reversed(calls) if (c.get("metrics") or {}).get("biggest")), None)
    if latest:
        parts.append(Rule(f"largest outputs in the latest {latest.get('by', '')} run", style="dim", align="left"))
        for b in latest["metrics"]["biggest"]:
            parts.append(Text(f"~{tok(b['tokens']):>5} tok  {b['step']}", no_wrap=True, overflow="ellipsis"))
    if insights:
        parts.append(Rule("worth a look", style="yellow", align="left"))
        parts += [Text(f"• {i}") for i in insights]
    if not calls:
        parts.append(Text("no agent calls logged yet", style="dim"))
    return Group(*parts)


# ---------- /metrics --ab ----------

def ab_view(data: dict, proxy_status: str) -> Group:
    def num(v, fmt="{:,.0f}"):
        return "" if v is None else fmt.format(v)

    cols = [("role", "left"), ("arm", "left"), ("calls", "right"), ("bps", "right"), ("in/call", "right"),
            ("out/call", "right"), ("cache", "right"), ("orient", "right"), ("steps", "right"),
            ("failed", "right"), ("tool out", "right"), ("time", "right"), ("spend", "right"),
            ("saved", "right")]
    body = []
    for g in data["groups"]:
        body.append([g["role"], Text(g["arm"], style="cyan" if g["arm"] != "off" else "dim"), str(g["calls"]),
                     str(g["blueprints"]), tok(g["in"]) if g["in"] else "", tok(g["out"]) if g["out"] else "",
                     _pct(round(g["cache"])) if g["cache"] is not None else Text(""), num(g["orientation"], "{:.1f}"),
                     num(g["steps"], "{:.1f}"), num(g["failed"], "{:.1f}"),
                     tok(g["tool_out"]) if g["tool_out"] else "", clock(g["duration"]) if g["duration"] else "",
                     f"${g['cost']:.2f}" if g["cost"] else "", tok(g["saved"]) if g.get("saved") else ""])
    parts = [Text("Headroom A/B", style="bold"), Text(proxy_status, style="dim")]
    if body:
        parts.append(_table(cols, body))
    oc = data["outcomes"]
    if any(v.get("blueprints") for v in oc.values()):
        ocols = [("arm", "left"), ("blueprints", "right"), ("verify fails / run", "right"),
                 ("reviewed", "right"), ("first-pass accept", "right"), ("review cycles", "right"),
                 ("tokens / accepted", "right")]
        obody = []
        for arm in ("headroom", "off"):
            o = oc.get(arm) or {}
            if not o.get("blueprints"):
                continue
            obody.append([Text(arm, style="cyan" if arm != "off" else "dim"), str(o["blueprints"]),
                          num(o["verify_fails_per_run"], "{:.2f}"), str(o["reviewed"] or ""),
                          num(None if o["first_pass_accept"] is None else 100 * o["first_pass_accept"], "{:.0f}%"),
                          num(o["review_cycles"], "{:.1f}"),
                          tok(o["tokens_per_accepted"]) if o.get("tokens_per_accepted") else ""])
        parts += [Rule("outcomes per blueprint (worker arm)", style="dim", align="left"), _table(ocols, obody)]
    parts.append(Rule("so far", style="yellow", align="left"))
    parts += [Text(f"• {line}") for line in data["verdict"]]
    parts.append(Text("in / call is what the provider counted, after compression. tool out is measured before the "
                      "proxy, so it is the same on both arms by design. proxy saved is Headroom's own count and "
                      "includes any other traffic through the same proxy during the call.", style="dim"))
    return Group(*parts)


def stdin_is_terminal() -> bool:
    """A person can answer at stdin. On Windows a redirected-empty stdin (NUL) still reports isatty(), so a
    background or piped run would otherwise think it can ask and spin on prompts nobody answers."""
    import os
    import sys
    try:
        if not sys.stdin or not sys.stdin.isatty():
            return False
    except (ValueError, OSError):
        return False
    if os.name != "nt":
        return True
    try:
        import ctypes
        import msvcrt
        mode = ctypes.c_uint()
        return bool(ctypes.windll.kernel32.GetConsoleMode(msvcrt.get_osfhandle(sys.stdin.fileno()), ctypes.byref(mode)))
    except Exception:
        return False
