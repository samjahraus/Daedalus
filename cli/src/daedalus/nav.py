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


# JavaScript / TypeScript: `import x from "m"`, `import "m"`, `export {x} from "m"`, `import("m")`,
# `require("m")`. Bare package names are dropped at resolution, so only repo files become edges.
JS_EXT = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
_JS_IMPORT = re.compile(r'''(?:\bfrom|\bimport|\brequire)\s*\(?\s*["']([^"'\n]+)["']''')


def _strip_jsonc(text: str) -> str:
    """tsconfig is JSON with comments and trailing commas; drop both (strings kept intact)."""
    text = re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', lambda m: m.group(1) or "", text, flags=re.S)
    return re.sub(r",(\s*[}\]])", r"\1", text)


def _js_aliases(top: Path) -> list[tuple[str, list[str]]]:
    """`compilerOptions.paths` from tsconfig.json or jsconfig.json, as (prefix, [target prefixes]) relative
    to the repo top. Only `x/*` -> `y/*` and exact entries; longest prefix first, as TypeScript matches."""
    import json
    for name in ("tsconfig.json", "jsconfig.json"):
        p = top / name
        if not p.is_file():
            continue
        try:
            opts = json.loads(_strip_jsonc(p.read_text(encoding="utf-8"))).get("compilerOptions") or {}
        except (ValueError, OSError):
            return []
        base = (opts.get("baseUrl") or ".").replace("\\", "/")
        out = []
        for key, targets in (opts.get("paths") or {}).items():
            wild = key.endswith("*")
            tgts = [_norm(f"{base}/{t[:-1] if t.endswith('*') else t}") + ("/" if wild and t.endswith("/*") else "")
                    for t in targets if isinstance(t, str)]
            out.append((key[:-1] if wild else key, wild, tgts))
        return sorted(out, key=lambda a: -len(a[0]))
    return []


def _norm(path: str) -> str:
    parts: list[str] = []
    for part in path.replace("\\", "/").split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return "/".join(parts)


def _resolve_js(spec: str, importer: str, aliases, known: set[str]) -> str | None:
    """The repo file an import specifier names, or None for a package or anything not in the repo."""
    if spec.startswith("."):
        bases = [_norm(f"{Path(importer).parent.as_posix()}/{spec}")]
    else:
        bases = []
        for pre, wild, tgts in aliases:
            if (wild and spec.startswith(pre)) or spec == pre:
                bases = [_norm(t + spec[len(pre):]) for t in tgts]
                break
    for base in bases:
        # `./x.js` written for a `x.ts` source is TypeScript's ESM convention: try the stem too
        stem = base[: -len(Path(base).suffix)] if Path(base).suffix in JS_EXT else None
        for cand in [base, *(base + e for e in JS_EXT), *(f"{base}/index{e}" for e in JS_EXT),
                     *((stem + e for e in JS_EXT) if stem else ())]:
            if cand in known:
                return cand
    return None


def _cargo_deps(manifest: str) -> list[str]:
    """Crate names under [dependencies] and [build-dependencies] (dev-dependencies are tests, not edges)."""
    names, on = [], False
    for line in manifest.splitlines():
        s = line.strip()
        if s.startswith("["):
            on = s in ("[dependencies]", "[build-dependencies]")
            continue
        m = re.match(r"([A-Za-z0-9_-]+)\s*(?:\.workspace\s*)?=", s) if on else None
        if m:
            names.append(m.group(1))
    return names


def compute_edges(repo: Repo, nodes: list[Node]) -> dict[str, set[str]]:
    files = repo_files(repo)
    owned = {f: o.id for f in files if (o := owner(nodes, f))}
    by_tail: dict[str, list[str]] = {}
    for f in owned:
        by_tail.setdefault(Path(f).name.lower(), []).append(f)
    deps: dict[str, set[str]] = {n.id: set() for n in nodes}
    aliases = None
    # Rust: a crate's Cargo.toml names the crates it depends on; each maps to the node owning that crate's manifest
    crates = {Path(f).parent.name: owned[f] for f in owned if Path(f).name == "Cargo.toml" and "/" in f}
    for f, node_id in owned.items():
        if Path(f).name != "Cargo.toml" or "/" not in f:
            continue
        try:
            manifest = (repo.top / f).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for name in _cargo_deps(manifest):
            target = crates.get(name)
            if target and target != node_id:
                deps[node_id].add(target)
    for f, node_id in owned.items():
        suffix = Path(f).suffix.lower()
        if suffix not in CODE_EXT and suffix not in JS_EXT:
            continue
        try:
            text = (repo.top / f).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if suffix in JS_EXT:
            if aliases is None:
                aliases = _js_aliases(repo.top)
            for spec in _JS_IMPORT.findall(text):
                target_file = _resolve_js(spec, f, aliases, owned.keys())
                if target_file and owned[target_file] != node_id:
                    deps[node_id].add(owned[target_file])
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
