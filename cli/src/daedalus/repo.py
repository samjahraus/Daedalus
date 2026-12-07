"""Repo access: the .daedalus root, config, documents with frontmatter, the project profile, git."""
from __future__ import annotations

import hashlib
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import yaml


class Refused(Exception):
    """An action the rules don't allow. The message says why and what would make it legal."""


DEFAULT_CONFIG = {
    "roles": {
        "architect": {"cli": "claude", "model": "opus", "effort": "high"},
        "worker": {"cli": "codex"},
        "reviewer": {"cli": "claude", "model": "opus", "effort": "high"},
        "gardener": {"cli": "claude", "model": "haiku", "effort": "low"},
        "intake": {"cli": "claude", "model": "sonnet", "effort": "medium"},
    },
    "limits": {"max_review_cycles": 3, "max_verify_retries": 5, "parallel_workers": 1, "max_resumes": 2,
               "max_steps": {"worker": 60, "reviewer": 25, "architect": 30}},
    "verify_gates": {"low": ["fast", "full"], "med": ["fast", "full"], "high": ["fast", "full", "visual"]},
    "flow": "feature",              # feature: one look before and after a feature; blueprint: gates on each one
    "human_tiers": ["visual"],
    "final_tiers": ["package"],     # slow machine tiers: run once after the reviewer accepts, not every round
    "on_demand_tiers": [],          # never per blueprint: run on the whole project when you ask (before a release)
    "warnings_fail": [],
    "pack_budgets": {"core": 6000, "project": 4000, "blueprint": 20000, "call": 40000, "files": 8000},
    "base_branch": "main",
    "links": {},                    # linked repos: alias -> {path, url} (proposals/cross-repo-blueprints.md)
    "nav": {"cover": ["**/*.cpp", "**/*.h", "**/*.cs", "**/*.usf", "**/*.ush", "**/*.py", "**/*.ts",
                      "**/*.js", "**/*.rs", "**/*.go", "*.uplugin", "scripts/*.ps1"],
            "ignore": [".daedalus/**", "Intermediate/**", "Binaries/**", "Saved/**", "DerivedDataCache/**",
                       "node_modules/**", ".venv/**", "shared/**", "build/**", "dist/**"]},
}


def deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


# ---------- documents ----------

FM_RE = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n?", re.S)


def read_doc(path: Path) -> tuple[dict, str]:
    """Return (frontmatter, full text). Missing frontmatter is an error for documents that need it."""
    text = path.read_text(encoding="utf-8")
    m = FM_RE.match(text)
    if not m:
        raise Refused(f"{path.name}: no frontmatter")
    try:
        meta = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError as e:
        raise Refused(f"{path.name}: frontmatter isn't valid YAML ({e.__class__.__name__})") from e
    return meta, text


def set_field(path: Path, key: str, value: str) -> None:
    """Rewrite one top-level frontmatter scalar in place, leaving everything else byte-identical."""
    text = path.read_text(encoding="utf-8")
    m = FM_RE.match(text)
    if not m:
        raise Refused(f"{path.name}: no frontmatter")
    fm, n = re.subn(rf"(?m)^{re.escape(key)}:[^\r\n]*", f"{key}: {value}", m.group(1), count=1)
    if n != 1:
        raise Refused(f"{path.name}: no '{key}' field")
    path.write_text(text[:m.start(1)] + fm + text[m.end(1):], encoding="utf-8")


def section(text: str, heading: str) -> str:
    m = re.search(rf"(?ms)^## {re.escape(heading)}\s*\n(.*?)(?=^## |\Z)", text)
    return m.group(1).strip() if m else ""


def strip_comments(text: str) -> str:
    """Drop <!-- ... --> blocks: templates keep examples there that must not count as content."""
    return re.sub(r"(?s)<!--.*?-->", "", text)


def has_list_items(body: str) -> bool:
    return bool(re.search(r"(?m)^\s*(\d+\.|-)\s+\S", body))


# ---------- repo ----------

@dataclass
class Repo:
    root: Path            # the .daedalus folder
    config: dict = field(default_factory=dict)

    @property
    def top(self) -> Path:
        return self.root.parent

    @property
    def cache(self) -> Path:
        p = self.root / ".cache"
        p.mkdir(exist_ok=True)
        gi = self.root / ".gitignore"
        if not gi.exists():
            gi.write_text(".cache/\n", encoding="utf-8")
        return p

    @classmethod
    def find(cls, start: Path | None = None) -> "Repo":
        here = (start or Path.cwd()).resolve()
        for p in [here, *here.parents]:
            if (p / ".daedalus" / "DAEDALUS.md").is_file():
                return cls.load(p / ".daedalus")
            if p.name == ".daedalus" and (p / "DAEDALUS.md").is_file():
                return cls.load(p)
        raise Refused("no .daedalus/ here or in any parent folder. Copy the core into the repo root first.")

    @classmethod
    def load(cls, root: Path) -> "Repo":
        cfg_path = root / "config.yaml"
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
        return cls(root=root, config=deep_merge(DEFAULT_CONFIG, raw or {}))

    # ----- limits and settings -----
    def limit(self, key: str) -> int:
        return int(self.config["limits"][key])

    def role(self, name: str) -> dict:
        return dict(self.config["roles"].get(name) or {})

    # ----- project profile -----
    def project_commands(self) -> dict:
        """The ```yaml block under '## Commands' in project.md."""
        path = self.root / "project.md"
        if not path.is_file():
            return {}
        body = section(path.read_text(encoding="utf-8"), "Commands")
        m = re.search(r"```ya?ml\s*\n(.*?)```", body, re.S)
        if not m:
            return {}
        try:
            return yaml.safe_load(m.group(1)) or {}
        except yaml.YAMLError as e:
            mark = getattr(e, "problem_mark", None)
            where = f" at line {mark.line + 1} of the block" if mark else ""
            raise Refused(f"project.md: the Commands yaml block doesn't parse{where} "
                          f"({getattr(e, 'problem', None) or e.__class__.__name__}). A command containing ': ' "
                          f"needs quoting, or write it as a folded block (>-).") from e

    def tier_commands(self, tier: str) -> list[str]:
        """Expand a verify tier into shell commands. '<name>' refers to another tier or a top-level key."""
        return [cmd for _, cmd in self.tier_steps(tier)]

    def tier_steps(self, tier: str) -> list[tuple[str, str]]:
        """(name, command) per step of a tier. A step's name is the key that defined it (build, drift, ...)."""
        cmds = self.project_commands()
        verify = cmds.get("verify") or {}

        def expand(item, seen: frozenset, name: str) -> list[tuple[str, str]]:
            if item is None:
                return []
            if isinstance(item, list):
                return [c for x in item for c in expand(x, seen, name)]
            s = str(item).strip()
            ref = re.fullmatch(r"<([\w-]+)>", s)
            if ref:
                ref_name = ref.group(1)
                if ref_name in seen:
                    # `capture: [<capture>]`: a tier may name a command of the same name; only a tier that
                    # leads back to itself through tiers is a loop
                    if ref_name in cmds and ref_name != "verify" and not isinstance(cmds[ref_name], (list, dict)):
                        return [(ref_name, str(cmds[ref_name]).strip())]
                    raise Refused(f"project.md: verify reference <{ref_name}> loops")
                target = verify.get(ref_name, cmds.get(ref_name))
                if target is None:
                    raise Refused(f"project.md: <{ref_name}> isn't a verify tier or command")
                return expand(target, seen | {ref_name}, ref_name)
            if name == tier:   # a literal command written straight into the tier: name it by its program
                prog = re.split(r"[\s\"']+", s.strip("\"'"), maxsplit=1)[0]
                name = re.split(r"[\\/]", prog)[-1] or s[:20]
            return [(name, s)]

        if tier not in verify:
            raise Refused(f"project.md has no verify tier '{tier}' (has: {', '.join(verify) or 'none'})")
        return expand(verify[tier], frozenset({tier}), tier)

    # ----- git -----
    def git(self, *args: str, check: bool = True) -> str:
        r = subprocess.run(["git", *args], cwd=self.top, capture_output=True, text=True, encoding="utf-8",
                           errors="replace")
        if check and r.returncode != 0:
            raise Refused(f"git {' '.join(args)} failed: {r.stderr.strip()[:300]}")
        return r.stdout.strip()

    def is_git(self) -> bool:
        return self.git("rev-parse", "--is-inside-work-tree", check=False) == "true"

    def code_id(self) -> str:
        """Identity of the code under test: HEAD, plus a hash of uncommitted changes outside .daedalus/.

        Recording events writes into .daedalus/, so excluding it keeps the id stable across verify tiers.
        """
        if not self.is_git():
            return "nogit"
        head = self.git("rev-parse", "--short=7", "HEAD", check=False) or "nohead"
        # bytecode caches come and go as scripts run; they're never the code under test
        junk = (":(exclude,glob)**/__pycache__/**", ":(exclude,glob)**/*.pyc")
        diff = self.git("diff", "HEAD", "--binary", "--", ".", ":(exclude).daedalus", *junk, check=False)
        untracked = self.git("ls-files", "--others", "--exclude-standard", "--", ".", ":(exclude).daedalus", *junk,
                             check=False)
        if not diff and not untracked:
            return head
        h = hashlib.sha1()
        h.update(diff.encode("utf-8", "replace"))
        for rel in sorted(untracked.splitlines()):
            p = self.top / rel
            h.update(rel.encode())
            if p.is_file():
                h.update(p.read_bytes())
        return f"{head}+{h.hexdigest()[:7]}"

    def changed_files(self, base: str | None) -> list[str]:
        """Files changed against base (committed and uncommitted), plus untracked files; .daedalus excluded."""
        if not self.is_git():
            return []
        out = set()
        if base:
            out |= set(self.git("diff", "--name-only", base, "--", ".", ":(exclude).daedalus",
                                check=False).splitlines())
        out |= set(self.git("diff", "--name-only", "HEAD", "--", ".", ":(exclude).daedalus",
                            check=False).splitlines())
        out |= set(self.git("ls-files", "--others", "--exclude-standard", "--", ".", ":(exclude).daedalus",
                            check=False).splitlines())
        return sorted(x for x in out if x)

    def file_stamps(self, files: list[str]) -> dict[str, str]:
        """A short content fingerprint per file ("-" when it's gone), to tell later whether it changed."""
        import hashlib
        out = {}
        for f in files:
            p = self.top / f
            out[f] = hashlib.sha1(p.read_bytes()).hexdigest()[:16] if p.is_file() else "-"
        return out

    def diff_text(self, base: str | None, limit_chars: int) -> str:
        if not self.is_git():
            return ""
        args = ["diff", base or "HEAD", "--", ".", ":(exclude).daedalus"]
        text = self.git(*args, check=False)
        if len(text) > limit_chars:
            text = text[:limit_chars] + f"\n\n[diff truncated at {limit_chars} chars; run git {' '.join(args)}]"
        return text
