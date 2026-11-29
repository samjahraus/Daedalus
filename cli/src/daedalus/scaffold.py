"""Create epics, blueprints, spikes, intakes and ADRs from the templates."""
from __future__ import annotations

import re
from datetime import date
from pathlib import Path

from .repo import Refused, Repo

KINDS = {"blueprint": "BP", "spike": "BP", "epic": "EP", "intake": "INTAKE", "adr": "ADR"}
WIDTH = {"BP": 3, "EP": 2, "INTAKE": 3, "ADR": 3}
PLACEHOLDER = {"BP": "BP-000", "EP": "EP-00", "INTAKE": "INTAKE-000", "ADR": "ADR-000"}


def next_id(repo: Repo, prefix: str) -> str:
    nums = [0]
    for p in repo.root.rglob(f"{prefix}-*"):
        m = re.match(rf"{prefix}-(\d{{{WIDTH[prefix]},}})", p.name)
        if m:
            nums.append(int(m.group(1)))
    return f"{prefix}-{max(nums) + 1:0{WIDTH[prefix]}d}"


def slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40] or "untitled"


def _sub(body: str, key: str, value: str) -> str:
    return re.sub(rf"(?m)^{key}:[^\r\n]*", lambda m: f"{key}: {value}", body, count=1)


def yaml_text(value: str) -> str:
    """A front-matter scalar that stays a plain string: quoted when YAML would read it as something else
    (a colon-space, a leading backtick or quote, a #, brackets ...)."""
    import json
    v = " ".join(str(value).split())
    if not v or re.search(r":\s|\s#|^[`'\"\[\]{}&*!|>%@,?-]|[`]", v) or v.lower() in ("yes", "no", "true", "false", "null"):
        return json.dumps(v, ensure_ascii=False)
    return v


def create(repo: Repo, kind: str, title: str, slug: str | None = None, epic: str | None = None,
           risk: str | None = None, message: str | None = None) -> Path:
    if kind not in KINDS:
        raise Refused(f"unknown kind '{kind}' (one of {', '.join(KINDS)})")
    prefix = KINDS[kind]
    ident = next_id(repo, prefix)
    slug = slugify(slug or title)
    tmpl_path = repo.root / "templates" / f"{kind}.md"
    if not tmpl_path.is_file():
        raise Refused(f"template {tmpl_path.name} is missing")
    body = tmpl_path.read_text(encoding="utf-8").replace(PLACEHOLDER[prefix], ident)
    title = " ".join(title.replace("`", "").split())
    body = _sub(body, "title", yaml_text(title))
    body = _sub(body, "date", str(date.today()))
    body = body.replace(f"# {ident}: Title", f"# {ident}: {title}")
    body = body.replace(f"# Spike {ident}: Question", f"# Spike {ident}: {title}")

    if prefix == "BP":
        body = re.sub(rf"(?m)^branch: (bp|spike)/{ident}-slug", rf"branch: \1/{ident}-{slug}", body, count=1)
        if epic:
            body = _sub(body, "epic", epic)
        if risk:
            body = _sub(body, "risk", risk)
        parent = repo.root / "work"
        if epic:
            eps = [p for p in parent.glob(f"{epic}*") if p.is_dir()]
            if not eps:
                raise Refused(f"no epic folder {epic}* under work/")
            parent = eps[0]
        out_dir = parent / f"{ident}-{slug}"
        out_dir.mkdir(parents=True)
        out = out_dir / "blueprint.md"
    elif prefix == "EP":
        out_dir = repo.root / "work" / f"{ident}-{slug}"
        out_dir.mkdir(parents=True)
        out = out_dir / "epic.md"
    elif prefix == "INTAKE":
        out = repo.root / "work" / f"{ident}.md"
        if message is not None:
            # the original message goes in verbatim, in its own fence that can't be closed by its content
            fence = "`" * max(3, max((len(m) for m in re.findall(r"`+", message)), default=0) + 1)
            body = re.sub(r"(?ms)(## Original message\s*\n.*?\n)```\s*\n```",
                          lambda m: m.group(1) + f"{fence}\n{message.rstrip()}\n{fence}", body, count=1)
    else:
        out = repo.root / "decisions" / f"{ident}-{slug}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(body, encoding="utf-8")

    if prefix == "BP":
        from .repo import read_doc
        from .state import Blueprint  # local import keeps scaffold importable without state
        meta, text = read_doc(out)
        Blueprint(out.parent, meta, text).log({"type": "transition", "by": "architect", "from": "none", "to": "draft"})
    return out
