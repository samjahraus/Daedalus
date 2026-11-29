"""Questions agents ask the human, in one plain format every file and agent shares.

A question is a numbered item; its options are lettered sub-items, one of them may be `(recommended)`:

    1. Should Autumn turn leaves at random or by age?
       - A: At random, one leaf at a time (recommended): matches the removed Age Tint
       - B: By age, young leaves last

They live under `## Open questions` (blueprints, intakes, plans) or `## Blocked` (a worker's worklog). Daedalus
shows each as a pick-one wizard with room for your own answer, then writes the answer back into the same
file under `## Decisions` and removes the question, so the file stays the record.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from .repo import strip_comments

Q_RE = re.compile(r"^(\s*)(\d+)\.\s+(.+)$")
OPT_RE = re.compile(r"^\s*[-*]\s+\**([A-Za-z])\**\s*[:.)]\s*(.+)$")
REC_RE = re.compile(r"\s*\((recommended|recommend|rec)\)", re.I)


@dataclass
class Option:
    key: str
    label: str
    recommended: bool = False


@dataclass
class Question:
    number: int
    text: str
    options: list[Option] = field(default_factory=list)
    raw: str = ""                       # the exact lines, for removal

    @property
    def recommended(self) -> Option | None:
        return next((o for o in self.options if o.recommended), None)


def _section_span(text: str, heading: str) -> tuple[int, int] | None:
    """The body of the section titled exactly `heading`. When there are several (a worklog can block more than
    once), the last one: earlier ones are renamed `Blocked (answered ...)` and don't match."""
    found = list(re.finditer(rf"(?m)^##\s+{re.escape(heading)}[ \t]*\r?\n", text))
    if not found:
        return None
    m = found[-1]
    nxt = re.search(r"(?m)^##\s+", text[m.end():])
    return m.end(), (m.end() + nxt.start()) if nxt else len(text)


def parse(text: str, heading: str = "Open questions") -> list[Question]:
    span = _section_span(text, heading)
    if not span:
        return []
    body = strip_comments(text[span[0]:span[1]])
    out: list[Question] = []
    cur: Question | None = None
    lines: list[str] = []
    for line in body.splitlines():
        q = Q_RE.match(line)
        if q and q.group(3).strip() and not OPT_RE.match(line):
            if cur:
                cur.raw = "\n".join(lines)
                out.append(cur)
            cur, lines = Question(int(q.group(2)), q.group(3).strip()), [line]
            continue
        if cur is None:
            continue
        o = OPT_RE.match(line)
        if o:
            label = o.group(2).strip()
            rec = bool(REC_RE.search(label))
            cur.options.append(Option(o.group(1).upper(), REC_RE.sub("", label).strip(), rec))
            lines.append(line)
        elif line.strip() and line.startswith((" ", "\t")):
            if cur.options:
                cur.options[-1].label += " " + line.strip()
            else:
                cur.text += " " + line.strip()
            lines.append(line)
        elif not line.strip():
            lines.append(line)
        else:
            break
    if cur:
        cur.raw = "\n".join(lines).rstrip()
        out.append(cur)
    return out


def blocked_text(text: str) -> str:
    """The prose of a `## Blocked` section (questions excluded), for showing why something stopped."""
    span = _section_span(text, "Blocked")
    if not span:
        return ""
    body = strip_comments(text[span[0]:span[1]])
    keep = []
    for line in body.splitlines():
        if Q_RE.match(line) or OPT_RE.match(line):
            break
        keep.append(line)
    return "\n".join(keep).strip()


def answer(path: Path, q: Question, reply: str, heading: str = "Open questions", by: str = "you") -> None:
    """Write the answer under `## Decisions`, and take the question out of its section."""
    text = path.read_text(encoding="utf-8")
    if q.raw and q.raw in text:
        text = text.replace(q.raw, "", 1)
    span = _section_span(text, heading)
    if span and heading == "Open questions":
        rest = strip_comments(text[span[0]:span[1]])
        if not re.search(r"(?m)^\s*\d+\.\s+\S", rest):
            text = text[:span[0]] + "\nNone.\n\n" + text[span[1]:].lstrip("\n")
    line = f"- {q.text} **{reply.strip()}** ({by}, {date.today().isoformat()})\n"
    dspan = _section_span(text, "Decisions")
    if dspan:
        body = text[dspan[0]:dspan[1]].rstrip("\n")
        text = text[:dspan[0]] + body + ("\n" if body else "") + line + "\n" + text[dspan[1]:].lstrip("\n")
    else:
        target = _section_span(text, heading)
        at = re.search(rf"(?m)^##\s+{re.escape(heading)}\b", text)
        insert = at.start() if at else len(text)
        if target is None and not at:
            text = text.rstrip("\n") + "\n\n"
            insert = len(text)
        text = text[:insert] + "## Decisions\n\n" + line + "\n" + text[insert:]
    path.write_text(re.sub(r"\n{3,}", "\n\n", text), encoding="utf-8")


def resolve_blocked(path: Path) -> None:
    """Mark a worklog's `## Blocked` as answered so the worker's next run doesn't read it as a new block."""
    text = path.read_text(encoding="utf-8")
    text = re.sub(r"(?m)^##\s+Blocked\s*$", f"## Blocked (answered {date.today().isoformat()})", text)
    path.write_text(text, encoding="utf-8")


def reply_for(q: Question, raw: str) -> str | None:
    """Turn what the human typed into an answer: Enter = the recommended option, a letter = that option,
    anything longer = their own words. None when it can't be read (ask again)."""
    s = raw.strip()
    if not s:
        r = q.recommended
        return f"{r.key}: {r.label}" if r else None
    if len(s) == 1 and q.options:
        o = next((o for o in q.options if o.key == s.upper()), None)
        return f"{o.key}: {o.label}" if o else None
    return s


FORMAT_HELP = """Write each question as a numbered item, its options as lettered sub-items, and mark the one you'd pick:

    1. <the decision, in one sentence>
       - A: <option> (recommended): <why, briefly>
       - B: <option>

Ask only what you can't settle from the repo and is expensive to reverse. Two to four options, the human can always answer in their own words."""
