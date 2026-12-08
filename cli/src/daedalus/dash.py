"""The dashboard and everything you open from it.

`daedalus` shows the dashboard: every open blueprint with a plain status (Planned, In progress, Blocked, Needs
your check, ...), what is running now, recent work, and plans. Type a blueprint id to open it: why it's where it
is, a recommendation and a wizard of options (Enter takes the recommended one, a letter picks, or type your own).
`/execute` runs everything planned (or one blueprint) and brings any question Claude or Codex asks back here.
`/create` and `/plan` hand your words to the architect, which asks its follow-up questions here too.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from pathlib import Path


from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from rich.markdown import Markdown

from . import feature, links, live, loop, questions, roles, state, ui, verify
from .repo import Refused, Repo, read_doc, section, set_field, strip_comments

ID_RE = re.compile(r"^(BP|INTAKE)-\d+$", re.I)


# ---------- plain statuses ----------

def describe(repo: Repo, b: state.Blueprint, status_of: dict, running: str | None) -> dict:
    """label, style, why (one line), group: needs | flight | ready | later | done."""
    st = b.status
    if b.hand_edited:
        return _d("Status edited by hand", "bold red", f"file says {st}, log says {b.recorded_status or 'draft'}",
                  "needs")
    if running and running == b.id:
        return _d("Working", "bold bright_cyan", _loop_phase(repo), "flight")
    if st in ("draft", "approved"):
        twin = duplicate_of(repo, b)
        if twin:
            return _d("Copy", "bold red", f"same work as {twin.id}; drop it (it won't run)", "needs")
    if st in ("approved", "in_progress", "changes_requested"):
        s = roles.step_up_pending(repo, b)
        if s:
            return _d("Needs your call", "bold yellow", f"struggling ({s['why']}); step up to {s['to_label']}?",
                      "needs")
    if st == "draft":
        n = len(questions.parse(b.text))
        if n:
            return _d("Needs answers", "yellow", f"{n} question{'s' if n != 1 else ''} from the architect", "needs")
        errs = state.validate(b)
        if errs:
            return _d("Draft", "yellow", f"incomplete: {errs[0]}", "needs")
        return _d("Draft", "yellow", "ready for your go-ahead", "needs")
    if st == "approved":
        waiting = [x for x in b.lst("blocked_by") if status_of.get(x) not in state.DONE_FOR_DEPS]
        if waiting:
            return _d("Waiting", "dim", "on " + ", ".join(links.describe_ref(repo, x) if ":" in x else x
                                                         for x in waiting), "later")
        holder = checkout_holder(repo, b, status_of)
        if holder:
            return _d("Planned", "cyan", f"starts after {holder} is merged (one checkout)", "ready")
        return _d("Planned", "cyan", "ready to execute", "ready")
    if st == "in_progress":
        last = _last_transition(b)
        why = "unblocked, pending work" if last and last.get("from") == "escalated" else (
            "back from verify, pending work" if last and last.get("from") == "implemented" else "pending work")
        return _d("In progress", "bright_cyan", why, "ready")
    if st == "changes_requested":
        return _d("Changes requested", "yellow", "the reviewer asked for changes; pending work", "ready")
    if st == "implemented":
        pend = state.pending_tiers(repo, b, None, "review")
        return _d("Built", "bright_blue", "verify pending" if pend else "review pending", "ready")
    if st == "in_review":
        return _d("In review", "magenta", "reviewer's turn", "ready")
    if st == "escalated":
        return _d("Blocked", "bold red", _block_reason(b), "needs")
    if st == "accepted":
        held = links.merge_blockers(repo, b)
        if held:
            return _d("Accepted", "bright_blue", f"merges after its linked work: {held[0]}", "later")
        final = state.pending_tiers(repo, b, repo.code_id(), "final")
        if final:
            return _d("Accepted", "bright_blue", f"reviewer accepted it; {' and '.join(final)} verify runs next "
                      f"(/execute)", "ready")
        human = state.pending_tiers(repo, b, None, "merge")
        if human:
            return _d("Needs your check", "bold yellow", f"accepted by the reviewer; your {' and '.join(human)} "
                      f"check, then merge", "needs")
        if feature.on(repo):     # the run commits it locally and goes on; nothing for you to do
            return _d("Accepted", "bright_blue", "the reviewer accepted it; committed locally when the run goes on "
                      "(/execute)", "ready")
        return _d("Ready to merge", "bold green", "the reviewer accepted it", "needs")
    if st == "merged":
        return _d("Done", "dim green", "merged", "done")
    return _d(st.replace("_", " ").capitalize(), "dim", "", "done")


def _d(label, style, why, group):
    return {"label": label, "style": style, "why": why, "group": group}


def _last_transition(b: state.Blueprint) -> dict | None:
    return next((e for e in reversed(b.events()) if e.get("type") == "transition"), None)


def _block_reason(b: state.Blueprint) -> str:
    log = b.dir / "worklog.md"
    if log.is_file():
        qs = questions.parse(log.read_text(encoding="utf-8"), "Blocked")
        if qs:
            return f"asks: {qs[0].text}"
        prose = questions.blocked_text(log.read_text(encoding="utf-8"))
        if prose:
            return " ".join(prose.split())[:110]
    t = next((e for e in reversed(b.events()) if e.get("type") == "transition" and e.get("to") == "escalated"), None)
    return (t or {}).get("note") or "stopped and needs a decision"


def _loop_phase(repo: Repo) -> str:
    lp = live._read(repo.cache / "loop.json")
    lv = live._read(repo.cache / "live.json")
    bits = [lp.get("phase", "running")]
    if lv and not lv.get("done") and live._alive(lv.get("pid")):
        bits.append(ui.clock(time.time() - (lv.get("started") or time.time())))
        if lv.get("tokens"):
            bits.append(f"{ui.tok(lv['tokens'])} tok")
        if lv.get("plan"):
            bits.append(f"plan {lv['plan'][0]}/{lv['plan'][1]}")
    return "  ".join(bits)


def running_bp(repo: Repo) -> str | None:
    lp = live._read(repo.cache / "loop.json")
    if lp and not lp.get("done") and live._alive(lp.get("pid")):
        return lp.get("bp")
    return None


# ---------- the dashboard ----------

GROUP_ORDER = {"needs": 0, "flight": 1, "ready": 2, "later": 3, "done": 4}


def _ago(ts: str) -> str:
    try:
        t = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return ""
    s = (datetime.now(timezone.utc) - t).total_seconds()
    if s < 90:
        return "just now"
    if s < 3600:
        return f"{int(s // 60)}m ago"
    if s < 86400:
        return f"{int(s // 3600)}h ago"
    return f"{int(s // 86400)}d ago"


RECENT_WORDS = {"implemented": "built", "accepted": "accepted by the reviewer", "merged": "merged",
                "escalated": "blocked", "changes_requested": "sent back with changes", "approved": "approved",
                "in_progress": None, "draft": "drafted", "in_review": None, "abandoned": "dropped"}


def intake_title(text: str) -> str:
    """The human's own words: the first line inside the Original message fence."""
    m = re.search(r"(?s)## Original message.*?(`{3,})[^\n]*\n(.*?)\n\1", text)
    first = next((l.strip() for l in (m.group(2) if m else "").splitlines() if l.strip()), "")
    return first[:140]


def recent(repo: Repo, n: int = 6) -> list[tuple[str, str, str]]:
    items = []
    for b in state.all_blueprints(repo):
        for e in b.events():
            if e.get("type") == "transition":
                word = RECENT_WORDS.get(e.get("to"))
                if e.get("to") == "in_progress" and e.get("from") == "escalated":
                    word = "unblocked"
                if word:
                    items.append((e.get("ts", ""), b.id, word))
            elif e.get("type") == "verify":
                items.append((e.get("ts", ""), b.id, f"verify {e.get('tier')} {e.get('result')}"))
    items.sort(key=lambda x: x[0], reverse=True)
    return items[:n]


def linked_lines(repo: Repo) -> list[str]:
    """One line per linked repo: where it is, its open blueprints, whether a run is going there."""
    out = []
    for alias in links.configured(repo):
        try:
            other = links.linked(repo, alias)
        except Refused as e:
            out.append(f"{alias}: {e}")
            continue
        # only the linked work this repo's open blueprints wait on: the other repo's own backlog (spikes, its
        # other work) is its board's business
        waits = sorted({links.parse_ref(r)[1] for b in state.all_blueprints(repo)
                        if b.status not in ("merged", "abandoned") for r in links.linked_refs(b)
                        if links.parse_ref(r)[0] == alias})
        open_ = [(i, links.status(repo, f"{alias}:{i}")) for i in waits]
        open_ = [(i, s) for i, s in open_ if s != "merged"]
        run = running_bp(other)
        what = (f"waiting on {', '.join(f'{i} ({s})' for i, s in open_)}" if open_
                else "nothing here waits on it")
        out.append(f"{alias}: {other.top.name}, {what}" + (f"; running {run}" if run else ""))
    return out


def dashboard(repo: Repo, width: int | None = None):
    from rich.console import Group
    bps = state.all_blueprints(repo)
    status_of = links.status_map(repo, bps)
    run = running_bp(repo)
    rows = []
    for b in bps:
        d = describe(repo, b, status_of, run)
        if d["group"] == "done":
            continue
        rows.append((GROUP_ORDER[d["group"]], b, d))
    rows.sort(key=lambda r: (r[0], r[1].id))
    from . import gitops
    gl = gitops.status_line(repo) if repo.is_git() else ""
    parts = [Text.assemble(("daedalus", "bold cyan"), ("  " + repo.top.name, "dim"), ("   " + gl if gl else "", "dim"))]
    if run:
        parts.append(Text.assemble(("Now  ", "dim"), (f"{run}  {_loop_phase(repo)}", "bold bright_cyan")))
    for line in linked_lines(repo):
        parts.append(Text.assemble(("Linked  ", "dim"), (line, "dim")))
    intakes = [p for p in sorted((repo.root / "work").glob("INTAKE-*.md")) if read_doc(p)[0].get("status") != "closed"]
    if rows or intakes:
        # ids and statuses never shrink; the title and the why share what's left (Rich's ratio columns drop whole
        # columns on a narrow console instead of shrinking them, so the widths are set here)
        ids = [p.stem for p in intakes] + [b.id for _, b, _ in rows]
        labels = ["Needs answers", "Ready to draft", "Breakdown"] if intakes else []
        labels += [d["label"] for _, _, d in rows]
        idw, lw = max(len(x) for x in ids), max(len(x) for x in labels)
        room = max(20, (width or ui.console.width) - idw - lw - 6)
        tw = min(46, max(12, room * 3 // 5))
        ww = max(8, min(60, room - tw))
        t = Table.grid(padding=(0, 2))
        t.add_column(no_wrap=True, width=idw)
        t.add_column(no_wrap=True, overflow="ellipsis", width=tw)
        t.add_column(no_wrap=True, width=lw)
        t.add_column(no_wrap=True, overflow="ellipsis", width=ww)
        for p in intakes:
            meta, text = read_doc(p)
            n = len(questions.parse(text))
            label = "Needs answers" if n else ("Ready to draft" if meta.get("status") == "approved" else "Breakdown")
            title = intake_title(text) or p.stem
            t.add_row(Text(p.stem, style="bold"), Text(title[:46]), Text(label, style="yellow"),
                      Text(f"{n} questions" if n else "the architect's breakdown of your request", style="dim"))
        for _, b, d in rows:
            t.add_row(Text(b.id, style="bold"), Text(str(b.meta.get("title", ""))), Text(d["label"], style=d["style"]),
                      Text(d["why"], style="dim"))
        parts += [Text(""), t]
    else:
        parts += [Text(""), Text("Nothing in flight. What do you want to work on?", style="bold")]
    plans = sorted((repo.root / "plans").glob("*.md"), key=lambda p: -p.stat().st_mtime) if (repo.root / "plans").is_dir() else []
    if plans:
        parts += [Text(""), Text("Plans", style="bold dim")]
        for p in plans[:5]:
            meta, text = read_doc(p)
            title = meta.get("title") or next((l[2:].strip() for l in text.splitlines() if l.startswith("# ")), p.stem)
            n = len(questions.parse(text))
            parts.append(Text.assemble(("  " + p.stem, "bold"), ("  " + title, ""),
                                       (f"  {n} open questions" if n else "", "yellow")))
    rec = recent(repo)
    if rec:
        parts += [Text(""), Text("Recently", style="bold dim")]
        for ts, bid, what in rec:
            parts.append(Text.assemble((f"  {_ago(ts):>9}  ", "dim"), (bid, "bold"), (f"  {what}", "")))
    hint = ("Type an id to open it  ·  /execute runs everything planned  ·  /create <idea>  ·  /patch <tiny fix>  ·  "
            "/plan <idea>  ·  or just say what you want")
    parts += [Text(""), Text(hint, style="dim")]
    return Group(*parts)


# ---------- the wizard ----------

def wizard(title: str, options: list[tuple[str, str, bool]], ask, out, body: str = "",
           custom: str | None = "or type your own answer") -> str:
    """Returns the chosen key, or the human's own words. Enter takes the recommended option. There's always room
    to type: where the caller takes free text (`custom`), it gets the words; where it can only act on a choice,
    the words go to Daedalus once this flow is done, and the wizard takes its last, do-nothing option ("Not now",
    "Leave it")."""
    passes_on = custom is None and bool(options)
    if passes_on:
        custom = "or tell Daedalus what you'd like instead"
    from rich.console import Group
    from rich.markdown import Markdown
    lines = Text()
    top = None
    if body and re.search(r"(?m)^\s*\|.*\|\s*$\n^\s*\|[\s:|-]+\|\s*$", body):
        top = Markdown(body.strip())        # a checklist table reads as a table, not as pipes
    elif body:
        lines.append(body.strip() + "\n\n")
    for key, label, rec in options:
        lines.append(f"  {key}  ", style="bold cyan")
        lines.append(label)
        if rec:
            lines.append("  (recommended)", style="green")
        lines.append("\n")
    rec_key = next((k for k, _, r in options if r), None)
    hint = []
    if rec_key:
        hint.append(f"Enter = {rec_key}")
    if options:
        hint.append("a letter picks")
    if custom:
        hint.append(custom)
    lines.append("\n" + "  ·  ".join(hint), style="dim")
    ui.console.print(Panel(Group(top, lines) if top is not None else lines, title=Text(title, style="bold"),
                           title_align="left", border_style="cyan", padding=(0, 1)))
    keys = {k.upper() for k, _, _ in options}
    while True:
        raw = (ask("› ") or "").strip()
        if not raw and rec_key:
            return rec_key
        if raw.upper() in keys:
            return raw.upper()
        if raw and custom and len(raw) > 1:
            if passes_on:
                labels = ", ".join(f"{k}: {l}" for k, l, _ in options)
                QUEUED.append(f"At the \"{title}\" choice ({labels}) I said: {raw}")
                out("  noted; Daedalus picks that up when this is done")
                return options[-1][0]
            return raw
        out("  pick a letter" + (", press Enter for the recommended one" if rec_key else "")
            + (", or type your own answer" if custom else ""))


def ask_questions(path: Path, heading: str, ask, out, record_in: Path | None = None) -> int:
    """Walk every question in a section through the wizard. Answers go under Decisions in `record_in`
    (default: the same file); the question leaves the section. Returns how many were answered."""
    done = 0
    while True:
        qs = questions.parse(path.read_text(encoding="utf-8"), heading)
        if not qs:
            return done
        q = qs[0]
        opts = [(o.key, o.label, o.recommended) for o in q.options]
        pick = wizard(f"Question {done + 1}" + (f" of {done + len(qs)}" if len(qs) > 1 else ""), opts, ask, out,
                      body=q.text)
        reply = next((f"{o.key}: {o.label}" for o in q.options if o.key == pick), pick)
        if record_in and record_in != path:
            questions.answer(record_in, questions.Question(q.number, q.text), reply)
            text = path.read_text(encoding="utf-8")
            path.write_text(text.replace(q.raw, "", 1), encoding="utf-8")
        else:
            questions.answer(path, q, reply, heading)
        out(f"  noted: {reply}")
        done += 1


# ---------- opening things ----------

def open_item(repo: Repo, ident: str, ask, out, during_execute: bool = False) -> str:
    ident = ident.strip()
    if ident.upper().startswith("INTAKE"):
        return open_intake(repo, state.get_intake(repo, ident), ask, out)
    plan = (repo.root / "plans" / f"{ident}.md")
    if plan.is_file():
        return open_plan(repo, plan, ask, out)
    return open_blueprint(repo, state.get(repo, ident), ask, out, during_execute)


def _header(repo: Repo, b: state.Blueprint, d: dict) -> None:
    goal = " ".join(section(b.text, "Goal").split())
    body = Text()
    body.append(d["label"], style=d["style"])
    if d["why"]:
        body.append(f"  ·  {d['why']}", style="dim")
    body.append("\n")
    body.append_text(ui.stage_strip(b.status))
    if goal:
        body.append("\n\n" + goal[:500])
    ui.console.print(Panel(body, title=Text(f"{b.id}  {b.meta.get('title', '')}", style="bold"),
                           title_align="left", border_style=d["style"].split()[-1] if d["style"] else "white",
                           padding=(0, 1)))


def open_blueprint(repo: Repo, b: state.Blueprint, ask, out, during_execute: bool = False,
                   asked_architect: bool = False) -> str:
    status_of = links.status_map(repo)
    d = describe(repo, b, status_of, running_bp(repo))
    _header(repo, b, d)
    st = b.status
    if b.hand_edited:
        out(f"  Put the status line in {roles.rel(repo, b.path)} back to '{b.recorded_status or 'draft'}'; "
            f"then open it again.")
        return ""

    twin = duplicate_of(repo, b) if st in ("draft", "approved") else None
    if twin:
        pick = wizard("A copy of other work", [("A", "Drop it", True), ("B", "It's different work, keep it", False),
                                               ("C", "Leave it for now", False)], ask, out,
                      body=f"Same title as {twin.id} ({twin.meta.get('title')}, {twin.status}). A copy never runs.",
                      custom=None)
        if pick == "A":
            return _drop(repo, b)
        if pick != "B":
            return ""
        b.log({"type": "not_a_copy", "by": "you", "of": twin.id})
        return open_blueprint(repo, state.reload(b), ask, out, during_execute)

    if st == "draft":
        n = ask_questions(b.path, "Open questions", ask, out)
        b = state.reload(b)
        errs = state.validate(b)
        if errs:
            body = "; ".join(errs)
            if asked_architect:
                body += "\nThe architect has had a go and it still isn't complete."
            finish = not asked_architect          # once the architect has had a go, don't recommend paying again
            options = [("A", "Drop it", not finish)]
            if not asked_architect:
                options.append(("B", "Ask the architect to finish it", finish))
            options.append(("C", "Leave it for now", False))
            pick = wizard("It isn't complete yet", options, ask, out,
                          body=body, custom="or say what to change in it")
            if pick == "A":
                return _drop(repo, b)
            if pick == "C":
                return ""
            if pick == "B" and not asked_architect:
                roles.finish_drafts(repo, [b], out)
            else:
                roles.revise_headless(repo, b.path, pick, b, out)
            b = state.reload(b)
            if state.validate(b):          # one more look, never the same loop again
                return open_blueprint(repo, b, ask, out, during_execute, asked_architect=True)
            return open_blueprint(repo, b, ask, out, during_execute)
        body = _summary(b, repo) + (f"\n\n{n} answer{'s' if n != 1 else ''} recorded under Decisions." if n else "")
        pick = wizard("Go ahead?", [("A", "Approve and execute now", not during_execute),
                                    ("B", "Approve, execute later", during_execute),
                                    ("C", "Drop it", False)], ask, out, body=body, custom="or say what to change")
        if pick in ("A", "B"):
            state.transition(repo, b.id, "approved", "you")
            if pick == "A" and not during_execute:
                return execute(repo, b.id, ask, out)
            return f"{b.id}: planned"
        if pick == "C":
            return _drop(repo, b)
        roles.revise_headless(repo, b.path, pick, b, out)
        return open_blueprint(repo, state.reload(b), ask, out, during_execute)

    if st == "escalated":
        log = b.dir / "worklog.md"
        text = log.read_text(encoding="utf-8") if log.is_file() else ""
        prose = questions.blocked_text(text)
        if prose:
            ui.console.print(Panel(Text(prose[:900]), title="what the worker said", title_align="left",
                                   border_style="dim", padding=(0, 1)))
        if questions.parse(text, "Blocked"):
            ask_questions(log, "Blocked", ask, out, record_in=b.path)
            questions.resolve_blocked(log)
            state.transition(repo, b.id, "in_progress", "you", "unblocked: answered in Daedalus")
            return f"{b.id}: unblocked, pending work"
        if asked_architect:
            out("  The architect didn't leave a question this time; pick what to do, or say it in your own words.")
        options = [] if asked_architect else [("A", "Ask the architect for options", True)]
        options += [("B", "Send it back to work as it is", asked_architect), ("C", "Drop it", False)]
        can_requeue, _ = state.requeue_check(repo, b)
        if can_requeue:
            # stopped with nothing to decide: back in line, no new approval (it's what you approved)
            options = [(k, l, False) for k, l, _ in options] + [
                ("Q", "Back to the queue: it starts when it's next in line", True)]
        pick = wizard("How do you want to unblock it?", options, ask, out, body=_block_reason(b),
                      custom="or tell the worker what to do")
        if pick == "Q" and can_requeue:
            return state.requeue(repo, b.id)
        if pick == "A" and not asked_architect:
            roles.blocked_options(repo, b, out)
            return open_blueprint(repo, state.reload(b), ask, out, during_execute, asked_architect=True)
        if pick == "B":
            if log.is_file():
                questions.resolve_blocked(log)
            state.transition(repo, b.id, "in_progress", "you", "unblocked as is")
            return f"{b.id}: unblocked, pending work"
        if pick == "C":
            return _drop(repo, b)
        questions.answer(b.path, questions.Question(0, "Instruction after a block"), pick)
        if log.is_file():
            questions.resolve_blocked(log)
        state.transition(repo, b.id, "in_progress", "you", "unblocked with an instruction")
        return f"{b.id}: unblocked with your instruction, pending work"

    if st == "accepted" and d["label"] == "Needs your check":
        tier = state.pending_tiers(repo, b, None, "merge")[0]
        body = verify.checklist(repo, tier)
        caps = latest_captures(b)
        if caps:
            body += "\n\nCaptures from the capture tier (the reviewer has seen them):\n" + "\n".join(f"  {c}" for c in caps)
        acs = [l.strip() for l in section(b.text, "Acceptance criteria").splitlines() if "(visual)" in l]
        if acs:
            body += "\n\nThis blueprint's own:\n" + "\n".join(acs)
        pick = wizard(f"Your {tier} check", [("A", "Looks right", False), ("B", "Something's wrong", False),
                                             ("C", "Not checked yet", False)], ask, out, body=body,
                      custom="or describe what's wrong")
        if pick == "C":
            return f"{b.id}: still waiting for your {tier} check"
        code = repo.code_id()
        if pick == "A":
            state.record_verify(repo, b.id, tier, "pass", code, "you")
            if during_execute:
                return f"{b.id}: {tier} passed"
            return open_blueprint(repo, state.reload(b), ask, out)       # straight on to the merge question
        note = pick if pick != "B" else (ask("  What's wrong? › ") or "").strip()
        msgs = state.record_verify(repo, b.id, tier, "fail", code, "you", note=note or None)
        return f"{b.id}: {tier} failed; " + ("; ".join(msgs) or "sent back to the worker")

    if st == "accepted":
        rev = b.latest_review()
        body = ""
        if rev:
            body = " ".join(section(strip_comments(rev[2].read_text(encoding="utf-8")), "Summary").split())[:600]
        from . import gitops
        files, mixed = gitops.blueprint_files(repo, b) if repo.is_git() else ([], [])
        code = [f for f in files if not f.startswith(".daedalus/")]
        if code:
            body += ("\n\n" if body else "") + f"The merge commits {len(code)} file{'s' if len(code) != 1 else ''} " \
                    f"this blueprint changed (and its records), nothing else: " + ", ".join(code[:8]) \
                    + (" ..." if len(code) > 8 else "")
        pick = wizard("Merge it?", [("A", "Merge and commit", True), ("B", "Not yet", False)], ask, out, body=body,
                      custom=None)
        if pick != "A":
            return ""
        leave = []
        if mixed:
            k = wizard("Some files had changes before the worker started", [
                ("A", "Commit them as they are now", True), ("B", "Leave them out of the commit", False)], ask, out,
                body="These already had uncommitted changes (maybe yours) when the worker edited them: "
                     + ", ".join(mixed) + ". The commit takes the whole file.", custom=None)
            leave = mixed if k == "B" else []
        mode = gitops.settings(repo)["push"]
        push = None
        if mode == "ask" and repo.is_git():
            k = wizard(f"Push {gitops.branch(repo)} after the commit?", [("A", "Push", True), ("B", "Not now", False)],
                       ask, out, custom=None)
            push = k == "A"
        return roles.merge(repo, b.id, out, push=push, leave_out=leave)

    if d["label"] == "Needs your call":
        s = roles.step_up_pending(repo, b)
        pack = f"about {ui.tok(s['pack'])} tokens" if s.get("pack") else "about one context pack"
        body = (f"{b.id} has struggled on {s['from_label']}: {s['why']}.\n\n"
                f"Stepping up means the next run uses {s['to_label']}. A different model can't reuse the cache, so "
                f"that run's first turn costs {pack} at full price; after that it caches as usual. Trying again on "
                f"{s['from_label']} keeps the cache only if it runs soon, and may fail the same way.")
        pick = wizard("Step up the model?", [("A", f"Step up to {s['to_label']}", True),
                                             ("B", f"Try again on {s['from_label']}", False),
                                             ("C", "Stop here for now", False)], ask, out, body=body,
                      custom="or tell the worker what to do differently (stays on the same model)")
        if pick == "C":
            return f"{b.id}: left as it is"
        if pick == "A":
            roles.decide_step_up(repo, b, "up")
            msg = f"{b.id}: next run on {s['to_label']}"
        elif pick == "B":
            roles.decide_step_up(repo, b, "stay")
            msg = f"{b.id}: trying again on {s['from_label']}"
        else:
            questions.answer(b.path, questions.Question(0, "Instruction after struggling"), pick)
            roles.decide_step_up(repo, b, "stay", note=pick)
            msg = f"{b.id}: trying again on {s['from_label']} with your instruction"
        if during_execute:
            return msg
        out(msg)
        return execute(repo, b.id, ask, out)

    if st == "approved" and d["label"] == "Waiting":
        out(f"  {b.id} starts once {d['why'][3:]} is accepted or merged.")
        return ""

    if st in ("approved", "in_progress", "changes_requested", "implemented", "in_review"):
        if during_execute:
            return ""
        pick = wizard("Execute it?", [("A", "Execute now", True), ("B", "Not now", False)], ask, out,
                      body=_summary(b, repo), custom="or say what to change first")
        if pick == "A":
            return execute(repo, b.id, ask, out)
        if pick == "B":
            return ""
        roles.revise_headless(repo, b.path, pick, b, out)
        return open_blueprint(repo, state.reload(b), ask, out)
    return ""


def latest_captures(b: state.Blueprint) -> list[str]:
    for e in reversed(b.events()):
        if e.get("type") == "verify" and e.get("tier") == "capture" and e.get("captures"):
            return list(e["captures"])
    return []


def _summary(b: state.Blueprint, repo: Repo | None = None) -> str:
    acs = [l.strip()[6:].strip() for l in section(b.text, "Acceptance criteria").splitlines()
           if l.strip().startswith("- [")]
    risk = b.risk + (" (visual)" if "visual" in b.tags else "") + (" (patch lane)" if b.is_patch else "")
    checks = ["fast"] + state.required_tiers(repo, b, "review") + state.required_tiers(repo, b, "final") \
        + state.required_tiers(repo, b, "merge")
    if feature.on(repo) and "visual" in b.tags:
        checks.append("your look at the built feature")
    lines = [f"risk {risk}  ·  touches {', '.join(b.lst('nav')) or '-'}  ·  checks {', '.join(dict.fromkeys(checks))}"]
    if repo:
        lines.append("runs on: " + roles.route_summary(repo, b))
    if acs:
        lines.append("Done when:")
        lines += [f"  • {a[:120]}" for a in acs[:6]]
        if len(acs) > 6:
            lines.append(f"  • ... {len(acs) - 6} more")
    return "\n".join(lines)


def _norm_title(t) -> str:
    t = re.sub(r"\((draft|approved|accepted)[^)]*\)?", "", str(t or ""), flags=re.I)   # "(draft)" from the old bug
    return " ".join(re.findall(r"[a-z0-9]+", t.lower()))


def _goal(b: state.Blueprint) -> str:
    return _norm_title(strip_comments(section(b.text, "Goal")))


def duplicate_of(repo: Repo, b: state.Blueprint) -> state.Blueprint | None:
    """An older blueprint, not dropped, with the same title and the same Goal: this one is a copy of it.
    A title alone isn't enough: an architect can give sibling blueprints one title ("Tighten the guide") with
    different goals, and those must all run."""
    mine = _norm_title(b.meta.get("title"))
    if not mine or any(e.get("type") == "not_a_copy" for e in b.events()):
        return None
    goal = _goal(b)
    for o in state.all_blueprints(repo):
        if o.id < b.id and o.status != "abandoned" and _norm_title(o.meta.get("title")) == mine:
            theirs = _goal(o)
            if goal and theirs and goal != theirs:
                continue
            return o
    return None


def _drop(repo: Repo, b: state.Blueprint) -> str:
    if b.status not in ("draft", "escalated"):
        state.transition(repo, b.id, "escalated", "you", "dropping")
    state.transition(repo, b.id, "abandoned", "you", "dropped from the dashboard")
    return f"{b.id}: dropped"


# ---------- intakes and plans ----------

def open_intake(repo: Repo, path: Path, ask, out) -> str:
    meta, text = read_doc(path)
    rows = [l for l in section(text, "Proposed breakdown").splitlines() if l.startswith("|") and "---" not in l][1:]
    body = Text()
    said = intake_title(text)
    if said:
        body.append(f"“{said}”\n\n", style="italic")
    body.append("The architect proposes:\n")
    for r in rows[:8]:
        cells = [c.strip() for c in r.strip("|").split("|")]
        if len(cells) >= 3 and any(cells):
            # the ID column's label (A, B or an id), so questions that say "A and B above" can be followed
            label = re.sub(r"[`*()]", "", cells[1]).split(",")[0].strip() if len(cells) > 1 else ""
            label = label if label and label not in ("-", "none") else "•"
            body.append(f"  {label}  {cells[0]}: {cells[2]}"
                        + (f"  (risk {cells[4]})" if len(cells) > 4 and cells[4] else "") + "\n")
    ui.console.print(Panel(body, title=Text(f"{path.stem}  your request", style="bold"), title_align="left",
                           border_style="yellow", padding=(0, 1)))
    ask_questions(path, "Open questions", ask, out)
    pick = wizard("Draft these blueprints?", [("A", "Yes, draft them", True), ("B", "Drop the request", False)],
                  ask, out, custom="or say what to change in the breakdown")
    if pick == "B":
        set_field(path, "status", "closed")
        return f"{path.stem}: dropped"
    if pick != "A":
        roles.revise_headless(repo, path, pick, None, out)
        return open_intake(repo, path, ask, out)
    if read_doc(path)[0].get("status") != "approved":
        state.approve_intake(repo, path.stem)
    new = roles.draft_headless(repo, path.stem, out)
    if not new:
        return f"{path.stem}: the architect didn't draft anything; open it again or say what to change"
    return review_drafts(repo, new, ask, out)


def review_drafts(repo: Repo, new: list, ask, out) -> str:
    """Freshly drafted blueprints: their questions, then approve and execute in one go."""
    for b in new:
        ask_questions(b.path, "Open questions", ask, out)
    ready = [state.reload(b) for b in new if not state.validate(state.reload(b))]
    unfinished = [state.reload(b) for b in new if state.validate(state.reload(b))]
    if unfinished:
        body = "\n".join(f"{b.id} {b.meta.get('title', '')}: " + "; ".join(state.validate(b)) for b in unfinished)
        pick = wizard(f"{len(unfinished)} of {len(new)} drafts aren't finished", [
            ("A", "Ask the architect to finish them", True), ("B", "Leave them as drafts", False)], ask, out,
            body=body, custom=None)
        if pick != "A":
            return f"{len(unfinished)} unfinished drafts on the dashboard"
        roles.finish_drafts(repo, unfinished, out)
        new = [state.reload(b) for b in new]
        for b in new:
            ask_questions(b.path, "Open questions", ask, out)
        ready = [b for b in new if not state.validate(b)]
    names = ", ".join(f"{b.id} {b.meta.get('title', '')}" for b in new)
    if len(new) == 1:
        names += "\n\n" + _summary(state.reload(new[0]), repo)
    if not ready:
        return "the drafts still aren't complete; open one to see what's missing"
    pick = wizard(f"{len(ready)} blueprint{'s' if len(ready) != 1 else ''} ready",
                  [("A", "Approve and execute now", True), ("B", "Approve, execute later", False),
                   ("C", "Leave them as drafts to look at", False)], ask, out, body=names, custom=None)
    if pick == "C":
        return f"{len(new)} drafts on the dashboard"
    for b in ready:
        state.transition(repo, b.id, "approved", "you")
    skipped = [b.id for b in new if b not in ready and b.id not in {r.id for r in ready}]
    msg = f"approved {', '.join(b.id for b in ready) or 'none'}" + (f"; still drafts: {', '.join(skipped)}" if skipped else "")
    if pick == "A" and ready:
        out(msg)
        return execute(repo, None, ask, out, only=[b.id for b in ready])
    return msg


def open_plan(repo: Repo, path: Path, ask, out) -> str:
    meta, text = read_doc(path)
    body = "\n".join(l for l in strip_comments(text).splitlines()[:28])
    ui.console.print(Panel(Text(body), title=Text(f"plan  {path.stem}", style="bold"), title_align="left",
                           border_style="cyan", padding=(0, 1)))
    ask_questions(path, "Open questions", ask, out)
    pick = wizard("What next?", [("A", "Turn it into blueprints", False), ("B", "Keep it as a plan for now", True)],
                  ask, out, custom="or say what to change in it")
    if pick == "A":
        title = meta.get("title") or path.stem
        return create(repo, f"Build the plan in .daedalus/plans/{path.name} ({title}). Break it into blueprints.",
                      ask, out)
    if pick == "B":
        return f"plan {path.stem} saved"
    roles.revise_headless(repo, path, pick, None, out)
    return open_plan(repo, path, ask, out)


# ---------- the verbs ----------

def create(repo: Repo, message: str, ask, out) -> str:
    out("  the architect is reading the repo and your request...")
    path, drafted = roles.intake_headless(repo, message, out)
    if drafted:   # a simple request came back already drafted: no second architect call
        out(f"  one blueprint, nothing to ask: {drafted.id} is drafted already")
        return review_drafts(repo, [drafted], ask, out)
    return open_intake(repo, path, ask, out)


def patch(repo: Repo, message: str, ask, out) -> str:
    """`/patch`: a tiny low-risk change straight to the worker, no architect call; a cheaper reviewer checks it."""
    b = roles.patch_blueprint(repo, message)
    pick = wizard(f"Patch {b.id} ready", [("A", "Execute now", True), ("B", "Later", False)], ask, out,
                  body=_summary(b, repo) + f"\n\nNo architect call. If it turns out to need more than "
                       f"{roles.patch_max_files(repo)} files or a design decision, it comes back to you to /create.",
                  custom=None)
    if pick == "A":
        return execute(repo, b.id, ask, out)
    return f"{b.id}: planned (patch)"


def plan(repo: Repo, message: str, ask, out) -> str:
    out("  the architect is working on the plan...")
    changed = roles.plan_headless(repo, message, out)
    if not changed:
        return "the architect didn't change any plan; say more about what you want"
    msg = ""
    for p in changed:
        msg = open_plan(repo, p, ask, out)
    return msg


UNMERGED = ("in_progress", "implemented", "in_review", "changes_requested", "accepted", "escalated")


def checkout_holder(repo: Repo, b: state.Blueprint, status_of: dict) -> str | None:
    """The blueprint whose unmerged work is in the checkout, when `b` would have to start beside it. Blueprints
    work in place in one checkout, so a second one started before the first merges mixes their edits: the first's
    verify goes stale, and its review and scope check see the second's files. One at a time until merged
    (`limits.one_at_a_time: false` turns this off)."""
    if b.status != "approved" or (repo.config.get("limits") or {}).get("one_at_a_time") is False:
        return None
    for i, s in sorted(status_of.items()):
        if i == b.id or ":" in i or s not in UNMERGED:     # a linked repo's blueprint holds its own checkout
            continue
        if s == "escalated":
            # stopped and waiting on you: it holds the checkout only if its worker's edits are still there
            o = state.get(repo, i)
            files = {f for e in o.events() if e.get("type") == "files" for f in e.get("files") or []}
            if not files & set(repo.changed_files(None)):
                continue
        return i
    return None


def runnable(repo: Repo, b: state.Blueprint, status_of: dict) -> bool:
    if b.status == "accepted" and not b.hand_edited:
        if links.merge_blockers(repo, b):
            return False               # its linked work merges first, in that repo
        # the run still has work on it: commit it locally (feature flow), or its slow final tiers
        return feature.on(repo) or bool(state.pending_tiers(repo, b, repo.code_id(), "final"))
    if b.hand_edited or b.status not in ("approved", "in_progress", "changes_requested", "implemented", "in_review"):
        return False
    if roles.step_up_pending(repo, b):
        return False
    if b.status == "approved" and duplicate_of(repo, b):
        return False                   # a copy of other work: never built twice
    if b.status == "approved" and any(status_of.get(x) not in state.DONE_FOR_DEPS for x in b.lst("blocked_by")):
        return False
    if checkout_holder(repo, b, status_of):
        return False
    return True


def execute(repo: Repo, bp_id: str | None, ask, out, only: list[str] | None = None) -> str:
    """Run one blueprint, or everything runnable, until each needs you; ask its questions right here. From the
    interactive shell it goes to the background instead, so you keep steering while it runs."""
    import sys
    if BACKGROUND:
        return start_background(repo, bp_id if bp_id or not only or len(only) != 1 else only[0])
    import os
    # a background run has nobody to ask (and on Windows its empty stdin still claims to be a terminal)
    interactive = ui.stdin_is_terminal() and not os.environ.get("DAEDALUS_BACKGROUND")
    done = []
    for _ in range(20):
        bps = state.all_blueprints(repo)
        status_of = links.status_map(repo, bps)
        if bp_id:
            todo = [b for b in bps if b.id == state.get(repo, bp_id).id and runnable(repo, b, status_of)]
        else:
            todo = [b for b in bps if runnable(repo, b, status_of) and (only is None or b.id in only)
                    and b.id not in done]
        if not todo:
            break
        b = todo[0]
        ui.console.print(Text(f"\n▶ {b.id}  {b.meta.get('title', '')}", style="bold cyan"))
        result = loop.run(repo, b.id, out)
        out(result)
        if result.startswith("NEEDS YOU") and interactive:
            ob = state.get(repo, b.id)
            msg = open_blueprint(repo, ob, ask, out, during_execute=True)
            if msg:
                out(msg)
            nb = state.get(repo, b.id)
            # go round again only if your answer moved it: otherwise the same stop comes straight back
            moved = len(nb.events()) != len(ob.events()) or nb.status != ob.status
            if moved and runnable(repo, nb, links.status_map(repo)):
                continue
        done.append(b.id)
        if bp_id:
            break
    if not done:
        return nothing_runs_because(repo, bp_id)
    return "back to the dashboard"


def _bg_file(repo: Repo):
    return repo.cache / "background.json"


def project_check(repo: Repo, tier: str, out) -> str:
    """A verify tier on the whole project when the human asks (the strict package before a release): in the
    background from the shell, right here otherwise."""
    tier = (tier or "package").strip().lower()
    try:
        repo.tier_steps(tier)
    except Refused as e:
        return f"✗ {tier} check: {e}"
    if BACKGROUND:
        return start_background(repo, None, argv=["verify", tier], what=f"project {tier} check")
    res = verify.run_tier(repo, tier)
    return f"{'✓' if res.passed else '✗'} project {tier} check {'passed' if res.passed else 'FAILED'} " \
           f"({ui.clock(res.seconds)}; summary: {res.summary or res.log})"


def start_background(repo: Repo, bp_id: str | None, argv: list[str] | None = None, what: str | None = None) -> str:
    """`/execute` from the dashboard: the run goes on in its own process while you keep steering. It never asks
    you anything (no terminal): whatever needs you stops it, and the For you block says so when it's done."""
    import json
    import os
    import subprocess
    import sys
    cur = _bg_read(repo)
    if cur and live._alive(cur.get("pid")):
        return f"✗ already running in the background ({cur.get('what')}); it shows here when it's done"
    if argv is None:
        status_of = links.status_map(repo)
        todo = ([state.get(repo, bp_id)] if bp_id else state.all_blueprints(repo))
        if not any(runnable(repo, b, status_of) or b.status == "accepted" for b in todo):
            return nothing_runs_because(repo, bp_id)
        argv = ["execute"] + ([bp_id] if bp_id else [])
    log = repo.cache / "background.log"
    flags = (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW) if os.name == "nt" else 0
    with log.open("w", encoding="utf-8") as fh:
        p = subprocess.Popen([sys.executable, "-m", "daedalus"] + argv,
                             cwd=repo.top, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                             env={**os.environ, "PYTHONIOENCODING": "utf-8", "COLUMNS": "110",
                                  "DAEDALUS_BACKGROUND": "1"},
                             creationflags=flags, start_new_session=os.name != "nt")
    what = what or (f"execute {bp_id}" if bp_id else "execute (everything planned)")
    _bg_file(repo).write_text(json.dumps({"pid": p.pid, "what": what, "started": time.time(), "log": str(log),
                                          "reported": False}), encoding="utf-8")
    return f"✓ {what} running in the background; keep going, it shows here when it needs you (\"stop\" stops it)"


def _bg_read(repo: Repo) -> dict:
    import json
    try:
        return json.loads(_bg_file(repo).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def background_status(repo: Repo) -> str:
    cur = _bg_read(repo)
    if not cur or not live._alive(cur.get("pid")):
        return ""
    run = running_bp(repo)
    return f"{cur['what']}, {ui.clock(time.time() - cur['started'])}" + (f"; now {run} {_loop_phase(repo)}" if run else "")


def background_report(repo: Repo) -> str:
    """Once, after a background run ends: what it said needs you or stopped, from its log."""
    import json
    cur = _bg_read(repo)
    if not cur or cur.get("reported") or live._alive(cur.get("pid")):
        return ""
    cur["reported"] = True
    _bg_file(repo).write_text(json.dumps(cur), encoding="utf-8")
    try:
        text = Path(cur["log"]).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return f"{cur['what']} finished"
    keep = [l.strip() for l in text.splitlines()
            if re.match(r"\s*(NEEDS YOU|STOPPED|refused|nothing can run|BP-\d+: |project \w+: |Traceback|\w*Error)", l)]
    took = ui.clock(time.time() - cur["started"])
    return f"{cur['what']} finished ({took})" + ("".join(f"\n  {l[:200]}" for l in keep[-8:]) if keep else "")


def stop_background(repo: Repo) -> str:
    import os
    import subprocess
    cur = _bg_read(repo)
    if not cur or not live._alive(cur.get("pid")):
        return "nothing is running in the background"
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(cur["pid"])], capture_output=True)
    else:
        import signal
        os.killpg(cur["pid"], signal.SIGTERM)
    return f"✓ stopped {cur['what']}; what it was working on stays in progress (/execute picks it up)"


def nothing_runs_because(repo: Repo, bp_id: str | None = None) -> str:
    """Why /execute found nothing to run, item by item, instead of a bare 'nothing planned'."""
    bps = state.all_blueprints(repo)
    status_of = links.status_map(repo, bps)
    running = running_bp(repo)
    if bp_id:
        bps = [b for b in bps if b.id == state.get(repo, bp_id).id]
    lines = [f"  {b.id} {d['label'].lower()}: {d['why']}" for b in bps
             if b.status not in ("merged", "abandoned") for d in [describe(repo, b, status_of, running)]]
    return "nothing can run yet" + (":\n" + "\n".join(lines) if lines else "; there's no open work")


def looks_like_id(repo: Repo, text: str) -> bool:
    t = text.strip()
    return bool(ID_RE.match(t)) or (repo.root / "plans" / f"{t}.md").is_file()




def btw(repo: Repo, text: str, ask, out) -> str:
    """`/btw [BP-NNN] <words>`: a short chat. Without an id it's the architect about the project; with a reviewed
    blueprint it's the reviewer about its review. Follow-ups keep the same session; Enter on its own ends it.
    When an answer suggests something, it comes up as the usual choice of options and is acted on here."""
    bp = None
    m = re.match(r"\s*((?:BP|SP)-\d+)\b[:,]?\s*(.*)$", text, re.S)
    if m:
        bp = state.get(repo, m.group(1))
        text = m.group(2).strip() or "What should I know about this one?"
    session, result, turns = None, "", 0
    while text:
        r = roles.btw(repo, text, bp, session, out)
        session = r["session"] or session
        turns += 1
        answer = r["text"].strip()
        shown = re.split(r"(?m)^## Suggestion\s*$", answer)[0].strip()
        title = f"{r['role']}" + (f"  {bp.id}" if bp else "")
        ui.console.print(Panel(Text(shown or "(no answer)"), title=Text(title, style="bold"), title_align="left",
                               border_style="magenta", padding=(0, 1)))
        qs = questions.parse(answer, "Suggestion")
        if qs:
            q = qs[0]
            opts = [(o.key, o.label, o.recommended) for o in q.options]
            pick = wizard("Act on it?", opts, ask, out, body=q.text, custom="or keep talking")
            chosen = next((o for o in q.options if o.key == pick), None)
            if chosen is None:
                text = pick                     # their own words: carry on the conversation
                continue
            done = _act_on_suggestion(repo, chosen.label, bp, ask, out)
            if done:
                return done
        try:
            text = (ask("  btw › (Enter to finish) ") or "").strip()
        except (Refused, EOFError):          # one-shot, no terminal to follow up in
            text = ""
    return result or f"btw: {turns} turn{'s' if turns != 1 else ''}"


def _act_on_suggestion(repo: Repo, label: str, bp, ask, out) -> str:
    """Do what a /btw suggestion offered, through the normal flows (so every gate still applies)."""
    kind, _, what = label.partition(":")
    kind, what = kind.strip().lower(), what.strip()
    if kind.startswith("create") and what:
        return create(repo, what, ask, out)
    if kind.startswith("patch") and what:
        return patch(repo, what, ask, out)
    if kind.startswith("plan") and what:
        return plan(repo, what, ask, out)
    if kind.startswith("change") and what:
        target = bp or next((b for b in state.all_blueprints(repo) if b.id in kind.upper()), None)
        if target is None:
            return ""
        roles.revise_headless(repo, target.path, what, target, out)
        return f"{target.id}: changed as suggested; open it to check"
    return ""


# ---------- plain words: the architect reads them and says what to do; Daedalus does it ----------

_DISPATCH: dict[str, str] = {}     # repo -> the dispatch session, so "and the other one" follows on


def board_text(repo: Repo) -> str:
    """The board as plain lines for the architect: what the dashboard shows, plus what's waiting on the human."""
    bps = state.all_blueprints(repo)
    status_of = links.status_map(repo, bps)
    run = running_bp(repo)
    lines = []
    for p in sorted((repo.root / "work").glob("INTAKE-*.md")):
        meta, text = read_doc(p)
        if meta.get("status") == "closed":
            continue
        n = len(questions.parse(text))
        lines.append(f"- {p.stem} (intake, {meta.get('status')}): \"{intake_title(text) or p.stem}\""
                     + (f"; {n} open questions" if n else ""))
    for b in bps:
        d = describe(repo, b, status_of, run)
        if d["group"] == "done":
            continue
        twin = duplicate_of(repo, b)
        lines.append(f"- {b.id} [{b.status}] {b.meta.get('title')}: {d['label']}, {d['why']}"
                     + (f" (risk {b.risk})" if b.risk else "") + (" (visual)" if "visual" in b.tags else "")
                     + (f" (copy of {twin.id})" if twin else ""))
    plans = sorted((repo.root / "plans").glob("*.md")) if (repo.root / "plans").is_dir() else []
    lines += [f"- plan {p.stem}" for p in plans]
    done = [b.id for b in bps if b.status in ("merged", "abandoned")]
    if done:
        lines.append(f"- done: {', '.join(done[-12:])}")
    for unit in dict.fromkeys(feature.unit_of(b) for b in bps if b.status not in ("merged", "abandoned")):
        if unit.startswith("EP-"):
            lines.append(f"- feature {unit} \"{feature.title(repo, unit)}\": "
                         + ", ".join(f"{b.id} {b.status}" for b in feature.members(repo, unit)))
    looks = feature.awaiting_look(repo)
    if looks:
        lines.append(f"- built and waiting for the human's look: {', '.join(looks)}")
    wait = looks + waiting_on_you(repo)
    lines.append(f"\nFlow: {'feature' if feature.on(repo) else 'blueprint'}")
    lines.append(f"Waiting on the human: {', '.join(wait) if wait else 'nothing'}")
    asks = roles.open_asks(repo)
    if asks:
        lines.append("Your open questions to the human (asks.md, not yet answered):")
        lines += [f"  {q.number}. {q.text}" for q in asks]
    bg = background_status(repo)
    if bg:
        lines.append(f"Running in the background: {bg}")
    return "\n".join(lines) or "(nothing open)"


def waiting_on_you(repo: Repo) -> list[str]:
    """Ids that need the human, in dashboard order: intakes with questions or ready to draft, then blueprints."""
    out = []
    for p in sorted((repo.root / "work").glob("INTAKE-*.md")):
        meta, text = read_doc(p)
        if meta.get("status") != "closed" and (questions.parse(text) or meta.get("status") in ("draft", "approved")):
            out.append("-".join(p.stem.split("-")[:2]))
    bps = state.all_blueprints(repo)
    status_of = links.status_map(repo, bps)
    run = running_bp(repo)
    out += [b.id for b in bps if describe(repo, b, status_of, run)["group"] == "needs"]
    return out


def _known(repo: Repo, ident: str) -> bool:
    if not ident:
        return False
    if ident.startswith("EP-"):
        return feature.epic_dir(repo, ident) is not None
    if any(b.id == ident for b in state.all_blueprints(repo)):
        return True
    work = repo.root / "work"
    return any(work.glob(f"{ident}*.md")) or (repo.root / "plans" / f"{ident.lower()}.md").is_file() \
        or (repo.root / "plans" / f"{ident}.md").is_file()


_TURN: dict[str, dict] = {}
BACKGROUND = False          # set by the interactive shell: /execute runs in its own process while you keep going
QUEUED: list[str] = []      # words typed at a choice that could only take a letter; Daedalus reads them next


def drain_queued(repo: Repo, ask, out, command=None) -> str:
    """Hand anything the human typed at a fixed-choice wizard to Daedalus, now that flow is over."""
    msgs = []
    while QUEUED:
        msgs.append(plain(repo, QUEUED.pop(0), ask, out, command))
    return "\n".join(m for m in msgs if m)


def next_step(repo: Repo, b: state.Blueprint, d: dict) -> str:
    """What the human says or does next for an item that waits on them, in their words."""
    label, i = d["label"], b.id
    if label == "Copy":
        return f"\"drop {i}\""
    if label == "Needs answers":
        q = questions.parse(b.text)
        return (f"{q[0].text}" + (f" (+{len(q) - 1} more)" if len(q) > 1 else "") + f"  → \"answer {i}\"") if q \
            else f"type {i}"
    if label == "Draft":
        if d["why"].startswith("incomplete"):
            return f"\"finish {i}\" or \"drop {i}\""
        unit = feature.unit_of(b)
        if feature.on(repo) and unit != b.id:
            return f"look it over (\"show {unit}\"), then any yes approves {unit} and runs it"
        return f"\"approve {i}\""
    if label == "Needs your check":
        return f"look at it, then \"{i} looks good\" or say what's wrong"
    if label == "Ready to merge":
        return f"\"merge {i}\""
    if label == "Blocked":
        return f"{d['why']}  → type {i}"
    return f"type {i}"


def for_you(repo: Repo, msg: str = "") -> "Panel | None":
    """One block at the end of every turn with everything that needs the human: what just happened, the
    architect's questions, and each item waiting on them with what to say. Nothing else should have to be
    scrolled back for."""
    turn = _TURN.pop(str(repo.top), {})
    body = Text()

    def section(title):
        if body.plain:
            body.append("\n")
        body.append(title + "\n", style="bold dim")

    finished = background_report(repo)
    if finished:
        section("Background run")
        body.append(finished + "\n")
    running = background_status(repo)
    if running:
        section("Running in the background")
        body.append(f"  {running}  (Enter refreshes; \"stop\" stops it)\n", style="cyan")
    if msg and msg.strip():
        section("Done")
        for line in msg.strip().splitlines():
            body.append(line + "\n", style="red" if line.lstrip().startswith("✗") else "")
    if turn.get("reply"):
        section("Daedalus")
        body.append(turn["reply"].strip() + "\n")
    asks = roles.open_asks(repo)
    if asks:
        section("Daedalus asks  (say \"answer\" to go through them, or just tell it)")
        for q in asks:
            body.append(f"  ? {q.text}\n", style="yellow")
    bps = state.all_blueprints(repo)
    status_of = links.status_map(repo, bps)
    run = running_bp(repo)
    waiting = []
    for p in sorted((repo.root / "work").glob("INTAKE-*.md")):
        meta, text = read_doc(p)
        if meta.get("status") == "closed":
            continue
        q = questions.parse(text)
        if q:
            waiting.append((p.stem, intake_title(text), "Needs answers", f"{q[0].text}"
                            + (f" (+{len(q) - 1} more)" if len(q) > 1 else "") + f"  → \"answer {p.stem}\""))
        elif meta.get("status") == "approved":
            waiting.append((p.stem, intake_title(text), "Ready to draft", f"type {p.stem}"))
    for unit in feature.awaiting_look(repo):
        waiting.append((unit, feature.title(repo, unit), "Built, your look",
                        f"\"look at {unit}\" for the checklist, then \"{unit} looks good\" or say what's wrong"))
    for b in bps:
        d = describe(repo, b, status_of, run)
        if d["group"] == "needs":
            waiting.append((b.id, str(b.meta.get("title", "")), d["label"], next_step(repo, b, d)))
    if waiting:
        section("Waiting on you")
        w = max(len(x[0]) for x in waiting)
        tw = min(36, max(len(x[1]) for x in waiting))
        lw = max(len(x[2]) for x in waiting)
        for i, title, label, step in waiting:
            title = title if len(title) <= tw else title[:tw - 1] + "…"
            body.append(f"  {i:<{w}}  ", style="bold")
            body.append(f"{title:<{tw}}  ", style="dim")
            body.append(f"{label:<{lw}}  ", style="yellow")
            body.append(step.rstrip() + "\n")
    if not body.plain:
        return None
    body.rstrip()
    return Panel(body, title=Text("For you", style="bold"), title_align="left", border_style="yellow",
                 padding=(0, 1))


def plain(repo: Repo, text: str, ask, out, command=None) -> str:
    """Plain words: the architect, as the human's manager at the dashboard, reads them with the board in front of
    it, replies, and names the actions. What the human's words ask for is done straight away (their words are the
    go-ahead); a wizard comes up only where something is genuinely undecided (open questions, mixed files at a
    merge, stepping up a model). `command(argv)` runs a CLI command (push)."""
    key = str(repo.top)
    msgs, replies = [], []
    message, last = text, _DISPATCH.get(key + "#last", "")
    for rnd in range(1 + REACT_ROUNDS):
        with ui.console.status("[dim]Daedalus is " + ("reading that…" if rnd == 0 else "looking at what happened…")
                               + "[/dim]"):
            r = roles.dispatch(repo, message, board_text(repo), _DISPATCH.get(key), lambda *a: None, last)
        if r["session"]:
            _DISPATCH[key] = r["session"]
        roles.add_asks(repo, r.get("asks") or [])          # kept until answered; For you shows them
        if r["reply"] and r["actions"]:
            ui.console.print(Text(r["reply"]))              # what it's about to do, while it does it
        elif r["reply"]:
            replies.append(r["reply"])                       # an answer, or what's left: the For you block shows it
        done = []
        # quick things first, long runs last: "start 002 and show me 003" shows 003 before the worker takes minutes
        for a in sorted(r["actions"], key=lambda a: a["do"] == "execute"):
            try:
                m = do_action(repo, a, ask, out, command)
            except Refused as e:
                m = f"✗ {a['do']} {a['id']}: {e}".replace("  ", " ")
            if m:
                done.append(m)
        msgs += done
        last = "\n".join(done) or "(no actions)"
        if not r["actions"] or not NEEDS_A_LOOK.search(last):
            break
        # something was refused, stopped or answered: Daedalus sees the results and finishes the job or says
        # plainly what's left, instead of leaving the human to work out the next thing to type
        message = ("(Not the human: this is Daedalus checking its own work.) Above is what your actions did. If "
                   "something was refused or stopped and the human's request still covers a next step, do it. If "
                   "the human answered questions, act on the answers the way the request needs (record them with "
                   "`change`, or carry on). Otherwise say plainly what's left, and put anything you need from them "
                   "in \"ask\". No actions if it's done.")
    _DISPATCH[key + "#last"] = last
    _TURN[key] = {"reply": "\n\n".join(replies)}
    return "\n".join(msgs)       # the shell prints these under the redrawn board, right above the prompt


def record_answer(repo: Repo, ident: str, text: str) -> str:
    """The human answered one of Daedalus's open questions in their own words: record it and close the question."""
    qs = roles.open_asks(repo, ident)
    m = re.match(r"\s*(\d+)\s*[:.)]\s*(.*)", text or "", re.S)
    if m:
        qs = [q for q in roles.open_asks(repo) if q.number == int(m.group(1))]
        text = m.group(2)
    if not qs:
        return f"✗ answered {ident}: no open question{' about ' + ident if ident else ''}"
    if len(qs) > 1:
        return f"✗ answered {ident}: {len(qs)} questions are open about it; say which number"
    q = qs[0]
    reply = text.strip()
    o = next((o for o in q.options if re.match(rf"{o.key}\b", reply)), None)
    if o and len(reply) <= 2:
        reply = f"{o.key}: {o.label}"
    questions.answer(repo.root / roles.ASKS, q, reply)
    return f"✓ recorded: {q.text} → {reply}"


REACT_ROUNDS = 2
NEEDS_A_LOOK = re.compile(r"✗|NEEDS YOU|STOPPED|nothing can run|^answered", re.I | re.M)


def answer_item(repo: Repo, ident: str, ask, out) -> str:
    """`answer <id>`: every open question about an item, one wizard after another: its own (blueprint, intake,
    plan), a blocked worker's, and Daedalus's about it. No id: everything open. Returns the answers, which
    Daedalus then acts on."""
    ident = ident.strip().upper()
    files = []
    if ident:
        if ident.startswith(("BP-", "SP-")):
            b = state.get(repo, ident)
            files.append((b.path, "Open questions"))
            if (b.dir / "worklog.md").is_file():
                files.append((b.dir / "worklog.md", "Blocked"))
        else:
            p = next((repo.root / "work").glob(f"{ident}*.md"), None) or (repo.root / "plans" / f"{ident.lower()}.md")
            if p and p.is_file():
                files.append((p, "Open questions"))
    else:
        for b in state.all_blueprints(repo):
            if b.status not in ("merged", "abandoned"):
                files.append((b.path, "Open questions"))
        files += [(p, "Open questions") for p in sorted((repo.root / "work").glob("INTAKE-*.md"))]
    asks_path = repo.root / roles.ASKS
    walk = [(p, h, q) for p, h in files if p.is_file()
            for q in questions.parse(p.read_text(encoding="utf-8"), h)]
    walk += [(asks_path, "Open questions", q) for q in roles.open_asks(repo, ident)]
    if not walk:
        return f"no open questions{' for ' + ident if ident else ''}"
    answered = []
    for n, (path, heading, q) in enumerate(walk, 1):
        label = path.parent.name if path.name in ("blueprint.md", "worklog.md") else path.stem
        opts = [(o.key, o.label, o.recommended) for o in q.options]
        pick = wizard(f"Question {n} of {len(walk)}" + (f"  ·  {label}" if label != "asks" else ""), opts, ask, out,
                      body=q.text, custom="or type your answer  ·  \"later\" stops here")
        if pick.strip().lower() in ("later", "skip", "stop"):
            break
        reply = next((f"{o.key}: {o.label}" for o in q.options if o.key == pick), pick)
        questions.answer(path, q, reply, heading)
        if heading == "Blocked" and not questions.parse(path.read_text(encoding="utf-8"), "Blocked"):
            questions.resolve_blocked(path)
        answered.append(f"answered: {q.text} → {reply}")
    left = len(walk) - len(answered)
    again = f"answer {ident}" if ident else "answer"
    return "\n".join(answered) + (f"\n{left} still open (\"{again}\" picks them up)" if left else "")


def do_action(repo: Repo, a: dict, ask, out, command=None) -> str:
    do, ident, arg = a["do"], a["id"], a["text"]
    needs_id = ("open", "show", "approve", "unapprove", "drop", "restore", "check", "merge", "requeue", "change", "finish", "reopen",
                "ask_reviewer")
    if do in needs_id and not _known(repo, ident):
        return f"✗ {do} {ident or '(no id)'}: no such item"
    b = state.get(repo, ident) if do in needs_id and ident.startswith(("BP-", "SP-")) else None
    if ident.startswith("EP-") and do in ("show", "open"):
        ui.console.print(Panel(Text(feature.summary(repo, ident)), title=Text("The feature", style="bold"),
                               title_align="left", border_style="cyan", padding=(0, 1)))
        return ""
    if ident.startswith("EP-") and do == "approve":
        msgs = [do_action(repo, {"do": "approve", "id": d.id, "text": ""}, ask, out, command)
                for d in feature.drafts(repo, ident)]
        return "\n".join(msgs) or f"{ident} has no drafts to approve"
    if do == "look":
        unit = ident or next(iter(feature.awaiting_look(repo)), "")
        if not unit:
            return "✗ look: no built feature is waiting for your look"
        if not arg.strip():
            ui.console.print(Panel(Markdown(feature.checklist(repo, unit)), title=Text(f"Your look at {unit}",
                                   style="bold"), title_align="left", border_style="cyan", padding=(0, 1)))
            return ""
        # it passes only when it says so; anything else is what's wrong
        ok = re.match(r"\s*(pass|good|looks good|looks right|ok|okay|fine|yes|lgtm)\b", arg, re.I)
        note = re.sub(r"^\s*(pass|fail|wrong|bad|no)\b[:,]?\s*", "", arg, flags=re.I)
        return feature.record_look(repo, unit, "pass" if ok else "fail", "" if ok else note)
    if do == "show":
        if b is None:
            return open_item(repo, ident, ask, out)
        status_of = links.status_map(repo)
        _header(repo, b, describe(repo, b, status_of, running_bp(repo)))
        out(_summary(b, repo))
        return ""
    if do == "open":
        return open_item(repo, ident, ask, out)
    if do == "next":
        ids = waiting_on_you(repo)
        return "\n".join(m for m in (open_item(repo, i, ask, out) for i in ids) if m) or "Nothing is waiting on you."
    if do == "approve":
        if b is None:
            if ident.startswith("INTAKE-"):
                return open_item(repo, ident, ask, out)     # approving an intake means drafting: its own flow
            return f"✗ approve {ident}: only blueprints and intakes are approved"
        if b.status != "draft":
            return f"{b.id} is already {b.status}"
        twin = duplicate_of(repo, b)
        if twin:
            return f"✗ approve {b.id}: it's a copy of {twin.id}"
        if questions.parse(b.text):
            ask_questions(b.path, "Open questions", ask, out)       # the one thing only you can settle
            b = state.reload(b)
        errs = state.validate(b)
        if errs:
            return f"✗ approve {b.id}: {errs[0]} (say \"finish {b.id}\" to have the architect fill it in)"
        state.transition(repo, b.id, "approved", "you", "approved in plain words")
        return f"✓ {b.id} approved"
    if do == "drop":
        if b is None:
            p = next((repo.root / "work").glob(f"{ident}*.md"), None)
            if p is None:
                return f"✗ drop {ident}: not a blueprint or intake"
            set_field(p, "status", "closed")
            return f"✓ {ident} closed"
        if b.status in ("merged", "abandoned"):
            return f"{b.id} is already {b.status}"
        _drop(repo, b)
        return f"✓ {b.id} dropped (\"restore {b.id}\" brings it back)"
    if do == "unapprove":
        if b is None or b.status != "approved":
            return f"✗ unapprove {ident}: only an approved blueprint that hasn't started goes back to draft"
        state.transition(repo, b.id, "draft", "you", "approval taken back")
        return f"✓ {b.id} back to draft"
    if do == "restore":
        if b is None or b.status != "abandoned":
            return f"✗ restore {ident}: it isn't dropped"
        state.transition(repo, b.id, "draft", "you", "restored")
        return f"✓ {b.id} back as a draft"
    if do == "check":
        if b is None or b.status != "accepted":
            return f"✗ check {ident}: there's no check waiting on you"
        pend = state.pending_tiers(repo, b, None, "merge")
        if not pend:
            return f"{b.id} has no check waiting; it's ready to merge"
        fail = arg.lower().startswith(("fail", "wrong", "bad", "no"))
        note = re.sub(r"^(pass|fail|wrong|bad|no)\b[:,]?\s*", "", arg, flags=re.I) or None
        msgs = state.record_verify(repo, b.id, pend[0], "fail" if fail else "pass", repo.code_id(), "you", note=note)
        return f"✓ {b.id} {pend[0]} check {'failed' if fail else 'passed'}" + (f"; {'; '.join(msgs)}" if msgs else "")
    if do == "merge":
        if b is None or b.status != "accepted":
            return f"✗ merge {ident}: only accepted blueprints merge"
        if state.pending_tiers(repo, b, None, "merge"):
            return f"✗ merge {b.id}: your {state.pending_tiers(repo, b, None, 'merge')[0]} check comes first"
        from . import gitops
        if repo.is_git() and gitops.blueprint_files(repo, b)[1]:
            return open_item(repo, b.id, ask, out)          # files mixed with other changes: that's a real choice
        return roles.merge(repo, b.id, out, push="push" in arg.lower() or None)
    if do == "requeue":
        return "✓ " + state.requeue(repo, b.id) if b else f"✗ requeue {ident}: not a blueprint"
    if do == "change" and arg:
        target = b.path if b else next((repo.root / "work").glob(f"{ident}*.md"), None)
        if target is None:
            return f"✗ change {ident}: can't find its file"
        roles.revise_headless(repo, target, arg, b, out)
        return f"✓ {ident} changed; \"show {ident}\" to look"
    if do == "finish":
        if b is None:
            return f"✗ finish {ident}: not a blueprint"
        if b.status == "accepted":                    # close it out: your check passes, then it merges
            msgs = []
            for tier in state.pending_tiers(repo, b, None, "merge"):
                state.record_verify(repo, b.id, tier, "pass", repo.code_id(), "you", note=arg or None)
                msgs.append(f"✓ {b.id} {tier} check passed")
            msgs.append(do_action(repo, {"do": "merge", "id": b.id, "text": arg}, ask, out, command))
            return "\n".join(m for m in msgs if m)
        if b.status != "draft":
            return f"{b.id} is {b.status}; nothing to finish"
        roles.finish_drafts(repo, [b], out)
        errs = state.validate(state.reload(b))
        return f"✗ {b.id} still incomplete: {errs[0]}" if errs else f"✓ {b.id} filled in"
    if do == "execute":
        if BACKGROUND:      # the shell keeps going while it runs
            return start_background(repo, ident or None)
        return execute(repo, ident or None, ask, out)
    if do == "stop":
        return stop_background(repo)
    if do == "project_check":
        return project_check(repo, ident or arg, out)
    if do == "create" and arg:
        return create(repo, arg, ask, out)
    if do == "patch" and arg:
        return patch(repo, arg, ask, out)
    if do == "plan" and arg:
        return plan(repo, arg, ask, out)
    if do == "answer":
        return answer_item(repo, ident, ask, out)
    if do == "answered":
        return record_answer(repo, ident, arg)
    if do == "reopen":
        if b is None or b.status != "accepted":
            return f"✗ reopen {ident}: only an accepted blueprint goes back for more work"
        state.transition(repo, b.id, "in_progress", "you", f"reopened for more work: {arg or 'see the blueprint'}")
        return f"✓ {b.id} back to the worker ({arg or 'see the blueprint'}); it's reviewed again after"
    if do == "ask_reviewer" and ident:
        return btw(repo, f"{ident} {arg or 'What should I know about this one?'}", ask, out)
    if do == "cleanup":
        from . import gitops
        done = gitops.cleanup(repo)
        return "✓ cleaned up: " + (", ".join(done[:8]) + (" ..." if len(done) > 8 else "") if done else "nothing to clean")
    if do == "push":
        from . import gitops
        return "✓ " + gitops.push(repo)
    return ""
