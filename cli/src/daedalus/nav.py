"""Nav graph: check paths and coverage, and sync the generated layer (D-06) from the code itself."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from .repo import Repo

CODE_EXT = {".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".inl", ".usf", ".ush", ".hlsl", ".cs"}


@lru_cache(maxsize=512)
def _glob_re(pattern: str) -> re.Pattern:
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(out + "$")


def matches(path: str, pattern: str) -> bool:
    pattern = pattern.replace("\\", "/")
    if pattern.endswith("/"):
        return path.startswith(pattern)
    return bool(_glob_re(pattern).match(path))


@dataclass
class Node:
    id: str
    path: Path
    files: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    used_by: list[str] = field(default_factory=list)

    def owns(self, rel: str) -> bool:
        return any(matches(rel, p) for p in self.files)


def _list_field(text: str, key: str) -> list[str]:
    m = re.search(rf"(?m)^\s+{key}:\s*\[(.*)\]\s*$", text)
    return [x.strip().strip("'\"") for x in m.group(1).split(",") if x.strip()] if m else []


def load_nodes(repo: Repo) -> list[Node]:
    out = []
    for p in sorted((repo.root / "nav" / "nodes").glob("*.md")):
        text = p.read_text(encoding="utf-8")
        out.append(Node(p.stem, p, [f.replace("\\", "/") for f in _list_field(text, "files")],
                        _list_field(text, "depends_on"), _list_field(text, "used_by")))
    return out


def repo_files(repo: Repo) -> list[str]:
    if repo.is_git():
        listed = repo.git("ls-files", "--cached", "--others", "--exclude-standard", check=False).splitlines()
        return sorted({f for f in listed if (repo.top / f).is_file()})
    return sorted(p.relative_to(repo.top).as_posix() for p in repo.top.rglob("*") if p.is_file())


def covered_targets(repo: Repo, files: list[str]) -> list[str]:
    cover = repo.config["nav"]["cover"]
    ignore = repo.config["nav"]["ignore"]
    return [f for f in files if any(matches(f, c) for c in cover) and not any(matches(f, i) for i in ignore)]


def owner(nodes: list[Node], rel: str) -> Node | None:
    return next((n for n in nodes if n.owns(rel)), None)


def check(repo: Repo) -> list[str]:
    nodes = load_nodes(repo)
    findings = []
    if not nodes:
        return ["nav/nodes has no nodes yet (run /init)"]
    for n in nodes:
        for entry in n.files:
            if entry.endswith("/"):
                if not (repo.top / entry).is_dir():
                    findings.append(f"node {n.id}: '{entry}' does not exist")
            elif any(c in entry for c in "*?"):
                if not any(matches(f, entry) for f in repo_files(repo)):
                    findings.append(f"node {n.id}: '{entry}' matches no file")
            elif not (repo.top / entry).exists():
                findings.append(f"node {n.id}: '{entry}' does not exist")
    for f in covered_targets(repo, repo_files(repo)):
        if not owner(nodes, f):
            findings.append(f"'{f}' is not covered by any node")
    index = (repo.root / "nav" / "NAVIGATION.md")
    index_text = index.read_text(encoding="utf-8") if index.is_file() else ""
    for n in nodes:
        if n.id not in index_text:
            findings.append(f"node {n.id} is missing from nav/NAVIGATION.md")
    return findings


def _references(text: str) -> list[str]:
    refs = re.findall(r'#\s*include\s*[<"]([^">]+)[">]', text)
    refs += re.findall(r'"(/?[\w./-]+\.(?:usf|ush|h|hpp|cpp|hlsl))"', text)
    return refs


def compute_edges(repo: Repo, nodes: list[Node]) -> dict[str, set[str]]:
    files = repo_files(repo)
    owned = {f: o.id for f in files if (o := owner(nodes, f))}
    by_tail: dict[str, list[str]] = {}
    for f in owned:
        by_tail.setdefault(Path(f).name.lower(), []).append(f)
    deps: dict[str, set[str]] = {n.id: set() for n in nodes}
    for f, node_id in owned.items():
        if Path(f).suffix.lower() not in CODE_EXT:
            continue
        try:
            text = (repo.top / f).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for ref in _references(text):
            ref = ref.replace("\\", "/")
            candidates = by_tail.get(Path(ref).name.lower(), [])
            # prefer a candidate whose path ends with the full reference
            best = [c for c in candidates if c.endswith(ref.lstrip("/"))] or candidates
            for c in best[:1]:
                target = owned[c]
                if target != node_id:
                    deps[node_id].add(target)
    return deps


def _set_list(text: str, key: str, values: list[str]) -> str:
    return re.sub(rf"(?m)^(\s+{key}:\s*)\[.*\]\s*$", lambda m: f"{m.group(1)}[{', '.join(values)}]", text, count=1)


def sync(repo: Repo, write: bool = True) -> list[str]:
    """Recompute depends_on/used_by and bump verified_at. Returns a description of each change."""
    nodes = load_nodes(repo)
    deps = compute_edges(repo, nodes)
    used: dict[str, set[str]] = {n.id: set() for n in nodes}
    for a, bs in deps.items():
        for b in bs:
            used[b].add(a)
    head = repo.git("rev-parse", "--short=7", "HEAD", check=False) if repo.is_git() else ""
    changes = []
    for n in nodes:
        new_dep, new_used = sorted(deps[n.id]), sorted(used[n.id])
        if new_dep != sorted(n.depends_on):
            changes.append(f"{n.id}: depends_on {sorted(n.depends_on)} -> {new_dep}")
        if new_used != sorted(n.used_by):
            changes.append(f"{n.id}: used_by {sorted(n.used_by)} -> {new_used}")
        if write:
            text = n.path.read_text(encoding="utf-8")
            text = _set_list(text, "depends_on", new_dep)
            text = _set_list(text, "used_by", new_used)
            if head:
                text = re.sub(r"(?m)^(\s+verified_at:\s*)\S*\s*$", lambda m: f"{m.group(1)}{head}", text, count=1)
            n.path.write_text(text, encoding="utf-8")
    return changes


def impact(repo: Repo, node_ids: list[str]) -> list[str]:
    """Downstream nodes reachable through used_by edges."""
    by_id = {n.id: n for n in load_nodes(repo)}
    seen, stack = set(), list(node_ids)
    while stack:
        cur = stack.pop()
        for u in (by_id.get(cur).used_by if cur in by_id else []):
            if u not in seen and u not in node_ids:
                seen.add(u)
                stack.append(u)
    return sorted(seen)
