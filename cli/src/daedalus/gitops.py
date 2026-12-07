"""Git through Daedalus: the merge commit, pushes and cleanup.

Blueprints work in place on the current branch, often next to the human's own uncommitted work, so a merge
commits only what the blueprint touched: the files its worker runs changed (recorded per run as a `files`
event), its own folder under .daedalus/work/, and the nav files the merge updated. Nothing is ever force-pushed,
and nothing outside that list is staged.

Every step is a plain command (`daedalus merge BP --push`, `daedalus push`, `daedalus cleanup --yes`), so the
human or an AI session driving Daedalus can run it without a prompt; `git:` in config.yaml says what is allowed.
"""
from __future__ import annotations

import re
import time

from . import state
from .repo import Refused, Repo, read_doc, section, strip_comments

DEFAULTS = {"commit_on_merge": True, "push": "ask", "remote": "origin", "cache_days": 14}


def settings(repo: Repo) -> dict:
    return {**DEFAULTS, **(repo.config.get("git") or {})}


def _dirty(repo: Repo) -> set[str]:
    """Files that differ from HEAD (staged or not, deleted included) or are untracked and not ignored."""
    has_head = bool(repo.git("rev-parse", "--verify", "-q", "HEAD", check=False))
    changed = (repo.git("diff", "--name-only", "HEAD", check=False) if has_head
               else repo.git("ls-files", check=False))
    untracked = repo.git("ls-files", "--others", "--exclude-standard", check=False)
    return {p.strip().replace("\\", "/") for p in (changed + "\n" + untracked).splitlines() if p.strip()}


def blueprint_files(repo: Repo, bp: state.Blueprint) -> tuple[list[str], list[str]]:
    """(files to commit, the ones among them that already had changes before the worker touched them). Only
    files that still differ from HEAD: a change the worker later undid isn't committed."""
    dirty = _dirty(repo)
    touched, mixed = set(), set()
    for e in bp.events():
        if e.get("type") == "files":
            # changed before this blueprint first touched it: yours. A later run (a resume, a retry) finds the
            # blueprint's own earlier edits already there; those aren't yours.
            mixed |= set(e.get("already_dirty") or []) - touched
            touched |= set(e.get("files") or [])
    if not any(e.get("type") == "files" for e in bp.events()):
        # a steerer's subagent worker records no files event: take what the scope check measured, the diff since
        # this attempt started minus files that were already changed then and still hold the same content
        from . import checks
        touched = {f for f in checks.own_files(repo, bp, checks.diff_base(repo, bp))[0]
                   if not f.startswith(".daedalus/")}
    folder = bp.dir.relative_to(repo.top).as_posix() + "/"
    own = {f for f in dirty if f.startswith(folder)}
    code = sorted(f for f in touched if f in dirty and "__pycache__/" not in f and not f.endswith((".pyc", ".pyo")))
    return code + sorted(own), sorted(f for f in mixed if f in dirty)


def commit_message(repo: Repo, bp: state.Blueprint) -> str:
    title = str(bp.meta.get("title") or "").strip()
    goal = " ".join(strip_comments(section(bp.text, "Goal")).split())
    if len(goal) > 500:
        goal = goal[:497] + "..."
    lines = [f"{bp.id}: {title}" if title else bp.id, ""]
    if goal:
        lines += [goal, ""]
    rev = bp.latest_review()
    if rev:
        try:
            meta, _ = read_doc(rev[2])
        except Refused:
            meta = {}
        who = f" by {meta['reviewer_model']}" if meta.get("reviewer_model") else ""
        verdict = "accepted" if meta.get("verdict") == "accept" else str(meta.get("verdict") or "no verdict")
        lines.append(f"Reviewed{who}: {verdict} ({rev[2].name}).")
    over = next((e for e in reversed(bp.events()) if e.get("type") == "transition" and e.get("to") == "accepted"
                 and (e.get("from") == "changes_requested" or e.get("by") == "you")), None)
    if over:
        lines.append(f"Review overruled: {over.get('note') or 'no note'}")
    lines.append(f"Daedalus-Blueprint: {bp.id}")
    from . import links
    lines += links.built_against(repo, bp)     # the linked commit this was built against: what a release pins
    return "\n".join(lines) + "\n"


def commit_merge(repo: Repo, bp: state.Blueprint, extra: list[str], leave_out: list[str] | None = None) -> str:
    """Commit the blueprint's files (plus `extra`, the nav files the merge changed). Returns the short sha, or ""
    when git or the setting is off. Raises Refused when git refuses."""
    if not settings(repo)["commit_on_merge"] or not repo.is_git():
        return ""
    files, _ = blueprint_files(repo, bp)
    paths = sorted((set(files) | set(extra)) - set(leave_out or []))
    if not paths:
        return ""
    repo.git("add", "-A", "--", *paths)
    repo.git("commit", "-q", "-m", commit_message(repo, bp), "--", *paths)
    return repo.git("rev-parse", "--short=7", "HEAD", check=False)


def branch(repo: Repo) -> str:
    """The current branch, also in a repo with no commits yet (where rev-parse only says HEAD)."""
    return (repo.git("symbolic-ref", "--short", "-q", "HEAD", check=False)
            or repo.git("rev-parse", "--abbrev-ref", "HEAD", check=False))


def ahead(repo: Repo) -> int | None:
    """Commits not on the remote yet, or None when the branch has no upstream."""
    up = repo.git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", check=False)
    if not up or "fatal" in up:
        return None
    n = repo.git("rev-list", "--count", f"{up}..HEAD", check=False)
    return int(n) if n.isdigit() else None


def unpushed_upstream(repo: Repo) -> list[str]:
    """`Built-against: engine@abc1234` trailers in the commits about to be pushed whose linked commit isn't on any
    remote branch of that repo yet: pushing them first would leave a pin nobody else can fetch."""
    from . import links
    up = repo.git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", check=False)
    rng = f"{up}..HEAD" if up and "fatal" not in up else "HEAD"
    body = repo.git("log", "--format=%B", rng, check=False)
    out = []
    for alias, sha, ref in re.findall(r"(?m)^Built-against: ([\w-]+)@(\w+) \(([^)]*)\)", body):
        try:
            other = links.linked(repo, alias)
        except Refused:
            continue
        if not other.git("branch", "-r", "--contains", sha, check=False).strip():
            out.append(f"{alias}@{sha} ({ref})")
    return sorted(set(out))


def push(repo: Repo) -> str:
    """Push the current branch (never forced). Sets the upstream the first time."""
    if not repo.is_git():
        raise Refused("not a git repo")
    s = settings(repo)
    if s["push"] == "never":
        raise Refused("pushing is off for this repo (git.push: never in .daedalus/config.yaml)")
    b = branch(repo)
    if not b or b == "HEAD":
        raise Refused("not on a branch (detached HEAD); check out a branch first")
    remote = str(s["remote"])
    if remote not in repo.git("remote", check=False).splitlines():
        raise Refused(f"no git remote named '{remote}' (set git.remote in config.yaml)")
    n = ahead(repo)
    if n == 0:
        return f"{b} is up to date on {remote}"
    unpushed = unpushed_upstream(repo)
    if unpushed:
        raise Refused("these commits name linked commits that aren't pushed yet: " + "; ".join(unpushed)
                      + ". Push that repo first (`daedalus push` there), then here")
    args = ["push", "-u", remote, b] if n is None else ["push", remote, b]
    repo.git(*args)
    return f"pushed {b} to {remote}" + (f" ({n} commit{'s' if n != 1 else ''})" if n else " (new branch)")


def cleanup_plan(repo: Repo, days: int | None = None) -> list[tuple[str, str]]:
    """(kind, target) for what cleanup would do: merged blueprint branches, stale worktree records, the
    remote's deleted branches, and run caches (transcripts, packs, logs) older than `days`."""
    s = settings(repo)
    days = int(days if days is not None else s["cache_days"])
    plan: list[tuple[str, str]] = []
    if repo.is_git():
        base = str(repo.config.get("base_branch", "main"))
        current = branch(repo)
        merged = repo.git("branch", "--merged", base, "--format=%(refname:short)", check=False).splitlines()
        for b in merged:
            b = b.strip()
            if b.startswith("bp/") and b not in (current, base):
                plan.append(("branch", b))
        if repo.git("worktree", "prune", "--dry-run", check=False).strip():
            plan.append(("worktrees", "prune stale worktree records"))
        remote = str(s["remote"])
        if remote in repo.git("remote", check=False).splitlines():
            stale = repo.git("remote", "prune", "--dry-run", remote, check=False)
            if "[would prune]" in stale:
                plan.append(("remote", f"prune {stale.count('[would prune]')} deleted branch refs from {remote}"))
    cutoff = time.time() - days * 86400
    for sub in ("runs", "packs", "logs"):
        d = repo.cache / sub
        if d.is_dir():
            old = [p for p in d.iterdir() if p.is_file() and p.stat().st_mtime < cutoff]
            if old:
                plan.append(("cache", f"{sub}: {len(old)} files older than {days} days"))
    return plan


def cleanup(repo: Repo, days: int | None = None) -> list[str]:
    s = settings(repo)
    days = int(days if days is not None else s["cache_days"])
    done = []
    for kind, target in cleanup_plan(repo, days):
        if kind == "branch":
            repo.git("branch", "-d", target)          # -d, not -D: git refuses anything not merged
            done.append(f"deleted branch {target}")
        elif kind == "worktrees":
            repo.git("worktree", "prune")
            done.append("pruned stale worktree records")
        elif kind == "remote":
            repo.git("remote", "prune", str(s["remote"]))
            done.append(target.replace("prune", "pruned", 1))
        elif kind == "cache":
            sub = target.split(":", 1)[0]
            cutoff = time.time() - days * 86400
            n = 0
            for p in (repo.cache / sub).iterdir():
                if p.is_file() and p.stat().st_mtime < cutoff:
                    p.unlink()
                    n += 1
            done.append(f"removed {n} old files from .daedalus/.cache/{sub}")
    return done


def status_line(repo: Repo) -> str:
    """One line for the dashboard: branch, unpushed commits."""
    if not repo.is_git():
        return ""
    b = branch(repo)
    n = ahead(repo)
    if n is None:
        return f"git: {b} (not pushed yet)"
    return f"git: {b}" + (f", {n} commit{'s' if n != 1 else ''} to push" if n else ", up to date")

