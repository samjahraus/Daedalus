"""Entry point. `daedalus` opens the interactive shell; `daedalus <command> ...` runs one command."""
from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
from pathlib import Path

from . import __version__, checks, events, links, nav, pack as packs, proxy, roles, scaffold, state, ui, verify
from rich.text import Text

from .repo import Refused, Repo, read_doc, section, strip_comments


class Ctx:
    def __init__(self, repo: Repo, interactive_shell: bool):
        self.repo = repo
        self.shell = interactive_shell
        self.touched: str | None = None     # blueprint id the last command acted on


# ---------- views ----------

def classify(repo: Repo, show_all: bool = False) -> list[tuple[str, list[dict]]]:
    """The inbox as data: (section, items). Both the board and the plain inbox draw from this."""
    bps = state.all_blueprints(repo)
    status_of = links.status_map(repo, bps)
    code = repo.code_id() if any(b.status in ("in_progress", "implemented", "in_review") for b in bps) else None
    secs: dict[str, list[dict]] = {"NEEDS YOU": [], "IN FLIGHT": [], "READY": [], "OTHER": []}
    for b in bps:
        nxt = state.next_step(repo, b, status_of, code)
        item = {"id": b.id, "status": b.status, "risk": b.risk, "title": b.meta.get("title", ""), "bp": b,
                "mark": "", "hint": ""}
        if b.status == "escalated":
            item.update(mark="!", hint=f"escalated: /resume {b.id}")
            secs["NEEDS YOU"].append(item)
        elif nxt and nxt[0] == "you":
            item["mark"] = {"accepted": "+", "draft": "?" if b.has_open_questions() else "*"}.get(b.status, "*")
            if b.status == "draft" and not b.has_open_questions():
                errs = state.validate(b)
                item["hint"] = f"/approve {b.id}" if not errs else f"draft incomplete: {errs[0]}"
            else:
                item["hint"] = nxt[1]
            secs["NEEDS YOU"].append(item)
        elif b.status == "approved":
            blockers = [x for x in b.lst("blocked_by") if status_of.get(x) not in state.DONE_FOR_DEPS]
            if blockers:
                item["hint"] = "blocked by " + ", ".join(links.describe_ref(repo, x) if ":" in x else x
                                                          for x in blockers)
                secs["OTHER"].append(item)
            else:
                item["hint"] = nxt[1] if nxt else ""
                secs["READY"].append(item)
        elif b.status in ("in_progress", "implemented", "in_review", "changes_requested"):
            item["hint"] = nxt[1] if nxt else ""
            secs["IN FLIGHT"].append(item)
        elif b.status not in ("merged", "abandoned") or show_all:
            secs["OTHER"].append(item)
    for p in sorted((repo.root / "work").glob("INTAKE-*.md")):
        meta, text = read_doc(p)
        st = meta.get("status")
        base = {"id": p.stem, "status": f"intake {st}", "risk": "", "bp": None, "mark": ""}
        if st == "draft":
            qs = len([l for l in section(text, "Open questions").splitlines() if l.strip()[:2].rstrip(".").isdigit()])
            secs["NEEDS YOU"].append({**base, "mark": "?", "title": f"{qs} open questions",
                                      "hint": f"review the breakdown, then /approve {p.stem}"})
        elif st == "approved":
            secs["READY"].append({**base, "title": "breakdown approved", "hint": f"/draft {p.stem}"})
    for items in secs.values():
        for it in items:
            it["code"] = code
    return list(secs.items())


EMPTY = "Nothing here yet. Start with /create \"<what you want built>\" or /new blueprint --title \"...\""


def inbox(repo: Repo, show_all: bool = False) -> str:
    """Plain-text inbox (pipes, tests, the agents' own reads)."""
    sections = classify(repo, show_all)
    if not any(items for _, items in sections):
        return EMPTY
    parts = []
    for title, items in sections:
        if items:
            lines = []
            for it in items:
                lines.append(f"{(it['mark'] + ' ') if it['mark'] else ''}{it['id']:<8} {it['status']:<18} "
                             f"{it['risk']:<4} {it['title']}" + (f"\n      {it['hint']}" if it["hint"] else ""))
            parts.append(title + "\n" + "\n".join("  " + i for i in lines))
    return "\n".join(parts)


def board_view(repo: Repo, show_all: bool = False):
    from rich.text import Text
    sections = classify(repo, show_all)
    if not any(items for _, items in sections):
        return Text(EMPTY)
    total_calls = []
    for _, items in sections:
        for it in items:
            b = it.get("bp")
            if not b:
                continue
            calls = [e for e in b.events() if e.get("type") == "call"]
            total_calls += calls
            it["strip"] = ui.stage_strip(b.status, compact=True)
            it["spend"] = ui.spend_text(calls)
            if b.status in ("in_progress", "implemented", "in_review", "changes_requested"):
                last = {}
                for e in b.attempt():
                    if e.get("type") == "verify":
                        last[e.get("tier")] = e
                it["gates"] = ui.gate_text(["fast"] + state.required_tiers(repo, b), last, it.get("code"))
    n_bp = sum(1 for _, items in sections for it in items if it.get("bp"))
    spend = ui.spend_text(total_calls).plain
    header = f"{repo.top.name}   {n_bp} open blueprint{'s' if n_bp != 1 else ''}" + (f"   {spend} spent" if spend else "")
    return ui.board(sections, header)


def show_board(repo: Repo, show_all: bool = False, out=print) -> None:
    if out is print:
        from . import dash
        ui.console.print(dash.dashboard(repo) if not show_all else board_view(repo, show_all))
    else:
        out(inbox(repo, show_all))


# ---------- runs: watch and replay ----------

def _runs(repo: Repo, bp_id: str | None) -> list:
    runs = repo.cache / "runs"
    if not runs.is_dir():
        return []
    pat = f"{bp_id.upper()}-*" if bp_id else "*"
    found = list(runs.glob(pat + ".jsonl"))
    found += [p for p in runs.glob(pat + ".txt") if not p.name.endswith((".last.txt", ".err.txt"))]
    return sorted(set(found), key=lambda p: p.stat().st_mtime)


def _meta(path) -> dict:
    m = path.with_suffix(".meta.json")
    if m.is_file():
        try:
            return json.loads(m.read_text(encoding="utf-8"))
        except ValueError:
            return {}
    stem = path.stem.split("-")
    return {"bp": "-".join(stem[:2]) if stem[0] == "BP" else None, "role": stem[2] if len(stem) > 2 else "",
            "harness": "", "title": path.stem, "who": path.stem, "done": True}


def _alive(pid) -> bool:
    """Is the daedalus process that started a run still running? (os.kill(pid, 0) sends Ctrl-C on Windows.)"""
    if not pid:
        return False
    if os.name == "nt":
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))   # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok) and code.value == 259          # STILL_ACTIVE
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _load_run(repo: Repo, path, meta: dict):
    bp = None
    if meta.get("bp"):
        try:
            bp = state.get(repo, meta["bp"])
        except Refused:
            bp = None
    run = events.Run(meta.get("harness", ""), meta.get("role", ""), repo.top, roles.scope_checker(repo, bp))
    if meta.get("started_epoch"):
        run.t0 = float(meta["started_epoch"])
    text = path.read_text(encoding="utf-8", errors="replace")
    acts = [a for line in text.splitlines() for a in events.parse_line(meta.get("harness", ""), line)]
    if not acts and path.suffix == ".txt":
        acts = events.legacy_claude_json(text)
    for a in acts:
        run.apply(a, now=run.t0)
    return run, bp


def replay(repo: Repo, bp_id: str | None, which: str | None, out=print) -> None:
    runs = _runs(repo, bp_id)
    if not runs:
        raise Refused(f"no saved runs{' for ' + bp_id.upper() if bp_id else ''} in .daedalus/.cache/runs")
    if which == "list":
        for i, p in enumerate(reversed(runs), 1):
            m = _meta(p)
            out(f"  {i:>2}  {p.stem:<40} {m.get('who', '')}" + ("" if m.get("done", True) else "  (running)"))
        out("replay one with: daedalus replay <BP> <n>")
        return
    idx = int(which) if which and which.isdigit() else 1
    if idx < 1 or idx > len(runs):
        raise Refused(f"there are {len(runs)} runs; pick 1 to {len(runs)} (1 is the latest)")
    path = runs[-idx]
    meta = _meta(path)
    run, bp = _load_run(repo, path, meta)
    run.t1 = run.t0 + float(meta.get("duration_s") or 0)
    if not run.finished:
        run.close(int(meta.get("exit", 0) or 0), now=run.t1)
    ui.print_replay(run, f"{meta.get('title', path.stem)}   (replay of {path.stem})", meta.get("who", ""))
    if not run.rows and not run.said:
        out(f"  (no events in {path.name}; it may be an interactive run or an old transcript)")


def watch(repo: Repo, bp_id: str | None, out=print) -> None:
    """Follow a run another daedalus process is making, from its transcript. Ctrl-C stops watching, not the run."""
    import time
    live = [p for p in _runs(repo, bp_id) if not _meta(p).get("done", True) and _alive(_meta(p).get("pid"))]
    if not live:
        runs = _runs(repo, bp_id)
        hint = f" Last run: {runs[-1].stem}. To see it: daedalus replay {bp_id or ''}".rstrip() if runs else ""
        out(f"no run in progress{' for ' + bp_id.upper() if bp_id else ''}.{hint}")
        return
    path = live[-1]
    meta = _meta(path)
    run, bp = _load_run(repo, path, meta)
    run.t0 = float(meta.get("started_epoch") or time.time())
    with ui.RunView(run, meta.get("title", path.stem), meta.get("who", ""), meta.get("status"),
                    hint="watching; Ctrl-C stops watching, not the run") as view:
        try:
            with path.open(encoding="utf-8", errors="replace") as fh:
                fh.seek(0, 2)
                while True:
                    line = fh.readline()
                    if line:
                        for a in events.parse_line(meta.get("harness", ""), line):
                            run.apply(a)
                            view.on_act(a)
                        continue
                    m = _meta(path)
                    if m.get("done") or not _alive(m.get("pid")):
                        run.close(int(m.get("exit", 0) or 0))
                        break
                    time.sleep(0.25)
        except KeyboardInterrupt:
            pass
    out(f"stopped watching. The whole run: daedalus replay {meta.get('bp') or ''}".rstrip())


def approval_view(repo: Repo, bp: state.Blueprint) -> str:
    nodes = bp.lst("nav")
    lines = [f"{bp.id}  {bp.meta.get('title')}",
             f"  risk {bp.risk}   nav {', '.join(nodes) or '-'}   ADRs {', '.join(bp.lst('adrs')) or '-'}",
             f"  verify {', '.join(state.required_tiers(repo, bp)) or '-'}   blocked_by {', '.join(links.describe_ref(repo, x) if ':' in x else x for x in bp.lst('blocked_by')) or '-'}",
             f"  downstream at risk: {', '.join(nav.impact(repo, nodes)) or 'none'}",
             *([f"  for: {', '.join(links.describe_ref(repo, x) for x in bp.lst('for'))}"] if bp.lst("for") else []),
             f"  runs on: {roles.route_summary(repo, bp)}"]
    acs = [l.strip() for l in section(bp.text, "Acceptance criteria").splitlines() if l.strip().startswith("- [")]
    if acs:
        lines += ["  acceptance criteria:"] + [f"    {a}" for a in acs[:12]]
    goal = section(bp.text, "Goal")
    if goal:
        lines += ["  goal: " + " ".join(goal.split())[:300]]
    lines.append(f"  full blueprint: {roles.rel(repo, bp.path)}")
    return "\n".join(lines)


def resume_view(repo: Repo, bp: state.Blueprint) -> str:
    ev = bp.events()[-6:]
    lines = [f"{bp.id} [{bp.status}] {bp.meta.get('title')}", "  recent events:"]
    for e in ev:
        what = e.get("to") or f"{e.get('tier', '')} {e.get('result', '')}".strip() or e.get("note", "")
        lines.append(f"    {e.get('ts', '')}  {e.get('type'):<10} {e.get('by', ''):<9} {what}"
                     + (f"  ({e['note']})" if e.get("note") and e.get("type") == "transition" else ""))
    log = strip_comments((bp.dir / "worklog.md").read_text(encoding="utf-8")) if (bp.dir / "worklog.md").is_file() else ""
    for h in ("Blocked", "Handoff"):
        body = section(log, h)
        if body:
            lines += [f"  {h.lower()}:", "    " + body[:600].replace("\n", "\n    ")]
    rev = bp.latest_review()
    if rev:
        lines.append(f"  latest review: review-{rev[0]}.md ({rev[1].get('verdict')})")
    nxt = state.next_step(repo, bp, links.status_map(repo),
                          repo.code_id() if bp.status == "implemented" else None)
    if nxt:
        lines.append(f"  next ({nxt[0]}): {nxt[1]}")
    return "\n".join(lines)


def call_metrics(repo: Repo, call: dict) -> dict:
    """A call's metrics: stored on the event, or recomputed from its transcript (calls logged before metrics)."""
    if call.get("metrics"):
        return call["metrics"]
    path = call.get("transcript")
    if not path:
        return {}
    from pathlib import Path
    p = Path(path)
    if not p.is_file():
        return {}
    meta = _meta(p)
    meta.setdefault("harness", call.get("cli", ""))
    if not meta.get("harness"):
        meta["harness"] = call.get("cli", "")
    run, _ = _load_run(repo, p, meta)
    run.close(int(call.get("exit") or 0))
    return events.analyze(run)


def _insights(bp_id: str, calls: list[dict]) -> list[str]:
    out = []
    for c in calls:
        m = c.get("metrics") or {}
        if (m.get("context_pct") or 0) >= 60:
            out.append(f"{bp_id}: a {c.get('by')} run used {m['context_pct']}% of its context window; a smaller "
                       f"blueprint or a tighter pack keeps it clear of the limit.")
            break
    heavy = [c for c in calls if (c.get("metrics") or {}).get("resent", 0) > 25]
    if heavy:
        m = heavy[-1]["metrics"]
        out.append(f"{bp_id}: a {heavy[-1].get('by')} run sent its context about {m['resent']:.0f} times (one per "
                   f"turn). Fewer turns is the biggest saving: check what it read or ran that the pack could have "
                   f"held (daedalus replay {bp_id}).")
    capped = [c for c in calls if c.get("capped")]
    if capped and capped[-1].get("capped_by") == "context":
        out.append(f"{bp_id}: a run filled its context (~{int(capped[-1]['capped']) // 1000}k tokens) and was "
                   f"restarted fresh. Check the replay for big reads or command output the pack could have held.")
    elif capped and capped[-1].get("capped_by") == "setup":
        out.append(f"{bp_id}: a run was stopped early because its environment was broken (missing modules or "
                   f"programs). `daedalus doctor` checks the setup the agents get.")
    elif capped:
        out.append(f"{bp_id}: a run hit the step cap ({capped[-1]['capped']} steps). Look at the replay before "
                   f"raising it: a run that long is usually going in circles.")
    worker = [c for c in calls if c.get("by") == "worker" and c.get("metrics")]
    if worker:
        m = worker[-1]["metrics"]
        if m.get("orientation", 0) > ui.ORIENT_WARN:
            out.append(f"{bp_id}: the worker took {m['orientation']} steps before its first code edit. The pack or "
                       f"the nav node's Entry and Gotchas are probably missing where to start.")
        if m.get("raw_builds"):
            out.append(f"{bp_id}: the worker ran the build itself {m['raw_builds']} time(s), so the full build log "
                       f"went into its context. `daedalus verify` keeps only the compacted errors.")
    for c in calls:
        m = c.get("metrics") or {}
        if m.get("failed_commands", 0) >= 3:
            out.append(f"{bp_id}: {m['failed_commands']} failed commands in one {c.get('by')} run; each one costs a "
                       f"turn (daedalus replay {bp_id} shows them).")
            break
    big = [c for c in calls if (c.get("metrics") or {}).get("tokens_in", 0) > 50_000
           and (c.get("metrics") or {}).get("cache_pct", 100) < 50]
    if big:
        out.append(f"{bp_id}: {len(big)} large call(s) with under 50% cache hits. Check that the pack has no "
                   f"content that changes between calls (timestamps, ordering).")
    return out


def metrics_data(repo: Repo):
    rows, insights = [], []
    tot = {"calls": 0, "in": 0, "out": 0, "cached": 0, "cost": 0.0, "accepted": 0, "accepted_tokens": 0,
           "accepted_cost": 0.0}
    for b in state.all_blueprints(repo):
        ev = b.events()
        calls = [e for e in ev if e.get("type") == "call"]
        for c in calls:
            c["metrics"] = call_metrics(repo, c)
        tin = sum((c.get("tokens") or {}).get("in", 0) for c in calls)
        tout = sum((c.get("tokens") or {}).get("out", 0) for c in calls)
        cached = sum((c.get("tokens") or {}).get("cached", 0) for c in calls)
        cost = sum(c.get("cost_usd") or 0 for c in calls)
        worker = [c for c in calls if c.get("by") == "worker" and c.get("metrics")]
        rows.append({
            "id": b.id, "status": b.status, "calls": len(calls), "in": tin, "out": tout, "cost": cost,
            "cache_pct": round(100 * cached / tin) if tin else None,
            "orientation": worker[-1]["metrics"].get("orientation") if worker else None,
            "tool_out": sum((c.get("metrics") or {}).get("tool_out_tokens", 0) for c in calls),
            "failed": sum((c.get("metrics") or {}).get("failed_commands", 0) for c in calls),
            "raw": sum((c.get("metrics") or {}).get("raw_builds", 0) for c in calls),
            "verify_fails": sum(1 for e in ev if e.get("type") == "verify" and e.get("result") == "fail"),
            "reviews": sum(1 for e in ev if e.get("type") == "transition" and e.get("from") == "in_review"),
            "_calls": calls, "_title": b.meta.get("title", ""),
        })
        insights += _insights(b.id, calls)
        tot["calls"] += len(calls)
        tot["in"] += tin
        tot["out"] += tout
        tot["cached"] += cached
        tot["cost"] += cost
    tot["cache_pct"] = round(100 * tot["cached"] / tot["in"]) if tot["in"] else 0
    for r in rows:
        if r["status"] in ("accepted", "merged"):
            tot["accepted"] += 1
            tot["accepted_tokens"] += r["in"] + r["out"]
            tot["accepted_cost"] += r["cost"]
    return rows, insights, tot


MIN_PER_ARM = 5   # blueprints per arm before the comparison says anything


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def ab_data(repo: Repo) -> dict:
    """Calls and outcomes grouped by proxy arm. Calls logged before the proxy existed count as 'off'."""
    calls_by: dict[tuple[str, str], list[dict]] = {}
    bps_by: dict[str, list] = {"headroom": [], "off": []}
    for b in state.all_blueprints(repo):
        ev = b.events()
        calls = [e for e in ev if e.get("type") == "call" and e.get("mode", "headless") == "headless"]
        if not calls:
            continue
        for c in calls:
            c["metrics"] = call_metrics(repo, c)
            c["_bp"] = b.id
            calls_by.setdefault((c.get("by", ""), c.get("proxy", "off")), []).append(c)
        worker_arms = {c.get("proxy", "off") for c in calls if c.get("by") == "worker"}
        if len(worker_arms) == 1:      # a blueprint whose worker ran on both arms tells us nothing clean
            arm = worker_arms.pop()
            reviews = [e for e in ev if e.get("type") == "transition" and e.get("from") == "in_review"]
            first = reviews[0].get("to") if reviews else None
            bps_by.setdefault(arm, []).append({
                "id": b.id,
                "verify_fails": sum(1 for e in ev if e.get("type") == "verify" and e.get("result") == "fail"),
                "worker_calls": sum(1 for c in calls if c.get("by") == "worker"),
                "first_review": first, "review_cycles": len(reviews),
                "accepted": b.status in ("accepted", "merged"),
                "tokens": sum((c.get("tokens") or {}).get("in", 0) + (c.get("tokens") or {}).get("out", 0)
                              for c in calls)})
    groups = []
    for (role, arm), cs in sorted(calls_by.items()):
        ms = [c.get("metrics") or {} for c in cs]
        tin = [m.get("tokens_in", (c.get("tokens") or {}).get("in")) for c, m in zip(cs, ms)]
        groups.append({
            "role": role, "arm": arm, "calls": len(cs), "blueprints": len({c.get("_bp") for c in cs}),
            "in": _mean(tin), "out": _mean([m.get("tokens_out", (c.get("tokens") or {}).get("out")) for c, m in zip(cs, ms)]),
            "cache": _mean([m.get("cache_pct") for m in ms]), "orientation": _mean([m.get("orientation") for m in ms]),
            "steps": _mean([m.get("steps") for m in ms]), "failed": _mean([m.get("failed_commands") for m in ms]),
            "tool_out": _mean([m.get("tool_out_tokens") for m in ms]),
            "duration": _mean([c.get("duration_s") for c in cs]),
            "cost": sum(c.get("cost_usd") or 0 for c in cs),
            "saved": sum(c.get("proxy_saved_tokens") or 0 for c in cs) if arm != "off" else None,
        })
    outcomes = {}
    for arm, items in bps_by.items():
        reviewed = [i for i in items if i["first_review"]]
        outcomes[arm] = {
            "blueprints": len(items),
            "verify_fails_per_run": _mean([i["verify_fails"] / i["worker_calls"] for i in items if i["worker_calls"]]),
            "first_pass_accept": (sum(1 for i in reviewed if i["first_review"] == "accepted") / len(reviewed)
                                  if reviewed else None),
            "reviewed": len(reviewed),
            "review_cycles": _mean([i["review_cycles"] for i in reviewed]),
            "tokens_per_accepted": (sum(i["tokens"] for i in items if i["accepted"])
                                    / max(1, sum(1 for i in items if i["accepted"])))
            if any(i["accepted"] for i in items) else None,
        }
    return {"groups": groups, "outcomes": outcomes, "verdict": _ab_verdict(groups, outcomes)}


def _ab_verdict(groups: list[dict], outcomes: dict) -> list[str]:
    on, off = outcomes.get("headroom", {}), outcomes.get("off", {})
    n_on, n_off = on.get("blueprints", 0), off.get("blueprints", 0)
    if not n_on:
        return ["No blueprint has run on the Headroom arm yet. With `proxy: ab` on the worker (config.yaml), "
                "about half of the blueprints you work go through the proxy; the comparison fills in from there."]
    lines = []
    if n_on < MIN_PER_ARM or n_off < MIN_PER_ARM:
        lines.append(f"Too early to call: {n_on} blueprint(s) on Headroom, {n_off} off. Aim for "
                     f"{MIN_PER_ARM}+ per arm; until then treat the numbers below as anecdotes.")
    w = {g["arm"]: g for g in groups if g["role"] == "worker"}
    if "headroom" in w and "off" in w and w["off"]["in"]:
        d = 100 * (w["headroom"]["in"] - w["off"]["in"]) / w["off"]["in"]
        lines.append(f"Worker input per call: {d:+.0f}% on Headroom ({w['headroom']['in']:,.0f} vs "
                     f"{w['off']['in']:,.0f} tokens).")
    vf_on, vf_off = on.get("verify_fails_per_run"), off.get("verify_fails_per_run")
    if vf_on is not None and vf_off is not None:
        worse = vf_on > vf_off * 1.25 + 0.05
        lines.append(f"Verify failures per worker run: {vf_on:.2f} on vs {vf_off:.2f} off"
                     + (" (worse on Headroom: compression may be costing accuracy)" if worse else "."))
    tp_on, tp_off = on.get("tokens_per_accepted"), off.get("tokens_per_accepted")
    if tp_on and tp_off:
        d = 100 * (tp_on - tp_off) / tp_off
        lines.append(f"Tokens per accepted blueprint: {d:+.0f}% on Headroom ({tp_on:,.0f} vs {tp_off:,.0f}); "
                     f"this is the number that matters, since it counts retries.")
    fa_on, fa_off = on.get("first_pass_accept"), off.get("first_pass_accept")
    if fa_on is not None and fa_off is not None:
        lines.append(f"Accepted on first review: {100 * fa_on:.0f}% on vs {100 * fa_off:.0f}% off.")
    return lines


def metrics(repo: Repo, bp_id: str | None = None, out=print, ab: bool = False) -> str | None:
    if ab:
        view = ui.ab_view(ab_data(repo), proxy.status(repo))
        return _show(view, out)
    rows, insights, tot = metrics_data(repo)
    if bp_id:
        row = next((r for r in rows if r["id"] == state.get(repo, bp_id).id), None)
        view = ui.metrics_detail(row["id"], row["_title"], row["_calls"],
                                 [i for i in insights if i.startswith(row["id"] + ":")])
    else:
        view = ui.metrics_overview(rows, insights, tot)
    return _show(view, out)


def _show(view, out=print) -> None:
    if out is print:
        ui.console.print(view)
        return None
    from rich.console import Console
    import io
    con = Console(file=io.StringIO(), width=120, color_system=None, legacy_windows=False)
    con.print(view)
    out(con.file.getvalue().rstrip())
    return None


# ---------- parser ----------

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="daedalus", description="Daedalus: architect, worker, reviewer over files.")
    ap.add_argument("--version", action="version", version=f"daedalus {__version__}")
    sub = ap.add_subparsers(dest="cmd")

    s = sub.add_parser("status", help="inbox: what needs you, what's in flight, what's ready")
    s.add_argument("--all", action="store_true")
    s = sub.add_parser("metrics", help="tokens, cache, orientation, tool output and failures per blueprint or call")
    s.add_argument("id", nargs="?", help="a blueprint: one row per agent call, plus its largest outputs")
    s.add_argument("--ab", action="store_true", help="compare calls with and without the Headroom proxy")

    s = sub.add_parser("new", help="create an epic, blueprint, spike, intake or ADR from its template")
    s.add_argument("kind", choices=sorted(scaffold.KINDS))
    s.add_argument("--title", required=True)
    s.add_argument("--slug")
    s.add_argument("--epic")
    s.add_argument("--risk", choices=["low", "med", "high"])

    s = sub.add_parser("approve", help="approve a draft blueprint or an intake breakdown (shows it first)")
    s.add_argument("id")
    s.add_argument("--yes", action="store_true", help="don't ask")

    s = sub.add_parser("mark", help="move a blueprint to a status directly (rules still apply)")
    s.add_argument("id")
    s.add_argument("status", choices=sorted(state.TRANSITIONS))
    s.add_argument("--by", required=True, choices=state.ACTORS)
    s.add_argument("--note")

    s = sub.add_parser("note", help="add a note to a blueprint's events")
    s.add_argument("id")
    s.add_argument("text")
    s.add_argument("--by", default="you", choices=state.ACTORS)

    s = sub.add_parser("verify", help="run verify tiers for a blueprint (default: the pending gates), or a tier on "
                                      "the whole project (`daedalus verify package` before a release)")
    s.add_argument("id", help="a blueprint id, or a tier name to run on the whole project")
    s.add_argument("tiers", nargs="*")
    s.add_argument("--record", "--result", dest="record", choices=["pass", "fail"],
                   help="record a result without running (for runs done by hand)")
    s.add_argument("--tier", action="append", dest="tier_opts", default=[], help="same as a positional tier (v0 form)")
    s.add_argument("--commit", help="with --record: the code id it ran on (default: current)")
    s.add_argument("--errors", type=int, help="with --record: error count")
    s.add_argument("--by", default="you", choices=state.ACTORS)

    s = sub.add_parser("call", help="record an agent call's usage by hand (the CLI logs its own calls)")
    s.add_argument("id")
    s.add_argument("--by", required=True, choices=state.ACTORS)
    s.add_argument("--cli")
    s.add_argument("--model")
    s.add_argument("--effort")
    s.add_argument("--tokens-in", type=int)
    s.add_argument("--tokens-out", type=int)
    s.add_argument("--tokens-cached", type=int)
    s.add_argument("--duration", type=float, help="seconds")

    for name, hlp in (("work", "worker implements the blueprint (headless by default)"),
                      ("review", "pre-review checks, then the reviewer writes review-N.md")):
        s = sub.add_parser(name, help=hlp)
        s.add_argument("id")
        s.add_argument("--dry-run", action="store_true", help="show the call and pack, don't run it")
        s.add_argument("--over-budget", action="store_true", help="send a pack that is over its token budget")
        s.add_argument("--proxy", choices=["off", "headroom", "ab"],
                       help="override this role's proxy setting for this call")
        if name == "work":
            s.add_argument("--interactive", action="store_true", help="open the worker's own session instead")
            s.add_argument("--cli", choices=["claude", "codex"], help="this run's harness, over config")
            s.add_argument("--model", help="this run's model, over config")
        else:
            s.add_argument("--anyway", action="store_true",
                           help="call the reviewer even when pre-review fails; the failures go to it as facts")

    s = sub.add_parser("create", help="take raw requests into a new intake and have the architect break them down")
    s.add_argument("message", nargs="+", help="the text, or a path to a file holding it")
    s.add_argument("--headless", action="store_true")
    s.add_argument("--dry-run", action="store_true")

    s = sub.add_parser("draft", help="architect drafts the blueprints of an approved intake")
    s.add_argument("id")
    s.add_argument("--interactive", action="store_true")
    s.add_argument("--dry-run", action="store_true")

    s = sub.add_parser("setup", help="put Daedalus into a project: copy the core, add the pointer block, git init")
    s.add_argument("path", nargs="?", help="the project folder (default: here)")
    s.add_argument("--core", help="the core .daedalus folder to copy (default: the one next to this CLI)")
    s.add_argument("--no-git", action="store_true", help="don't git init a folder that isn't a repo")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--init", dest="init", action="store_true", default=None, help="run init right after")
    g.add_argument("--no-init", dest="init", action="store_false", help="don't run or ask about init")

    s = sub.add_parser("init", help="architect profiles the repo and builds the nav skeleton")
    s.add_argument("--dry-run", action="store_true")

    s = sub.add_parser("merge", help="merge an accepted blueprint: apply its nav delta and commit only its files")
    s.add_argument("id")
    s.add_argument("--push", action="store_true", help="push the branch after the commit")
    s.add_argument("--no-push", action="store_true", help="don't push, even with git.push: auto")
    s.add_argument("--leave-out", nargs="*", default=[], help="files to keep out of the commit")
    s.add_argument("--by", default="you", help=argparse.SUPPRESS)

    s = sub.add_parser("btw", help="a quick aside: ask the architect, or the reviewer about a blueprint (btw BP-001 ...)")
    s.add_argument("message", nargs="+")

    s = sub.add_parser("requeue", help="put a stopped or escalated blueprint back to Planned, if it's unchanged since you approved it")
    s.add_argument("id")
    s.add_argument("--note", default="")

    s = sub.add_parser("push", help="push the current branch to the configured remote (never forced)")

    s = sub.add_parser("cleanup", help="delete merged bp/ branches, prune worktrees and remote refs, drop old run caches")
    s.add_argument("--yes", action="store_true", help="do it (without this, only lists what it would do)")
    s.add_argument("--days", type=int, default=None, help="keep run caches newer than this (default git.cache_days, 14)")

    s = sub.add_parser("precheck", help="run the deterministic pre-review checks")
    s.add_argument("id")

    s = sub.add_parser("pack", help="build a role's context pack and show its size per layer")
    s.add_argument("id")
    s.add_argument("role", nargs="?", default="worker", choices=["architect", "worker", "reviewer", "gardener"])

    s = sub.add_parser("nav", help="check, sync or show impact on the nav graph")
    s.add_argument("action", choices=["check", "sync", "impact"])
    s.add_argument("nodes", nargs="*")
    s.add_argument("--dry-run", action="store_true", help="sync: show changes without writing")

    s = sub.add_parser("resume", help="where a blueprint stands and what's next")
    s.add_argument("id")

    s = sub.add_parser("links", help="the linked repos (config.yaml links): where each is, its git remote; "
                                     "--clone fetches the missing ones")
    s.add_argument("--clone", action="store_true", help="clone each missing linked repo from its url (asks first)")
    s.add_argument("--yes", action="store_true", help="with --clone: don't ask")
    s = sub.add_parser("doctor", help="check git, the agent CLIs and logins, rtk and the verify programs")
    s.add_argument("--login", action="store_true", help="also make one tiny call per agent CLI to prove the login")

    s = sub.add_parser("execute", help="run everything planned (or one blueprint) until each needs you")
    s.add_argument("id", nargs="?")

    s = sub.add_parser("patch", help="a tiny low-risk change straight to the worker: no architect call, cheaper review")
    s.add_argument("message", nargs="+")

    s = sub.add_parser("plan", help="start or change a plan document; the architect asks what it needs")
    s.add_argument("message", nargs="+")

    s = sub.add_parser("open", help="open a blueprint, intake or plan: why, recommendation, options")
    s.add_argument("id")

    s = sub.add_parser("run", help="drive a blueprint unattended (worker, verify, review) until it needs you")
    s.add_argument("id")
    s.add_argument("--proxy", choices=["off", "headroom", "ab"], help="override the worker/reviewer proxy")

    s = sub.add_parser("record", help="record your result for a human verify tier (visual), with a note")
    s.add_argument("id")
    s.add_argument("tier")
    s.add_argument("result", choices=["pass", "fail"])
    s.add_argument("--note", default="")


    s = sub.add_parser("proxy", help="Headroom proxy: status, start or stop")
    s.add_argument("action", nargs="?", default="status", choices=["status", "start", "stop"])

    s = sub.add_parser("watch", help="follow an agent run in progress (from another terminal)")
    s.add_argument("id", nargs="?")

    s = sub.add_parser("replay", help="replay a finished agent run step by step")
    s.add_argument("id", nargs="?")
    s.add_argument("which", nargs="?", help="1 = latest (default), 2 = the one before, or 'list'")
    return ap


def run(ctx: Ctx, argv: list[str], ask=input, out=print) -> None:
    repo = ctx.repo
    a = build_parser().parse_args(argv)
    ctx.touched = getattr(a, "id", None)
    if ctx.touched and not str(ctx.touched).upper().startswith("BP-"):
        ctx.touched = None
    cmd = a.cmd or "status"

    if cmd == "status":
        show_board(repo, getattr(a, "all", False), out)
    elif cmd == "metrics":
        metrics(repo, a.id, out, a.ab)
    elif cmd == "run":
        from . import loop
        out(loop.run(repo, a.id, out, a.proxy))
    elif cmd == "record":
        bp = state.get(repo, a.id)
        if a.tier not in repo.config["human_tiers"]:
            raise Refused(f"'{a.tier}' isn't a human tier; machine tiers are recorded by `daedalus verify`")
        code = repo.code_id()
        msgs = state.record_verify(repo, bp.id, a.tier, a.result, code, "you", note=a.note.strip() or None)
        out(f"{bp.id}: {a.tier} {a.result} recorded on {code}" + "".join(f"\n{m}" for m in msgs))
    elif cmd == "proxy":
        if a.action == "start":
            s_ = proxy.settings(repo)
            proxy.ensure(repo, proxy.Arm("headroom", "flag", f"http://{s_['host']}:{s_['port']}"), out)
            out(proxy.status(repo))
        elif a.action == "stop":
            out(proxy.stop(repo))
        else:
            out(proxy.status(repo))
    elif cmd == "new":
        path = scaffold.create(repo, a.kind, a.title, a.slug, a.epic, a.risk)
        out(f"created {roles.rel(repo, path)}")
        if path.name == "blueprint.md":
            ctx.touched = path.parent.name.split("-")[0] + "-" + path.parent.name.split("-")[1]
    elif cmd == "approve":
        if a.id.upper().startswith("INTAKE"):
            state.approve_intake(repo, a.id)
            out(f"{a.id.upper()}: breakdown approved. Next: /draft {a.id.upper()}")
            return
        bp = state.get(repo, a.id)
        out(approval_view(repo, bp))
        if not a.yes and ctx.shell:
            ans = (ask(f"\nApprove {bp.id}? [y/N] ") or "").strip().lower()
            if ans not in ("y", "yes"):
                out("not approved")
                return
        out(f"{bp.id}: -> {state.transition(repo, bp.id, 'approved', 'you')}")
    elif cmd == "mark":
        final = state.transition(repo, a.id, a.status, a.by, a.note)
        out(f"{a.id.upper()}: -> {final}" + ("  (cycle cap hit: escalated to you)" if final != a.status else ""))
    elif cmd == "note":
        state.get(repo, a.id).log({"type": "note", "by": a.by, "note": a.text})
        out("note logged")
    elif cmd == "verify" and not a.id.upper().startswith(("BP-", "SP-")):
        # a tier on the whole project, not tied to a blueprint: the release checks you run when you say so
        for tier in [a.id] + a.tiers + a.tier_opts:
            res = verify.run_tier(repo, tier)
            out(f"project {tier}: {'PASS' if res.passed else 'FAIL'}  (summary: {res.summary or res.log})")
    elif cmd == "verify":
        bp = state.get(repo, a.id)
        stage = "final" if bp.status == "accepted" else "review"    # the slow tiers wait until the review accepts
        tiers = (a.tiers + a.tier_opts) or ["fast"] + state.pending_tiers(repo, bp, repo.code_id(), stage)
        if bp.is_spike and not a.record:
            # the project's tiers build the project, which a spike's standalone code isn't part of; running them
            # only fails, and each failure counts toward the retry cap
            own = set(bp.lst("verify"))
            skipped = [t for t in tiers if t not in own]
            tiers = [t for t in tiers if t in own]
            if skipped:
                out(f"  {', '.join(skipped)}: skipped, {bp.id} is a spike outside the project build; run it the way "
                    f"its Method says and record the results in worklog.md")
            if not tiers:
                return
        deferred = [t for t in tiers if t in (repo.config.get("on_demand_tiers") or [])]
        if deferred and not a.record:
            # a release check: the whole project, when the human asks; never one blueprint's run
            out(f"  {', '.join(deferred)}: runs on the whole project when the human asks, before a release, not per "
                f"blueprint; skipped (treat it as deferred)")
            tiers = [t for t in tiers if t not in deferred]
            if not tiers:
                return
        if a.record:
            code = a.commit or repo.code_id()
            for t in tiers:
                out(f"  {t}: {a.record} recorded on {code}")
                for m in state.record_verify(repo, bp.id, t, a.record, code, a.by, errors=a.errors):
                    out("  " + m)
        else:
            verify.verify_blueprint(repo, bp.id, list(dict.fromkeys(tiers)), ask=ask, out=out)
    elif cmd == "call":
        ev = {"type": "call", "by": a.by}
        for k in ("cli", "model", "effort"):
            if getattr(a, k):
                ev[k] = getattr(a, k)
        tok = {k: v for k, v in (("in", a.tokens_in), ("out", a.tokens_out), ("cached", a.tokens_cached)) if v is not None}
        if tok:
            ev["tokens"] = tok
        if a.duration is not None:
            ev["duration_s"] = a.duration
        state.get(repo, a.id).log(ev)
        out("call logged")
    elif cmd == "work":
        out(roles.work(repo, a.id, a.interactive, a.dry_run, a.over_budget, out, a.proxy, a.cli, a.model))
    elif cmd == "review":
        out(roles.review(repo, a.id, a.dry_run, a.over_budget, out, a.proxy, a.anyway))
    elif cmd == "create":
        if a.dry_run:
            out(roles.create(repo, " ".join(a.message), not a.headless, a.dry_run, out))
        else:
            from . import dash
            out(dash.create(repo, " ".join(a.message), ask, out))
    elif cmd == "links":
        if a.clone:
            done = links.clone_missing(repo, None if a.yes else ask, out)
            out("\n".join(done) or "nothing cloned")
        rows = links.link_rows(repo)
        if not rows:
            out("no linked repos (add `links:` to .daedalus/config.yaml, e.g. engine: {path: ../Kalopsia_Engine, "
                "url: https://github.com/<you>/Kalopsia_Engine.git})")
        for r in rows:
            where = (f"{r['path']}  on {r['branch'] or '?'}" if r["here"] else f"{r['path']}  (not here)")
            out(f"{r['alias']:<10} {where}  url {r['url'] or '-'}"
                + "".join(f"\n           ! {p}" for p in r["problems"]))
    elif cmd == "doctor":
        from . import doctor
        results = doctor.checks(repo, a.login)
        if out is print:
            ui.console.print(doctor.render(results))
        else:
            for c in results:
                out(f"{c.status:>4}  {c.name}: {c.detail}" + (f"  (fix: {c.fix})" if c.fix else ""))
        bad = [c for c in results if c.status == "fail"]
        out(f"\n{len(bad)} problem{'s' if len(bad) != 1 else ''}" + (": fix those first" if bad else "; all set")
            + ("" if a.login else ". `daedalus doctor --login` also tests the agent logins (one tiny call each)."))
    elif cmd == "execute":
        from . import dash
        out(dash.execute(repo, a.id, ask, out))
    elif cmd == "patch":
        from . import dash
        out(dash.patch(repo, " ".join(a.message), ask, out))
    elif cmd == "plan":
        from . import dash
        out(dash.plan(repo, " ".join(a.message), ask, out))
    elif cmd == "open":
        from . import dash
        out(dash.open_item(repo, a.id, ask, out) or "")
    elif cmd == "draft":
        if a.interactive or a.dry_run:
            out(roles.draft(repo, a.id, a.interactive, a.dry_run, out))
        else:
            # the dashboard's path: Daedalus creates the blueprints first and the architect's step budget grows
            # with their number (the old path ran every draft under the plain architect cap and got cut off)
            if read_doc(state.get_intake(repo, a.id))[0].get("status") != "approved":
                raise Refused(f"{a.id} isn't approved; approve the breakdown first (/approve {a.id})")
            new = roles.draft_headless(repo, a.id, out)
            out(f"{len(new)} drafts:")
            for b in new:
                errs = state.validate(b)
                out(f"  {b.id} {b.meta.get('title')}: " + ("ready for approval" if not errs and not b.has_open_questions()
                                                          else "; ".join(errs) or "has open questions"))
    elif cmd == "setup":
        raise Refused(f"{repo.top.name} is already set up (it has .daedalus/). `daedalus init` profiles it again")
    elif cmd == "init":
        out(roles.init(repo, True, a.dry_run, out))
    elif cmd == "merge":
        out(roles.merge(repo, a.id, out, push=True if a.push else False if a.no_push else None,
                        leave_out=a.leave_out, by=a.by))
    elif cmd == "btw":
        from . import dash
        out(dash.btw(repo, " ".join(a.message), ask, out))
    elif cmd == "requeue":
        out(state.requeue(repo, a.id, a.note))
    elif cmd == "push":
        from . import gitops
        out(gitops.push(repo))
    elif cmd == "cleanup":
        from . import gitops
        if a.yes:
            done = gitops.cleanup(repo, a.days)
            out("\n".join(done) or "nothing to clean up")
        else:
            plan = gitops.cleanup_plan(repo, a.days)
            out("\n".join(f"  would {'delete branch' if k == 'branch' else k}: {t}" for k, t in plan)
                + "\n  daedalus cleanup --yes does it" if plan else "nothing to clean up")
    elif cmd == "precheck":
        out(checks.render(checks.precheck(repo, a.id)))
    elif cmd == "pack":
        bp = state.get(repo, a.id)
        diff = repo.diff_text(checks.diff_base(repo, bp), 120000) if a.role == "reviewer" else None
        p = packs.build(repo, a.role, bp, diff=diff)
        path = packs.write(repo, p, f"{bp.id}-{a.role}", allow_over=True)
        over = packs.check_budgets(repo, p)
        out(packs.describe(repo, p))
        out(f"written: {roles.rel(repo, path)}" + (f"\nOVER BUDGET: {'; '.join(over)}" if over else ""))
    elif cmd == "nav":
        if a.action == "check":
            f = nav.check(repo)
            out("nav: clean" if not f else "\n".join(f"  {x}" for x in f))
        elif a.action == "sync":
            changes = nav.sync(repo, write=not a.dry_run)
            out("\n".join(changes) if changes else "nav: edges already match the code")
            if a.dry_run:
                out("(dry run: nothing written)")
        else:
            out(", ".join(nav.impact(repo, a.nodes)) or "no downstream nodes")
    elif cmd == "resume":
        out(resume_view(repo, state.get(repo, a.id)))
    elif cmd == "watch":
        watch(repo, a.id, out)
    elif cmd == "replay":
        replay(repo, a.id, a.which, out)


# ---------- shell ----------

COMMANDS = ["execute", "plan", "patch", "doctor", "links", "status", "metrics", "new", "approve", "mark", "note", "call", "verify", "work", "review", "create", "draft",
            "init", "merge", "push", "cleanup", "requeue", "btw", "precheck", "pack", "nav", "resume", "watch", "replay", "proxy", "run", "record", "help", "quit"]


def _session(repo: Repo):
    if not sys.stdin.isatty():
        return None   # piped input: plain input() reads it line by line
    try:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.completion import WordCompleter
        from prompt_toolkit.history import FileHistory
    except ImportError:
        return None

    def words():
        ids = [b.id for b in state.all_blueprints(repo)]
        ids += [p.stem for p in (repo.root / "work").glob("INTAKE-*.md")]
        return [f"/{c}" for c in COMMANDS] + ids + ["fast", "full", "visual", "check", "sync", "impact"]

    class Dyn(WordCompleter):
        def get_completions(self, document, complete_event):
            self.words = words()
            yield from super().get_completions(document, complete_event)

    return PromptSession(history=FileHistory(str(repo.cache / "history")),
                         completer=Dyn([], ignore_case=True, sentence=True))


SHELL_HELP = """Type an id (BP-003, INTAKE-002, or a plan's name) to open it: why it's where it is, what I'd
recommend, and a choice of options. Enter takes the recommended one.

  plain words        talk to Daedalus like a project manager: it reads you against the board and does it, then
                     looks at what happened and finishes the job or tells you what's left. "approve BP-003 &
                     004", "drop the copies", "BP-001 looks good, merge it", "give me the questions for BP-002"
                     (a wizard), "what's next?", "add moss to the bark" (new work, to the architect). It only
                     does what you asked. Its questions stay in For you until you answer ("answer").
  /execute [BP]      run everything planned, or one blueprint, in the background; keep going meanwhile (/stop)
  /create <idea>     the architect breaks it into blueprints and asks what it needs to know
  /patch <tiny fix>  straight to the worker, no architect call, cheaper review (small, low-risk changes only)
  /plan <idea>       start or change a plan document ("add to the rewrite plan that ...")
  /btw [BP] <words>  a quick chat: the architect about the project, or the reviewer about a blueprint's review;
                     follow up as long as you like, Enter ends it; a suggestion it makes becomes a choice
  /merge <BP>        commit only that blueprint's files (asks before pushing)  ·  /push  ·  /cleanup

  Enter on its own redraws the dashboard. The old commands still work: /verify, /review, /merge, /metrics,
  /replay, /nav, /precheck ... (/commands lists them). /quit leaves."""


def shell(repo: Repo, first_msg: str = "") -> int:
    from . import dash
    ctx = Ctx(repo, True)
    sess = _session(repo)
    dash.BACKGROUND = True      # /execute runs in its own process; you keep steering meanwhile

    def ask(prompt: str) -> str:
        return sess.prompt(prompt) if sess else input(prompt)

    safe = answer_or_refuse(ask)

    def draw(msg: str = ""):
        ui.console.print()
        ui.console.print(dash.dashboard(repo))
        # last, right above the prompt: what happened, the architect's questions, and everything waiting on you
        box = dash.for_you(repo, msg)
        if box:
            ui.console.print()
            ui.console.print(box)

    draw(first_msg)
    while True:
        try:
            line = ask("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not line:
            draw()
            continue
        slash = line.startswith("/")
        bare = line.lstrip("/")
        verb, _, rest = bare.partition(" ")
        verb = verb.lower()
        if verb in ("quit", "exit", "q") and (slash or not rest.strip()):
            return 0
        if verb in ("help", "?") and (slash or not rest.strip()):
            print(SHELL_HELP)
            continue
        if verb == "commands":
            print(build_parser().format_help())
            continue
        msg = None
        try:
            if dash.looks_like_id(repo, bare):
                msg = dash.open_item(repo, bare, safe, print)
            elif slash and verb in ("execute", "exec", "go"):
                msg = dash.start_background(repo, rest.strip() or None)
            elif slash and verb == "stop":
                msg = dash.stop_background(repo)
            elif slash and verb == "create" and rest.strip():
                msg = dash.create(repo, rest.strip(), safe, print)
            elif slash and verb == "plan" and rest.strip():
                msg = dash.plan(repo, rest.strip(), safe, print)
            elif slash and verb == "patch" and rest.strip():
                msg = dash.patch(repo, rest.strip(), safe, print)
            elif slash and verb == "btw" and rest.strip():
                msg = dash.btw(repo, rest.strip(), safe, print)
            elif slash or (verb in COMMANDS and not rest.strip()):
                run(ctx, shlex.split(bare, posix=True), ask=safe)
            else:
                # plain words: the architect reads them against the board and says what to do
                msg = dash.plain(repo, line, safe, print, lambda argv: run(ctx, argv, ask=safe))
        except Refused as e:
            print(f"refused: {e}")
        except ValueError as e:
            print(f"can't read that: {e}")
        except SystemExit:
            pass   # argparse already printed usage
        except KeyboardInterrupt:
            print("\ninterrupted")
        try:    # words typed at a choice that could only take a letter: Daedalus acts on them now
            more = dash.drain_queued(repo, safe, print, lambda argv: run(ctx, argv, ask=safe))
            msg = "\n".join(m for m in (msg, more) if m)
        except Refused as e:
            print(f"refused: {e}")
        draw(msg or "")
        sys.stdout.flush()


def answer_or_refuse(ask):
    """Wrap a prompt so end of input refuses the command instead of crashing or looping. On Windows a
    redirected-empty stdin (NUL) still reports isatty(), so a one-shot command can reach a prompt."""
    def wrapped(prompt: str) -> str:
        try:
            return ask(prompt)
        except EOFError:
            raise Refused("no answer (end of input); run it in a terminal, or pass --yes where there is one")
    return wrapped


def setup_command(a) -> int:
    """`daedalus setup [folder]`: copy the core in, add the pointer block, git init if needed; then init for an
    existing codebase (asked first: it's an architect session), or a starter project.md for a new one."""
    from . import setup as su
    target = Path(a.path or ".")
    core = su.core_dir(a.core)
    su.plan(target)                    # refuses before anything is printed or written
    print(f"Setting up Daedalus in {target.resolve()}")
    res = su.run(target, core, git_init=not a.no_git)
    if res["existing"]:
        print(f"\n  Found {res['sources']}{'+' if res['sources'] >= 200 else ''} source files: an existing codebase. "
              f"Next is `daedalus init`: the architect reads the code and drafts .daedalus/project.md (stack, build "
              f"and verify commands) and the nav map, and asks about anything it can't tell.")
        go = a.init
        if go is None and ui.stdin_is_terminal():
            go = (input("  Run init now? It opens a Claude session (architect, Opus) [Y/n] ").strip().lower()
                  in ("", "y", "yes"))
        if go:
            from . import roles
            os.chdir(res["top"])
            print(roles.init(Repo.find(res["top"]), True, False, print))
        else:
            print(f"  Later: cd \"{res['top']}\" and run `daedalus init`.")
    else:
        print("\n  A new project (no code yet), so there's nothing for init to profile. Fill in "
              ".daedalus/project.md as it takes shape (at least the build and verify commands before the first "
              "blueprint runs) and set confirmed: true. Then `daedalus` and say what to build.")
    print("  Review .daedalus/project.md, then set confirmed: true. `daedalus doctor` checks the rest.")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if argv[:1] == ["setup"]:          # the one command that runs before there is a .daedalus/
        try:
            return setup_command(build_parser().parse_args(argv))
        except Refused as e:
            print(f"refused: {e}", file=sys.stderr)
            return 2
    try:
        repo = Repo.find()
    except Refused as e:
        if argv[:1] in (["--version"], ["-h"], ["--help"]):
            build_parser().parse_args(argv)
        print(f"daedalus: {e}", file=sys.stderr)
        return 2
    if not argv:
        return shell(repo)
    if not argv[0].startswith("-") and argv[0] not in build_parser()._subparsers._group_actions[0].choices:
        # `daedalus approve BP-001 and show me BP-003` from PowerShell: plain words, then the dashboard
        from . import dash
        try:
            safe = answer_or_refuse(input)
            msg = dash.plain(repo, " ".join(argv), safe, print,
                             lambda av: run(Ctx(repo, ui.stdin_is_terminal()), av, ask=safe))
        except Refused as e:
            print(f"refused: {e}", file=sys.stderr)
            msg = ""
        if ui.stdin_is_terminal() and sys.stdout.isatty():
            return shell(repo, msg or "")    # its first draw ends with the For you block
        box = dash.for_you(repo, msg or "")
        if box:
            ui.console.print(box)
        return 0
    try:
        run(Ctx(repo, ui.stdin_is_terminal()), argv, ask=answer_or_refuse(input))
    except Refused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
