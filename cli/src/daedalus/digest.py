"""Per-node API digest: one line per public declaration in a nav node's files.

A worker that knows the names and signatures it can call doesn't spend turns opening files to find them, and
each of those turns re-sends the whole context. The digest is built from the files as they are (regex, no
agent call), so it is byte-identical until a file changes and stays in the cached prefix.
"""
from __future__ import annotations

import re

from . import nav
from .repo import Repo

DIGEST_BUDGET = 1200      # tokens per node (pack_budgets.digest overrides)
LINE_MAX = 200

_PY = re.compile(r"^( {0,4})(?:async\s+)?(def|class)\s+([A-Za-z]\w*)[^\n]*")
_CPP_TYPE = re.compile(r"^\s{0,4}(?:template\s*<[^>]*>\s*)?(?:class|struct|enum(?:\s+class)?|namespace)\s+"
                       r"(?:\w+_API\s+)?[A-Za-z_]\w*")
_CPP_FN = re.compile(r"^\s{0,8}(?:(?:static|virtual|inline|explicit|constexpr|FORCEINLINE|friend)\s+)*"
                     r"[A-Za-z_][\w:<>,\s\*&]*?[\s\*&]~?[A-Za-z_]\w*\s*\([^;{}]*\)\s*(?:const\s*)?"
                     r"(?:noexcept\s*)?(?:override\s*|final\s*)*(?:=\s*(?:0|default|delete)\s*)?(?:;|\{.*|$)")
_CPP_START = re.compile(r"^\s{0,8}[A-Za-z_][\w:<>,\s\*&]*?[\s\*&]~?[A-Za-z_]\w*\s*\(")
_CPP_SKIP = re.compile(r"^\s*(?:return|if|else|for|while|switch|case|delete|new|using|typedef|#)\b")
_HLSL_FN = re.compile(r"^[A-Za-z_][\w<>,\s]*\s+[A-Za-z_]\w*\s*\([^;{}]*\)\s*(?::\s*\w+)?\s*$")
_JS = re.compile(r"^export\s+(?:default\s+)?(?:async\s+)?(?:function\*?|class|const|let|interface|type|enum)\s+\w+[^\n]*")
_CS = re.compile(r"^\s{0,8}(?:public|internal|protected)\s+[^=;{]*?(?:class|struct|interface|enum|record|\([^)]*\))")
_RS = re.compile(r"^\s{0,4}pub(?:\([^)]*\))?\s+(?:async\s+)?(?:fn|struct|enum|trait|type|const)\s+\w+[^{;]*")
_GO = re.compile(r"^(?:func|type)\s+[^\n{]*")

EXT = {".py": "py", ".h": "cpp", ".hh": "cpp", ".hpp": "cpp", ".inl": "cpp", ".usf": "hlsl", ".ush": "hlsl",
       ".hlsl": "hlsl", ".ts": "js", ".tsx": "js", ".js": "js", ".mjs": "js", ".jsx": "js", ".cs": "cs",
       ".rs": "rs", ".go": "go"}


def _clip(s: str) -> str:
    s = re.sub(r"\s+", " ", s.strip()).rstrip("{:").rstrip()
    s = s.replace("( ", "(").replace(" )", ")")
    return s if len(s) <= LINE_MAX else s[:LINE_MAX - 3] + "..."


def declarations(path: str, text: str) -> list[str]:
    """Public declarations in one file, in file order."""
    kind = EXT.get("." + path.rsplit(".", 1)[-1].lower()) if "." in path else None
    out: list[str] = []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if kind == "py":
            m = _PY.match(line)
            if m and not m.group(3).startswith("_"):
                sig = line
                j = i
                while sig.count("(") > sig.count(")") and j + 1 < len(lines) and j - i < 8:
                    j += 1
                    sig += " " + lines[j].strip()
                out.append(("  " if m.group(1) else "") + _clip(sig))
        elif kind == "cpp":
            if _CPP_SKIP.match(line):
                continue
            sig = line
            if _CPP_START.match(line):
                j = i
                while sig.count("(") > sig.count(")") and j + 1 < len(lines) and j - i < 10:
                    j += 1
                    sig += " " + lines[j].strip()
            forward = line.rstrip().endswith(";") and "{" not in line     # class FFoo;
            if (_CPP_TYPE.match(line) and not forward) or _CPP_FN.match(sig):
                out.append(_clip(sig.split("{")[0]))
        elif kind == "hlsl":
            if _HLSL_FN.match(line) or _CPP_TYPE.match(line):
                out.append(_clip(line))
        elif kind == "js":
            if _JS.match(line):
                out.append(_clip(line.split("=")[0] if " const " in f" {line} " else line))
        elif kind == "cs":
            if _CS.match(line) and not line.strip().startswith(("return", "//")):
                out.append(_clip(line))
        elif kind == "rs":
            if _RS.match(line):
                out.append(_clip(line))
        elif kind == "go":
            if _GO.match(line):
                out.append(_clip(line))
    return out


def node_digest(repo: Repo, node_id: str, skip: set[str] | None = None, budget: int | None = None) -> str | None:
    """The digest for one node: files it owns, each with its declarations, up to the budget. Files in `skip`
    are already in the pack in full."""
    from .pack import estimate_tokens
    node = next((n for n in nav.load_nodes(repo) if n.id == node_id), None)
    if not node or not node.files:
        return None
    budget = budget or int((repo.config.get("pack_budgets") or {}).get("digest", DIGEST_BUDGET))
    skip = skip or set()
    files = [f for f in nav.repo_files(repo) if node.owns(f) and f not in skip and "." in f
             and EXT.get("." + f.rsplit(".", 1)[-1].lower())]
    chunks, used, left = [], 0, []
    for f in files:
        try:
            text = (repo.top / f).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        decl = declarations(f, text)
        if not decl:
            continue
        block = f"{f}\n" + "\n".join(f"  {d}" for d in decl)
        t = estimate_tokens(block)
        if used + t > budget:
            left.append(f)
            continue
        used += t
        chunks.append(block)
    if not chunks:
        return None
    body = "\n".join(chunks)
    if left:
        body += "\n(not listed, over the digest budget: " + ", ".join(left[:12]) + (" ..." if len(left) > 12 else "") + ")"
    return "```\n" + body + "\n```"
