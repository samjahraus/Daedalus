"""Offline checks for the feature flow: one look before (any yes approves the feature's drafts), accepted work is
committed locally and the next blueprint goes on, one look at the built feature at the end.
Run: uv run python tests/test_feature.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daedalus import dash, feature, loop, roles, scaffold, state  # noqa: E402
from test_lean import make_repo  # noqa: E402


def epic_with(r, *titles, visual=True):
    scaffold.create(r, "epic", "Boston ivy")
    out = []
    for t in titles:
        p = scaffold.create(r, "blueprint", t, epic="EP-01", risk="low")
        if visual:
            p.write_text(p.read_text(encoding="utf-8").replace("tags: []", "tags: [visual]"), encoding="utf-8")
        out.append(state.get(r, "-".join(p.parent.name.split("-")[:2])))
    return out


def accept(r, b):
    prev = "approved" if b.status == "approved" else "draft"
    for to in (["approved"] if prev == "draft" else []) + ["in_progress", "implemented", "in_review", "accepted"]:
        b.log({"type": "transition", "by": "cli", "from": prev, "to": to})
        prev = to
    b.path.write_text(b.path.read_text(encoding="utf-8").replace(f"status: {b.status}", "status: accepted"),
                      encoding="utf-8")
    return state.reload(b)


def test_blueprints_belong_to_their_feature():
    r = make_repo()
    a, b = epic_with(r, "Leaf table", "Boston leaf")
    assert feature.unit_of(a) == "EP-01" and [x.id for x in feature.members(r, "EP-01")] == [a.id, b.id]
    s = feature.summary(r, "EP-01")
    assert s.startswith("EP-01") and a.id in s and b.id in s and "visual" in s


def test_any_yes_approves_the_whole_feature():
    r = make_repo()
    a, b = epic_with(r, "Leaf table", "Boston leaf")
    real = state.validate
    state.validate = lambda bp: []
    try:
        msg = dash.do_action(r, {"do": "approve", "id": "EP-01", "text": ""}, lambda p: "", lambda *x: None)
    finally:
        state.validate = real
    assert state.reload(a).status == "approved" and state.reload(b).status == "approved", msg


def test_no_per_blueprint_look_in_the_feature_flow():
    r = make_repo()
    a, = epic_with(r, "Leaf table")
    a = accept(r, a)
    assert state.required_tiers(r, a, "merge") == []                       # your look waits for the feature
    r.config["flow"] = "blueprint"
    assert state.required_tiers(r, a, "merge") == ["visual"]                # the older per-blueprint gate
    r.config["flow"] = "feature"


def test_accepted_work_is_committed_and_the_feature_waits_for_one_look():
    r = make_repo()
    a, b = epic_with(r, "Leaf table", "Boston leaf")
    merged, real = [], roles.merge
    def fake_merge(repo, i, out=print, push=None, leave_out=None, by="you"):
        assert push is False and by == "cli"                              # never pushed, committed by Daedalus
        state.transition(repo, i, "merged", by)
        merged.append(i)
        return f"{i}: merged. Committed abc123."
    roles.merge = fake_merge
    try:
        res = loop.run(r, accept(r, a).id, lambda *x: None)
        assert res.startswith("DONE") and merged == [a.id]
        assert feature.awaiting_look(r) == []                               # b isn't built yet
        loop.run(r, accept(r, b).id, lambda *x: None)
    finally:
        roles.merge = real
    assert feature.awaiting_look(r) == ["EP-01"]
    box = dash.for_you(r, "").renderable.plain
    assert "EP-01" in box and "Built, your look" in box and "looks good" in box
    msg = dash.do_action(r, {"do": "look", "id": "EP-01", "text": "pass"}, lambda p: "", lambda *x: None)
    assert msg.startswith("✓ EP-01") and feature.awaiting_look(r) == []


def test_one_go_runs_the_whole_feature_in_order():
    r = make_repo()
    a, b, c = epic_with(r, "Leaf table", "Boston leaf", "Leaf switch")
    a = accept(r, a)                                        # accepted earlier, not committed yet
    for x in (b, c):
        x.log({"type": "transition", "by": "you", "from": "draft", "to": "approved"})
        x.path.write_text(x.path.read_text(encoding="utf-8").replace("status: draft", "status: approved"),
                          encoding="utf-8")
    order, real = [], (loop.run, dash.BACKGROUND)

    def fake_run(repo, i, out, *k, **kw):     # each blueprint: built, reviewed, committed
        order.append(i)
        bp = state.get(repo, i)
        if bp.status != "accepted":
            bp = accept(repo, bp)
        state.transition(repo, i, "merged", "cli")
        return f"DONE: {i} committed"
    loop.run, dash.BACKGROUND = fake_run, False
    try:
        dash.execute(r, None, lambda p: "", lambda *x: None)
    finally:
        loop.run, dash.BACKGROUND = real
    assert order == [a.id, b.id, c.id]                      # the accepted one is committed first, then the rest
    assert feature.awaiting_look(r) == ["EP-01"]


def test_a_resumed_run_never_counts_its_own_edits_as_yours():
    from daedalus import gitops
    r = make_repo()
    a, = epic_with(r, "Leaf table")
    a.log({"type": "files", "files": ["src/mesh.cpp", "src/mats.py"], "already_dirty": []})       # first run
    a.log({"type": "files", "files": ["src/mats.py"], "already_dirty": ["src/mats.py"]})          # resumed
    a.log({"type": "files", "files": ["src/new.py"], "already_dirty": ["src/new.py"]})            # yours, first
    real = gitops._dirty
    gitops._dirty = lambda repo: {"src/mesh.cpp", "src/mats.py", "src/new.py"}
    try:
        files, mixed = gitops.blueprint_files(r, state.reload(a))
    finally:
        gitops._dirty = real
    assert mixed == ["src/new.py"] and "src/mats.py" in files


def test_files_the_blueprint_names_are_in_scope_and_bytecode_never_counts():
    from daedalus import checks
    text = "AC-1: holds `T_BostonIvy_BC`, `_N` and `_Roll`. AC-2: `IvyFlowLeafAtlasShapeBostonIvy.h` exists."
    assert checks.named_in(text, "Source/IvyFlow/Private/IvyFlowLeafAtlasShapeBostonIvy.h")
    assert checks.named_in(text, "SourceArt/BostonIvy_v1/T_BostonIvy_Roll.png")
    assert not checks.named_in(text, "Source/Other/Unrelated.cpp")
    assert checks.is_junk("scripts/__pycache__/x.cpython-314.pyc") and not checks.is_junk("scripts/x.py")


def test_a_failed_look_says_the_fix_is_new_work():
    r = make_repo()
    a, = epic_with(r, "Leaf table")
    accept(r, a)
    state.transition(r, a.id, "merged", "cli")
    msg = dash.do_action(r, {"do": "look", "id": "EP-01", "text": "the leaves are too red"}, lambda p: "",
                         lambda *x: None)
    assert msg.startswith("✗ EP-01") and "too red" in msg and "patch or a blueprint" in msg


def test_non_visual_features_need_no_look():
    r = make_repo()
    a, = epic_with(r, "Leaf table", visual=False)
    accept(r, a)
    state.transition(r, a.id, "merged", "cli")
    assert feature.awaiting_look(r) == []


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")


def test_a_named_folder_covers_its_files():
    from daedalus import checks
    note = "- `crates/kalopsia-io/**` is a new crate; `crates/kalopsia-assets` too; `tools/gen/`"
    assert checks.dir_named_in(note, "crates/kalopsia-io/src/exr_io.rs")
    assert checks.dir_named_in(note, "crates/kalopsia-io/tests/common/mod.rs")
    assert checks.dir_named_in(note, "crates/kalopsia-assets/src/lib.rs")
    assert checks.dir_named_in(note, "tools/gen/a.py")
    assert not checks.dir_named_in(note, "crates/kalopsia-gpu/src/image.rs")
    assert not checks.dir_named_in("see crates and things", "crates/x.rs")


def test_a_delta_creates_its_new_nodes():
    from types import SimpleNamespace
    from daedalus import roles
    from test_lean import make_repo
    repo = make_repo()
    d = repo.root / "work" / "BP-900"
    d.mkdir(parents=True)
    (d / "nav-delta.yaml").write_text(
        "blueprint: BP-900\nnodes: []\nnew_nodes:\n"
        "  - id: thing-io\n    purpose: \"Files in and out: decode and encode.\"\n"
        "    entry: crates/thing-io/src/lib.rs\n    files:\n      - crates/thing-io/**\n"
        "    gotchas:\n      - \"Sniffed by magic bytes. (BP-900)\"\n      - \"No colour conversion.\"\n",
        encoding="utf-8")
    bp = SimpleNamespace(id="BP-900", dir=d)
    assert "new node thing-io" in roles.apply_nav_delta(repo, bp)
    node = (repo.root / "nav" / "nodes" / "thing-io.md").read_text(encoding="utf-8")
    assert "files: [crates/thing-io/**]" in node and "**Entry:** `crates/thing-io/src/lib.rs`" in node
    assert "- Sniffed by magic bytes. (BP-900)\n" in node and "- No colour conversion. (BP-900)\n" in node
    index = repo.root / "nav" / "NAVIGATION.md"
    if index.is_file():
        assert "| [thing-io](nodes/thing-io.md) | Files in and out |" in index.read_text(encoding="utf-8")
    # applying again changes nothing
    assert "new node" not in roles.apply_nav_delta(repo, bp)


def test_cargo_manifest_dependencies_are_edges():
    from daedalus import nav
    m = ("[package]\nname = \"a\"\n\n[dependencies]\nkalopsia-gpu.workspace = true\nthiserror = \"2\"\n"
         "kalopsia-assets = { path = \"../kalopsia-assets\" }\n\n[dev-dependencies]\ntempfile.workspace = true\n")
    assert nav._cargo_deps(m) == ["kalopsia-gpu", "thiserror", "kalopsia-assets"]
