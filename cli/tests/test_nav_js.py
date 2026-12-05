"""Nav edges from JavaScript / TypeScript imports: relative paths and tsconfig `paths` aliases."""
from pathlib import Path

from daedalus import nav


def _repo(tmp_path: Path, files: dict[str, str]):
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return tmp_path


def test_strip_jsonc_keeps_strings():
    text = '{\n // c\n "a": "x//y", /* b */ "p": {"@/*": ["./*",],},\n}'
    import json
    assert json.loads(nav._strip_jsonc(text)) == {"a": "x//y", "p": {"@/*": ["./*"]}}


def test_alias_and_relative_imports_resolve(tmp_path):
    top = _repo(tmp_path, {
        "tsconfig.json": '{ "compilerOptions": { "paths": { "@/*": ["./*"], "brand": ["./lib/brand.ts"] } } }',
    })
    aliases = nav._js_aliases(top)
    known = {"lib/media.ts", "lib/brand.ts", "components/Page.tsx", "lib/docs/index.ts", "app/x/util.ts"}
    r = lambda spec, imp="app/x/page.tsx": nav._resolve_js(spec, imp, aliases, known)
    assert r("@/lib/media") == "lib/media.ts"
    assert r("@/components/Page") == "components/Page.tsx"
    assert r("@/lib/docs") == "lib/docs/index.ts"
    assert r("brand") == "lib/brand.ts"
    assert r("./util") == "app/x/util.ts"
    assert r("./util.js") == "app/x/util.ts"          # ESM-style specifier for a .ts source
    assert r("../../lib/media") == "lib/media.ts"
    assert r("react") is None and r("next/link") is None and r("@/missing") is None


def test_import_forms_found():
    text = '''import a from "@/a";
import type { B } from '@/b';
import "./side";
export { c } from "../c";
const d = await import("@/d");
const e = require("./e");
'''
    assert nav._JS_IMPORT.findall(text) == ["@/a", "@/b", "./side", "../c", "@/d", "./e"]


def test_no_tsconfig_means_relative_only(tmp_path):
    assert nav._js_aliases(tmp_path) == []
    assert nav._resolve_js("@/lib/a", "app/p.ts", [], {"lib/a.ts"}) is None


def test_create_reads_a_message_file(tmp_path):
    from daedalus import roles
    f = tmp_path / "req.txt"
    f.write_text("Add the stills to the product page.", encoding="utf-8")
    assert roles.message_text(str(f)) == "Add the stills to the product page."
    assert roles.message_text(f'"{f}"') == "Add the stills to the product page."
    assert roles.message_text("just words") == "just words"


def test_edit_to_an_already_dirty_file_counts(tmp_path):
    import subprocess
    from daedalus import roles
    from daedalus.repo import Repo
    run = lambda *a: subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True)
    run("init", "-q"); run("config", "user.email", "t@t"); run("config", "user.name", "t")
    (tmp_path / ".daedalus").mkdir()
    (tmp_path / ".daedalus" / "config.yaml").write_text("{}\n", encoding="utf-8")
    (tmp_path / "CLAUDE.md").write_text("a\n", encoding="utf-8")
    (tmp_path / "other.md").write_text("x\n", encoding="utf-8")
    run("add", "."); run("commit", "-qm", "init")
    (tmp_path / "CLAUDE.md").write_text("a\npointer\n", encoding="utf-8")     # dirty before the run
    (tmp_path / "other.md").write_text("x\nmine\n", encoding="utf-8")          # dirty, untouched by the run
    repo = Repo.load(tmp_path / ".daedalus")
    before = roles.dirty_now(repo)
    (tmp_path / "CLAUDE.md").write_text("a\npointer\ntrimmed\n", encoding="utf-8")   # the worker, via a shell
    rows = roles.changed_rows(repo, None, before, None)
    assert [r[0] for r in rows] == ["CLAUDE.md"]
