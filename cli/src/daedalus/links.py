"""Blueprints across repos: a repo names its neighbours by alias in config.yaml (`links:`), and a blueprint names
another repo's blueprint as `engine:BP-016`. Status is always read live from the other repo's files, never copied.
See proposals/cross-repo-blueprints.md."""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path

from .repo import Refused, Repo

REF = re.compile(r"^(?:([a-z0-9][a-z0-9_-]*):)?(BP-\d+)$", re.I)


def parse_ref(ref: str) -> tuple[str | None, str]:
    """"engine:BP-016" -> ("engine", "BP-016"); "BP-003" -> (None, "BP-003"). Refused when it is neither."""
    m = REF.match(str(ref).strip())
    if not m:
        raise Refused(f"'{ref}' isn't a blueprint id (BP-NNN, or alias:BP-NNN for a linked repo)")
    return (m.group(1).lower() if m.group(1) else None), m.group(2).upper()


def is_linked(ref: str) -> bool:
    return ":" in str(ref)


def configured(repo: Repo) -> dict[str, dict]:
    """alias -> {"path": absolute Path, "url": str | None, "raw": the path as written}. A link may be written as a
    bare path string or as {path, url}."""
    out = {}
    for alias, v in (repo.config.get("links") or {}).items():
        if isinstance(v, str):
            v = {"path": v}
        v = v or {}
        raw = str(v.get("path") or "")
        p = Path(raw)
        out[str(alias).lower()] = {"path": (p if p.is_absolute() else repo.top / p).resolve() if raw else None,
                                   "url": v.get("url") or None, "raw": raw}
    return out


def clone_hint(alias: str, link: dict) -> str:
    if link.get("url"):
        return f"`daedalus links --clone` clones it from {link['url']}"
    return f"give the link a url in .daedalus/config.yaml (links: {alias}: url:), or clone it there yourself"


def linked(repo: Repo, alias: str) -> Repo:
    """The linked repo for an alias, or Refused saying what's missing and how to get it."""
    links = configured(repo)
    alias = alias.lower()
    if alias not in links:
        raise Refused(f"no linked repo named '{alias}' (links in .daedalus/config.yaml: "
                      f"{', '.join(links) or 'none'})")
    link = links[alias]
    p = link["path"]
    if not p:
        raise Refused(f"link '{alias}' has no path in .daedalus/config.yaml")
    if not p.is_dir():
        raise Refused(f"linked repo '{alias}' isn't here ({p}); {clone_hint(alias, link)}")
    if not (p / ".daedalus" / "DAEDALUS.md").is_file():
        raise Refused(f"linked repo '{alias}' ({p}) has no .daedalus/ yet: run `daedalus setup` there")
    return Repo.load(p / ".daedalus")


def resolve(repo: Repo, ref: str):
    """(the repo it lives in, the Blueprint) for a local or linked reference."""
    from . import state
    alias, bp_id = parse_ref(ref)
    target = linked(repo, alias) if alias else repo
    return target, state.get(target, bp_id)


def status(repo: Repo, ref: str) -> str:
    """A linked blueprint's status as its own files say, or "missing" when it can't be found (which blocks)."""
    try:
        return resolve(repo, ref)[1].status
    except Refused:
        return "missing"


def linked_refs(bp) -> list[str]:
    return [r for r in bp.lst("blocked_by") if is_linked(r)]


def status_map(repo: Repo, bps=None) -> dict[str, str]:
    """{id: status} for every local blueprint, plus every linked reference any of them names."""
    from . import state
    bps = state.all_blueprints(repo) if bps is None else bps
    out = {b.id: b.status for b in bps}
    for b in bps:
        if b.status in ("merged", "abandoned"):
            continue
        for r in linked_refs(b):
            if r not in out:
                out[r] = status(repo, r)
    return out


def describe_ref(repo: Repo, ref: str) -> str:
    """"engine:BP-016 (accepted, Kalopsia_Engine)" or "engine:BP-016 (missing: why)"."""
    try:
        target, b = resolve(repo, ref)
        return f"{ref} ({b.status} in {target.top.name})"
    except Refused as e:
        return f"{ref} (missing: {e})"


# ---------- what code a pass was verified against ----------

def tree_id(top: Path) -> str:
    """A content id of a working tree, .daedalus/ left out: the same files give the same id whether they are
    committed or not, so a neighbour's local commit of accepted work doesn't make passes against it stale, but any
    real change does. Uses a throwaway copy of the index, so the repo's own index is never touched."""
    def git(*args, env=None):
        return subprocess.run(["git", *args], cwd=top, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", env=env)
    if git("rev-parse", "--is-inside-work-tree").stdout.strip() != "true":
        return "nogit"
    real = git("rev-parse", "--git-path", "index").stdout.strip()
    real_p = Path(real) if Path(real).is_absolute() else top / real
    fd, tmp = tempfile.mkstemp(prefix="daedalus-index-")
    os.close(fd)
    try:
        if real_p.is_file():
            Path(tmp).write_bytes(real_p.read_bytes())
        else:
            os.remove(tmp)
        env = {**os.environ, "GIT_INDEX_FILE": tmp}
        git("add", "-A", "--", ".", ":(exclude).daedalus", env=env)
        git("rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", ".daedalus", env=env)
        r = git("write-tree", env=env)
        return r.stdout.strip()[:12] or "notree"
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def upstream_ids(repo: Repo, bp) -> dict[str, str]:
    """{alias: tree id} for every linked repo the blueprint waits on; {} for a blueprint with no linked blockers."""
    out = {}
    for r in linked_refs(bp):
        alias, _ = parse_ref(r)
        if alias in out:
            continue
        try:
            out[alias] = tree_id(linked(repo, alias).top)
        except Refused:
            out[alias] = "missing"
    return out


def last_upstream(bp) -> dict | None:
    """The upstream ids the blueprint's latest passing verify recorded, or None when no pass recorded any."""
    for e in reversed(bp.attempt()):
        if e.get("type") == "verify" and e.get("result") == "pass" and e.get("upstream") is not None:
            return e["upstream"]
    return None


def moved_since_verify(repo: Repo, bp) -> list[str]:
    """Aliases whose tree changed since the blueprint's last pass recorded it."""
    rec = last_upstream(bp)
    if rec is None:
        return []
    now = upstream_ids(repo, bp)
    return sorted(a for a in now if rec.get(a) != now[a])


def merge_blockers(repo: Repo, bp) -> list[str]:
    """Why a blueprint may not be merged yet on account of linked repos (empty when it may)."""
    out = []
    for r in linked_refs(bp):
        st = status(repo, r)
        if st != "merged":
            out.append(f"it waits on {describe_ref(repo, r)}, which has to be merged first")
    if not out and linked_refs(bp):
        if last_upstream(bp) is None:
            out.append("its checks never recorded the linked repo's code; verify it again")
        else:
            moved = moved_since_verify(repo, bp)
            if moved:
                out.append(f"{' and '.join(moved)} changed since {bp.id} was verified; verify it again")
    return out


def built_against(repo: Repo, bp) -> list[str]:
    """Commit trailers naming the linked commit each linked blocker landed in."""
    out = []
    for r in linked_refs(bp):
        alias, _ = parse_ref(r)
        try:
            other = linked(repo, alias)
            sha = other.git("rev-parse", "--short=7", "HEAD", check=False)
        except Refused:
            sha = "unknown"
        out.append(f"Built-against: {alias}@{sha or 'unknown'} ({r})")
    return out


# ---------- edits in a linked repo during a run ----------

def snapshot(repo: Repo) -> dict[str, dict]:
    """{alias: {file: fingerprint}} of each linked repo's dirty files, to tell afterwards what a run changed there."""
    from .roles import dirty_now
    out = {}
    for alias in configured(repo):
        try:
            other = linked(repo, alias)
        except Refused:
            continue
        d = dirty_now(other)
        out[alias] = dict(d.prints)
    return out


def edits_since(repo: Repo, before: dict[str, dict]) -> dict[str, list[str]]:
    """{alias: files} the linked repos changed since `before` (new dirty files, or dirty ones whose content moved)."""
    now = snapshot(repo)
    out = {}
    for alias, prints in now.items():
        old = before.get(alias, {})
        changed = sorted(f for f, fp in prints.items() if f not in old or old[f] != fp)
        if changed:
            out[alias] = changed
    return out


def recorded_edits(bp) -> dict[str, list[str]]:
    out: dict[str, set] = {}
    for e in bp.events():
        if e.get("type") == "linked_edits":
            for alias, files in (e.get("edits") or {}).items():
                out.setdefault(alias, set()).update(files)
    return {a: sorted(f) for a, f in out.items()}


# ---------- the upstream block of a worker's or reviewer's pack ----------

def upstream_block(repo: Repo, ref: str) -> str:
    """What a linked blocker changes, for the dependent's worker: its goal, contract, criteria and nav delta, and the
    files it touched. Not its diff: build against the contract."""
    from .repo import section
    try:
        target, b = resolve(repo, ref)
    except Refused as e:
        return f"(can't read {ref}: {e})"
    parts = [f"{ref}: {b.meta.get('title', '')} ({b.status} in {target.top.name}; read-only for you: never edit "
             f"files in that repo, it has its own blueprint)"]
    for heading in ("Goal", "Interface", "Approach", "Acceptance criteria"):
        body = section(b.text, heading).strip()
        if body:
            parts.append(f"### {heading}\n{body}")
    delta = b.dir / "nav-delta.yaml"
    if delta.is_file():
        parts.append("### nav-delta.yaml\n```yaml\n" + delta.read_text(encoding="utf-8").strip() + "\n```")
    files = sorted({f for e in b.events() if e.get("type") == "files" for f in e.get("files") or []})
    if files:
        parts.append("### files it changed\n" + "\n".join(f"- {f}" for f in files))
    return "\n\n".join(parts)


def linked_node(repo: Repo, ref: str) -> str | None:
    """A linked repo's nav node (`engine:kalopsia-compute`), read-only."""
    alias, _, nid = ref.partition(":")
    try:
        other = linked(repo, alias)
    except Refused:
        return None
    p = other.root / "nav" / "nodes" / f"{nid}.md"
    return p.read_text(encoding="utf-8") if p.is_file() else None


# ---------- doctor and `daedalus links` ----------

def link_rows(repo: Repo) -> list[dict]:
    """One row per link: alias, path, url, here, git, daedalus, branch, origin, problems."""
    rows = []
    for alias, link in configured(repo).items():
        p = link["path"]
        row = {"alias": alias, "path": str(p) if p else link["raw"], "url": link["url"], "here": bool(p and p.is_dir()),
               "git": False, "daedalus": False, "branch": "", "origin": "", "problems": []}
        if row["here"]:
            row["daedalus"] = (p / ".daedalus" / "DAEDALUS.md").is_file()
            r = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=p, capture_output=True, text=True)
            row["git"] = r.stdout.strip() == "true"
            if row["git"]:
                row["branch"] = subprocess.run(["git", "branch", "--show-current"], cwd=p, capture_output=True,
                                               text=True).stdout.strip()
                row["origin"] = subprocess.run(["git", "remote", "get-url", "origin"], cwd=p, capture_output=True,
                                               text=True).stdout.strip()
        if not row["here"]:
            row["problems"].append(f"not here; {clone_hint(alias, link)}")
        else:
            if not row["git"]:
                row["problems"].append("not a git repo")
            if not row["daedalus"]:
                row["problems"].append("no .daedalus/ (run `daedalus setup` there)")
        if not link["url"]:
            row["problems"].append("no url: a fresh machine can't clone it (add links: <alias>: url:)")
        elif row["origin"] and _norm_url(row["origin"]) != _norm_url(link["url"]):
            row["problems"].append(f"its origin is {row['origin']}, the link says {link['url']}")
        rows.append(row)
    return rows


def _norm_url(u: str) -> str:
    return re.sub(r"\.git$", "", u.strip().rstrip("/")).lower()


def clone_missing(repo: Repo, ask=input, out=print) -> list[str]:
    """Clone each link that isn't here and has a url into its path. Asks before each clone (ask=None: no asking).
    Only clones: never pushes, never creates a remote."""
    done = []
    for alias, link in configured(repo).items():
        p = link["path"]
        if not p or p.exists() or not link["url"]:
            continue
        if ask is not None:
            a = ask(f"clone {alias} from {link['url']} into {p}? [y/N] ").strip().lower()
            if a not in ("y", "yes"):
                continue
        r = subprocess.run(["git", "clone", "-q", link["url"], str(p)], capture_output=True, text=True)
        if r.returncode != 0:
            out(f"{alias}: clone failed: {r.stderr.strip()[:300]}")
            continue
        done.append(f"cloned {alias} into {p}")
    return done


def reference_problems(repo: Repo) -> list[str]:
    """Broken cross-repo references: unknown alias, unresolvable id, abandoned blocker, a cycle across repos, a
    `for:` back-link the other side no longer matches."""
    from . import state
    probs = []
    for b in state.all_blueprints(repo):
        if b.status in ("merged", "abandoned"):
            continue
        for r in linked_refs(b):
            try:
                target, other = resolve(repo, r)
            except Refused as e:
                probs.append(f"{b.id} waits on {r}: {e}")
                continue
            if other.status == "abandoned":
                probs.append(f"{b.id} waits on {r}, which is abandoned")
            # a cycle: the other one waits (directly) on something in this repo that waits on it
            for back in linked_refs(other):
                try:
                    _, bb = resolve(target, back)
                except Refused:
                    continue
                if bb.dir.resolve() == b.dir.resolve():
                    probs.append(f"{b.id} and {r} wait on each other")
    for b in state.all_blueprints(repo):
        for r in b.lst("for"):
            try:
                target, other = resolve(repo, r)
            except Refused as e:
                probs.append(f"{b.id} is for {r}: {e}")
                continue
            if not any(_same(other_repo_ref, repo, b, target) for other_repo_ref in linked_refs(other)):
                probs.append(f"{b.id} says it is for {r}, but {r} doesn't wait on it")
    return probs


def _same(ref: str, home: Repo, b, from_repo: Repo) -> bool:
    try:
        _, x = resolve(from_repo, ref)
    except Refused:
        return False
    return x.dir.resolve() == b.dir.resolve()


def ref_meta_ok(repo: Repo, ref: str) -> str | None:
    """A validation error for one blocked_by entry, or None."""
    try:
        alias, _ = parse_ref(ref)
    except Refused as e:
        return str(e)
    if alias and alias not in configured(repo):
        return f"blocked_by {ref}: no linked repo named '{alias}' in config.yaml links"
    return None

