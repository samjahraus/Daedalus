"""`daedalus setup`: put Daedalus into a project folder, new or existing.

Setup is mechanical and costs no tokens: it copies the core `.daedalus/` in, adds the pointer block to AGENTS.md and
CLAUDE.md, and makes the folder a git repo if it isn't one. `daedalus init` is the next step for a codebase that
already exists: the architect reads the code and drafts project.md and the nav map. An empty project skips init
and fills project.md in as it takes shape.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from .repo import Refused

SOURCE_EXT = {".py", ".c", ".cc", ".cpp", ".h", ".hpp", ".cs", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java",
              ".kt", ".swift", ".usf", ".ush", ".hlsl", ".lua", ".rb", ".php", ".gd"}
SKIP_DIRS = {".git", ".daedalus", "node_modules", ".venv", "venv", "__pycache__", "Binaries", "Intermediate",
             "DerivedDataCache", "Saved", "build", "dist", "target", ".idea", ".vs", ".vscode"}
EXISTING_AT = 5          # this many source files or more: an existing codebase that init should profile


def core_dir(explicit: str | None = None) -> Path:
    """The core to copy: --core, then $DAEDALUS_CORE, then the core/ folder of the Daedalus checkout the CLI was
    installed from (the editable install)."""
    for c in (explicit, os.environ.get("DAEDALUS_CORE"), Path(__file__).resolve().parents[3] / "core" / ".daedalus"):
        if c and (Path(c) / "DAEDALUS.md").is_file():
            return Path(c)
    raise Refused("can't find the Daedalus core (core/.daedalus with DAEDALUS.md). Pass --core <path>, or set "
                  "DAEDALUS_CORE")


def pointer_block(core: Path) -> str:
    """The markdown block from core/POINTER-BLOCK.md that tells any agent the repo uses Daedalus."""
    p = core.parent / "POINTER-BLOCK.md"
    if p.is_file():
        m = re.search(r"```markdown\n(.*?)```", p.read_text(encoding="utf-8"), re.S)
        if m:
            return m.group(1).strip() + "\n"
    return ("## Daedalus\nThis repo uses Daedalus. Before any work, read `.daedalus/DAEDALUS.md` and your role file "
            "in `.daedalus/roles/`.\nNever act on a blueprint whose status isn't one your role handles, and never "
            "edit a `status` field.\n")


def source_files(top: Path, limit: int = 200) -> int:
    n = 0
    for root, dirs, files in os.walk(top):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        n += sum(1 for f in files if Path(f).suffix.lower() in SOURCE_EXT)
        if n >= limit:
            break
    return n


def _git(top: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=top, capture_output=True, text=True, encoding="utf-8", errors="replace")


def plan(target: Path) -> dict:
    """What setup would do here, and whether it's an existing codebase."""
    top = target.resolve()
    if not top.is_dir():
        raise Refused(f"{top} isn't a folder")
    if (top / ".daedalus").exists():
        raise Refused(f"{top} already has .daedalus/. Run `daedalus` there (or `daedalus init` to profile it again)")
    inside = _git(top, "rev-parse", "--show-toplevel")
    git_top = Path(inside.stdout.strip()).resolve() if inside.returncode == 0 and inside.stdout.strip() else None
    if git_top and git_top != top:
        raise Refused(f"{top} is inside the git repo {git_top}; set Daedalus up at the repo root: "
                      f"daedalus setup \"{git_top}\"")
    return {"top": top, "git": git_top is not None, "sources": source_files(top)}


def run(target: Path, core: Path, git_init: bool = True, out=print) -> dict:
    p = plan(target)
    top = p["top"]
    if not p["git"] and git_init:
        r = _git(top, "init", "-q", "-b", "main")
        if r.returncode != 0:
            raise Refused(f"git init failed: {r.stderr.strip()[:200]}")
        out(f"  git: made {top.name} a git repo (branch main); Daedalus uses git for diffs, scope checks and merges")
    shutil.copytree(core, top / ".daedalus", ignore=shutil.ignore_patterns(".cache", "__pycache__"))
    out(f"  copied the Daedalus core into {top.name}/.daedalus/")
    if not (top / ".daedalus" / ".gitignore").is_file():
        (top / ".daedalus" / ".gitignore").write_text(".cache/\n", encoding="utf-8")
    block = pointer_block(core)
    for name in ("AGENTS.md", "CLAUDE.md"):
        f = top / name
        text = f.read_text(encoding="utf-8") if f.is_file() else ""
        if "## Daedalus" in text:
            out(f"  {name}: already points at Daedalus")
            continue
        f.write_text((text.rstrip("\n") + "\n\n" if text.strip() else "") + block, encoding="utf-8")
        out(f"  {name}: {'added' if text else 'created with'} the Daedalus pointer block")
    existing = p["sources"] >= EXISTING_AT
    if not existing:
        pm = top / ".daedalus" / "project.md"
        t = pm.read_text(encoding="utf-8")
        t = re.sub(r"(?m)^name:\s*$", f"name: {top.name}", t, count=1)
        t = t.replace("Empty until `/init`. The architect inspects the repo and drafts every section below; the human "
                      "confirms it once.",
                      "A new project: fill this in as it takes shape (at least the build and verify commands before "
                      "the first blueprint runs), then set confirmed: true. Run `daedalus init` later, once there is "
                      "code, to have the architect profile it.")
        pm.write_text(t, encoding="utf-8")
    return {**p, "existing": existing}
