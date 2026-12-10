"""Blueprint state: the single writer of status (D-01) and events.jsonl (D-02)."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .repo import Refused, Repo, has_list_items, read_doc, section, set_field

STATUSES = ["draft", "approved", "in_progress", "implemented", "in_review",
            "changes_requested", "accepted", "merged", "escalated", "abandoned"]
OPEN = {"approved", "in_progress", "implemented", "in_review", "changes_requested", "accepted"}
DONE_FOR_DEPS = {"accepted", "merged"}   # a blocker here lets dependents start (stacked branches)
ACTORS = ["you", "architect", "worker", "reviewer", "gardener", "cli"]

# target -> (allowed from, allowed actors)
TRANSITIONS: dict[str, tuple[set[str], set[str]]] = {
    "approved":          ({"draft", "escalated"}, {"you"}),
    "in_progress":       ({"approved", "changes_requested", "escalated", "implemented", "accepted"},
                          {"worker", "cli", "you"}),
    "implemented":       ({"in_progress"}, {"worker", "cli"}),
    "in_review":         ({"implemented"}, {"cli", "you"}),
    "accepted":          ({"in_review", "changes_requested"}, {"reviewer", "cli", "you"}),   # you: overrule a review, with a note
    "changes_requested": ({"in_review"}, {"reviewer", "cli"}),
    "merged":            ({"accepted"}, {"you", "cli"}),    # cli: the feature flow commits accepted work locally
    "escalated":         (OPEN | {"draft"}, set(ACTORS)),
    "draft":             ({"escalated", "abandoned", "approved"}, {"you"}),   # restore; take back an approval
    "abandoned":         ({"draft", "escalated"}, {"you"}),
}


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Blueprint:
    dir: Path
    meta: dict
    text: str

    @property
    def id(self) -> str:
        return str(self.meta.get("id"))

    @property
    def status(self) -> str:
        return str(self.meta.get("status"))

    @property
    def recorded_status(self) -> str | None:
        """The status the event log says it has: the last transition's target."""
        for e in reversed(self.events()):
            if e.get("type") == "transition" and e.get("to"):
                return str(e["to"])
        return None

    @property
    def hand_edited(self) -> bool:
        """The file's status disagrees with the event log, so someone edited it outside the CLI (D-01). A
        blueprint with no recorded transition can only be a draft: every later status is reached through one."""
        return (self.recorded_status or "draft") != self.status

    @property
    def risk(self) -> str:
        """The risk everything routes and gates on: the declared one, raised to high by a `visual` tag (a change
        someone has to look at gets the strongest worker and the full set of checks)."""
        return "high" if "visual" in self.tags else self.declared_risk

    @property
    def declared_risk(self) -> str:
        return str(self.meta.get("risk", "low"))

    @property
    def tags(self) -> list[str]:
        v = self.meta.get("tags") or []
        return [str(x).strip().lower() for x in (v if isinstance(v, list) else [v])]

    @property
    def path(self) -> Path:
        return self.dir / "blueprint.md"

    def lst(self, key: str) -> list[str]:
        v = self.meta.get(key) or []
        return [str(x) for x in v] if isinstance(v, list) else [str(v)]

    @property
    def is_spike(self) -> bool:
        return self.meta.get("kind") == "spike"

    @property
    def is_patch(self) -> bool:
        """The patch lane: a tiny low-risk change from `/patch`, built without an architect spec."""
        return self.meta.get("lane") == "patch" and "visual" not in self.tags

    def events(self) -> list[dict]:
        p = self.dir / "events.jsonl"
        if not p.is_file():
            return []
        return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]

    def log(self, event: dict) -> None:
        with (self.dir / "events.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": now(), **event}, separators=(",", ":")) + "\n")

    def attempt(self) -> list[dict]:
        """Events since work last started, ignoring a verify bounce (implemented -> in_progress)."""
        ev = self.events()
        idx = 0
        for i, e in enumerate(ev):
            if e.get("type") == "transition" and e.get("to") == "in_progress" and e.get("from") != "implemented":
                idx = i + 1
        return ev[idx:]

    def has_open_questions(self) -> bool:
        return has_list_items(section(self.text, "Open questions"))

    def latest_review(self) -> tuple[int, dict, Path] | None:
        found = []
        for p in self.dir.glob("review-*.md"):
            m = re.fullmatch(r"review-(\d+)\.md", p.name)
            if m:
                found.append((int(m.group(1)), p))
        if not found:
            return None
        n, p = max(found)
        meta, _ = read_doc(p)
        return n, meta, p

    def reviews_done(self) -> int:
        return sum(1 for e in self.events() if e.get("type") == "transition" and e.get("from") == "in_review")


# ---------- lookup ----------

def all_blueprints(repo: Repo) -> list[Blueprint]:
    out = []
    for p in sorted((repo.root / "work").glob("**/BP-*/blueprint.md")):
        meta, text = read_doc(p)
        out.append(Blueprint(p.parent, meta, text))
    return out


def get(repo: Repo, bp_id: str) -> Blueprint:
    bp_id = bp_id.upper()
    hits = [p for p in (repo.root / "work").glob("**/BP-*/blueprint.md")
            if p.parent.name == bp_id or p.parent.name.startswith(bp_id + "-")]
    if not hits:
        raise Refused(f"{bp_id}: no blueprint folder under work/")
    if len(hits) > 1:
        raise Refused(f"{bp_id}: more than one folder matches")
    meta, text = read_doc(hits[0])
    return Blueprint(hits[0].parent, meta, text)


def reload(bp: Blueprint) -> Blueprint:
    meta, text = read_doc(bp.path)
    return Blueprint(bp.dir, meta, text)


# ---------- validation ----------

def validate(bp: Blueprint) -> list[str]:
    errs = []
    for key in ("id", "title", "status", "risk", "branch"):
        if bp.meta.get(key) in (None, ""):
            errs.append(f"missing {key}")
    if bp.status not in STATUSES:
        errs.append(f"status '{bp.status}' is not a known status")
    if bp.risk not in ("low", "med", "high"):
        errs.append("risk must be low, med or high")
    for key in ("blocked_by", "nav", "adrs", "verify", "intake", "for"):
        if key in bp.meta and bp.meta[key] is not None and not isinstance(bp.meta[key], list):
            errs.append(f"{key} must be a list")
    if isinstance(bp.meta.get("blocked_by"), list):
        from . import links
        linked = [r for r in bp.lst("blocked_by") if links.is_linked(r)]
        home = _repo_of(bp) if linked else None
        for ref in linked:
            err = links.ref_meta_ok(home, ref)
            if err:
                errs.append(err)
    if not bp.is_spike and not bp.is_patch and not bp.lst("nav"):
        errs.append("nav is empty: list every node this blueprint touches")
    if not bp.is_spike:
        for heading in ("Goal", "Approach", "Acceptance criteria"):
            if not section(bp.text, heading):
                errs.append(f"section '{heading}' is empty")
        # pre-review and the reviewer find criteria by their AC-N label: catch a missing one at draft time
        acs = section(bp.text, "Acceptance criteria")
        if (re.search(r"(?m)^\s*-\s*\[[ x]\]\s*\S", acs)
                and not re.search(r"(?m)^\s*-\s*\[[ x]\]\s*AC-\d+:?\s*\S", acs)):
            errs.append("acceptance criteria need labels: start each one '- [ ] AC-1: ...'")
    return errs


def _repo_of(bp: Blueprint) -> Repo:
    """The repo a blueprint lives in: the .daedalus folder above its work/ folder."""
    for p in bp.dir.parents:
        if p.name == "work" and (p.parent / "DAEDALUS.md").is_file():
            return Repo.load(p.parent)
    return Repo.find(bp.dir)


def required_tiers(repo: Repo, bp: Blueprint, stage: str | None = None) -> list[str]:
    """Gate tiers a blueprint needs. stage "review": the machine tiers, which must pass before review. stage
    "merge": the human tiers, which you check after the reviewer accepts and before merge, so you never look at
    code the review is about to send back. A `visual` blueprint also needs the project's `capture` tier when it
    has one (scripted screenshots the reviewer looks at)."""
    if getattr(bp, "is_spike", False):
        # spike code sits outside the project build and is never merged: only the tiers it lists itself apply
        return sorted(set(bp.lst("verify")) - set(repo.config.get("on_demand_tiers") or []))
    tiers = set(bp.lst("verify")) | set(repo.config["verify_gates"].get(bp.risk, []))
    if "visual" in bp.tags:
        try:
            if "capture" in (repo.project_commands().get("verify") or {}):
                tiers.add("capture")
        except Refused:
            pass
    tiers -= {"fast"}
    tiers -= set(repo.config.get("on_demand_tiers") or [])   # only when you ask (a release check), never per blueprint
    human = set(repo.config["human_tiers"])
    final = set(repo.config.get("final_tiers") or []) - human
    if stage == "review":
        tiers -= human | final
    elif stage == "final":
        tiers &= final          # slow machine tiers (a strict package build): once, after the reviewer accepts
    elif stage == "merge":
        # feature flow: your look is once, at the end of the feature, not on every blueprint before it commits
        tiers &= human if str(repo.config.get("flow") or "feature") != "feature" else set()
    return sorted(tiers)


def pending_tiers(repo: Repo, bp: Blueprint, code: str | None = None, stage: str | None = None) -> list[str]:
    """Required gate tiers not yet passed. With `code`, a pass recorded on other code counts as pending."""
    last = {}
    for e in bp.attempt():
        if e.get("type") == "verify":
            last[e.get("tier")] = e
    pend = []
    up = None
    if code is not None:
        from . import links
        up = links.upstream_ids(repo, bp) or None
    for t in required_tiers(repo, bp, stage):
        e = last.get(t) or {}
        stale = code is not None and e.get("commit") not in (None, code)
        if up and e.get("result") == "pass" and e.get("upstream") is not None and e.get("upstream") != up:
            stale = True
        if e.get("result") != "pass" or stale:
            pend.append(t)
    return pend


def check_preconditions(repo: Repo, bp: Blueprint, target: str, by: str | None = None,
                        note: str | None = None) -> None:
    if target == "approved":
        errs = validate(bp)
        if errs:
            raise Refused("blueprint isn't valid: " + "; ".join(errs))
        if bp.has_open_questions():
            raise Refused("blueprint has open questions; answer them first")
        from . import links
        for adr in bp.lst("adrs"):          # ADR-003 here, or engine:ADR-001 in a linked repo
            why = links.adr_problem(repo, adr)
            if why:
                raise Refused(f"cites {why}")
    elif target == "in_progress":
        from . import links
        for dep in bp.lst("blocked_by"):
            d = links.resolve(repo, dep)[1] if links.is_linked(dep) else get(repo, dep)
            if d.status not in DONE_FOR_DEPS:
                raise Refused(f"blocked by {dep}, which is '{d.status}'")
    elif target == "implemented":
        for name in ("worklog.md", "nav-delta.yaml"):
            if not (bp.dir / name).is_file():
                raise Refused(f"{name} is missing from {bp.dir.name}/")
        # a blueprint that changed no file (a carry-over that only records a human check) has no nav change to
        # describe: asking for an entry per listed node only sends the worker round in circles
        changed = [f for e in files_events(bp) for f in e.get("files") or []]
        if not bp.is_spike and changed:
            from . import nav
            # only the listed nodes whose files the change touched owe an entry: a node the plan named but the
            # work never reached has nothing to describe (unknown owners keep every listed node required)
            nodes = nav.load_nodes(repo)
            owners = {getattr(nav.owner(nodes, str(f).replace("\\", "/")), "id", None) for f in changed}
            touched = set(bp.lst("nav")) if None in owners and not nodes else owners
            delta = (bp.dir / "nav-delta.yaml").read_text(encoding="utf-8")
            missing = [n for n in bp.lst("nav") if n in touched and ":" not in n
                       and not re.search(rf"(?m)^\s*-?\s*id:\s*{re.escape(n)}\s*$", delta)]
            if missing:
                raise Refused(f"nav-delta.yaml has no entry for: {', '.join(missing)}")
    elif target == "in_review":
        attempt = bp.attempt()
        last = {}
        for e in attempt:
            if e.get("type") == "verify":
                last[e.get("tier")] = e
        for tier in required_tiers(repo, bp, "review"):
            if tier not in last:
                raise Refused(f"verify '{tier}' hasn't run in this attempt")
            if last[tier].get("result") != "pass":
                raise Refused(f"latest verify '{tier}' failed")
        commits = {t: last[t].get("commit") for t in required_tiers(repo, bp, "review")}
        if len(set(commits.values()) - {None}) > 1:
            raise Refused(f"required tiers passed on different code: {commits}. Rerun the stale ones.")
    elif target == "merged":
        final = pending_tiers(repo, bp, repo.code_id(), "final")
        if final:
            raise Refused(f"the {' and '.join(final)} verify hasn't passed on this code yet; `daedalus execute "
                          f"{bp.id}` runs it")
        pend = pending_tiers(repo, bp, None, "merge")
        if pend:
            raise Refused(f"your {' and '.join(pend)} check hasn't passed yet; do it before merging")
        from . import links
        why = links.merge_blockers(repo, bp)
        if why:
            raise Refused(f"{bp.id} can't be merged yet: " + "; ".join(why))
    elif target == "accepted" and (bp.status == "changes_requested" or (
            by == "you" and bp.status == "in_review"
            and ((bp.latest_review() or (0, {}, None))[1].get("verdict") != "accept"))):
        # in_review: the worker fixed a review's points and you accept them without another review call
        # only the human overrules a review, and says why
        if by != "you":
            raise Refused("only you can accept over a changes_requested review")
        if not (note or "").strip():
            raise Refused("overruling a review needs a note saying why (--note)")
    elif target in ("accepted", "changes_requested"):
        rev = bp.latest_review()
        if not rev:
            raise Refused("no review-N.md in the blueprint folder")
        n, rmeta, _ = rev
        want = "accept" if target == "accepted" else "changes_requested"
        if rmeta.get("verdict") != want:
            raise Refused(f"review-{n}.md verdict is '{rmeta.get('verdict')}', not '{want}'")
        if n != bp.reviews_done() + 1:
            raise Refused(f"expected review-{bp.reviews_done() + 1}.md, latest is review-{n}.md")


def transition(repo: Repo, bp_id: str, target: str, by: str, note: str | None = None) -> str:
    bp = get(repo, bp_id)
    if bp.hand_edited:
        rec = bp.recorded_status or "draft"
        raise Refused(f"{bp.id}'s status was edited by hand: the file says '{bp.status}', the event log says "
                      f"'{rec}'. Put the file back to '{rec}', then change it with the CLI (approve, mark, ...)")
    if target not in TRANSITIONS:
        raise Refused(f"'{target}' isn't a status you can move to")
    allowed_from, allowed_by = TRANSITIONS[target]
    if bp.status not in allowed_from:
        raise Refused(f"{bp.id} is '{bp.status}'; '{target}' needs one of: {', '.join(sorted(allowed_from))}")
    if by not in allowed_by:
        raise Refused(f"'{by}' can't move a blueprint to '{target}' (allowed: {', '.join(sorted(allowed_by))})")
    check_preconditions(repo, bp, target, by, note)

    if target == "changes_requested":
        cycles = 1
        for e in bp.events():
            if e.get("type") != "transition":
                continue
            if e.get("to") == "escalated":
                cycles = 1
            elif e.get("to") == "changes_requested":
                cycles += 1
        if cycles >= repo.limit("max_review_cycles"):
            note = f"review cycle cap ({repo.limit('max_review_cycles')}) hit" + (f"; {note}" if note else "")
            target = "escalated"

    previous = bp.status
    set_field(bp.path, "status", target)
    ev = {"type": "transition", "by": by, "from": previous, "to": target}
    if target == "approved":
        ev["spec"] = spec_hash(bp.path.read_text(encoding="utf-8"))      # what was approved, for requeue
    if target == "in_progress" and previous != "implemented" and repo.is_git():
        # where this attempt's work starts: its diff, scope check and review are measured from here, so commits
        # already on the branch (other work, earlier blueprints) are never counted as this blueprint's
        head = repo.git("rev-parse", "HEAD", check=False)
        if head and " " not in head:
            ev["base"] = head
        if previous == "approved":
            # a fresh attempt: files already changed or untracked now (your work in progress, art made by other
            # tools) aren't this blueprint's unless its run changes them, so remember what they hold
            already = repo.changed_files(None)
            if len(already) <= 5000:
                ev["already_changed"] = repo.file_stamps(already)
    if note:
        ev["note"] = note
    bp.log(ev)
    if target == "implemented" and by == "worker" and repo.is_git():
        # A steerer's subagent worker records no files event of its own (only a harness run does), so with two
        # blueprints open in one checkout each would be blamed for the other's edits, and a merge could miss
        # files. Snapshot what this blueprint changed now; a harness run's own record overrides these.
        from . import checks
        files = [f for f in checks.own_files(repo, bp, checks.diff_base(repo, bp))[0] if not f.startswith(".daedalus/")]
        if files:
            bp.log({"type": "files", "by": "worker", "source": "mark", "files": files})
    return target


def files_events(bp: "Blueprint") -> list[dict]:
    """The blueprint's files events. A harness run records exactly what its worker changed; `mark implemented`
    snapshots the diff (source: mark) for workers that record nothing. The snapshots count only when no run
    recorded anything, since a diff snapshot can also hold your own edits made while the worker ran."""
    events = [e for e in bp.events() if e.get("type") == "files"]
    exact = [e for e in events if e.get("source") != "mark"]
    return exact or events


def record_verify(repo: Repo, bp_id: str, tier: str, result: str, commit: str, by: str,
                  errors: int | None = None, warnings: int | None = None, log: str | None = None,
                  summary: str | None = None, note: str | None = None,
                  captures: list[str] | None = None, suspect: list[str] | None = None) -> list[str]:
    """Record a verify run. Returns follow-up messages (bounce, escalation). A human tier's `note` is what
    the worker reads next attempt when it failed."""
    bp = get(repo, bp_id)
    human = tier in repo.config["human_tiers"] or tier in (repo.config.get("final_tiers") or [])
    if bp.status not in ("in_progress", "implemented") and not (human and bp.status == "accepted"):
        raise Refused(f"verify runs while in_progress or implemented (a human tier also once accepted); "
                      f"{bp.id} is '{bp.status}'")
    ev = {"type": "verify", "by": by, "tier": tier, "result": result, "commit": commit}
    if errors is not None:
        ev["errors"] = errors
    if warnings is not None:
        ev["warnings"] = warnings
    if log:
        ev["log"] = log
    if summary:
        ev["summary_path"] = summary
    if note:
        ev["note"] = note
    if captures:
        ev["captures"] = captures
    if suspect and result == "fail":
        ev["suspect"] = "environment"
        ev["suspect_files"] = suspect[:20]
    from . import links
    up = links.upstream_ids(repo, bp)
    if up:
        ev["upstream"] = up        # the linked repos' code this ran against: a later change there makes it stale
    bp.log(ev)
    msgs = []
    if result == "fail" and ev.get("suspect"):
        msgs.append("every error is outside what this blueprint changed and everything that depends on it ("
                    + ", ".join(suspect[:4]) + "): likely the environment (a stale build, another crate), so it "
                    "doesn't count against the worker and nothing is sent back. Fix it and verify again; if the "
                    f"change did cause it, `daedalus mark {bp.id} in_progress` sends it to the worker")
        return msgs
    if result == "fail":
        fails = 0                         # failures of this tier since its last pass: a pass resets the count
        for e in reversed(reload(bp).attempt()):
            if e.get("type") != "verify" or e.get("tier") != tier:
                continue
            if e.get("result") == "pass":
                break
            fails += e.get("result") == "fail" and not e.get("suspect")
        cap = repo.limit("max_verify_retries")
        msgs.append(f"failures this attempt: {fails}/{cap}")
        if fails >= cap:
            transition(repo, bp.id, "escalated", "cli", f"verify retry cap ({cap}) hit")
            msgs.append("retry cap hit: escalated to you")
        elif bp.status in ("implemented", "accepted"):
            transition(repo, bp.id, "in_progress", "cli", f"verify {tier} failed")
            msgs.append("back to in_progress for the worker")
    return msgs


# ---------- intake ----------

def get_intake(repo: Repo, intake_id: str) -> Path:
    hits = list((repo.root / "work").glob(f"{intake_id.upper()}*.md"))
    if not hits:
        raise Refused(f"{intake_id}: no intake file under work/")
    return hits[0]


def approve_intake(repo: Repo, intake_id: str) -> None:
    path = get_intake(repo, intake_id)
    meta, text = read_doc(path)
    if meta.get("status") != "draft":
        raise Refused(f"{intake_id} is '{meta.get('status')}', not draft")
    if has_list_items(section(text, "Open questions")):
        raise Refused(f"{intake_id} has open questions; answer them in the file first")
    rows = [l for l in section(text, "Items").splitlines() if l.startswith("|") and not re.match(r"^\|\s*[-#]", l)]
    if not [r for r in rows if re.search(r"\|\s*\d+\s*\|", r)]:
        raise Refused(f"{intake_id} has no numbered items yet")
    set_field(path, "status", "approved")


# ---------- next step ----------

def next_step(repo: Repo, bp: Blueprint, all_status: dict[str, str], code: str | None = None) -> tuple[str, str] | None:
    """(who, command) for the next legal step on a blueprint, or None. `code` marks stale verify passes."""
    st = bp.status
    blockers = [b for b in bp.lst("blocked_by") if all_status.get(b) not in DONE_FOR_DEPS]
    if st == "draft":
        if bp.has_open_questions():
            return "you", f"answer the open questions in {bp.dir.name}/blueprint.md"
        return "you", f"/approve {bp.id}"
    if st in ("approved", "changes_requested"):
        if blockers:
            return None
        return "worker", f"/work {bp.id}"
    if st == "in_progress":
        return "worker", f"/work {bp.id}  (resume)"
    if st == "implemented":
        pend = pending_tiers(repo, bp, code, "review")
        if pend:
            return "cli", f"/verify {bp.id} {' '.join(pend)}"
        return "reviewer", f"/review {bp.id}"
    if st == "in_review":
        return "reviewer", f"/review {bp.id}"
    if st == "accepted":
        from . import links
        waiting = [r for r in links.linked_refs(bp) if all_status.get(r, links.status(repo, r)) != "merged"]
        if waiting:
            return "you", f"merge {', '.join(waiting)} in its repo first; then /merge {bp.id}"
        final = pending_tiers(repo, bp, repo.code_id(), "final")
        if final:
            return "cli", f"/verify {bp.id} {' '.join(final)}"
        human = pending_tiers(repo, bp, None, "merge")
        if human:
            return "you", f"/verify {bp.id} {' '.join(human)}"
        return "you", f"/merge {bp.id}"
    if st == "escalated":
        return "you", f"/resume {bp.id}"
    return None


# ---------- requeue: back to Planned without a new approval ----------

def spec_hash(text: str) -> str:
    """The blueprint as approved: its whole file minus the status line (which every transition rewrites)."""
    import hashlib
    body = re.sub(r"(?m)^status:[^\n]*\n?", "", text.replace("\r\n", "\n"), count=1)
    return hashlib.sha1(body.encode("utf-8")).hexdigest()[:12]


def requeue_check(repo: Repo, bp: Blueprint) -> tuple[bool, str]:
    """Whether a stopped or escalated blueprint can go back to approved without you approving it again: you
    approved it before, its text is exactly what you approved, none of its work is in the checkout, and it isn't
    waiting on an answer. Anything else is a real decision, so it stays yours."""
    if bp.hand_edited:
        return False, "its status was edited by hand"
    if bp.status not in ("in_progress", "escalated"):
        return False, f"it's '{bp.status}'; requeue is for a stopped (in_progress) or escalated blueprint"
    ev = bp.events()
    approvals = [e for e in ev if e.get("type") == "transition" and e.get("to") == "approved"]
    if not approvals:
        return False, "you never approved it"
    now = spec_hash(bp.path.read_text(encoding="utf-8"))
    approved = approvals[-1].get("spec")
    if approved is None and repo.is_git():
        # approved before specs were recorded: the committed copy counts if it was committed as approved
        rel = bp.path.relative_to(repo.top).as_posix()
        committed = repo.git("show", f"HEAD:{rel}", check=False)
        if re.search(r"(?m)^status:\s*approved\b", committed):
            # repo.git strips the final newline, so try the copy with and without it
            approved = next((h for h in (spec_hash(committed + "\n"), spec_hash(committed)) if h == now),
                            spec_hash(committed))
    if approved is None:
        return False, "there's no record of what you approved to compare against"
    if approved != now:
        return False, "the blueprint changed since you approved it"
    files = {f for e in ev if e.get("type") == "files" for f in e.get("files") or []}
    left = sorted(files & set(repo.changed_files(None)))
    if left:
        return False, "its worker's edits are still in the checkout (" + ", ".join(left[:4]) + "): finish or stash them"
    log = bp.dir / "worklog.md"
    if log.is_file():
        from . import questions
        if questions.parse(log.read_text(encoding="utf-8"), "Blocked"):
            return False, "its worker is waiting on an answer (open it to answer)"
    return True, "unchanged since you approved it"


def requeue(repo: Repo, bp_id: str, note: str = "") -> str:
    bp = get(repo, bp_id)
    ok, why = requeue_check(repo, bp)
    if not ok:
        raise Refused(f"{bp.id} can't go back to the queue without you: {why}")
    previous = bp.status
    set_field(bp.path, "status", "approved")
    bp.log({"type": "transition", "by": "cli", "from": previous, "to": "approved", "requeue": True,
            "spec": spec_hash(bp.path.read_text(encoding="utf-8")),
            "note": note or "requeued: unchanged since you approved it"})
    return f"{bp.id}: back to Planned ({why})"
