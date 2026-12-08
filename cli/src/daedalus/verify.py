"""Verify tiers (D-09) with compacted error output (D-08)."""
from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import harness, state
from .repo import Refused, Repo, section

# ---------- parsers ----------

PARSERS: dict[str, list[re.Pattern]] = {
    "msvc": [re.compile(r"^\s*(?P<file>(?:[A-Za-z]:)?[^:()\r\n]+?)\((?P<line>\d+)(?:,\d+)?\)\s*:\s*"
                        r"(?P<sev>fatal error|error|warning)\s+(?P<code>[A-Z]+\d+)\s*:\s*(?P<msg>.+)$"),
             re.compile(r"(?P<sev>fatal error|error|warning)\s+(?P<code>LNK\d+)\s*:\s*(?P<msg>.+)$"),
             # the compiler's own lines, no file: "c1xx: fatal error C1076: compiler limit: internal heap limit reached"
             re.compile(r"^\s*(?:c1xx|c1|c2|cl)\s*:\s*(?P<sev>fatal error|error|warning)\s+(?P<code>C\d{4})\s*:\s*(?P<msg>.+)$")],
    "ubt": [re.compile(r"^(?:\[[^\]]*\]\s*)?(?P<sev>ERROR|Error):\s*(?P<msg>.+)$")],
    "shader": [re.compile(r"(?P<file>[^\s\"']+\.(?:usf|ush))\((?P<line>\d+)(?:,\d+)?\)\s*:?\s*"
                          r"(?P<sev>error|warning)[^:]*:\s*(?P<msg>.+)$"),
               re.compile(r"(?P<sev>)(?P<msg>Shader parameter .+ could not be bound.*)$"),
               re.compile(r"(?P<sev>)(?P<msg>Failed to compile global shader.*)$")],
    "gcc": [re.compile(r"^(?P<file>[^:\s][^:\r\n]*):(?P<line>\d+):(?:\d+:)?\s*(?P<sev>error|warning):\s*(?P<msg>.+)$")],
    "python": [re.compile(r"^(?P<sev>)(?P<msg>(?:[A-Za-z_][\w.]*Error|AssertionError|FAILED) .+)$")],
}


@dataclass(frozen=True)
class Finding:
    severity: str     # error | warning
    file: str
    line: str
    msg: str

    def render(self) -> str:
        where = f"{self.file}:{self.line}: " if self.file else ""
        return f"{where}{self.msg}"


def parse(text: str, parsers: list[str]) -> list[Finding]:
    found: dict[tuple, Finding] = {}
    for raw in text.splitlines():
        line = raw.rstrip()
        for name in parsers:
            for pat in PARSERS.get(name, []):
                m = pat.search(line)
                if not m:
                    continue
                g = m.groupdict()
                sev = (g.get("sev") or "error").lower()
                sev = "warning" if "warning" in sev else "error"
                code = g.get("code")
                msg = (f"{code}: " if code else "") + (g.get("msg") or "").strip()
                f = Finding(sev, (g.get("file") or "").strip(), g.get("line") or "", msg[:400])
                found.setdefault((f.severity, f.file, f.line, f.msg), f)
                break
            else:
                continue
            break
    return list(found.values())


# ---------- running ----------

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
MAX_CAPTURES = 4      # each image costs the reviewer roughly 1.5k tokens

@dataclass
class TierResult:
    tier: str
    passed: bool
    exit_codes: list[int] = field(default_factory=list)
    errors: list[Finding] = field(default_factory=list)
    warnings: list[Finding] = field(default_factory=list)
    log: Path | None = None
    summary: Path | None = None
    seconds: float = 0.0
    captures: list[str] = field(default_factory=list)


def _run_streaming(cmd: str, cwd: Path, log: Path, on_line=None, env: dict | None = None) -> tuple[int, str]:
    out_lines: list[str] = []
    with log.open("a", encoding="utf-8", errors="replace") as fh:
        fh.write(f"\n$ {cmd}\n")
        proc = subprocess.Popen(cmd, cwd=cwd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace",
                                env=harness.project_env(env))
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                fh.write(line)
                out_lines.append(line)
                if on_line:
                    on_line(line)
            code = proc.wait()
        except KeyboardInterrupt:
            proc.terminate()
            proc.wait()
            raise
    return code, "".join(out_lines)


def run_tier(repo: Repo, tier: str, bp_id: str | None = None, show: bool = True) -> TierResult:
    from . import ui
    steps = repo.tier_steps(tier)
    cmds = [c for _, c in steps]
    parsers = repo.project_commands().get("error_parsers") or list(PARSERS)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    logs = repo.cache / "logs"
    logs.mkdir(exist_ok=True)
    base = f"{bp_id or 'repo'}-{tier}-{stamp}"
    log = logs / f"{base}.log"
    res = TierResult(tier, False, log=log)
    start = time.time()
    # every tier's commands learn where to put images (DAEDALUS_CAPTURE_DIR) and for which blueprint; the
    # capture tier is the one that writes them (see .daedalus/visual.md)
    cap_dir = repo.cache / "captures" / base
    cap_dir.mkdir(parents=True, exist_ok=True)
    env = {"DAEDALUS_CAPTURE_DIR": str(cap_dir), "DAEDALUS_BP": bp_id or ""}
    view = ui.VerifyView(tier, steps) if show else None
    with (view if view else _Null()):
        for i, cmd in enumerate(cmds):
            seen: set = set()

            def on_line(line: str, i=i, seen=seen):
                if view:
                    new = [f for f in parse(line, parsers) if (f.severity, f.file, f.line, f.msg) not in seen]
                    seen.update((f.severity, f.file, f.line, f.msg) for f in new)
                    view.line(i, line, new)

            if view:
                view.start(i)
            code, out = _run_streaming(cmd, repo.top, log, on_line, env)
            if view:
                view.end(i, code)
            res.exit_codes.append(code)
            found = parse(out, parsers)
            res.errors += [f for f in found if f.severity == "error"]
            res.warnings += [f for f in found if f.severity == "warning"]
            if code != 0:
                break   # later commands in a tier assume the earlier ones passed
    res.seconds = time.time() - start
    imgs = sorted((p for p in cap_dir.rglob("*") if p.suffix.lower() in IMAGE_EXT), key=lambda p: p.stat().st_mtime)
    limit = int(((repo.config.get("visual") or {}).get("max_captures")) or MAX_CAPTURES)
    res.captures = [str(p) for p in imgs[-limit:]]
    if not any(cap_dir.iterdir()):
        cap_dir.rmdir()
    warn_fail = tier in (repo.config.get("warnings_fail") or [])
    res.passed = (all(c == 0 for c in res.exit_codes) and len(res.exit_codes) == len(cmds)
                  and not res.errors and not (warn_fail and res.warnings))

    lines = [f"# verify {tier}: {'PASS' if res.passed else 'FAIL'}", "",
             f"exit codes: {res.exit_codes} (of {len(cmds)} commands); {len(res.errors)} errors, "
             f"{len(res.warnings)} warnings{' (warnings fail this tier)' if warn_fail else ''}; {res.seconds:.0f}s",
             f"raw log: {log}", ""]
    if res.errors:
        lines += ["## Errors", *[f"- {f.render()}" for f in res.errors[:30]]]
        if len(res.errors) > 30:
            lines.append(f"- ... and {len(res.errors) - 30} more in the raw log")
    if res.warnings and (warn_fail or not res.passed):
        lines += ["", "## Warnings", *[f"- {f.render()}" for f in res.warnings[:15]]]
    if not res.errors and any(c != 0 for c in res.exit_codes):
        tail = "\n".join(out.strip().splitlines()[-15:])
        lines += ["", "## No error lines matched; last output", "```", tail, "```"]
    if res.captures:
        lines += ["", "## Captures", *[f"- {c}" for c in res.captures]]
    elif tier == "capture":
        lines += ["", "## Captures", "- none written: the capture commands must save images in DAEDALUS_CAPTURE_DIR"]
        res.passed = False
    res.summary = logs / f"{base}.summary.md"
    res.summary.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return res


def _rel(repo: Repo, p: Path | None) -> str:
    try:
        return p.resolve().relative_to(repo.top.resolve()).as_posix() if p else ""
    except ValueError:
        return str(p)


class _Null:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def checklist(repo: Repo, tier: str) -> str:
    text = (repo.root / "project.md").read_text(encoding="utf-8") if (repo.root / "project.md").is_file() else ""
    for heading in (f"{tier.capitalize()} checklist", "Visual checklist", "Checklist"):
        body = section(text, heading)
        if body:
            return body
    return "(no checklist section in project.md)"


def verify_blueprint(repo: Repo, bp_id: str, tiers: list[str], ask=input, out=print) -> bool:
    """Run tiers for a blueprint and record each. Human tiers ask instead of running. Returns all-passed."""
    bp = state.get(repo, bp_id)
    after_accept = set(repo.config["human_tiers"]) | set(repo.config.get("final_tiers") or [])
    human_only = all(t in after_accept for t in tiers)
    if bp.status not in ("in_progress", "implemented") and not (human_only and bp.status == "accepted"):
        raise Refused(f"verify runs while in_progress or implemented (your human check also once accepted); "
                      f"{bp.id} is '{bp.status}'")
    commit = repo.code_id()
    all_ok = True
    for tier in tiers:
        if tier in repo.config["human_tiers"]:
            if out is print:
                from rich.markdown import Markdown
                from rich.panel import Panel
                from . import ui
                ui.console.print(Panel(Markdown(checklist(repo, tier)), title=f"{tier} is yours",
                                       subtitle=f"code under test {commit}", title_align="left",
                                       subtitle_align="right", border_style="yellow", padding=(0, 1)))
            else:
                out(f"\n{tier} is yours. Code under test: {commit}\n")
                out(checklist(repo, tier))
            ans = ""
            while ans not in ("p", "f", "s"):
                ans = (ask(f"\n{tier} result? [p]ass / [f]ail / [s]kip: ") or "").strip().lower()[:1]
            if ans == "s":
                out(f"  {tier}: skipped, nothing recorded")
                all_ok = False
                continue
            note = (ask("  note (optional): ") or "").strip()
            result = "pass" if ans == "p" else "fail"
            msgs = state.record_verify(repo, bp.id, tier, result, commit, "you", note=note or None)
            out(f"  {tier}: {result}" + "".join(f"\n  {m}" for m in msgs))
            all_ok &= result == "pass"
            if result == "fail":
                break
            continue

        res = run_tier(repo, tier, bp.id)
        result = "pass" if res.passed else "fail"
        suspect = None if res.passed else outside_files(repo, bp, res)
        # the summary path lets the worker's next pack include the compacted errors
        msgs = state.record_verify(repo, bp.id, tier, result, commit, "cli",
                                   errors=len(res.errors), warnings=len(res.warnings), log=str(res.log),
                                   summary=str(res.summary) if res.summary else None,
                                   captures=res.captures or None, suspect=suspect)
        out(f"  verify {tier}: {result.upper()}  ({len(res.errors)} errors, {len(res.warnings)} warnings, "
            f"{res.seconds:.0f}s)  summary: {_rel(repo, res.summary)}")
        for f in res.errors[:5]:
            out(f"    {f.render()}")
        for m in msgs:
            out(f"  {m}")
        all_ok &= res.passed
        if not res.passed:
            break
    if all_ok:
        advance_after_fix(repo, bp.id, commit, out)
    return all_ok


def advance_after_fix(repo: Repo, bp_id: str, code: str, out=print) -> None:
    """A blueprint a failed verify sent back to in_progress, fixed by someone other than its worker: once every
    check review needs has passed on this code, it is implemented again (no worker run needed)."""
    bp = state.get(repo, bp_id)
    if bp.status != "in_progress":
        return
    last = next((e for e in reversed(bp.events()) if e.get("type") == "transition" and e.get("to") == "in_progress"),
                None)
    if (not last or last.get("from") not in ("implemented", "accepted")
            or not str(last.get("note", "")).startswith("verify")):
        return
    if state.pending_tiers(repo, bp, code, "review"):
        return
    try:
        state.transition(repo, bp.id, "implemented", "cli", "verify passed after the fix")
        out(f"  {bp.id}: every check passed on this code; implemented again, review is next")
    except Refused as e:
        out(f"  {bp.id}: the checks pass, but it stays in_progress ({e})")


# where a failure points: rustc's "--> file:line", a panic's "panicked at file:line", and any parser's file
_POINTERS = [re.compile(r"-->\s+(?P<file>(?:[A-Za-z]:)?[^\s:]+):\d+"),
             re.compile(r"panicked at (?P<file>(?:[A-Za-z]:)?[^\s:]+):\d+")]


def failure_files(res: TierResult) -> list[str]:
    files = {f.file for f in res.errors if f.file}
    if res.log and res.log.is_file():
        text = res.log.read_text(encoding="utf-8", errors="replace")
        for pat in _POINTERS:
            files |= {m.group("file") for m in pat.finditer(text)}
    return sorted(files)


def outside_files(repo: Repo, bp: state.Blueprint, res: TierResult) -> list[str] | None:
    """The files a failure points at, when every one is outside what the blueprint changed and every node that
    depends on what it changed: likely the environment (a stale build, another crate), not the worker. None when
    any is inside, or when the failure names no file (then it's the worker's, as before)."""
    from . import checks, nav
    pointed = failure_files(res)
    if not pointed:
        return None
    top = repo.top.resolve()
    mine = set(checks.own_files(repo, bp, checks.diff_base(repo, bp))[0])
    nodes = nav.load_nodes(repo)
    touched = {o.id for o in (nav.owner(nodes, f) for f in mine) if o} | {n for n in bp.lst("nav") if ":" not in n}
    reach = touched | set(nav.impact(repo, sorted(touched)))
    for raw in pointed:
        f = raw.replace("\\", "/")
        p = Path(raw)
        if p.is_absolute():
            try:
                f = p.resolve().relative_to(top).as_posix()
            except ValueError:
                continue                  # outside this repo (a linked repo, a toolchain): not this worker's
        if f.startswith("target/") or "/target/" in f:
            continue
        if f in mine:
            return None
        o = nav.owner(nodes, f)
        if o and o.id in reach:
            return None                   # downstream of the change: it may well have caused it
    return pointed
