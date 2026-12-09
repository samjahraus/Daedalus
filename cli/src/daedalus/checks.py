"""Deterministic pre-review (D-07). Everything a script can judge is judged here, before any model call."""
from __future__ import annotations

import re
from dataclasses import dataclass

from . import nav, state
from .repo import Refused, Repo, read_doc, section


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


def diff_base(repo: Repo, bp: state.Blueprint) -> str | None:
    """What the blueprint's diff is measured against."""
    if bp.meta.get("base"):
        return str(bp.meta["base"])
    if not repo.is_git():
        return None
    # Blueprints work in place on the current branch and never commit before the merge, so their work is
    # everything since the commit HEAD was at when this attempt started, not since the branch left main (that
    # would count every commit already on a feature branch as theirs).
    start = next((e for e in reversed(bp.events()) if e.get("type") == "transition" and e.get("to") == "in_progress"
                  and e.get("from") != "implemented"), None)
    if start:
        if start.get("base"):
            return str(start["base"])
        if start.get("ts"):       # started before bases were recorded: the last commit before it started
            sha = repo.git("rev-list", "-1", f"--before={start['ts']}", "HEAD", check=False)
            if sha and " " not in sha:
                return sha
    base_branch = repo.config.get("base_branch", "main")
    branch = repo.git("rev-parse", "--abbrev-ref", "HEAD", check=False)
    if branch == base_branch or bp.meta.get("branch") == base_branch:
        return None   # working on the base branch: only uncommitted changes belong to the blueprint
    return repo.git("merge-base", "HEAD", base_branch, check=False) or None


def is_junk(path: str) -> bool:
    """Generated litter that's never part of a change: Python bytecode caches."""
    return "__pycache__/" in path or path.endswith((".pyc", ".pyo"))


def _by_folder(files: list[str], show: int = 5) -> str:
    """"SourceArt/IvyLeaves_v3/shapes/ (24), Source/X.h": many files read as the folders they're in."""
    from collections import Counter
    folders = Counter(f.rsplit("/", 1)[0] + "/" if "/" in f else f for f in files)
    parts = [f"{d} ({n})" if n > 1 else next(f for f in files if f.startswith(d) or f == d)
             for d, n in folders.most_common(show)]
    return ", ".join(parts) + (f", and {len(folders) - show} more places" if len(folders) > show else "")


def dir_named_in(text: str, path: str) -> bool:
    """A folder named as a whole (`crates/io/**`, `crates/io/`, or `crates/io` in backticks) covers every file under
    it, so a new crate needs one scope note, not one per file."""
    parts = path.split("/")[:-1]
    for i in range(len(parts), 0, -1):
        d = "/".join(parts[:i])
        if f"{d}/**" in text or f"`{d}/`" in text or f"`{d}`" in text:
            return True
    return False


def named_in(bp_text: str, path: str) -> bool:
    """The blueprint asks for this file by name, so it's in scope even when no nav node covers it yet (a new
    header, a source image). `T_BostonIvy_Roll` also matches a list written as "`T_BostonIvy_BC`, ..., `_Roll`"."""
    stem = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    if len(stem) < 4:
        return False
    if stem in bp_text:
        return True
    head, _, tail = stem.rpartition("_")
    return bool(head) and len(head) >= 4 and head in bp_text and f"_{tail}" in bp_text


def own_files(repo: Repo, bp: state.Blueprint, base: str | None) -> tuple[list[str], list[str]]:
    """(files this blueprint changed, files it shares with another open blueprint). Blueprints work in place in
    one checkout, so a later one's uncommitted edits sit beside an earlier one's until it merges: files only another
    open blueprint's worker recorded editing belong to that one. Files nobody recorded (written by a tool or a
    script) still count, so nothing slips through unchecked."""
    changed = [f for f in repo.changed_files(base) if not is_junk(f)]
    # files that were already changed when this attempt started and still hold the same content aren't its work
    # The first attempt from the same base: a blueprint reopened in place (after the review cap, a shelve and
    # re-approve) would otherwise count its own earlier, unchanged-since edits as "already changed" and drop them.
    starts = [e for e in bp.events() if e.get("already_changed") is not None]
    latest = starts[-1] if starts else {}
    first = next((e for e in starts if e.get("base") == latest.get("base")), latest)
    stamps = first.get("already_changed") or {}
    if stamps:
        now = repo.file_stamps([f for f in changed if f in stamps])
        changed = [f for f in changed if f not in stamps or now[f] != stamps[f]]

    def recorded(b: state.Blueprint) -> set[str]:
        return {f for e in b.events() if e.get("type") == "files" for f in e.get("files") or []}
    mine = recorded(bp)
    theirs: set[str] = set()
    for o in state.all_blueprints(repo):
        if o.id != bp.id and o.status not in ("merged", "abandoned", "draft", "approved"):
            theirs |= recorded(o)
    own = [f for f in changed if f in mine or f not in theirs]
    return own, sorted(f for f in own if f in theirs)


def precheck(repo: Repo, bp_id: str) -> list[Check]:
    bp = state.get(repo, bp_id)
    out: list[Check] = []

    # template
    errs = state.validate(bp)
    out.append(Check("blueprint valid", not errs, "; ".join(errs) or "required fields and sections present"))
    for name in ("worklog.md", "nav-delta.yaml"):
        out.append(Check(f"{name} present", (bp.dir / name).is_file(), str(bp.dir / name)))

    # ADRs
    from . import links
    bad = [why for why in (links.adr_problem(repo, adr) for adr in bp.lst("adrs")) if why]
    out.append(Check("cited ADRs locked", not bad, "; ".join(bad) or f"{len(bp.lst('adrs'))} cited, all locked"))

    # scope: touched files against the listed nodes, with worklog scope notes as the escape hatch (INV-01)
    base = diff_base(repo, bp)
    touched, shared = own_files(repo, bp, base)
    if shared:
        out.append(Check("shared files", True, "also edited by another open blueprint (review them with care; "
                         "they merge with whichever is merged first): " + ", ".join(shared)))
    nodes = nav.load_nodes(repo)
    listed = set(bp.lst("nav"))
    worklog = (bp.dir / "worklog.md").read_text(encoding="utf-8") if (bp.dir / "worklog.md").is_file() else ""
    out_of_scope, unexplained, touched_nodes = [], [], set()
    for f in touched:
        o = nav.owner(nodes, f)
        if o:
            touched_nodes.add(o.id)
        if (o and o.id in listed) or (not o and (named_in(bp.text, f) or dir_named_in(bp.text, f))):
            continue
        where = f"node {o.id}" if o else "no node"
        out_of_scope.append(f"{f} ({where})")
        if f not in worklog and f.rsplit("/", 1)[-1] not in worklog and not dir_named_in(worklog, f):
            unexplained.append(f"{f} ({where})")
    detail = (f"{len(touched)} files changed vs {base or 'HEAD'}; "
              + (f"outside scope without a worklog scope note: {', '.join(unexplained)}" if unexplained
                 else f"{len(out_of_scope)} outside scope, all explained in worklog" if out_of_scope
                 else "all inside the listed nodes"))
    if bp.is_patch:
        from .roles import patch_max_files
        cap = patch_max_files(repo)
        code_files = [f for f in touched if not f.startswith(".daedalus/")]
        ok = len(code_files) <= cap
        out.append(Check("patch size", ok, f"{len(code_files)} files changed (patch cap {cap})" if ok else
                         f"{len(code_files)} files changed, over the patch cap of {cap}: too big for a patch. Drop it "
                         f"and ask for it with /create, so the architect specs it. Files: "
                         + _by_folder(code_files)
                         + ". Files that changed while it ran but aren't the worker's (yours, another tool's) count "
                           "too: move them aside and run it again"))
    else:
        out.append(Check("scope (INV-01)", not unexplained, detail))

    # nav delta covers every node the diff touched
    delta = (bp.dir / "nav-delta.yaml").read_text(encoding="utf-8") if (bp.dir / "nav-delta.yaml").is_file() else ""
    # the nodes the diff touched owe an entry; a listed node the work never reached has nothing to describe
    missing = sorted(n for n in touched_nodes
                     if not re.search(rf"(?m)^\s*-?\s*id:\s*{re.escape(n)}\s*$", delta))
    if bp.is_spike:
        missing = []
    out.append(Check("nav-delta covers touched nodes", not missing,
                     f"missing: {', '.join(missing)}" if missing else "every touched node has an entry"))

    # verify gates on this exact code
    pend = state.pending_tiers(repo, bp, None, "review")
    code = repo.code_id()
    last = {}
    for e in bp.attempt():
        if e.get("type") == "verify":
            last[e.get("tier")] = e
    stale = [t for t in state.required_tiers(repo, bp, "review")
             if t in last and last[t].get("commit") not in (None, code)]
    out.append(Check("verify gates passed", not pend,
                     f"pending: {', '.join(pend)}" if pend else
                     f"{', '.join(state.required_tiers(repo, bp, 'review')) or 'none required'} passed"))
    out.append(Check("verified code is current", not stale,
                     f"code is now {code}; stale tiers: " + ", ".join(f"{t}@{last[t].get('commit')}" for t in stale)
                     if stale else f"all gates ran on {code}"))

    # linked repos: the worker never edits them, and the checks ran against the code that's there now
    from . import links
    if links.configured(repo) or links.linked_refs(bp):
        edits = links.recorded_edits(bp, repo)
        still = {}
        for alias, files in edits.items():
            try:
                other = links.linked(repo, alias)
            except Refused:
                continue
            dirty = set(other.changed_files(None))
            left = [f for f in files if f in dirty]
            if left:
                still[alias] = left
        out.append(Check("linked repos untouched", not still,
                         "edited by this blueprint's worker, still changed: " + "; ".join(
                             f"{a}: {', '.join(f)}" for a, f in still.items())
                         + ". Undo them; that work belongs in a blueprint in that repo" if still
                         else "no edits in linked repos"))
    if links.linked_refs(bp):
        moved = links.moved_since_verify(repo, bp)
        out.append(Check("verified against the linked code now", not moved,
                         f"{' and '.join(moved)} changed since the last verify; run it again" if moved
                         else "the linked repos are as they were when it was verified"))

    # acceptance criteria exist and are checkable-looking
    acs = re.findall(r"(?m)^\s*-\s*\[[ x]\]\s*(AC-\d+)", section(bp.text, "Acceptance criteria"))
    if not bp.is_spike:
        out.append(Check("acceptance criteria listed", bool(acs), f"{len(acs)} criteria" if acs else "none found"))
    return out


def passed(checks: list[Check]) -> bool:
    return all(c.ok for c in checks)


def render(checks: list[Check]) -> str:
    return "\n".join(f"[{'ok' if c.ok else 'FAIL':>4}] {c.name}: {c.detail}" for c in checks)
