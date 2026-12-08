"""Context packs (D-04, D-05): fixed layer order, most stable first, with per-layer token budgets.

Layers 1-4 contain no timestamps or run ids, so the same blueprint gives byte-identical prefixes across
calls and the harness's prompt cache can reuse them. Layers 1-2 are the same for every role, and the role file
comes after them, so the reviewer and architect (same model) share that prefix too.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .repo import Refused, Repo, read_doc
from .state import Blueprint

# layer budget key per layer number
LAYER_BUDGET = {1: "core", 2: "project", 3: "core", 4: "blueprint", 5: "call"}
LAYER_NAMES = {1: "manual, invariants, ADR index", 2: "project + nav index", 3: "role",
               4: "epic, ADRs, nav nodes, API digest, routes", 5: "this call"}


def estimate_tokens(text: str) -> int:
    """Rough estimate (about 4 characters per token). Good enough for budgets; not billing-accurate."""
    return (len(text) + 3) // 4


@dataclass
class Pack:
    role: str
    parts: list[tuple[int, str, str]] = field(default_factory=list)   # (layer, title, body)

    def add(self, layer: int, title: str, body: str | None) -> None:
        if body and body.strip():
            self.parts.append((layer, title, body.strip()))

    def tokens_by_budget(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for layer, title, body in self.parts:
            key = LAYER_BUDGET[layer]
            out[key] = out.get(key, 0) + estimate_tokens(body) + estimate_tokens(title) + 4
        return out

    def render(self, min_layer: int = 1) -> str:
        """The pack as markdown. `min_layer` leaves out the layers a resumed session already holds."""
        # no role in the header: everything before the role file is the same in every role's pack
        chunks = ["# Daedalus context pack\n\n"
                  "Read all of this before acting. Sections are ordered from most stable to most specific.\n"]
        current = None
        for layer, title, body in sorted((p for p in self.parts if p[0] >= min_layer), key=lambda p: p[0]):
            if layer != current:
                chunks.append(f"\n\n<!-- layer {layer}: {LAYER_NAMES[layer]} -->")
                current = layer
            chunks.append(f"\n\n## {title}\n\n{body}")
        return "".join(chunks) + "\n"


def _read(p: Path) -> str | None:
    return p.read_text(encoding="utf-8") if p.is_file() else None


def _nav_node(repo: Repo, node: str) -> str | None:
    return _read(repo.root / "nav" / "nodes" / f"{node}.md")


def _routes_for(repo: Repo, nodes: list[str], files: list[str]) -> list[tuple[str, str]]:
    out = []
    for p in sorted((repo.root / "nav" / "routes").glob("*.md")):
        text = p.read_text(encoding="utf-8")
        try:
            meta, _ = read_doc(p)
        except Refused:
            meta = {}
        if meta.get("status") == "retired":
            continue
        if any(n in text for n in nodes) or any(Path(f).name in text for f in files):
            out.append((p.stem, text))
    return out


def node_files(repo: Repo, node: str) -> list[str]:
    text = _nav_node(repo, node) or ""
    m = re.search(r"(?m)^\s+files:\s*\[(.*)\]\s*$", text)
    return [x.strip().strip("'\"") for x in m.group(1).split(",") if x.strip()] if m else []


FILES_BUDGET = 8000          # tokens of source files a pack may carry (pack_budgets.files overrides)
FILE_MAX = 4000              # tokens: bigger files are left for the agent to open where it needs to
PATH_RE = re.compile(r"`([^`\s]+\.[A-Za-z0-9]{1,8})`")


def named_files(repo: Repo, bp: Blueprint) -> list[str]:
    """Repo files the blueprint names in backticks, in the order it names them."""
    seen, out = set(), []
    for m in PATH_RE.finditer(bp.text):
        rel = m.group(1).strip().removeprefix("./").replace("\\", "/")
        if rel in seen or rel.startswith(".daedalus/") or ".." in rel:
            continue
        seen.add(rel)
        if (repo.top / rel).is_file():
            out.append(rel)
    return out


def file_blocks(repo: Repo, paths: list[str], why: str) -> list[tuple[str, str]]:
    """The current contents of small files, up to the files budget. Reading them here costs one cached prefix;
    reading them in the session costs a turn each, and each turn re-sends the whole context."""
    budget = int((repo.config.get("pack_budgets") or {}).get("files", FILES_BUDGET))
    used, out, skipped = 0, [], []
    for rel in paths:
        try:
            text = (repo.top / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        t = estimate_tokens(text)
        if t > FILE_MAX or used + t > budget:
            skipped.append(rel)
            continue
        used += t
        out.append((f"{rel} ({why})", f"```\n{text.rstrip()}\n```"))
    if skipped:
        out.append(("files left out of this pack", "Too big for the pack; open them where you need them: "
                    + ", ".join(f"`{x}`" for x in skipped)))
    return out


def build(repo: Repo, role: str, bp: Blueprint | None = None, extra: list[tuple[str, str]] | None = None,
          diff: str | None = None) -> Pack:
    pack = Pack(role)
    pack.add(1, "DAEDALUS.md (operating manual)", _read(repo.root / "DAEDALUS.md"))
    pack.add(1, "invariants.md", _read(repo.root / "invariants.md"))
    pack.add(1, "decisions/INDEX.md", _read(repo.root / "decisions" / "INDEX.md"))
    pack.add(2, "project.md", _read(repo.root / "project.md"))
    pack.add(2, "nav/NAVIGATION.md", _read(repo.root / "nav" / "NAVIGATION.md"))
    pack.add(3, f"roles/{role}.md (your role)", _read(repo.root / "roles" / f"{role}.md"))
    if role in ("worker", "reviewer") and _terse(repo, bp):
        pack.add(3, "output (low risk)", TERSE)

    if bp is not None:
        epic = bp.meta.get("epic")
        if epic and epic != "none":
            ep = next((repo.root / "work").glob(f"{epic}*/epic.md"), None)
            if ep:
                pack.add(4, f"{epic} epic", ep.read_text(encoding="utf-8"))
        from . import links
        for adr in bp.lst("adrs"):          # engine:ADR-001 is read from the linked repo
            try:
                hit = links.find_adr(repo, adr)
            except Refused:
                hit = None
            pack.add(4, f"{adr}", hit.read_text(encoding="utf-8") if hit else f"(missing: {adr})")
        if "visual" in bp.tags:
            pack.add(4, "visual.md (how this project is checked by eye)", _read(repo.root / "visual.md")
                     or "(no .daedalus/visual.md yet: describe how to capture this change in your worklog)")
        from . import links
        if role in ("worker", "reviewer", "architect"):
            for ref in links.linked_refs(bp):
                pack.add(4, f"upstream {ref} (a linked repo's blueprint this one builds on)",
                         links.upstream_block(repo, ref))
                if role == "worker":
                    for title, body in links.upstream_extras(repo, ref):
                        pack.add(4, title, body)
        linked_nodes = [n for n in bp.lst("nav") if ":" in n]
        for n in linked_nodes:
            pack.add(4, f"nav node {n} (a linked repo's; read-only)", links.linked_node(repo, n)
                     or f"(missing node: {n})")
        nodes = [n for n in bp.lst("nav") if ":" not in n]
        for n in nodes:
            pack.add(4, f"nav node {n}", _nav_node(repo, n) or f"(missing node: {n})")
        files = [f for n in nodes for f in node_files(repo, n)]
        if role == "worker" and (repo.config.get("limits") or {}).get("digest", True) is not False:
            from .digest import node_digest
            named = set(named_files(repo, bp))
            for n in nodes:
                pack.add(4, f"nav node {n}: API digest (declarations as they are now)", node_digest(repo, n, named))
        for name, text in _routes_for(repo, nodes, files):
            pack.add(4, f"route {name}", text)

        pack.add(5, f"{bp.id} blueprint", bp.text)
        if role in ("worker", "reviewer"):
            pack.add(5, f"{bp.id} notes (newest last; a later note overrides an earlier one and the blueprint "
                        "where they conflict)", notes_block(bp))
        if role == "worker":
            for title, body in file_blocks(repo, named_files(repo, bp), "as it is now; named by the blueprint"):
                pack.add(5, title, body)
        if role in ("worker", "reviewer"):
            pack.add(5, f"{bp.id} worklog", _read(bp.dir / "worklog.md"))
            pack.add(5, f"{bp.id} nav-delta.yaml", _read(bp.dir / "nav-delta.yaml"))
        rev = bp.latest_review()
        if rev and role == "worker":
            pack.add(5, f"latest review (review-{rev[0]}.md)", rev[2].read_text(encoding="utf-8"))
        if role == "worker":
            errs = latest_verify_errors(bp)
            if errs:
                pack.add(5, "latest failed verify (compacted)", errs)
        if role == "reviewer" and diff is not None:
            pack.add(5, "diff under review", f"```diff\n{diff}\n```" if diff else "(empty diff)")
        intake_refs = bp.lst("intake")
        if intake_refs:
            pack.add(5, "intake items", "\n".join(f"- {r}" for r in intake_refs))
    for title, body in extra or []:
        pack.add(5, title, body)
    return pack


NOTES_MAX = 8               # the most recent notes a pack carries; older ones are summarised by count


def notes_block(bp: Blueprint) -> str | None:
    """Notes logged with `daedalus note` by people, the architect or the reviewer. They are direction given after
    the blueprint was written (Sam's answers, a redirect after a stopped run), so the worker and reviewer must see
    them. Notes the CLI logs about its own runs are left out: they describe runs, not what to do."""
    notes = [e for e in bp.events() if e.get("type") == "note" and e.get("by") != "cli" and e.get("note")]
    if not notes:
        return None
    lines = []
    if len(notes) > NOTES_MAX:
        lines.append(f"({len(notes) - NOTES_MAX} older notes left out)")
    for e in notes[-NOTES_MAX:]:
        lines.append(f"- {e.get('ts', '')} by {e.get('by', 'you')}: {e['note']}")
    return "\n".join(lines)


TERSE = ("This is low-risk work, so keep your words short: worklog entries and review notes in a few bullets, "
         "no restating the blueprint or the diff, no summary at the end of your turn beyond one line. Code and "
         "tests are as thorough as ever; only the prose gets shorter.")


def _terse(repo: Repo, bp: Blueprint | None) -> bool:
    """Short-form output for patch and low-risk work: output tokens cost several times input tokens."""
    if bp is None or (repo.config.get("limits") or {}).get("terse", True) is False:
        return False
    return bp.risk == "low"


def latest_verify_errors(bp: Blueprint) -> str | None:
    fails = [e for e in bp.attempt() if e.get("type") == "verify" and e.get("result") == "fail"]
    if not fails:
        return None
    e = fails[-1]
    summary = e.get("summary_path")
    if summary and Path(summary).is_file():
        return Path(summary).read_text(encoding="utf-8")
    if e.get("note"):
        return (f"# verify {e.get('tier')}: FAIL ({e.get('by', 'you')}, on {e.get('commit')})\n\n"
                f"What they saw: {e['note']}\n\nFix that, keep everything else as it is, and say what you changed "
                f"in the worklog.")
    return json.dumps(e)


def check_budgets(repo: Repo, pack: Pack) -> list[str]:
    budgets = repo.config["pack_budgets"]
    over = []
    for key, used in pack.tokens_by_budget().items():
        cap = int(budgets.get(key, 0) or 0)
        if cap and used > cap:
            over.append(f"{key}: ~{used} tokens, budget {cap}")
    return over


def write(repo: Repo, pack: Pack, name: str, allow_over: bool = False) -> Path:
    over = check_budgets(repo, pack)
    if over and not allow_over:
        raise Refused("context pack over budget (" + "; ".join(over) + "). Split or compact the layer, "
                      "or rerun with --over-budget to send it anyway.")
    out = repo.cache / "packs" / f"{name}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(pack.render(), encoding="utf-8")
    return out


def describe(repo: Repo, pack: Pack) -> str:
    budgets = repo.config["pack_budgets"]
    used = pack.tokens_by_budget()
    lines = [f"{k:<10} ~{used.get(k, 0):>6} / {budgets.get(k, '-')}" for k in ("core", "project", "blueprint", "call")]
    return "\n".join(lines)
