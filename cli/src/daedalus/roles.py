"""Role commands: /work, /review, /create, /draft, /init, /merge. The file is the handoff: after every
agent call the CLI checks the files the role was supposed to produce, never the chat output."""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

from . import checks, events, feature, harness, links, live, nav, pack as packs, proxy, scaffold, state, ui, windows
from .repo import Refused, Repo, read_doc, section, set_field, strip_comments

EFFORT_STEPS = ["low", "medium", "high", "xhigh", "max"]


TIERS = ["patch", "low", "med", "high"]


def base_tier(bp: state.Blueprint) -> str:
    return "patch" if bp.is_patch else bp.risk


def _route_state(bp: state.Blueprint) -> tuple[str, str]:
    """(the worker's tier, why it's struggling or ""). The tier is the blueprint's risk, raised only by a step-up
    the human agreed to (a `route` event). Struggling counts only what happened since the last such decision (or
    the start of this attempt): verify failed twice, or the reviewer asked for changes."""
    ev = bp.events()
    tier = base_tier(bp)
    last_decision = -1
    for i, e in enumerate(ev):
        if e.get("type") == "route":
            last_decision = i
            if e.get("choice") == "up" and e.get("tier") in TIERS and TIERS.index(e["tier"]) > TIERS.index(tier):
                tier = e["tier"]
    start = max(last_decision + 1, len(ev) - len(bp.attempt()))
    since = ev[start:]
    fails = sum(1 for e in since if e.get("type") == "verify" and e.get("result") == "fail")
    changes = any(e.get("type") == "transition" and e.get("to") == "changes_requested" for e in since)
    why = "verify failed twice" if fails >= 2 else "the reviewer asked for changes" if changes else ""
    return tier, why


def route_tier(repo: Repo, role: str, bp: state.Blueprint | None) -> tuple[str | None, str]:
    """The routing tier a blueprint's call runs at, and why. Never higher than its risk unless the human agreed
    to a step-up (see `step_up_pending`)."""
    if not bp or bp.risk not in TIERS:
        return None, ""
    if role == "worker":
        tier, _ = _route_state(bp)
        if tier != base_tier(bp):
            return tier, f"stepped up to {tier} (you agreed)"
        return tier, "patch lane" if tier == "patch" else f"{tier} risk"
    t = base_tier(bp)
    return t, "patch lane" if t == "patch" else f"{t} risk"


def step_up_pending(repo: Repo, bp: state.Blueprint) -> dict | None:
    """When the worker is struggling and a stronger tier exists: what it would change, for the human to decide.
    Nothing escalates without that decision."""
    routes = (repo.config.get("routing") or {}).get("worker") or {}
    if not routes or base_tier(bp) not in TIERS or bp.status not in ("in_progress", "changes_requested", "approved"):
        return None
    tier, why = _route_state(bp)
    if not why or tier == "high":
        return None
    to = TIERS[TIERS.index(tier) + 1]
    base = repo.role("worker")

    def label(t):
        c = {**base, **(routes.get(t) or (routes.get("low") if t == "patch" else None) or {})}
        return " ".join(str(x) for x in (c.get("model"), c.get("effort")) if x)
    pack = next((c.get("metrics", {}).get("pack_tokens") for c in reversed(bp.events())
                 if c.get("type") == "call" and c.get("by") == "worker" and c.get("metrics")), None)
    return {"from": tier, "to": to, "why": why, "from_label": label(tier), "to_label": label(to), "pack": pack}


def decide_step_up(repo: Repo, bp: state.Blueprint, choice: str, note: str = "") -> None:
    """Record the human's call: 'up' (run the next tier from now on) or 'stay' (try again on the same one)."""
    s = step_up_pending(repo, bp)
    ev = {"type": "route", "by": "you", "choice": choice, "tier": s["to"] if s and choice == "up" else
          (s["from"] if s else bp.risk)}
    if note:
        ev["note"] = note
    bp.log(ev)


def route_summary(repo: Repo, bp: state.Blueprint) -> str:
    """"worker gpt-6.2-sol low  ·  reviewer opus low", for the views where you decide."""
    parts = []
    for role in ("worker", "reviewer"):
        c = role_cfg(repo, role, bp)
        bits = " ".join(str(x) for x in (c.get("model"), c.get("effort")) if x) or c.get("cli", "")
        parts.append(f"{role} {bits}" + (" (stepped up)" if str(c.get("_tier_why", "")).startswith("stepped up") else ""))
    return "  ·  ".join(parts) + "  (defaults; `work --cli/--model` overrides them for one run)"


def role_cfg(repo: Repo, role: str, bp: state.Blueprint | None = None) -> dict:
    """A role's harness settings for one call: its base config, then `routing.<role>.<tier>` for the
    blueprint's tier when the repo routes that role; otherwise `effort_by_risk` bumps the effort."""
    cfg = repo.role(role)
    routes = (repo.config.get("routing") or {}).get(role) or {}
    tier, why = route_tier(repo, role, bp)
    if tier and routes:
        row = routes.get(tier) or (routes.get("low") if tier == "patch" else None) or {}
        cfg.update({k: v for k, v in row.items() if v is not None})
        cfg["_tier"], cfg["_tier_why"] = tier, why
        return cfg
    bump = (repo.config.get("effort_by_risk") or {}).get(bp.risk if bp else "", 0)
    if bump and cfg.get("effort") in EFFORT_STEPS:
        i = min(len(EFFORT_STEPS) - 1, EFFORT_STEPS.index(cfg["effort"]) + int(bump))
        cfg["effort"] = EFFORT_STEPS[i]
    return cfg


def rel(repo: Repo, p: Path) -> str:
    return p.resolve().relative_to(repo.top.resolve()).as_posix()


def scope_checker(repo: Repo, bp: state.Blueprint | None):
    """rel path -> '' when it's inside the blueprint's nav nodes, else why not (same rule as precheck)."""
    if not bp or bp.is_spike:
        return None
    nodes = nav.load_nodes(repo)
    listed = set(bp.lst("nav"))

    def check(path: str) -> str:
        if path.startswith(".daedalus/") or path.startswith("/") or ":" in path or checks.is_junk(path):
            return ""
        o = nav.owner(nodes, path)
        if (o and o.id in listed) or (not o and checks.named_in(bp.text, path)):
            return ""
        return f"outside scope ({o.id})" if o else "outside scope (no node)"
    return check


GENERIC_PROGRAMS = {"powershell", "powershell.exe", "pwsh", "pwsh.exe", "cmd", "cmd.exe", "python", "python.exe",
                    "py", "python3", "bash", "sh", "uv", "uvx", "npm", "npx", "node", "git", "dotnet"}


def command_checker(repo: Repo):
    """command -> '' or 'raw build: ...' when an agent runs a verify-tier program itself instead of through
    `daedalus verify`, which keeps the raw output out of its context. Programs come from project.md's tiers,
    plus `raw_commands` in config.yaml."""
    progs = {str(x).lower() for x in (repo.config.get("raw_commands") or [])}
    verify = (repo.project_commands().get("verify") or {}) if (repo.root / "project.md").is_file() else {}
    for tier in verify:
        if tier in repo.config["human_tiers"]:
            continue
        try:
            steps = repo.tier_steps(tier)
        except Refused:
            continue
        for _, cmd in steps:
            prog = re.split(r"\s+(?=(?:[^\"]*\"[^\"]*\")*[^\"]*$)", cmd.strip(), maxsplit=1)[0].strip("\"'")
            base = re.split(r"[\\/]", prog)[-1].lower()
            if base and base not in GENERIC_PROGRAMS:
                progs.add(base)
    if not progs:
        return None

    def check(command: str) -> str:
        low = command.lower()
        if "daedalus" in low:
            return ""
        hit = next((p for p in progs if p in low), None)
        return f"raw build ({hit}): use daedalus verify" if hit else ""
    return check


def rtk_hint(harness_name: str) -> str:
    """Your Codex instructions may tell agents to prefix commands with rtk. When rtk isn't installed anywhere,
    every such command fails and costs a turn, so say so up front."""
    if harness_name != "codex" or harness.rtk_dir() or shutil.which("rtk"):
        return ""
    agents = Path.home() / ".codex" / "AGENTS.md"
    try:
        if "rtk" not in agents.read_text(encoding="utf-8", errors="replace"):
            return ""
    except OSError:
        return ""
    return "rtk is not installed on this machine: run commands without the rtk prefix."


def lean_keep(repo: Repo, cfg: dict) -> dict:
    """What a lean agent keeps of your own setup: `lean.keep` in config for every role, plus the role's own
    `keep:` (lists add up; `skills: true` in either keeps Claude's skills)."""
    base = (repo.config.get("lean") or {}).get("keep") or {}
    own = cfg.get("keep") or {}
    out: dict = {}
    for k in ("mcp", "tools", "codex_features"):
        vals = [str(x) for x in list(base.get(k) or []) + list(own.get(k) or [])]
        if vals:
            out[k] = list(dict.fromkeys(vals))
    if own.get("skills", base.get("skills")):
        out["skills"] = True
    return out


MAX_CONTEXT_PCT = 50          # a run is stopped past this share of the model's window (limits.max_context_pct)
RESUME_MAX_CONTEXT_PCT = 35   # a retry starts fresh when the last run was fuller than this


def handover(repo: Repo, bp: state.Blueprint) -> str:
    """For a fresh run after one that was stopped at a cap: what it left, in a few lines, instead of its history."""
    calls = [e for e in bp.events() if e.get("type") == "call" and e.get("by") == "worker"]
    last = calls[-1] if calls else {}
    if not last.get("capped"):
        return ""
    why = ("filled its context" if last.get("capped_by") == "context"
           else "ran into a broken environment (since fixed)" if last.get("capped_by") == "setup"
           else f"hit the step cap ({last.get('capped')} steps)")
    changed = sorted(f for f in dirty_now(repo) if not f.startswith(".daedalus/"))
    said = str(last.get("last_said") or "").strip()
    return (f"\n\nHandover: an earlier run on {bp.id} {why} and was stopped, so this is a fresh session. Its "
            f"changes are already in the working tree"
            + (": " + ", ".join(f"`{f}`" for f in changed[:20]) if changed else " (none yet)")
            + (f". Its last words: \"{said}\"" if said else "")
            + ". Open only the changed files you need, don't redo finished work, and keep your reads small "
              "(search, then read the part you need).")


def _write_meta(path: Path, meta: dict) -> None:
    path.write_text(json.dumps(meta, indent=1), encoding="utf-8")


def _call(repo: Repo, role: str, cfg: dict, prompt: str, pack_path: Path, interactive: bool,
          bp: state.Blueprint | None, dry_run: bool, out=print) -> harness.RunResult | None:
    h = harness.for_role(cfg)
    cfg["_keep"] = lean_keep(repo, cfg)
    arm = proxy.choose(repo, cfg, bp.id if bp else None, cfg.pop("_proxy_override", None))
    if arm.on:
        if h.name not in ("claude", "codex"):
            raise Refused(f"the Headroom proxy routes claude and codex only; the {role} uses {h.name}")
        cfg["_arm"] = arm
    runs = repo.cache / "runs"
    runs.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    transcript = runs / f"{bp.id if bp else 'repo'}-{role}-{stamp}.jsonl"
    pack_text = pack_path.read_text(encoding="utf-8")
    cap = ((repo.config.get("limits") or {}).get("max_steps") or {}).get(role)
    if cap and not cfg.get("max_steps"):
        cfg["max_steps"] = int(cap)
    if not interactive:
        # the pack is sent on stdin above the task; telling the agent to read the file again cost a full copy
        # of the pack in its context on every later turn
        prompt = re.sub(r"Read the context pack at (\S+) in full(?: before anything else| first)?\.?",
                        r"Your context pack is above this task, in full (it is also saved at \1). Don't open or "
                        r"re-read it.", prompt)
    hint = rtk_hint(h.name)
    if hint:
        prompt += " " + hint
    if role == "architect" and deferred_note(repo):
        prompt += deferred_note(repo) + " When drafting, don't write acceptance criteria, tasks or `verify:` " \
                                        "entries that need it."
    stdin = cfg.get("_resume_prompt") or (pack_text + "\n\n---\n\n# Task\n\n" + prompt)
    if dry_run:
        cmd = (h.interactive_cmd(cfg, prompt, repo.top) if interactive
               else h.headless_cmd(cfg, repo.top, transcript.with_suffix(".last.txt")))
        out(f"  [dry run] {role} via {h.name} ({'interactive' if interactive else 'headless'}):")
        out("    " + " ".join(f'"{c}"' if " " in c else c for c in cmd))
        out(f"    pack: {rel(repo, pack_path)} (~{packs.estimate_tokens(pack_text)} tokens)"
            + (f"; resuming session {cfg['_resume']} instead, with a ~{packs.estimate_tokens(stdin)}-token follow-up"
               if cfg.get("_resume") else ""))
        out(f"    proxy: {arm.name} ({arm.reason})" + (f", routed to {arm.url}" if arm.on else ""))
        out(f"    prompt: {prompt[:300]}")
        return None
    proxy.ensure(repo, arm, out)
    saved_before = proxy.tokens_saved(arm.url) if arm.on else None
    who = " · ".join(x for x in (role, h.name, cfg.get("model"), f"effort {cfg['effort']}" if cfg.get("effort") else "",
                                 "interactive" if interactive else "",
                                 f"via headroom ({arm.reason})" if arm.on else "",
                                 cfg.get("_tier_why") if str(cfg.get("_tier_why", "")).startswith("stepped up")
                                 else "") if x)
    title = f"{bp.id}  {bp.meta.get('title', '')}" if bp else role
    meta_path = transcript.with_suffix(".meta.json")
    meta = {"bp": bp.id if bp else None, "role": role, "harness": h.name, "model": cfg.get("model"),
            "effort": cfg.get("effort"), "title": title, "who": who, "status": bp.status if bp else None,
            "pid": os.getpid(), "started": state.now(), "started_epoch": time.time(), "done": False,
            "mode": "interactive" if interactive else "headless", "proxy": arm.name}
    _write_meta(meta_path, meta)
    run = events.Run(h.name, role, repo.top, scope_checker(repo, bp), command_checker(repo))
    run.base_tokens = packs.estimate_tokens(stdin)
    run.window = windows.context_window(repo.config, h.name, cfg.get("model"))
    pct = int((repo.config.get("limits") or {}).get("max_context_pct", MAX_CONTEXT_PCT) or 0)
    if pct and run.window and not interactive:
        cfg["max_context"] = run.window * pct // 100
    try:
        if interactive:
            out(f"  {who}: handing the terminal to {h.name}; the summary follows when it exits")
            res = h.interactive(cfg, prompt, repo.top)
            run.close(res.exit_code)
            res.run = run
        else:
            with ui.RunView(run, title, who, bp.status if bp else None, say=not cfg.get("_prints_reply")) as view:
                writer = live.LiveWriter(repo, run, meta, view.on_act)
                try:
                    res = h.headless(cfg, stdin, repo.top, transcript, run, on_act=writer)
                finally:
                    writer.snapshot(done=True)
    finally:
        meta.update(done=True, finished=state.now())
        _write_meta(meta_path, meta)
    meta.update(exit=res.exit_code, duration_s=round(res.duration_s, 1), interrupted=res.interrupted)
    _write_meta(meta_path, meta)
    ev = {"type": "call", "by": role, "cli": h.name, "duration_s": round(res.duration_s, 1),
          "exit": res.exit_code, "mode": "interactive" if interactive else "headless"}
    for k in ("model", "effort"):
        if cfg.get(k):
            ev[k] = cfg[k]
    if cfg.get("_tier"):
        ev["tier"] = cfg["_tier"]
        if cfg.get("_tier_why", "").startswith("stepped up"):
            ev["tier_note"] = cfg["_tier_why"]
    if res.usage:
        ev["tokens"] = res.usage
    if res.cost_usd is not None:
        ev["cost_usd"] = res.cost_usd
    if res.interrupted:
        ev["interrupted"] = True
    ev["proxy"] = arm.name
    ev["proxy_reason"] = arm.reason
    if arm.on:
        saved_after = proxy.tokens_saved(arm.url)
        if saved_before is not None and saved_after is not None and saved_after >= saved_before:
            # the proxy's own count; it includes any other traffic through the same proxy meanwhile
            ev["proxy_saved_tokens"] = saved_after - saved_before
    if not interactive:
        ev["transcript"] = str(transcript)
        ev["metrics"] = events.analyze(run, packs.estimate_tokens(pack_text))
        if run.session:
            ev["session"] = run.session
        if res.resumed:
            ev["resumed"] = cfg.get("_resume")
            if cfg.get("_resume_from"):
                ev["resumed_from"] = cfg["_resume_from"]
        if res.capped:
            ev["capped"] = (cfg.get("max_steps") if res.capped_by == "steps" else cfg.get("max_context")
                            if res.capped_by == "context" else len(res.run.rows) if res.run else 0)
            ev["capped_by"] = res.capped_by
            ev["last_said"] = (res.last_message or "")[-600:]
    res.metrics = ev.get("metrics")
    if bp:
        fix_encoding(bp.dir)
        bp.log(ev)
    else:
        log_repo_call(repo, ev)
    return res


def fix_encoding(folder: Path) -> list[str]:
    """Agents on Windows sometimes write a line in the ANSI codepage (PowerShell's Add-Content, Set-Content), and
    every later read of that file as UTF-8 crashes. Re-save such lines as UTF-8 (read as cp1252) so the
    blueprint's records stay readable. Returns the files it fixed."""
    fixed = []
    for p in folder.glob("*"):
        if p.suffix not in (".md", ".yaml", ".yml", ".txt") or not p.is_file():
            continue
        raw = p.read_bytes()
        try:
            raw.decode("utf-8")
            continue
        except UnicodeDecodeError:
            pass
        lines = []
        for line in raw.split(b"\n"):
            try:
                lines.append(line.decode("utf-8"))
            except UnicodeDecodeError:
                lines.append(line.decode("cp1252", errors="replace"))
        p.write_bytes("\n".join(lines).encode("utf-8"))
        fixed.append(p.name)
    return fixed


def changed_rows(repo: Repo, run, before: set[str], scope) -> list[tuple]:
    """(path, verb, added, removed, flag) for what this run changed: files the agent reported editing, plus
    files that became dirty during the run (agents also edit through shell commands)."""
    files = dict(run.files()) if run else {}
    after = dirty_now(repo)
    for f in sorted(after - before):
        files.setdefault(f, "edit")
    prints = getattr(before, "prints", None)
    if prints:
        for f in sorted(after & before):
            if f in prints and prints[f] != after.prints.get(f):
                files.setdefault(f, "edit")      # already dirty, and this run changed it again
    files = {f: v for f, v in files.items() if not f.startswith(".daedalus/")}
    stats: dict[str, tuple[int, int]] = {}
    if files and repo.is_git():
        for line in repo.git("diff", "--numstat", "HEAD", "--", *files, check=False).splitlines():
            parts = line.split("\t")
            if len(parts) == 3 and parts[0].isdigit():
                stats[parts[2]] = (int(parts[0]), int(parts[1]))
    rows = []
    for f, verb in files.items():
        add, rem = stats.get(f, (None, None))
        p = repo.top / f
        if add is None and p.is_file() and verb == "write":
            try:
                add = len(p.read_text(encoding="utf-8", errors="replace").splitlines())
            except OSError:
                pass
        if not p.exists():
            verb = "delete"
        rows.append((f, verb, add, rem, scope(f) if scope else ""))
    return rows


class Dirty(set):
    """The dirty files, plus a fingerprint of each one's content, so a run's edit to a file that was already
    dirty still shows (a worker editing through shell commands reports no file edits of its own)."""
    def __init__(self, files=(), prints: dict | None = None):
        super().__init__(files)
        self.prints = prints or {}


HASH_MAX = 8 * 1024 * 1024   # bigger dirty files (art, captures) are compared by size and time only


def _fingerprint(p: Path):
    try:
        st = p.stat()
        if st.st_size > HASH_MAX:
            return (st.st_size, st.st_mtime_ns)
        import hashlib
        return hashlib.blake2b(p.read_bytes(), digest_size=16).hexdigest()
    except OSError:
        return None


def dirty_now(repo: Repo) -> Dirty:
    if not repo.is_git():
        return Dirty()
    files = repo.changed_files(None)
    return Dirty(files, {f: _fingerprint(repo.top / f) for f in files})


def card(repo: Repo, bp: state.Blueprint | None, role: str, res, outcome: str, ok, before: set[str],
         notes: list[str] | None = None) -> None:
    run = res.run if res else None
    scope = scope_checker(repo, bp)
    files = changed_rows(repo, run, before, scope)
    if bp and role == "worker" and files:
        # what the merge commit takes: only files this blueprint's runs changed, never the rest of the tree
        bp.log({"type": "files", "by": "worker", "files": [r[0] for r in files if r[1] != "read"],
                "already_dirty": sorted(r[0] for r in files if r[0] in before)})
    notes = list(notes or [])
    if any(r[4] for r in files):
        notes.append("Files outside the blueprint's nav nodes need a scope note in worklog.md, or precheck fails.")
    if res and res.transcript:
        notes.append(f"replay: daedalus replay {bp.id if bp else 'repo'}")
    blocked = ""
    nxt = None
    if bp:
        bp = state.reload(bp)
        log = bp.dir / "worklog.md"
        if log.is_file():
            blocked = section(strip_comments(log.read_text(encoding="utf-8")), "Blocked")
        n = state.next_step(repo, bp, links.status_map(repo),
                            repo.code_id() if bp.status == "implemented" else None)
        nxt = n[1] if n else None
    title = f"{bp.id}  {bp.meta.get('title', '')}" if bp else role
    ui.console.print(ui.summary_card(f"{title}   ({role} done)", outcome, ok, run, files, blocked, nxt, notes,
                                     getattr(res, "metrics", None) if res else None))


def log_repo_call(repo: Repo, ev: dict) -> None:
    with (repo.cache / "calls.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": state.now(), **ev}) + "\n")


# ---------- worker ----------

def _is_blocked(bp: state.Blueprint) -> bool:
    p = bp.dir / "worklog.md"
    text = strip_comments(p.read_text(encoding="utf-8")) if p.is_file() else ""
    return bool(re.search(r"(?m)^## Blocked\s*$", text))


def setup_check(repo: Repo) -> None:
    """Before a worker run spends anything: the python it gets is the project's, and every verify program exists
    where the agents and verify will look. A broken setup fails every step, so refuse with the fix instead."""
    from . import doctor, harness
    probs = harness.agent_python_problems() + [f"{c.name}: {c.detail}" for c in doctor._verify_programs(repo)
                                               if c.status == "fail"]
    if probs:
        raise Refused("the worker's setup is broken, so the run would fail on every step:\n  " + "\n  ".join(probs)
                      + "\n`daedalus doctor` shows the fix for each")


def deferred_note(repo: Repo) -> str:
    """Tiers that run on the whole project when the human asks (before a release), never per blueprint. A
    blueprint drafted earlier may still name them; nobody should run them or hold work for them."""
    tiers = list(repo.config.get("on_demand_tiers") or [])
    if not tiers:
        return ""
    t = " and ".join(f"`{x}`" for x in tiers)
    return (f" The {t} check runs on the whole project only when the human asks, before a release, not per "
            f"blueprint. Don't run it, and treat an acceptance criterion or task that asks for it as deferred to "
            f"that release check (say so in the worklog or review), never as a reason to hold or send back the work.")


def work(repo: Repo, bp_id: str, interactive: bool = False, dry_run: bool = False, over_budget: bool = False,
         out=print, proxy_override: str | None = None, harness: str | None = None, model: str | None = None) -> str:
    bp = state.get(repo, bp_id)
    if not dry_run and bp.status in ("approved", "changes_requested", "escalated", "in_progress"):
        # a proxy that's down refuses the call; check before the status moves, not after
        proxy.ensure(repo, proxy.choose(repo, repo.role("worker"), bp.id, proxy_override), out)
        setup_check(repo)
    if bp.status in ("approved", "changes_requested", "escalated"):
        if not dry_run:
            state.transition(repo, bp.id, "in_progress", "cli")
            bp = state.get(repo, bp.id)
    elif bp.status != "in_progress":
        raise Refused(f"{bp.id} is '{bp.status}'; /work needs approved, changes_requested or in_progress")
    cfg = role_cfg(repo, "worker", bp)
    if harness:   # the steerer picks the harness per work item (--cli codex), over config
        cfg["cli"] = harness
        cfg.pop("model", None)
    if model:
        cfg["model"] = model
    if proxy_override:
        cfg["_proxy_override"] = proxy_override
    session, why = resume_plan(repo, bp, cfg)
    p = packs.build(repo, "worker", bp)
    path = packs.write(repo, p, f"{bp.id}-worker", over_budget)
    across = None
    if not session and not interactive:
        across = related_session(repo, bp, cfg)
    if session and not interactive:
        cfg["_resume"] = session
        cfg["_resume_prompt"] = resume_prompt(repo, bp) + deferred_note(repo)
        out(f"  resuming the worker's last session ({why}): it keeps its context, so it doesn't re-read the repo")
    elif across:
        cfg["_resume"], cfg["_resume_from"] = across["session"], across["bp"]
        cfg["_resume_prompt"] = across_prompt(repo, bp, across["bp"], p) + deferred_note(repo)
        out(f"  continuing the worker's session from {across['bp']} ({across['why']}): the shared context is "
            f"already there, so only {bp.id}'s part of the pack is sent")
    folder = rel(repo, bp.dir)
    blocked_before = _is_blocked(bp)
    before = dirty_now(repo)
    linked_before = links.snapshot(repo)     # a worker may never edit a linked repo: see what the run changes there
    prompt = (f"You are the Daedalus worker for {bp.id}. Read the context pack at {rel(repo, path)} in full before "
              f"anything else. The files the blueprint names are in it as they are now: don't re-read those, only "
              f"files it doesn't include. Implement the blueprint following your role file. Work in this checkout on the "
              f"current branch: don't create or switch branches and don't commit; Daedalus and the human handle git. "
              f"While iterating, run `daedalus verify {bp.id} fast` (it runs the project's fast tier and records "
              f"the result). Don't run the project's other test or build commands yourself: inside your sandbox "
              f"they can fail for reasons that aren't the code (temp folders, locked files), and each failure costs "
              f"a turn. When you finish, Daedalus runs the remaining tiers outside the sandbox and sends you any "
              f"failures. When done, append an entry to "
              f"{folder}/worklog.md and write {folder}/nav-delta.yaml (templates in .daedalus/templates/). Never "
              f"edit any status field. Block (a '## Blocked' section with a question, format in DAEDALUS.md) only "
              f"for a decision about the work itself, not for your sandbox or tooling." + deferred_note(repo))
    if bp.is_patch:
        cap = patch_max_files(repo)
        prompt += (f" This is a PATCH: a tiny change with no architect spec, so the request in the blueprint's Goal "
                   f"is the whole brief. Make the smallest change that does it, touching at most {cap} files, with "
                   f"a test if it adds logic. List every file you changed in the worklog, and write nav-delta.yaml "
                   f"entries for the nav nodes those files belong to. If it needs more files or a design decision, "
                   f"stop with a '## Blocked' question offering to hand it to the architect as a full blueprint.")
    base_prompt = prompt
    if not session and not across:
        prompt += handover(repo, bp)
    res = _call(repo, "worker", cfg, prompt, path, interactive, bp, dry_run, out)
    if res is None:
        return "dry run"
    if res.resumed and res.exit_code != 0 and not (res.run and res.run.rows) and not res.interrupted:
        out("  the session couldn't be resumed; starting a fresh run")
        cfg.pop("_resume", None)
        cfg.pop("_resume_prompt", None)
        cfg.pop("_resume_from", None)
        res = _call(repo, "worker", cfg, prompt, path, interactive, bp, dry_run, out)
    bp = state.reload(bp)
    if res.capped and res.capped_by == "context" and not dry_run:
        # once: a fresh session with a short handover carries on more cheaply than the full one would
        out(f"  the worker's context passed {cfg.get('max_context', 0) // 1000}k tokens; starting a fresh session "
            f"with a short handover")
        for k in ("_resume", "_resume_prompt", "_resume_from"):
            cfg.pop(k, None)
        res = _call(repo, "worker", cfg, base_prompt + handover(repo, bp), path, interactive, bp, dry_run, out)
        bp = state.reload(bp)
    if res.capped and res.capped_by == "setup":
        errs = "\n".join((res.run.errors if res.run else [])[-1:])
        msg, ok = (f"{bp.id}: stopped early, the worker's environment is broken (not the work); still "
                   f"in_progress.\n{errs}\nFix the setup (`daedalus doctor` checks it), then /work {bp.id}"), False
    elif res.capped:
        what = ("filled its context again" if res.capped_by == "context"
                else f"hit the step cap ({cfg.get('max_steps')} steps)")
        msg, ok = (f"{bp.id}: the worker {what} and was stopped; still in_progress. Look at "
                   f"`daedalus replay {bp.id}` before running it again"), False
    elif res.interrupted:
        msg, ok = f"{bp.id}: run stopped; still in_progress. /work {bp.id} picks it up again", None
    elif res.exit_code not in (0, None) and res.run and res.run.errors and not dirty_now(repo) - before:
        # the agent itself failed (a usage limit, a login, a network error) before doing anything: say that,
        # not a missing worklog
        err = res.run.errors[-1].strip()
        limit = re.search(r"usage limit|rate limit|quota|credits", err, re.I)
        msg, ok = (f"{bp.id}: the worker couldn't run: {err[:300]}"
                   + (" Nothing was spent on the work; /execute carries on once the limit resets." if limit
                      else f" Nothing was changed; /work {bp.id} tries again.")), False
    elif stopped_by_limit(res.last_message):
        # the agent exited cleanly but said it stopped at its usage limit: the work is not done, whatever the
        # worklog holds
        msg, ok = (f"{bp.id}: the worker stopped at its usage limit; still in_progress. /work {bp.id} carries on "
                   f"once the limit resets (its worklog handoff says where)"), False
    elif _is_blocked(bp) and not blocked_before:
        state.transition(repo, bp.id, "escalated", "cli", "worker reported blocked")
        msg, ok = f"{bp.id}: worker is blocked; escalated to you (see worklog.md)", False
    else:
        try:
            if state.reload(bp).status != "implemented":     # a verify that passed meanwhile may have moved it
                state.transition(repo, bp.id, "implemented", "worker")
            msg, ok = f"{bp.id}: implemented", True
        except Refused as e:
            msg, ok = f"{bp.id}: still in_progress ({e})", False
    elsewhere, theirs = links.edits_since(repo, linked_before)
    if theirs:
        msg += (". A linked repo changed meanwhile, taken as its own blueprints' work ("
                + "; ".join(f"{a}: {', '.join(ids)} running" for a, ids in theirs.items()) + ")")
    if elsewhere:
        bp.log({"type": "linked_edits", "by": "worker", "edits": elsewhere})
        msg += (". It also edited a linked repo (" + "; ".join(f"{a}: {', '.join(f[:4])}" for a, f in elsewhere.items())
                + "): that belongs in a blueprint there, and precheck fails until it's undone")
        ok = False
    card(repo, bp, "worker", res, msg, ok, before)
    return msg


LIMIT_RE = re.compile(r"\b(usage|rate) limit (was |has been |is )?(reached|hit)|\bhit (your|the|its) (usage |rate )?limit"
                      r"|\blimit reached\b", re.I)


def stopped_by_limit(last_message: str | None) -> bool:
    """True when the agent's own last words say a usage limit stopped it. Only the opening of the message counts,
    so a worker that built a rate limiter and mentions one in its summary is not mistaken for a stopped run."""
    return bool(LIMIT_RE.search((last_message or "").strip()[:300]))


MAX_RESUMES = 2


def resume_plan(repo: Repo, bp: state.Blueprint, cfg: dict) -> tuple[str | None, str]:
    """(session to resume, why) for a retry, or (None, why not). A retry that resumes keeps the worker's
    context, so it doesn't spend a dozen turns re-reading the pack and the repo. Only on the same model (a
    different one can't use the old session's cache), only after a clean finish, and fresh again after a few
    resumes in a row so the context doesn't grow without bound."""
    if (repo.config.get("limits") or {}).get("resume") is False:
        return None, "resume is off"
    calls = [e for e in bp.events() if e.get("type") == "call" and e.get("by") == "worker"]
    if not calls:
        return None, "first run"
    last = calls[-1]
    if not last.get("session"):
        return None, "no session recorded"
    if last.get("interrupted") or last.get("capped") or last.get("exit") not in (0, None):
        return None, "the last run didn't finish cleanly"
    if (last.get("cli"), last.get("model")) != (cfg.get("cli"), cfg.get("model")):
        return None, "the model changed"
    pct = int((last.get("metrics") or {}).get("context_pct") or 0)
    limit_pct = int((repo.config.get("limits") or {}).get("resume_max_context_pct", RESUME_MAX_CONTEXT_PCT))
    if pct > limit_pct:
        return None, f"the last run already used {pct}% of the window"
    streak = 0
    for e in reversed(calls):
        if not e.get("resumed"):
            break
        streak += 1
    limit = int((repo.config.get("limits") or {}).get("max_resumes", MAX_RESUMES))
    if streak >= limit:
        return None, f"fresh after {streak} resumes"
    return str(last["session"]), "same model, last run finished"


ACROSS_MAX_CONTEXT_PCT = 35   # a session already fuller than this starts fresh: each turn re-sends all of it
ACROSS_MAX_AGE_S = 2 * 3600   # older sessions have lost their prompt cache, so resuming saves less


def _age_s(ts: str | None) -> float:
    try:
        return time.time() - datetime.strptime(str(ts), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return float("inf")


def related_session(repo: Repo, bp: state.Blueprint, cfg: dict) -> dict | None:
    """For a blueprint's first worker run: the session of a related blueprint's worker (this one is blocked by
    it, or they share a nav node or an intake) to continue instead of starting fresh, so the worker doesn't
    re-read the manual, the project and the same files. Only a recent, clean run on the same model whose
    context is still small, and never two hand-offs in a row."""
    if (repo.config.get("limits") or {}).get("resume_across") is False:
        return None
    if any(e.get("type") == "call" and e.get("by") == "worker" for e in bp.events()):
        return None
    mine_nav, mine_intake, deps = set(bp.lst("nav")), set(bp.lst("intake")), set(bp.lst("blocked_by"))
    best = None
    for other in state.all_blueprints(repo):
        if other.id == bp.id:
            continue
        why = ("it builds on " + other.id if other.id in deps
               else "same nav node" if mine_nav & set(other.lst("nav"))
               else "same intake" if mine_intake & set(other.lst("intake")) else "")
        if not why:
            continue
        calls = [e for e in other.events() if e.get("type") == "call" and e.get("by") == "worker"]
        if not calls:
            continue
        last = calls[-1]
        m = last.get("metrics") or {}
        if (not last.get("session") or last.get("interrupted") or last.get("capped")
                or last.get("exit") not in (0, None) or last.get("resumed_from")
                or (last.get("cli"), last.get("model")) != (cfg.get("cli"), cfg.get("model"))
                or int(m.get("context_pct") or 100) > int((repo.config.get("limits") or {}).get(
                    "resume_max_context_pct", ACROSS_MAX_CONTEXT_PCT))
                or _age_s(last.get("ts")) > ACROSS_MAX_AGE_S):
            continue
        if best is None or str(last.get("ts")) > best["ts"]:
            best = {"session": str(last["session"]), "bp": other.id, "why": why, "ts": str(last.get("ts"))}
    return best


def across_prompt(repo: Repo, bp: state.Blueprint, prev: str, pack: packs.Pack) -> str:
    """The next blueprint for a session that already holds the manual, project and role: only its own part."""
    folder = rel(repo, bp.dir)
    return (f"Daedalus again. {prev} is done; same session, new blueprint: {bp.id}. The manual, project, nav index "
            f"and your role are as before. Here is {bp.id}'s part of the pack:\n\n"
            + pack.render(min_layer=4)
            + f"\n\n---\n\n# Task\n\nImplement {bp.id} the same way you did {prev}: same rules (no branches or "
              f"commits, no status edits, don't run the project's tests yourself), `daedalus verify {bp.id} fast` "
              f"while iterating, then a worklog entry in {folder}/worklog.md and {folder}/nav-delta.yaml. Leave "
              f"{prev}'s files alone unless {bp.id} says otherwise.")


def resume_prompt(repo: Repo, bp: state.Blueprint) -> str:
    """What changed since the worker's last run, and nothing else: it already has the pack and the repo."""
    ev = bp.events()
    last_call = max((i for i, e in enumerate(ev) if e.get("type") == "call" and e.get("by") == "worker"), default=-1)
    after = ev[last_call + 1:]
    parts = []
    fails = [e for e in after if e.get("type") == "verify" and e.get("result") == "fail"]
    if fails:
        errs = packs.latest_verify_errors(bp)
        if errs:
            parts.append("Verify failed after you finished:\n\n" + errs.strip())
    if any(e.get("type") == "transition" and e.get("to") == "changes_requested" for e in after):
        rev = bp.latest_review()
        if rev:
            parts.append(f"The reviewer asked for changes ({rev[2].name}):\n\n" + rev[2].read_text(encoding="utf-8"))
    decisions = section(bp.text, "Decisions")
    if decisions.strip() and any(e.get("type") in ("transition", "route", "note") for e in after):
        parts.append("The blueprint's Decisions now read:\n\n" + decisions.strip())
    notes = [e.get("note") for e in after if e.get("type") in ("note", "route") and e.get("note")]
    if notes:
        parts.append("The human added: " + "; ".join(notes))
    handoff = open_handoff(bp)
    if handoff:
        parts.append("Your worklog's latest Handoff lists work still open:\n\n" + handoff)
    if not parts:
        parts.append("Your last run ended before the blueprint was finished (the worklog entry or nav-delta.yaml "
                     "is missing or incomplete). Finish it.")
    folder = rel(repo, bp.dir)
    return (f"Daedalus again, for {bp.id}. You worked on it earlier in this session; since then:\n\n"
            + "\n\n".join(parts)
            + f"\n\nAct on that, then carry on until the blueprint itself is done (its acceptance criteria, or a "
              f"spike's Done when), not only this change: a note that just says to resume means pick up the open "
              f"work. Run `daedalus verify {bp.id} fast`, then add a worklog entry in {folder}/worklog.md for this "
              f"cycle (with a Handoff section if work is still open when you stop) and update "
              f"{folder}/nav-delta.yaml if your changes touch other nodes. Same rules as before: no branches or "
              f"commits, no status edits.")


def open_handoff(bp: state.Blueprint) -> str | None:
    """The worklog's latest `## Handoff` section, or None. A run that stops at a cap or mid-task leaves one;
    without it in the resume prompt, a resumed worker treats the new cycle as a small fix and stops."""
    p = bp.dir / "worklog.md"
    if not p.is_file():
        return None
    text = re.sub(r"(?s)<!--.*?-->", "", p.read_text(encoding="utf-8"))
    found = re.findall(r"(?ms)^## Handoff[ \t]*\n(.*?)(?=^## |\Z)", text)
    return (found[-1].strip() or None) if found else None


# ---------- reviewer ----------

def review(repo: Repo, bp_id: str, dry_run: bool = False, over_budget: bool = False, out=print,
           proxy_override: str | None = None, anyway: bool = False) -> str:
    bp = state.get(repo, bp_id)
    # a subagent worker (the steerer's) never passes through run_role's repair: fix its records here
    for name in fix_encoding(bp.dir):
        out(f"  note: re-saved {name} as UTF-8 (a line was in the Windows codepage)")
    if bp.status == "implemented":
        results = checks.precheck(repo, bp.id)
        out(checks.render(results))
        if not checks.passed(results) and anyway:
            # the steerer judged these paperwork: the reviewer sees them as facts in its pack and weighs them
            out(f"  note: pre-review failures sent to the reviewer as facts (--anyway)")
        elif not checks.passed(results):
            return (f"{bp.id}: pre-review failed, no reviewer call made. Fix the failures, or send it back with "
                    f"/mark {bp.id} in_progress --by cli")
        if not dry_run:
            state.transition(repo, bp.id, "in_review", "cli")
            bp = state.get(repo, bp.id)
    elif bp.status != "in_review":
        raise Refused(f"{bp.id} is '{bp.status}'; /review needs implemented or in_review")
    else:
        results = checks.precheck(repo, bp.id)

    worker_cli = repo.role("worker").get("cli")
    cfg = role_cfg(repo, "reviewer", bp)
    cfg.setdefault("tools", ARCHITECT_TOOLS)   # same tool list as the architect: same model, same cached prefix
    if proxy_override:
        cfg["_proxy_override"] = proxy_override
    if cfg.get("cli") == worker_cli:
        out("  note: reviewer and worker use the same harness; cross-model review catches more")
    base = checks.diff_base(repo, bp)
    diff = repo.diff_text(base, limit_chars=int(repo.config["pack_budgets"].get("call", 40000)) * 3)
    n = bp.reviews_done() + 1
    changed = [f for f in checks.own_files(repo, bp, base)[0] if not f.startswith(".daedalus/")]
    captures = latest_captures(bp)
    p = packs.build(repo, "reviewer", bp,
                    extra=[("pre-review results (facts; don't redo these)", checks.render(results))]
                    + review_groups(repo, bp, base, changed, len(diff))
                    + ([("captures from the capture tier", "\n".join(f"- `{c}`" for c in captures))] if captures else []))
    # the diff is most of a review pack and the reviewer has to read it: a big change (a removal) goes over the
    # budget by its nature, so send it with a note instead of stopping the queue (the worker's pack stays strict)
    over = packs.check_budgets(repo, p)
    if over and not over_budget:
        out("  note: the reviewer's pack is over budget (" + "; ".join(over) + ") because the change is large; "
            "sending it anyway.")
    path = packs.write(repo, p, f"{bp.id}-reviewer", True)
    folder = rel(repo, bp.dir)
    prompt = (f"You are the Daedalus reviewer for {bp.id}. Read the context pack at {rel(repo, path)} in full. "
              f"Write {folder}/review-{n}.md from .daedalus/templates/review.md with blueprint: {bp.id}, cycle: {n}, "
              f"commit: {repo.code_id()}, reviewer_model set to your model, and verdict exactly 'accept' or "
              f"'changes_requested'. Do not edit code, the blueprint, or any status field. The pack groups the change by "
              f"nav node: each node's diff and its changed files' new contents together. Review node by node in one "
              f"pass, then judge every acceptance criterion; open other files only when something isn't shown."
              + (" Look at each capture listed in the pack once (open the image file); together with "
                 ".daedalus/visual.md they're how this change is checked by eye. Judge only what they show; the "
                 "human does the final look." if captures else "")
              + deferred_note(repo)
              + (" The human looks at the built feature once at the end, not per blueprint: an acceptance criterion "
                 "only they can judge by eye isn't a reason to hold this one." if feature.on(repo) else ""))
    before = dirty_now(repo)
    res = _call(repo, "reviewer", cfg, prompt, path, False, bp, dry_run, out)
    if res is None:
        return "dry run"
    msg, ok, notes = _review_outcome(repo, bp, n, res)
    card(repo, bp, "reviewer", res, msg, ok, before, notes)
    return msg


def latest_captures(bp: state.Blueprint) -> list[str]:
    for e in reversed(bp.attempt()):
        if e.get("type") == "verify" and e.get("tier") == "capture" and e.get("captures"):
            return [c for c in e["captures"] if Path(c).is_file()]
    return []


def review_groups(repo: Repo, bp: state.Blueprint, base: str | None, changed: list[str],
                  diff_chars: int) -> list[tuple[str, str]]:
    """The change grouped by nav node: per node, its purpose, then each changed file's diff and (when small) its
    new content. One section per node keeps related edits together, so the reviewer judges them in one pass
    instead of jumping between a long diff and the files."""
    nodes = nav.load_nodes(repo)
    groups: dict[str, list[str]] = {}
    for f in changed:
        o = nav.owner(nodes, f)
        groups.setdefault(o.id if o else "(no node)", []).append(f)
    budget_chars = int(repo.config["pack_budgets"].get("call", 40000)) * 3
    files_budget = int((repo.config.get("pack_budgets") or {}).get("files", packs.FILES_BUDGET)) * 4
    used, files_used, out = 0, 0, []
    listed = set(bp.lst("nav"))
    for nid in sorted(groups, key=lambda n: (n not in listed, n)):
        chunks = []
        for f in groups[nid]:
            d = repo.git("diff", base or "HEAD", "--", f, check=False) if repo.is_git() else ""
            if not d.strip():
                d = "(new file)"
            if used + len(d) > budget_chars:
                chunks.append(f"### {f}\n\n(diff left out: over the pack budget; run git diff {base or 'HEAD'} -- {f})")
                continue
            used += len(d)
            block = f"### {f}\n\n```diff\n{d.rstrip()}\n```"
            path = repo.top / f
            if path.is_file():
                try:
                    text = path.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    text = ""
                if text and len(text) <= packs.FILE_MAX * 4 and files_used + len(text) <= files_budget:
                    files_used += len(text)
                    block += f"\n\nNew content:\n\n```\n{text.rstrip()}\n```"
            chunks.append(block)
        node = next((n for n in nodes if n.id == nid), None)
        head = f"Changed files in {nid}" + ("" if nid in listed or nid == "(no node)" else " (not listed by the blueprint)")
        purpose = ""
        if node:
            m = re.search(r"(?m)^\*\*Purpose:\*\*\s*(.+)$", node.path.read_text(encoding="utf-8"))
            purpose = (m.group(1).strip() + "\n\n") if m else ""
        out.append((head, purpose + "\n\n".join(chunks)))
    return out


def _review_outcome(repo: Repo, bp: state.Blueprint, n: int, res) -> tuple[str, bool | None, list[str]]:
    bp = state.reload(bp)
    if res.interrupted:
        return f"{bp.id}: review stopped; still in_review", None, []
    rev = bp.latest_review()
    if not rev or rev[0] != n:
        return f"{bp.id}: reviewer didn't write review-{n}.md; still in_review", False, []
    verdict = rev[1].get("verdict")
    target = "accepted" if verdict == "accept" else "changes_requested" if verdict == "changes_requested" else None
    if not target:
        return f"{bp.id}: review-{n}.md has verdict '{verdict}'; fix it to accept or changes_requested", False, []
    final = state.transition(repo, bp.id, target, "reviewer")
    notes = []
    try:
        findings = section(strip_comments(rev[2].read_text(encoding="utf-8")), "Summary")
        if findings.strip():
            notes.append(f"review-{n}.md says: " + " ".join(findings.split())[:300])
    except (IndexError, OSError):
        pass
    return (f"{bp.id}: {final}" + (" (review cycle cap hit)" if final == "escalated" else ""),
            final == "accepted", notes)


# ---------- architect ----------

def message_text(message: str) -> str:
    """A request is its text, or a path to a file holding it: the intake keeps the words, not the path."""
    p = Path(message.strip().strip('"'))
    try:
        if len(message) < 260 and p.is_file():
            return p.read_text(encoding="utf-8")
    except OSError:
        pass
    return message


INTAKE_STEPS = 50   # reading the request across the repo, the breakdown, and sometimes the one blueprint too


def create(repo: Repo, message: str, interactive: bool = True, dry_run: bool = False, out=print) -> str:
    if not message.strip():
        raise Refused("nothing to take in: give a message, or a path to a file holding it")
    message = message_text(message)
    first = re.sub(r"\s+", " ", message.strip())[:60]
    path = scaffold.create(repo, "intake", first, message=message)
    cfg = role_cfg(repo, "architect")
    # The intake rides in the pack, so an architect without a file tool still sees the request.
    pack_path = architect_pack(repo, None, f"{path.stem}-architect",
                               lambda c: [(f"the intake ({rel(repo, path)})", path.read_text(encoding="utf-8")),
                                          ("open blueprints", _open_list(repo, c))], out)
    prompt = (f"You are the Daedalus architect. Read the context pack at {rel(repo, pack_path)} in full. Then process "
              f"{rel(repo, path)}: number every discrete request in the Items table in the requester's words; map "
              f"each to nav nodes, open blueprints and locked ADRs; propose the breakdown (epics, blueprints, patches, "
              f"with blocked_by and waves) per your grouping rules; list ambiguities under Open questions. Do not draft "
              f"blueprints yet: the human approves the breakdown first.")
    before = dirty_now(repo)
    res = _call(repo, "architect", cfg, prompt, pack_path, interactive, None, dry_run, out)
    if dry_run:
        return f"{path.stem} created (dry run, architect not called)"
    meta, text = read_doc(path)
    items = len(re.findall(r"(?m)^\|\s*\d+\s*\|", section(text, "Items")))
    qs = len(re.findall(r"(?m)^\s*\d+\.\s+\S", section(text, "Open questions")))
    msg = (f"{path.stem}: {items} items, {qs} open questions. "
           + (f"Answer them in the file, then /approve {path.stem}" if qs else f"Review the breakdown, then /approve {path.stem}"))
    card(repo, None, "architect", res, msg, res.exit_code == 0 if res else None, before)
    return msg


def draft(repo: Repo, intake_id: str, interactive: bool = False, dry_run: bool = False, out=print) -> str:
    path = state.get_intake(repo, intake_id)
    meta, _ = read_doc(path)
    if meta.get("status") != "approved":
        raise Refused(f"{intake_id} is '{meta.get('status')}'; approve the breakdown first (/approve {intake_id})")
    before = {b.id for b in state.all_blueprints(repo)}
    cfg = role_cfg(repo, "architect")
    pack_path = architect_pack(repo, None, f"{path.stem}-architect-draft",
                               lambda c: [("open blueprints", _open_list(repo, c))], out)
    prompt = (f"You are the Daedalus architect. Read the context pack at {rel(repo, pack_path)} in full. Draft every "
              f"epic and blueprint in the approved breakdown of {rel(repo, path)}. Create each one with "
              f"`daedalus new <epic|blueprint|spike> --title \"...\" [--epic EP-NN] [--risk low|med|high]` so ids and "
              f"events are right, then fill it in. Set intake refs like {path.stem}#N and blocked_by. Fill the "
              f"Outcome column of the Items table. Leave every blueprint in draft.")
    before_files = dirty_now(repo)
    res = _call(repo, "architect", cfg, prompt, pack_path, interactive, None, dry_run, out)
    if dry_run:
        return "dry run"
    new = [b for b in state.all_blueprints(repo) if b.id not in before]
    lines = [f"{len(new)} drafts:"]
    for b in new:
        errs = state.validate(b)
        lines.append(f"  {b.id} {b.meta.get('title')}: " + ("ready for approval" if not errs and not b.has_open_questions()
                                                             else "; ".join(errs) or "has open questions"))
    if new:
        set_intake_status = path.read_text(encoding="utf-8")
        path.write_text(re.sub(r"(?m)^status:[^\r\n]*", "status: closed", set_intake_status, count=1), encoding="utf-8")
    card(repo, None, "architect", res, lines[0], bool(new), before_files, lines[1:])
    return "\n".join(lines)


def init(repo: Repo, interactive: bool = True, dry_run: bool = False, out=print) -> str:
    cfg = role_cfg(repo, "architect")
    pk = packs.build(repo, "architect")
    pack_path = packs.write(repo, pk, "init-architect", True)
    prompt = (f"You are the Daedalus architect running init. Read the context pack at {rel(repo, pack_path)}. Draft "
              f".daedalus/project.md from the repo (stack, versions, build and verify commands per tier in the Commands "
              f"yaml block, conventions, no-go zones), leaving confirmed: false. Create one nav node per module in "
              f".daedalus/nav/nodes/ from .daedalus/templates/nav-node.md, with the generated files list filled, and a "
              f"line per node in .daedalus/nav/NAVIGATION.md. Add project invariants you can see evidence for. Ask the "
              f"human about anything you can't tell from the repo.")
    _call(repo, "architect", cfg, prompt, pack_path, interactive, None, dry_run, out)
    if dry_run:
        return "dry run"
    changes = nav.sync(repo)
    findings = nav.check(repo)
    return (f"init done. nav sync: {len(changes)} edge changes. nav check: "
            + ("clean" if not findings else f"{len(findings)} findings:\n  " + "\n  ".join(findings[:20]))
            + "\nReview .daedalus/project.md and set confirmed: true.")


# ---------- architect, headless (driven from the dashboard) ----------

# File tools only: Daedalus creates the blueprint files itself, so a headless architect never needs a shell (on
# Windows Claude runs commands through PowerShell, and any command it can't run asks a prompt nobody can answer)
ARCHITECT_TOOLS = ["Read", "Edit", "Write", "Glob", "Grep"]


def architect_cfg(repo: Repo, bp: state.Blueprint | None, kind: str | None = None) -> dict:
    """The architect's settings for one call. `kind: housekeeping` (applying a choice the human made, filling
    gaps in a doc) runs on `routing.architect.housekeeping` when the repo sets it: a smaller model is enough to
    edit a file as told, and design work stays on the architect's own model."""
    cfg = role_cfg(repo, "architect", bp)
    row = (((repo.config.get("routing") or {}).get("architect") or {}).get(kind) or {}) if kind else {}
    if row:
        cfg.update({k: v for k, v in row.items() if v is not None})
        cfg["_tier"], cfg["_tier_why"] = kind, kind
    cfg["allowed_tools"] = ARCHITECT_TOOLS
    cfg["tools"] = ARCHITECT_TOOLS
    return cfg


def _arch_cap(repo: Repo) -> int:
    return int(((repo.config.get("limits") or {}).get("max_steps") or {}).get("architect") or 0)


def _architect(repo: Repo, prompt: str, tag: str, bp: state.Blueprint | None = None, out=print,
               extra: list | None = None, kind: str | None = None, steps: int | None = None):
    """One headless architect call that edits files, then hands control back to the dashboard. `steps` raises
    the step cap for calls that write several files (drafting a breakdown)."""
    from .questions import FORMAT_HELP
    cfg = architect_cfg(repo, bp, kind)
    budget = steps or int(((repo.config.get("limits") or {}).get("max_steps") or {}).get("architect") or 0)
    if steps:
        cfg["max_steps"] = steps
    pack_path = architect_pack(repo, bp, f"{tag}-architect", lambda c: [("open blueprints", _open_list(repo, c, bp)),
                                                                     ("plans", plans_list(repo, c))] + list(extra or []),
                               out)
    # Codex reads files through its shell (it has no separate read tool), so it may run read-only commands.
    tools = ("Read and search with read-only shell commands (rg, Get-Content, git log/show); change files only "
             "with your edit tool, and run nothing that builds, tests or changes state."
             if cfg.get("cli") == "codex" else
             "You have file tools only (read, search, edit, write): don't try to run commands.")
    full = (f"You are the Daedalus architect, run from the dashboard; the human is waiting and will answer your "
            f"questions in Daedalus, not in this session. Read the context pack at {rel(repo, pack_path)} in full "
            f"first. {prompt}\n\nQuestion format, wherever you ask the human something:\n{FORMAT_HELP}\n\n"
            f"Never edit a `status:` field or events.jsonl. Do not change source code. {tools}"
            + (f"\n\nBudget: about {budget} tool steps, then the run is stopped and unwritten work is lost. Read "
               f"only what you will cite (search first, then read the part you need), write each file as soon as "
               f"you can, and refine it after; leave the last few steps for writing." if budget else ""))
    return _call(repo, "architect", cfg, full, pack_path, False, bp, False, out)


LIST_MAX = 30   # rows of open blueprints or plans an architect pack lists once it is over budget


def architect_pack(repo: Repo, bp: state.Blueprint | None, name: str, blocks, out=print) -> Path:
    """The architect's pack within its budgets. The repo-wide lists (open blueprints, plans) grow with the repo:
    over budget they shrink to ids and titles, the related ones first; still over, it's sent with a warning
    (a dashboard call can't stop to ask for --over-budget)."""
    pk = packs.build(repo, "architect", bp, extra=blocks(False))
    over = packs.check_budgets(repo, pk)
    if over:
        pk = packs.build(repo, "architect", bp, extra=blocks(True))
        over = packs.check_budgets(repo, pk)
        if over:
            out("  note: the architect's pack is over budget (" + "; ".join(over) + "); sending it anyway. "
                "Compact the layer named, or raise pack_budgets in config.yaml.")
    return packs.write(repo, pk, name, True)


def plans_list(repo: Repo, compact: bool = False) -> str:
    rows = []
    for p in sorted((repo.root / "plans").glob("*.md")):
        meta, text = read_doc(p)
        title = meta.get("title") or next((l[2:].strip() for l in text.splitlines() if l.startswith("# ")), p.stem)
        rows.append(f"- plans/{p.name}: {title}")
    if compact and len(rows) > LIST_MAX:
        rows = rows[:LIST_MAX] + [f"- ({len(rows) - LIST_MAX} more in .daedalus/plans/)"]
    return "\n".join(rows) or "(none)"


def intake_headless(repo: Repo, message: str, out=print) -> tuple[Path, state.Blueprint | None]:
    """`/create`: a new intake with the breakdown and any follow-up questions, without opening a session.

    A simple request (one blueprint, nothing to ask) is drafted in the same call: Daedalus creates an empty
    blueprint first and the architect fills it in, which saves the second architect call. Returns the intake
    and that blueprint when it was used; otherwise the empty one is removed."""
    import shutil as _sh
    from . import questions
    if not message.strip():
        raise Refused("say what you want built")
    message = message_text(message)
    first = re.sub(r"\s+", " ", message.strip())[:60]
    path = scaffold.create(repo, "intake", first, message=message)
    prov_path = scaffold.create(repo, "blueprint", "Untitled draft")
    prov = state.get(repo, "-".join(prov_path.parent.name.split("-")[:2]))
    blank = prov_path.read_text(encoding="utf-8")
    scaffolded = path.read_text(encoding="utf-8")
    res = _architect(repo, f"Process {rel(repo, path)}: number every discrete request in the Items table in the "
                     f"requester's words; map each to nav nodes, open blueprints, plans and locked ADRs; propose the "
                     f"breakdown (blueprints, and an epic only when several belong together) under Proposed "
                     f"breakdown. Put every ambiguity you can't settle from the repo under Open questions in the "
                     f"format below.\n\nDaedalus also created an empty blueprint, {prov.id}, at "
                     f"{rel(repo, prov_path)}. If the whole request is ONE blueprint and you have NO open questions "
                     f"for the human, fill {prov.id} in completely now (its title and risk in the front matter, then "
                     f"goal, approach, acceptance criteria, nav nodes, cited ADRs, tasks, impact; intake ref "
                     f"{path.stem}#N) and use {prov.id} as the ID in the breakdown and the Items Outcome column: that "
                     f"saves a second call. Otherwise leave {prov.id} exactly as it is; Daedalus removes it, and the "
                     f"human never sees it: don't mention it in what you say. In the breakdown's ID column, label "
                     f"blueprints still to draft A, B, C (just the letter), and refer to them by that letter.\n\n"
                     f"The request, as the human wrote it (also in {rel(repo, path)}):\n\n{message.strip()}",
               path.stem, out=out, steps=max(INTAKE_STEPS, _arch_cap(repo)))
    text = path.read_text(encoding="utf-8")
    prov = state.reload(prov)
    rows = [l for l in section(text, "Proposed breakdown").splitlines()
            if l.strip().startswith("|") and re.search(r"\|\s*`?(blueprint|spike|epic)`?\s*\|", l, re.I)]
    if not rows and prov_path.read_text(encoding="utf-8") == blank and text != scaffolded:
        # it wrote something, but no breakdown row Daedalus can read: keep it for the human, never delete work
        _sh.rmtree(prov_path.parent, ignore_errors=True)
        raise Refused(f"{path.stem}: the architect wrote the intake, but its Proposed breakdown has no row with a "
                      f"blueprint/spike/epic type that Daedalus can read. Open {rel(repo, path)}, fix the table, "
                      f"then /approve {path.stem}")
    if not rows and prov_path.read_text(encoding="utf-8") == blank:
        # nothing written: never show the empty template as "the architect proposes"
        _sh.rmtree(prov_path.parent, ignore_errors=True)
        path.unlink(missing_ok=True)
        why = ("stopped at its step cap" if res and getattr(res, "capped_by", "") == "steps"
               else "stopped at its context cap" if res and getattr(res, "capped_by", "") == "context"
               else f"ended (exit {res.exit_code})" if res and res.exit_code else "finished")
        raise Refused(f"the architect {why} without writing a breakdown, so nothing was kept. Split the request "
                      f"into smaller /create calls, or raise limits.max_steps.architect in config.yaml.")
    used = (prov_path.read_text(encoding="utf-8") != blank and not questions.parse(text) and len(rows) == 1
            and prov.id in rows[0] and not state.validate(prov))
    if used:
        state.approve_intake(repo, path.stem)
        set_field(path, "status", "closed")
        return path, _rename_draft(repo, prov)
    _sh.rmtree(prov_path.parent, ignore_errors=True)
    if prov.id in text:   # the architect named it anyway: let drafting assign a real id
        path.write_text(re.sub(rf"\b{re.escape(prov.id)}\b", "", text), encoding="utf-8")
    return path, None


def _rename_draft(repo: Repo, bp: state.Blueprint) -> state.Blueprint:
    """The placeholder folder (BP-NNN-untitled-draft) takes the slug of the title the architect gave it."""
    title = str(bp.meta.get("title") or "")
    slug = scaffold.slugify(title) if title and title != "Untitled draft" else ""
    if not slug or bp.dir.name == f"{bp.id}-{slug}":
        return bp
    target = bp.dir.with_name(f"{bp.id}-{slug}")
    if target.exists():
        return bp
    old_branch = f"bp/{bp.dir.name}"
    bp.dir.rename(target)
    text = (target / "blueprint.md").read_text(encoding="utf-8")
    (target / "blueprint.md").write_text(text.replace(old_branch, f"bp/{target.name}"), encoding="utf-8")
    return state.get(repo, bp.id)


PATCH_MAX_FILES = 5


def patch_max_files(repo: Repo) -> int:
    return int((repo.config.get("limits") or {}).get("patch_max_files", PATCH_MAX_FILES))


def patch_blueprint(repo: Repo, request: str) -> state.Blueprint:
    """`/patch`: a blueprint straight from your words, no architect call. Low risk, no nav list (the worker
    reports the nodes it touched), and approved: you asked for exactly this."""
    text = " ".join(request.split())
    if not text:
        raise Refused("say what the patch should do")
    title = text[:70].rstrip(" ,.;:") + ("..." if len(text) > 70 else "")
    path = scaffold.create(repo, "blueprint", title, risk="low")
    body = path.read_text(encoding="utf-8")
    body = re.sub(r"(?m)^tags:.*\n", "", body, count=1)          # older templates have no tags line
    body = re.sub(r"(?m)^(risk:[^\n]*\n)", lambda m: m.group(1) + "tags: []\nlane: patch\n", body, count=1)
    body = re.sub(r"(?s)## Goal\n\n.*?\n\n## ", lambda m: f"## Goal\n\n{text}\n\n## ", body, count=1)
    body = re.sub(r"(?s)## Approach\n\n.*?\n\n## ",
                  lambda m: "## Approach\n\nThe smallest change that does what the Goal asks; the worker decides "
                            "where. Patch lane: no architect spec.\n\n## ", body, count=1)
    body = re.sub(r"(?s)## Acceptance criteria\n\n.*?\n\n## ",
                  lambda m: f"## Acceptance criteria\n\n- [ ] AC-1: It does what the Goal says.\n"
                            f"- [ ] AC-2: At most {patch_max_files(repo)} files change, and new logic has a test.\n\n## ",
                  body, count=1)
    path.write_text(body, encoding="utf-8")
    bp = state.get(repo, "-".join(path.parent.name.split("-")[:2]))
    try:
        if not bp.is_patch:
            raise Refused("couldn't mark it as a patch (check templates/blueprint.md has a risk line)")
        state.transition(repo, bp.id, "approved", "you", "patch lane: approved by asking for it")
    except Refused:
        shutil.rmtree(bp.dir, ignore_errors=True)        # no half-made patch left on the dashboard
        raise
    return state.get(repo, bp.id)


def scaffold_breakdown(repo: Repo, intake: Path) -> list[state.Blueprint]:
    """Create the epic and blueprint files the intake's Proposed breakdown lists, with real ids, and write those
    ids back into the intake. The architect then only fills files in."""
    text = intake.read_text(encoding="utf-8")
    body = section(text, "Proposed breakdown")
    rows = [l for l in body.splitlines() if l.strip().startswith("|")]
    if len(rows) < 3:
        return []
    header = [c.strip().lower() for c in rows[0].strip().strip("|").split("|")]
    col = {name: i for i, name in enumerate(header)}
    made, epic_id = [], None
    letters: dict[str, str] = {}          # "(A, to draft)" in the ID column -> the id it got
    existing = {b.id for b in state.all_blueprints(repo)}
    existing |= {"-".join(p.name.split("-")[:2]) for p in (repo.root / "work").glob("EP-*") if p.is_dir()}
    for row in rows[2:]:
        cells = [c.strip() for c in row.strip().strip("|").split("|")]
        get = lambda k: cells[col[k]] if k in col and col[k] < len(cells) else ""    # noqa: E731
        kind = get("kind").strip("`* ").lower()
        scope = " ".join(get("title").replace("`", "").split())
        if kind not in ("epic", "blueprint", "spike") or not scope:
            continue
        title = short_title(scope)
        cell = get("risk").strip("`* ").lower()
        first = (re.findall(r"[a-z]+", cell) or [""])[0]
        risk = first if first in ("low", "med", "high") else ("med" if first == "medium" else None)
        guessed = get("id").strip("`* ")
        named = re.findall(r"\b(?:BP|SP|EP)-\d+\b", guessed)
        if named and named[0] in existing:
            # the row is about work that already exists (a status, an approval): never a second copy of it
            if kind == "epic":
                epic_id = named[0]
            continue
        deps = get("blocked by")
        dep_ids = [i for i in dict.fromkeys(re.findall(r"\b(?:BP|SP)-\d+\b", deps)
                                            + [letters[x] for x in re.findall(r"\b([A-Z])\b", deps) if x in letters])]
        epic = epic_id
        if kind != "epic" and not epic and dep_ids:
            # no epic row: it belongs where the work it builds on lives (and its folder goes there too)
            epic = next((d.meta.get("epic") for d in state.all_blueprints(repo)
                         if d.id in dep_ids and d.meta.get("epic") not in (None, "", "none")), None)
            if epic and not any(p.is_dir() for p in (repo.root / "work").glob(f"{epic}*")):
                epic = None
        path = scaffold.create(repo, kind, title, epic=epic if kind != "epic" else None,
                               risk=risk if kind != "epic" else None)
        new_id = "-".join(path.parent.name.split("-")[:2])
        m = re.match(r"\(?([A-Z])\b", guessed)
        if m:
            letters[m.group(1)] = new_id
        if kind == "epic":
            epic_id = new_id
        else:
            b = state.get(repo, new_id)
            if "visual" in cell:
                set_field(b.path, "tags", "[visual]")
            items = [x for x in re.findall(r"\d+", get("items"))]
            if items:
                set_field(b.path, "intake", "[" + ", ".join(f"{intake.stem}#{x}" for x in items) + "]")
            if scope != title:
                SCOPES[new_id] = scope
            dep_ids = [i for i in dep_ids if i != new_id]
            if dep_ids:
                set_field(b.path, "blocked_by", "[" + ", ".join(dep_ids) + "]")
            made.append(b)
        if guessed and guessed != new_id and re.fullmatch(r"(BP|EP)-\d+", guessed):
            text = re.sub(rf"\b{re.escape(guessed)}\b", new_id, text)
        elif not guessed:
            text = text.replace(row, row.replace("|  |", f"| {new_id} |", 1), 1)
        elif m:
            text = text.replace(row, row.replace(f"| {get('id')} |", f"| {new_id} |", 1), 1)
    intake.write_text(text, encoding="utf-8")
    return [state.reload(b) for b in made]


SCOPES: dict[str, str] = {}     # a breakdown row's full text, when its title was shortened


def short_title(text: str, limit: int = 70) -> str:
    """A title, not a spec: a long breakdown cell keeps the part before its first colon, or its first words."""
    text = text.strip().rstrip(".")
    if len(text) <= limit:
        return text
    head = text.split(":", 1)[0].strip()
    if 8 <= len(head) <= limit:
        return head
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(",;(") + "..."


def draft_headless(repo: Repo, intake_id: str, out=print) -> list[state.Blueprint]:
    path = state.get_intake(repo, intake_id)
    made = scaffold_breakdown(repo, path)
    if not made:
        raise Refused(f"{path.stem} has nothing new to draft: its breakdown only names blueprints that already "
                      f"exist (open those by id instead), or has no blueprint rows")
    listing = "\n".join(f"- {b.id}: {roles_rel(repo, b.path)} ({b.meta.get('title')})"
                        + (f"\n  scope from the breakdown: {SCOPES[b.id]}" if b.id in SCOPES else "") for b in made)
    _architect(repo, f"The blueprints in the approved breakdown of {rel(repo, path)} have been created for you, with "
                     f"ids and history:\n{listing}\nFill each one in completely from its template sections: goal, "
                     f"approach, acceptance criteria, nav nodes (`nav:`), cited ADRs, tasks, impact. Use the intake's "
                     f"Decisions as settled answers and its stated assumptions. Set `intake:` refs like "
                     f"{path.stem}#N and `blocked_by:`. Fill the Outcome column of the intake's Items table. Leave "
                     f"`status:` alone. Anything still ambiguous goes under the blueprint's Open questions. "
                     f"Daedalus already set risk, tags, blocked_by, epic and intake from the breakdown; correct "
                     f"them only if they're wrong. Write one blueprint completely before starting the next.",
               f"{path.stem}-draft", out=out, steps=min(90, 20 + 25 * len(made)))
    text = path.read_text(encoding="utf-8")
    path.write_text(re.sub(r"(?m)^status:[^\r\n]*", "status: closed", text, count=1), encoding="utf-8")
    return [state.reload(b) for b in made]


def roles_rel(repo: Repo, p: Path) -> str:
    return rel(repo, p)


def blocked_options(repo: Repo, bp: state.Blueprint, out=print) -> None:
    """Ask the architect why a blueprint stopped and what the human's options are, written into the worklog."""
    log = rel(repo, bp.dir / "worklog.md")
    _architect(repo, f"{bp.id} stopped and needs the human. Read its worklog ({log}), events, latest review and "
                     f"failed verify summary in the pack. In {log}, under a `## Blocked` heading (create it at the "
                     f"end if missing, keep what's there), write in two or three plain sentences what is wrong, then "
                     f"the decision the human has to make as one question with lettered options in the format "
                     f"below, recommended option first. If the blueprint itself is wrong, one option is the fix you'd "
                     f"make to it.", f"{bp.id}-options", bp, out=out)


def revise_headless(repo: Repo, target: Path, instruction: str, bp: state.Blueprint | None = None,
                    out=print, kind: str | None = "housekeeping", steps: int | None = None) -> None:
    _architect(repo, f"The human wants this change to {rel(repo, target)}: \"{instruction.strip()}\". Edit the "
                     f"file to do it, keeping its structure. New ambiguities go under its Open questions in the "
                     f"format below.", f"{target.stem}-revise", bp, out=out, kind=kind, steps=steps)


def finish_drafts(repo: Repo, bps: list[state.Blueprint], out=print) -> None:
    """Drafts the architect didn't get to finish (it ran out of steps): one call per blueprint, on the
    architect's own model, since this is drafting rather than an edit."""
    for b in bps:
        errs = state.validate(state.reload(b))
        if errs:
            revise_headless(repo, b.path, "Complete the missing parts: " + "; ".join(errs)
                            + (f". Scope from the breakdown: {SCOPES[b.id]}" if b.id in SCOPES else ""),
                            b, out, kind=None, steps=50)


def plan_headless(repo: Repo, message: str, out=print) -> list[Path]:
    """`/plan`: create a plan document, or edit the one the human refers to."""
    plans = repo.root / "plans"
    plans.mkdir(exist_ok=True)
    before = {p: p.stat().st_mtime for p in plans.glob("*.md")}
    tmpl = ".daedalus/templates/plan.md"
    _architect(repo, f"The human says about planning: \"{message.strip()}\". If it refers to an existing plan "
                     f"(listed under plans in the pack), edit that file; otherwise create "
                     f".daedalus/plans/<short-kebab-name>.md from {tmpl}. A plan is a current-state document: "
                     f"rewrite what changed, don't append history. Ambiguities go under its Open questions in the "
                     f"format below. Don't create blueprints.", "plan", out=out)
    return sorted((p for p in plans.glob("*.md") if before.get(p) != p.stat().st_mtime),
                  key=lambda p: -p.stat().st_mtime)


def _open_list(repo: Repo, compact: bool = False, bp: state.Blueprint | None = None) -> str:
    open_ = [b for b in state.all_blueprints(repo) if b.status not in ("merged", "abandoned")]
    if not compact:
        rows = [f"- {b.id} [{b.status}] {b.meta.get('title')} (nav: {', '.join(b.lst('nav'))})" for b in open_]
        return "\n".join(rows) or "(none)"
    nav_ = set(bp.lst("nav")) if bp else set()
    open_.sort(key=lambda b: (not (nav_ & set(b.lst("nav"))), b.id))     # the ones sharing a nav node first
    rows = [f"- {b.id} [{b.status}] {b.meta.get('title')}" for b in open_[:LIST_MAX]]
    if len(open_) > LIST_MAX:
        rows.append(f"- ({len(open_) - LIST_MAX} more: " + ", ".join(b.id for b in open_[LIST_MAX:]) + ")")
    return "\n".join(rows) or "(none)"


# ---------- merge ----------

def merge(repo: Repo, bp_id: str, out=print, push: bool | None = None, leave_out: list[str] | None = None,
          by: str = "you") -> str:
    """Mark an accepted blueprint merged, apply its nav delta, commit only its files, and push when asked
    (`push=True`) or when the repo says `git.push: auto`."""
    from . import gitops
    bp = state.get(repo, bp_id)
    if bp.status != "accepted":
        raise Refused(f"{bp.id} is '{bp.status}'; only accepted blueprints merge")
    from . import links
    why = links.merge_blockers(repo, bp)
    if why:       # before the nav delta is applied, so a refused merge changes nothing
        raise Refused(f"{bp.id} can't be merged yet: " + "; ".join(why))
    applied = apply_nav_delta(repo, bp)
    state.transition(repo, bp.id, "merged", by)
    msg = f"{bp.id}: merged. Nav delta applied: {applied or 'nothing to apply'}."
    # `applied` lists node ids and "route <task_type>" entries; routes are picked up below by last_used
    nav_files = merge_nav_files(repo, applied)
    nav_files += [rel(repo, p) for p in (repo.root / "nav" / "routes").glob("*.md")
                  if f"last_used: {bp.id}" in p.read_text(encoding="utf-8")] if (repo.root / "nav" / "routes").is_dir() else []
    try:
        sha = gitops.commit_merge(repo, state.reload(bp), nav_files, leave_out)
    except Refused as e:
        return msg + f" The commit failed ({e}); commit its files yourself."
    if not sha:
        return msg + (" Not committed (git.commit_on_merge is off)." if repo.is_git() else "")
    msg += f" Committed {sha} on {gitops.branch(repo)}."
    mode = gitops.settings(repo)["push"]
    if push or (push is None and mode == "auto"):
        try:
            msg += " " + gitops.push(repo) + "."
        except Refused as e:
            msg += f" Push failed: {e}."
    elif mode != "never":
        msg += " `daedalus push` sends it."
    return msg


def merge_nav_files(repo: Repo, applied: str) -> list[str]:
    """The nav files a merge changed, from apply_nav_delta's summary ("core, new node io, route add-op"). A new
    node runs `nav sync` (every node's generated block) and adds NAVIGATION.md rows, so then every changed file
    under nav/ goes in."""
    out, created = [], False
    for n in (x.strip() for x in applied.split(",")):
        if not n or n.startswith("route "):
            continue
        if n.startswith("new node "):
            n, created = n[len("new node "):].strip(), True
        p = repo.root / "nav" / "nodes" / f"{n}.md"
        if p.is_file():
            out.append(rel(repo, p))
    if created and repo.is_git():
        nav_rel = rel(repo, repo.root / "nav")
        changed = repo.git("ls-files", "-m", "-o", "--exclude-standard", "--", nav_rel, check=False).splitlines()
        out += [f.strip() for f in changed if f.strip()]
    return sorted(set(out))


def _tagged(gotcha: str, bp_id: str) -> str:
    """A gotcha carries its blueprint id once; a worker that already wrote it doesn't get a second."""
    return gotcha if bp_id in gotcha else f"{gotcha} ({bp_id})"


def _create_node(repo: Repo, bp: state.Blueprint, node: dict) -> bool:
    """Write a node a delta's `new_nodes` declares (a new crate or module), in the shape `init` writes, with its
    files, purpose, entry and gotchas. An existing node is left alone: its changes go through `nodes`."""
    nid = str(node.get("id") or "").strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", nid):
        return False
    npath = repo.root / "nav" / "nodes" / f"{nid}.md"
    if npath.is_file():
        return False
    files = [str(f) for f in node.get("files") or []]
    gotchas = [str(g) for g in node.get("gotchas") or node.get("gotchas_add") or [] if g]
    entry = node.get("entry")
    lines = ["---", f"id: {nid}", "# generated: written by `nav sync`, never edited by hand or by agents", "generated:",
             f"  files: [{', '.join(files)}]", "  depends_on: []", "  used_by: []", "  symbols: []",
             "  verified_at: 0000000", "---", "", f"# {nid}", "",
             "<!-- curated: changed only through a blueprint's nav-delta.yaml, applied on merge -->", "",
             f"**Purpose:** {node.get('purpose') or ''}".rstrip(), "",
             f"**Entry:** `{entry}`" if entry else "**Entry:**", "", "**Gotchas:**"]
    lines += [f"- {_tagged(g, bp.id)}" for g in gotchas]
    npath.parent.mkdir(parents=True, exist_ok=True)
    npath.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return True


def _index_rows(repo: Repo, nodes: list[dict]) -> None:
    """Add a NAVIGATION.md row for each new node after the table's last row, its dependencies from `nav sync`."""
    from . import nav
    index = repo.root / "nav" / "NAVIGATION.md"
    if not index.is_file():
        return
    text = index.read_text(encoding="utf-8")
    deps = {n.id: n.depends_on for n in nav.load_nodes(repo)}
    rows = []
    for node in nodes:
        nid = node["id"]
        if f"(nodes/{nid}.md)" in text:
            continue
        purpose = re.split(r"(?<=[a-z)]): |\. ", str(node.get("purpose") or ""), maxsplit=1)[0].rstrip(".")
        entry = f"`{node['entry']}`" if node.get("entry") else ""
        rows.append(f"| [{nid}](nodes/{nid}.md) | {purpose} | {entry} | {', '.join(deps.get(nid) or []) or 'none'} |")
    if not rows:
        return
    lines = text.split("\n")
    last = max((i for i, ln in enumerate(lines) if ln.startswith("| [")), default=None)
    if last is None:
        lines += rows
    else:
        lines[last + 1:last + 1] = rows
    index.write_text("\n".join(lines), encoding="utf-8")


def apply_nav_delta(repo: Repo, bp: state.Blueprint) -> str:
    path = bp.dir / "nav-delta.yaml"
    if not path.is_file():
        return ""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    done = []
    for node in data.get("nodes") or []:
        nid = node.get("id")
        npath = repo.root / "nav" / "nodes" / f"{nid}.md"
        if not nid or not npath.is_file():
            continue
        text = npath.read_text(encoding="utf-8")
        if node.get("purpose"):
            text = re.sub(r"(?m)^\*\*Purpose:\*\*.*$", lambda m: f"**Purpose:** {node['purpose']}", text, count=1)
        if node.get("entry"):
            text = re.sub(r"(?m)^\*\*Entry:\*\*.*$", lambda m: f"**Entry:** {node['entry']}", text, count=1)
        for g in node.get("gotchas_remove") or []:
            text = text.replace(f"- {g}\n", "")
        adds = [g for g in node.get("gotchas_add") or [] if g and g not in text]
        if adds:
            text = text.rstrip("\n") + "\n" + "".join(f"- {_tagged(g, bp.id)}\n" for g in adds)
        npath.write_text(text, encoding="utf-8")
        if adds or node.get("purpose") or node.get("entry") or node.get("gotchas_remove"):
            done.append(nid)
    created = [n for n in data.get("new_nodes") or [] if _create_node(repo, bp, n)]
    if created:
        from . import nav
        nav.sync(repo)
        _index_rows(repo, created)
        done += [f"new node {n['id']}" for n in created]
    route = data.get("route") or {}
    if route.get("task_type") and route.get("steps"):
        rpath = repo.root / "nav" / "routes" / f"{route['task_type']}.md"
        rpath.parent.mkdir(parents=True, exist_ok=True)
        if rpath.is_file():
            t = rpath.read_text(encoding="utf-8")
            m = re.search(r"(?m)^uses:\s*(\d+)", t)
            t = re.sub(r"(?m)^uses:\s*\d+", f"uses: {int(m.group(1)) + 1 if m else 1}", t, count=1)
            t = re.sub(r"(?m)^last_used:.*$", f"last_used: {bp.id}", t, count=1)
        else:
            steps = "\n".join(f"{i}. {s}" for i, s in enumerate(route["steps"], 1))
            t = (f"---\ntask_type: {route['task_type']}\nstatus: new\nlearned_from: {bp.id}\nlast_used: {bp.id}\n"
                 f"uses: 1\n---\n\n# Route: {route['task_type']}\n\n{steps}\n")
        rpath.write_text(t, encoding="utf-8")
        done.append(f"route {route['task_type']}")
    return ", ".join(done)


# ---------- plain words: the architect reads what the human asks and says what Daedalus should do ----------

DISPATCH_STEPS = 16     # room to read a few blueprints, worklogs and reviews when the human asks about them
DISPATCH_ACTIONS = """Done straight away (only when the human's words ask for it on those items; otherwise suggest it):
- show <id>: print a blueprint's summary and status, no questions asked. For "show me", "what's in", "look at".
  An epic id (show EP-01) shows the whole feature on one screen: the quick look before they say go.
- approve <id>: approve a draft, or every draft of a feature with its epic id (approve EP-01). Its open
  questions, if any, are asked first; an incomplete one is refused. The flow (see the board's "Flow:"):
  in the feature flow the human looks the drafts over once and ANY yes approves them ("yes", "go", "looks
  good", "move on to them"), then you execute. The only rule: they must have seen the drafts first. If they
  haven't (no show of them in this conversation), show the feature (show EP-01) and ask "go?" in "ask"; their
  next yes approves and executes.
- unapprove <id>: take an approval back (an approved blueprint that hasn't started goes back to draft).
- look <EP or id> [pass|fail <note>]: the human's one look at a built feature (feature flow, "Built, your look"
  on the board). Empty text shows them the checklist; "EP-01 looks good" is pass; what's wrong is fail with
  that note, then create or patch a fix (it's already committed locally).
- drop <id>: drop a blueprint or close an intake ("delete", "remove", "clean up the copies"). Undoable.
- restore <id>: bring a dropped blueprint back as a draft.
- finish <id>: close out a blueprint. On an accepted one it passes the check waiting on the human and merges
  it ("finish BP-001", "clear it", "BP-001 is done", "ship it"; put "push" in text if they say to push). On an
  incomplete draft it has the architect fill it in.
- change <id> <what>: edit a blueprint, intake or plan as told ("make BP-004 wait on BP-003", "rename it").
- check <id> pass|fail <note>: the human's visual or manual check of an accepted blueprint ("BP-001 looks good",
  "the leaves are too red on BP-001" is a fail with that note).
- merge <id> [push]: commit only that blueprint's files; put "push" in text when they say to push too.
- requeue <id>: a stopped blueprint back in line, unchanged.
- reopen <id> <why>: send an accepted blueprint back to the worker for more work (after a `change` added to it,
  or "get to work on it" when it's already accepted). Never record a failed check to do this.
- answered <id> <reply>: record the human's answer to one of your open questions when they answer it in their
  own words ("A, add it to the guide"); start text with the question's number ("2: A") when several are open
  about that id.
- execute <id or empty>: run one blueprint, or everything planned, in the background (the human keeps talking to
  you meanwhile). Put it after the approves and merges it depends on (a blueprint waiting on another's merge
  runs only once that one is merged). Only one background run at a time.
- stop: stop the background run.
- project_check <tier>: run a verify tier on the whole project, only when the human asks ("run the package
  check before the release"); text is the tier name (default package).
- cleanup: delete merged branches, stale worktree records and old run caches.
- push: push the current branch.
Walk-throughs and new work:
- open <id>: go through an item's choices with the human (answer its questions, decide on a block). Use when
  they want to work through it, not just see it.
- next: open everything waiting on the human, one after another ("what's next", "let's go through it").
- create <request>: new work for the architect to break into blueprints. One clear paragraph in the human's
  terms. Never for work that already has a blueprint: change or open that instead.
- patch <request>: a tiny low-risk change, straight to the worker.
- plan <request>: start or change a plan document.
- ask_reviewer <id> <question>: why the reviewer of a reviewed blueprint did something.
- answer <id or empty>: walk the human through an item's open questions as a wizard (its own questions, a blocked
  worker's, and yours about it); empty walks every open one. For "give me the questions for BP-002"."""

STEER_DEFAULT = {"cli": "claude", "model": "sonnet", "effort": "low"}


def steer_cfg(repo: Repo) -> dict:
    """Daedalus itself, the steerer: `roles.daedalus` in config (default Sonnet, low effort). Reading plain words
    against the board needs to know Daedalus well, not to design, so it doesn't run on the architect's model.
    Read-only, a small step cap."""
    cfg = dict(STEER_DEFAULT)
    cfg.update({k: v for k, v in repo.role("daedalus").items() if v is not None})
    cfg["tools"] = cfg["allowed_tools"] = CHAT_TOOLS
    cfg["max_steps"] = DISPATCH_STEPS
    cfg["_prints_reply"] = True        # dash.plain prints the reply; the run panel shouldn't quote it too
    return cfg


def _manual(repo: Repo, name: str) -> str:
    """A file of the drop-in core: the project's copy, or the one shipped with Daedalus when it hasn't got it."""
    for p in (repo.root / name, Path(__file__).resolve().parents[3] / "core" / ".daedalus" / name):
        if p.is_file():
            return p.read_text(encoding="utf-8")
    return ""


ASKS = "asks.md"


def add_asks(repo: Repo, asks: list[str]) -> list[str]:
    """Keep Daedalus's questions for the human in `.daedalus/asks.md` until they're answered (shown in For you,
    answered with `answer`). An ask about one item starts with its id ("BP-002: ..."). Returns the new ones."""
    from . import questions
    path = repo.root / ASKS
    if not path.is_file():
        path.write_text("# Questions for you\n\nDaedalus keeps what it needs you to answer here until you do.\n\n"
                        "## Open questions\n\n## Decisions\n\n", encoding="utf-8")
    text = path.read_text(encoding="utf-8")
    have = {q.text.strip().lower() for q in questions.parse(text)}
    new = [a.strip() for a in asks if a.strip() and a.strip().lower() not in have]
    if not new:
        return []
    n = max([q.number for q in questions.parse(text)] or [0])
    lines = "".join(_ask_lines(n + i, a) for i, a in enumerate(new, 1))
    text = re.sub(r"(?m)^## Open questions[ \t]*\r?\n(?:\s*None\.\s*\n)?", lambda m: "## Open questions\n\n", text, 1)
    span = re.search(r"(?m)^## Open questions[ \t]*\r?\n", text)
    nxt = re.search(r"(?m)^##\s+", text[span.end():])
    at = span.end() + (nxt.start() if nxt else len(text) - span.end())
    body = text[span.end():at].rstrip("\n")
    text = text[:span.end()] + (body + "\n" if body.strip() else "\n") + lines + "\n" + text[at:]
    path.write_text(re.sub(r"\n{3,}", "\n\n", text), encoding="utf-8")
    return new


def _ask_lines(n: int, ask: str) -> str:
    """One ask as a numbered question; options written inline ("... A: yes ... B: no") become lettered choices,
    so the wizard offers them as letters."""
    parts = re.split(r"(?:^|\s)([A-D])[:)]\s+", ask)
    if len(parts) < 5 or [p for p in parts[1::2]] != [chr(65 + i) for i in range(len(parts[1::2]))]:
        return f"{n}. {ask}\n"
    out = f"{n}. {parts[0].strip()}\n"
    for key, label in zip(parts[1::2], parts[2::2]):
        label = label.strip().rstrip(".")
        rec = bool(re.search(r"\(recommended\b[^)]*\)", label, re.I))
        label = re.sub(r"\s*\(recommended\b[^)]*\)", "", label, flags=re.I).strip()
        out += f"   - {key}: {label}{' (recommended)' if rec else ''}\n"
    return out


def open_asks(repo: Repo, ident: str = "") -> list:
    from . import questions
    path = repo.root / ASKS
    qs = questions.parse(path.read_text(encoding="utf-8")) if path.is_file() else []
    return [q for q in qs if not ident or q.text.upper().startswith(ident.upper())]


def dispatch(repo: Repo, message: str, board: str, session: str | None = None, out=print,
             last: str = "") -> dict:
    """Plain words from the shell. Daedalus (the steerer, `steer_cfg`) reads them with the board in front of it
    and answers: a short reply (the answer itself when it's a question), the actions to take in order, and its
    questions for the human. Follow-ups, and its look at what its actions did, resume the same session with the
    fresh board. Returns {"reply", "actions": [{"do", "id", "text"}], "asks", "session"}."""
    cfg = steer_cfg(repo)
    rules = (f"Answer with a short reply to the human in plain text, no markdown (one to four sentences: the answer itself if they asked a "
             f"question, otherwise what you're doing; mention anything you'd suggest but weren't asked to do), then "
             f"one fenced ```json block, the last thing in your message, shaped "
             f"{{\"actions\": [{{\"do\": \"approve\", \"id\": \"BP-001\", \"text\": \"\"}}], \"ask\": []}}. Put "
             f"every question you need the human to answer in \"ask\", one short self-contained question each, "
             f"starting with the id it's about (\"BP-001: What Autumn Color values did you settle on?\"); they're "
             f"kept and shown until answered, so don't rely on the reply for them, and don't re-ask one that's "
             f"already open. Actions, "
             f"in the order the human wants them:\n{DISPATCH_ACTIONS}\n\nThe human's own words are the go-ahead: "
             f"do what they ask without asking back, and when they ask for an outcome (\"finish 001 and start the "
             f"rest\"), send every step it takes, in order (finish BP-001, approve the drafts they've seen, then "
             f"execute), "
             f"never just the first step with a note telling them to say the next. But approve, drop, check, merge "
             f"and push only what their words ask for; never on your own initiative. Use ids exactly as the board shows them; a bare number after "
             f"an id means the same prefix (\"BP-003 & 004\" is BP-003 and BP-004); \"it\", \"them\", \"the "
             f"copies\" mean what the conversation or the board points at. If you really can't tell what they "
             f"mean, ask in the reply and send no actions. Read a file only when the board doesn't answer it, and "
             f"never edit one.")
    if session:
        cfg["_resume"] = session
        cfg["_resume_prompt"] = ((f"What Daedalus did with your last actions:\n{last}\n\n" if last else "")
                                 + f"The board now:\n\n{board}\n\nThe human says: \"{message.strip()}\"\n\n"
                                 f"Same rules: a short reply, then the ```json actions block. Don't repeat an "
                                 f"action that already happened unless they ask again.")
    pack = packs.Pack("daedalus")
    pack.add(1, "who you are (roles/daedalus.md)", _manual(repo, "roles/daedalus.md"))
    pack.add(1, "how Daedalus works (DAEDALUS.md)", _manual(repo, "DAEDALUS.md"))
    pack.add(2, "project.md", (repo.root / "project.md").read_text(encoding="utf-8")
             if (repo.root / "project.md").is_file() else "(none)")
    pack.add(5, "the board (everything open, as the dashboard shows it)", board)
    pack_path = packs.write(repo, pack, "repo-dispatch", True)
    prompt = (f"You are Daedalus, the tool itself, at the dashboard: the human steers you in plain words (approve "
              f"this, drop those, what's next, build that) and you turn it into actions. Read the context pack at "
              f"{rel(repo, pack_path)} in full. The human says: \"{message.strip()}\"\n\n{rules}")
    res = _call(repo, "daedalus", cfg, prompt, pack_path, False, None, False, out)
    text = (res.last_message if res else "") or ""
    if res and res.run and res.run.session and (res.capped or "```" not in text):
        # it ran out of steps reading, or stopped before its answer: one short turn to answer with what it has,
        # never a silent nothing
        cfg2 = steer_cfg(repo)
        cfg2["max_steps"] = 1
        cfg2["_resume"] = res.run.session
        cfg2["_resume_prompt"] = ("Stop reading now. Answer the human with what you've found so far: your reply "
                                  "(plain text, say what you couldn't check), then the ```json block.")
        res2 = _call(repo, "daedalus", cfg2, prompt, pack_path, False, None, False, out)
        text = (res2.last_message if res2 else "") or text
        res = res2 or res
    if not text.strip():
        text = "I couldn't finish reading that in time, so I did nothing. Ask again, or more narrowly."
    reply, actions = parse_dispatch(text)
    reply = re.sub(r"\*\*(.+?)\*\*", r"\1", reply)       # a terminal shows markdown bold as raw asterisks
    return {"reply": reply, "actions": actions, "asks": parse_asks(text),
            "session": res.run.session if res and res.run else None}


def parse_dispatch(text: str) -> tuple[str, list[dict]]:
    """The reply and the actions from a dispatch answer. A missing or broken json block means no actions: the
    reply is still shown, and nothing is done on a guess."""
    import json as _json
    blocks = list(re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S))
    if not blocks:
        return text.strip(), []
    reply = (text[:blocks[-1].start()] + text[blocks[-1].end():]).strip()
    try:
        data = _json.loads(blocks[-1].group(1))
    except ValueError:
        return reply, []
    acts = []
    for a in data.get("actions") or []:
        if isinstance(a, dict) and str(a.get("do", "")).strip():
            acts.append({"do": str(a["do"]).strip().lower(), "id": str(a.get("id") or "").strip().upper(),
                         "text": str(a.get("text") or "").strip()})
    return reply, acts


def parse_asks(text: str) -> list[str]:
    """The questions the architect put to the human (`"ask": [...]` in its json block), shown together at the end
    of the turn so none scrolls away."""
    import json as _json
    blocks = list(re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S))
    try:
        data = _json.loads(blocks[-1].group(1)) if blocks else {}
    except ValueError:
        return []
    asks = data.get("ask") or []
    return [str(q).strip() for q in (asks if isinstance(asks, list) else [asks]) if str(q).strip()]


# ---------- /btw: a short aside with the architect, or the reviewer about its review ----------

CHAT_TOOLS = ["Read", "Glob", "Grep"]       # read only: an aside never edits anything
CHAT_STEPS = 15
SUGGESTION_FORMAT = (
    "If what the human says points at new work or a change, end your answer with a `## Suggestion` heading and "
    "exactly one question in the format below, with options from this list (only the ones that fit, the one "
    "you'd pick first marked recommended):\n"
    "- A: Create a blueprint: <the request in one plain sentence>\n"
    "- B: Patch: <a tiny low-risk change in one sentence>\n"
    "- C: Plan: <what to add to which plan>\n"
    "- D: Change {bp}: <the edit to that blueprint>\n"
    "- E: Nothing for now\n"
    "No `## Suggestion` section when there's nothing to act on.")


def btw(repo: Repo, message: str, bp: state.Blueprint | None = None, session: str | None = None,
        out=print) -> dict:
    """One turn of an aside. With a blueprint that has a review, the reviewer answers about it (so the human can
    ask why it flagged something); otherwise the architect answers about the project. Read-only tools, a small
    step cap, low effort unless `routing.architect.chat` says otherwise. A follow-up resumes the same session, so
    it keeps what it already read. Returns {"text", "session", "role"}."""
    from .questions import FORMAT_HELP
    role = "reviewer" if bp is not None and bp.latest_review() else "architect"
    if role == "reviewer":
        cfg = role_cfg(repo, "reviewer", bp)
    else:
        cfg = architect_cfg(repo, bp, "chat")
        if cfg.get("_tier") != "chat":
            cfg["effort"] = "low"
    cfg["tools"] = cfg["allowed_tools"] = CHAT_TOOLS
    cfg["max_steps"] = CHAT_STEPS
    who = "the reviewer of " + bp.id if role == "reviewer" else "the architect"
    suggestion = SUGGESTION_FORMAT.replace("{bp}", bp.id if bp else "BP-NNN") + "\n\n" + FORMAT_HELP
    if session:
        cfg["_resume"] = session
        cfg["_resume_prompt"] = (f"The human follows up: \"{message.strip()}\"\n\nSame rules: short, plain, no "
                                 f"edits; a `## Suggestion` only if there's something to act on.")
    extra = []
    if bp is not None and role == "reviewer":
        rev = bp.latest_review()
        extra.append((f"your review ({rev[2].name})", rev[2].read_text(encoding="utf-8")))
    elif bp is None:
        extra += [("open blueprints", _open_list(repo, True)), ("plans", plans_list(repo, True))]
    pack_path = packs.write(repo, packs.build(repo, role, bp, extra=extra), f"{bp.id if bp else 'repo'}-btw", True)
    prompt = (f"This is not a work call. You are {who}, and the human is asking you something as an aside from "
              f"the Daedalus dashboard, like a quick chat. Read the context pack at {rel(repo, pack_path)} in full. "
              f"The human says: \"{message.strip()}\"\n\nAnswer in plain words, briefly: a few sentences, or a "
              f"short list when that's clearer. If you need to look something up, search first and read only the "
              f"part you need. Don't edit or write any file, don't change a status, and don't write a review. "
              f"Ask the human back when you need to know more to answer well.\n\n{suggestion}")
    res = _call(repo, role, cfg, prompt, pack_path, False, bp, False, out)
    return {"text": (res.last_message if res else "") or "", "session": (res.run.session if res and res.run else None),
            "role": role}
