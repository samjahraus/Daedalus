"""Offline checks for the second round of token savings: lean sessions, the shared pack prefix, short-form output,
API digests, resuming across related blueprints and the housekeeping architect. Run: uv run python tests/test_lean.py"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rich.console import Console  # noqa: E402

from daedalus import digest, harness, pack as packs, roles, state, ui  # noqa: E402
from daedalus.repo import Repo  # noqa: E402

CORE = Path(__file__).resolve().parents[2] / "core" / ".daedalus"


def make_repo() -> Repo:
    d = Path(tempfile.mkdtemp())
    shutil.copytree(CORE, d / ".daedalus")
    (d / ".daedalus" / "project.md").write_text("---\nconfirmed: true\n---\n\n## Commands\n\n```yaml\nbuild: "
                                                f"{sys.executable} -c \"print(1)\"\nverify:\n  fast: [<build>]\n"
                                                "  full: [<fast>]\n```\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=d, check=True)
    ui.console = Console(file=io.StringIO(), legacy_windows=False)
    return Repo.find(d)


def test_claude_lean_flags():
    exe = sys.executable
    cmd = harness.ClaudeCode().headless_cmd({"bin": exe, "tools": ["Read", "Write"]}, Path("."), Path("x"))
    for flag in ("--strict-mcp-config", "--disable-slash-commands", "--exclude-dynamic-system-prompt-sections"):
        assert flag in cmd, flag
    assert cmd[cmd.index("--tools") + 1] == "Read,Write"
    assert cmd[cmd.index("--permission-mode") + 1] == "auto"
    assert "auto" in harness.ClaudeCode().interactive_cmd({"bin": exe}, "go", Path("."))
    assert "--strict-mcp-config" not in harness.ClaudeCode().headless_cmd({"bin": exe, "lean": False}, Path("."), Path("x"))
    res = harness.ClaudeCode().resume_cmd({"bin": exe}, Path("."), Path("x"), "s1")
    assert res[2:4] == ["--resume", "s1"] and "--tools" in res


def test_project_keeps_what_it_needs():
    r = make_repo()
    (r.top / ".mcp.json").write_text('{"mcpServers": {"docs": {"command": "docs-mcp"}}}', encoding="utf-8")
    r.config["lean"] = {"keep": {"mcp": ["docs"], "tools": ["WebFetch"]}}
    keep = roles.lean_keep(r, {"keep": {"mcp": ["docs", "nope"], "skills": True}})
    assert keep == {"mcp": ["docs", "nope"], "tools": ["WebFetch"], "skills": True}
    run_dir = r.cache / "runs"
    cmd = harness.ClaudeCode().headless_cmd({"bin": sys.executable, "_keep": keep}, r.top, run_dir / "x.last.txt")
    assert "--disable-slash-commands" not in cmd and "WebFetch" in cmd[cmd.index("--tools") + 1]
    cfg_file = Path(cmd[cmd.index("--mcp-config") + 1])
    assert json.loads(cfg_file.read_text(encoding="utf-8")) == {"mcpServers": {"docs": {"command": "docs-mcp"}}}
    assert cmd[cmd.index("--allowedTools") + 1:] == ["mcp__docs"]        # unknown names are left out
    plain = harness.ClaudeCode().headless_cmd({"bin": sys.executable}, r.top, run_dir / "x.last.txt")
    assert "--mcp-config" not in plain and "--allowedTools" not in plain
    codex = harness.Codex().headless_cmd({"bin": sys.executable, "_keep": {"mcp": ["tokensave"],
                                                                            "codex_features": ["browser_use"]}},
                                         r.top, Path("x"))
    assert "mcp_servers.tokensave.enabled=false" not in codex and "features.browser_use=false" not in codex
    assert "features.plugins=false" in codex


def test_codex_lean_flags():
    home = Path(tempfile.mkdtemp())
    (home / "config.toml").write_text('[mcp_servers.tokensave]\ncommand = "x"\n[mcp_servers.headroom]\ncommand = "y"\n',
                                      encoding="utf-8")
    old = os.environ.get("CODEX_HOME")
    os.environ["CODEX_HOME"] = str(home)
    try:
        cmd = harness.Codex().headless_cmd({"bin": sys.executable}, Path("."), Path("x"))
        assert "mcp_servers.tokensave.enabled=false" in cmd and "mcp_servers.headroom.enabled=false" in cmd
        assert "features.plugins=false" in cmd and cmd[-1] == "-"
        assert 'approvals_reviewer="auto_review"' in cmd and 'approval_policy="on-request"' in cmd
        assert 'approvals_reviewer="auto_review"' in harness.Codex().resume_cmd({"bin": sys.executable}, Path("."),
                                                                                Path("x"), "s1")
        assert 'approvals_reviewer="auto_review"' not in harness.Codex().headless_cmd(
            {"bin": sys.executable, "auto_review": False}, Path("."), Path("x"))
        res = harness.Codex().resume_cmd({"bin": sys.executable}, Path("."), Path("x"), "s1")
        assert "features.apps=false" in res and res[-1] == "-"
        assert "features.plugins=false" not in harness.Codex().headless_cmd({"bin": sys.executable, "lean": False},
                                                                             Path("."), Path("x"))
    finally:
        if old is None:
            os.environ.pop("CODEX_HOME", None)
        else:
            os.environ["CODEX_HOME"] = old


def test_pack_prefix_shared_across_roles():
    r = make_repo()
    texts = {role: packs.build(r, role).render() for role in ("architect", "reviewer", "worker")}
    cut = {role: t.index("## roles/") for role, t in texts.items()}
    prefixes = {t[:cut[role]] for role, t in texts.items()}
    assert len(prefixes) == 1, "everything before the role file should be byte-identical"
    assert "DAEDALUS.md" in prefixes.pop()


def test_terse_only_for_low_risk():
    r = make_repo()
    low = roles.patch_blueprint(r, "Fix a typo")
    assert "output (low risk)" in packs.build(r, "worker", low).render()
    assert "output (low risk)" in packs.build(r, "reviewer", low).render()
    assert "output (low risk)" not in packs.build(r, "architect", low).render()
    high = state.reload(low)
    high.path.write_text(high.text.replace("tags: []", "tags: [visual]"), encoding="utf-8")
    assert "output (low risk)" not in packs.build(r, "worker", state.reload(high)).render()


def test_digest_lists_declarations():
    py = "import x\n\ndef add(a: int,\n        b: int) -> int:\n    return a + b\n\ndef _hidden():\n    pass\n\nclass Box:\n    def open(self):\n        pass\n"
    d = digest.declarations("m.py", py)
    assert d[0].startswith("def add(a: int, b: int) -> int") and not any("_hidden" in x for x in d)
    assert "class Box" in d[1] and d[2].strip().startswith("def open")
    h = ("#pragma once\nclass SSDM_API FSSDMPass : public FRenderPass\n{\npublic:\n"
         "    void Execute(FRDGBuilder& Graph, const FView& View) const override;\n    int32 Count = 0;\n"
         "    static bool IsEnabled();\n};\n")
    d = digest.declarations("Pass.h", h)
    assert any("class SSDM_API FSSDMPass" in x for x in d) and any("Execute(" in x for x in d)
    assert any("IsEnabled()" in x for x in d) and not any("Count" in x for x in d)
    js = "export function go(a) {\n}\nexport const LIMIT = 4;\nfunction inner() {}\n"
    assert digest.declarations("a.ts", js) == ["export function go(a)", "export const LIMIT"]


def test_digest_in_worker_pack():
    r = make_repo()
    (r.top / "src").mkdir()
    (r.top / "src" / "calc.py").write_text("def total(items):\n    return sum(items)\n", encoding="utf-8")
    (r.root / "nav" / "nodes").mkdir(parents=True, exist_ok=True)
    (r.root / "nav" / "nodes" / "calc.md").write_text("---\nid: calc\ngenerated:\n  files: [src/]\n---\n\n# calc\n",
                                                      encoding="utf-8")
    b = roles.patch_blueprint(r, "Round the total")
    b.path.write_text(b.text.replace("nav: []", "nav: [calc]"), encoding="utf-8")
    b = state.reload(b)
    w = packs.build(r, "worker", b).render()
    assert "API digest (declarations" in w and "def total(items)" in w
    assert "API digest (declarations" not in packs.build(r, "reviewer", b).render()


def test_resume_across_related_blueprints():
    r = make_repo()
    a = roles.patch_blueprint(r, "First half")
    b = roles.patch_blueprint(r, "Second half")
    for x in (a, b):
        x.path.write_text(x.text.replace("nav: []", "nav: [calc]"), encoding="utf-8")
    cfg = {"cli": "codex", "model": "gpt-6.2-sol"}
    call = {"type": "call", "by": "worker", "cli": "codex", "model": "gpt-6.2-sol", "exit": 0, "session": "sess-a",
            "metrics": {"context_pct": 12}}
    a.log(call)
    b = state.reload(b)
    got = roles.related_session(r, b, cfg)
    assert got and got["session"] == "sess-a" and got["bp"] == a.id and got["why"] == "same nav node"
    assert roles.related_session(r, b, {**cfg, "model": "gpt-6.2-astra"}) is None
    p = packs.build(r, "worker", b)
    prompt = roles.across_prompt(r, b, a.id, p)
    assert b.id in prompt and "## DAEDALUS.md" not in prompt and "## roles/worker.md" not in prompt
    assert len(prompt) < len(p.render())
    a.log({**call, "metrics": {"context_pct": 60}})
    assert roles.related_session(r, state.reload(b), cfg) is None        # too full: start fresh
    a.log({**call, "resumed_from": "BP-000"})
    assert roles.related_session(r, state.reload(b), cfg) is None        # never two hand-offs in a row


def test_housekeeping_architect_is_cheaper():
    r = make_repo()
    c = roles.architect_cfg(r, None, "housekeeping")
    assert (c["model"], c["effort"]) == ("sonnet", "low") and c["tools"] == roles.ARCHITECT_TOOLS
    d = roles.architect_cfg(r, None)
    assert d["model"] == "opus" and d["tools"] == c["tools"]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
