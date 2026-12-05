"""The feature flow (`flow: feature`, the default): you design a feature, the architect breaks it into blueprints,
you look them over once and any yes approves the lot. Then each blueprint is built, verified and reviewed in
order; when the reviewer accepts one it's committed locally and the next starts, without waiting on you. When the
whole feature is built you take one look at it (visual work), and pushing stays yours.

`flow: blueprint` keeps the older per-blueprint gates: your check and merge on each one."""
from __future__ import annotations

import re
from pathlib import Path

from . import state
from .repo import Repo, section


def on(repo: Repo) -> bool:
    return str(repo.config.get("flow") or "feature") == "feature"


def epic_dir(repo: Repo, ident: str) -> Path | None:
    return next((p for p in (repo.root / "work").glob(f"{ident.upper()}-*") if p.is_dir()), None)


def unit_of(bp: state.Blueprint) -> str:
    """The feature a blueprint belongs to: its epic (EP-01), or itself when it has none."""
    name = bp.dir.parent.name
    return "-".join(name.split("-")[:2]) if name.startswith("EP-") else bp.id


def members(repo: Repo, unit: str) -> list[state.Blueprint]:
    return [b for b in state.all_blueprints(repo) if unit_of(b) == unit and b.status != "abandoned"]


def title(repo: Repo, unit: str) -> str:
    d = epic_dir(repo, unit) if unit.startswith("EP-") else None
    if d and (d / "epic.md").is_file():
        m = re.search(r"(?m)^title:\s*(.+)$", (d / "epic.md").read_text(encoding="utf-8"))
        if m:
            return m.group(1).strip()
    bps = members(repo, unit)
    return str(bps[0].meta.get("title", "")) if bps else unit


def _committed_by_daedalus(b: state.Blueprint) -> str:
    """When Daedalus committed it on its own (feature flow), '' if you merged it yourself."""
    return next((e.get("ts", "") for e in reversed(b.events()) if e.get("type") == "transition"
                 and e.get("to") == "merged" and e.get("by") == "cli"), "")


def _looked(b: state.Blueprint) -> str:
    return next((e.get("ts", "") for e in reversed(b.events()) if e.get("type") == "looked"
                 and e.get("result") == "pass"), "")


def human_checks(repo: Repo, b: state.Blueprint) -> list[str]:
    """The human tiers a blueprint owes you: `visual` when tagged so, plus any human tier in its verify list
    (a `sandbox` purchase on the deployed site, say). Feature flow commits first and asks these at the end."""
    human = set(repo.config.get("human_tiers") or [])
    tiers = set(b.lst("verify")) | ({"visual"} if "visual" in b.tags else set())
    return sorted(tiers & human)


def awaiting_look(repo: Repo) -> list[str]:
    """Features that are fully built, committed by Daedalus, owe you a human check, and that you haven't
    looked at yet."""
    out = []
    for unit in dict.fromkeys(unit_of(b) for b in state.all_blueprints(repo)):
        bps = members(repo, unit)
        if not bps or any(b.status != "merged" for b in bps) or not any(human_checks(repo, b) for b in bps):
            continue
        if any(_committed_by_daedalus(b) > _looked(b) for b in bps):
            out.append(unit)
    return out


def checklist(repo: Repo, unit: str) -> str:
    """Every human check the feature owes, tier by tier: the project's checklist for the tier (only visual
    falls back to the generic one), then the blueprints' own criteria marked for it, e.g. `(visual)` or
    `(Sam, sandbox tier)`."""
    from . import verify
    bps = members(repo, unit)
    tiers = sorted({t for b in bps for t in human_checks(repo, b)}) or ["visual"]
    profile = (repo.root / "project.md").read_text(encoding="utf-8") if (repo.root / "project.md").is_file() else ""
    parts = []
    for tier in tiers:
        own_list = section(profile, f"{tier.capitalize()} checklist")
        body = verify.checklist(repo, tier) if tier == "visual" else own_list   # a visual list is no guide to a purchase
        mark = re.compile(r"\([^)]*\b" + re.escape(tier) + r"\b[^)]*\)")
        acs = [f"{b.id}: " + l.strip().lstrip("-* ") for b in bps if tier in human_checks(repo, b)
               for l in section(b.text, "Acceptance criteria").splitlines() if mark.search(l)]
        if not acs and tier != "visual":
            acs = [f"{b.id}: see its blueprint" for b in bps if tier in human_checks(repo, b)]
        text = (body + "\n\n" if body else "") + ("This feature's own:\n" + "\n".join(f"- {a}" for a in acs)
                                                  if acs else "")
        parts.append((f"**{tier}**\n\n" if len(tiers) > 1 else "") + text.strip())
    return "\n\n".join(parts)


def record_look(repo: Repo, unit: str, result: str, note: str = "") -> str:
    bps = members(repo, unit)
    for b in bps:
        ev = {"type": "looked", "by": "you", "result": result, "code": repo.code_id()}
        if note:
            ev["note"] = note
        b.log(ev)
    if result == "pass":
        return f"✓ {unit} looked at and good; `push` sends it"
    return (f"✗ {unit} doesn't look right: {note or '(no note)'}. It's committed locally, so the fix is new work: "
            f"a patch or a blueprint for what's wrong")


def summary(repo: Repo, unit: str) -> str:
    """The whole feature on one screen, for a quick look before you say go."""
    bps = members(repo, unit)
    lines = [f"{unit}  {title(repo, unit)}"]
    for b in bps:
        goal = " ".join(section(b.text, "Goal").split())
        first = re.split(r"(?<=[.!?])\s", goal, maxsplit=1)[0] if goal else ""
        errs = state.validate(b) if b.status == "draft" else []
        lines.append(f"\n{b.id}  {b.meta.get('title', '')}  [{b.status}, risk {b.risk}"
                     + (", visual" if "visual" in b.tags else "") + "]")
        if first:
            lines.append(f"  {first[:300]}")
        if b.lst("blocked_by"):
            lines.append(f"  after {', '.join(b.lst('blocked_by'))}")
        if errs:
            lines.append(f"  incomplete: {errs[0]}")
    return "\n".join(lines)


def drafts(repo: Repo, unit: str) -> list[state.Blueprint]:
    return [b for b in members(repo, unit) if b.status == "draft"]
