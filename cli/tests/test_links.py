"""Offline checks for blueprints across repos: links, alias:BP-NNN references, verify against the linked code, merge
order, the worker guard, doctor. Run: uv run python tests/test_links.py"""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daedalus import checks, dash, doctor, gitops, links, pack as packs, roles, state  # noqa: E402
from daedalus.repo import Refused, Repo  # noqa: E402
from test_lean import make_repo  # noqa: E402

ORDER = ["approved", "in_progress", "implemented", "in_review", "accepted", "merged"]


def git(top, *args):
    return subprocess.run(["git", *args], cwd=top, check=True, capture_output=True, text=True).stdout.strip()


def committed_repo() -> Repo:
    r = make_repo()
    git(r.top, "config", "user.email", "test@example.invalid")
    git(r.top, "config", "user.name", "test")
    git(r.top, "checkout", "-q", "-b", "main")
    (r.top / "lib.rs").write_text("pub fn op() {}\n", encoding="utf-8")
    git(r.top, "add", "-A")
    git(r.top, "commit", "-q", "-m", "start")
    return r


def link(app: Repo, engine: Repo, url: str | None = None) -> Repo:
    cfg = app.root / "config.yaml"
    entry = {"path": str(engine.top)} | ({"url": url} if url else {})
    cfg.write_text(cfg.read_text(encoding="utf-8").replace("links: {}", "links: " + json.dumps({"engine": entry})),
                   encoding="utf-8")
    return Repo.load(app.root)


def blueprint(r: Repo, bp_id: str, status: str, blocked_by=(), extra: str = "") -> state.Blueprint:
    d = r.root / "work" / f"{bp_id}-thing"
    d.mkdir(parents=True, exist_ok=True)
    (d / "blueprint.md").write_text(
        f"---\nid: {bp_id}\ntitle: Thing {bp_id}\nepic: none\nstatus: {status}\nrisk: low\ntags: []\n"
        f"blocked_by: [{', '.join(blocked_by)}]\nintake: []\nnav: [core]\nadrs: []\nverify: [fast, full]\n"
        f"branch: bp/{bp_id}\n{extra}---\n\n# {bp_id}\n\n## Goal\n\nAdd the blur op.\n\n## Approach\n\n"
        f"`blur(img, radius)` in lib.rs.\n\n## Acceptance criteria\n\n- [ ] AC-1: it blurs\n", encoding="utf-8")
    ev = []
    prev = "draft"
    for st in ORDER[:ORDER.index(status) + 1] if status in ORDER else [status]:
        ev.append({"ts": "2026-12-07T00:00:00Z", "type": "transition", "by": "cli", "from": prev, "to": st})
        prev = st
    (d / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in ev), encoding="utf-8")
    return state.get(r, bp_id)


def pair(engine_status="approved", app_status="approved"):
    engine = committed_repo()
    app = link(committed_repo(), engine)
    blueprint(engine, "BP-016", engine_status)
    blueprint(app, "BP-004", app_status, ["engine:BP-016"])
    return engine, app


def test_refs_and_validation():
    assert links.parse_ref("engine:bp-016") == ("engine", "BP-016")
    assert links.parse_ref("BP-3") == (None, "BP-3")
    engine, app = pair()
    assert not state.validate(state.get(app, "BP-004"))
    blueprint(app, "BP-005", "draft", ["nowhere:BP-001"])
    assert any("no linked repo named 'nowhere'" in e for e in state.validate(state.get(app, "BP-005")))
    assert links.status(app, "engine:BP-016") == "approved"
    assert links.status(app, "engine:BP-099") == "missing"
    sm = links.status_map(app)
    assert sm["engine:BP-016"] == "approved" and sm["BP-004"] == "approved"


def test_start_waits_on_the_linked_blocker():
    engine, app = pair()
    try:
        state.transition(app, "BP-004", "in_progress", "worker")
        raise AssertionError("should be blocked")
    except Refused as e:
        assert "engine:BP-016" in str(e)
    d = dash.describe(app, state.get(app, "BP-004"), links.status_map(app), None)
    assert d["label"] == "Waiting" and "engine:BP-016 (approved in" in d["why"], d
    for to in ("in_progress", "implemented", "in_review", "accepted"):
        state.get(engine, "BP-016").log({"type": "transition", "by": "cli", "from": "x", "to": to})
        state.set_field(state.get(engine, "BP-016").path, "status", to)
    # an accepted linked blocker lets it start, and doesn't hold this repo's checkout
    assert dash.checkout_holder(app, state.get(app, "BP-004"), links.status_map(app)) is None
    state.transition(app, "BP-004", "in_progress", "worker")


def test_tree_id_ignores_commits_not_content():
    r = committed_repo()
    a = links.tree_id(r.top)
    (r.top / "lib.rs").write_text("pub fn op() {}\npub fn blur() {}\n", encoding="utf-8")
    b = links.tree_id(r.top)
    assert a != b
    (r.root / "work" / "x.md").parent.mkdir(parents=True, exist_ok=True)
    (r.root / "work" / "x.md").write_text("ledger only\n", encoding="utf-8")
    assert links.tree_id(r.top) == b, "the .daedalus ledger isn't code"
    git(r.top, "add", "-A")
    git(r.top, "commit", "-q", "-m", "blur")
    assert links.tree_id(r.top) == b, "committing the same content keeps the id"
    assert git(r.top, "status", "--porcelain") == "", "the real index is untouched"


def test_verify_records_upstream_and_goes_stale():
    engine, app = pair("accepted", "in_progress")
    state.record_verify(app, "BP-004", "full", "pass", app.code_id(), "cli")
    e = [x for x in state.get(app, "BP-004").events() if x.get("type") == "verify"][-1]
    assert e["upstream"] == {"engine": links.tree_id(engine.top)}
    bp = state.get(app, "BP-004")
    assert "full" not in state.pending_tiers(app, bp, app.code_id())
    (engine.top / "lib.rs").write_text("pub fn op() { /* changed */ }\n", encoding="utf-8")
    assert "full" in state.pending_tiers(app, bp, app.code_id()), "an engine change makes the pass stale"
    assert links.moved_since_verify(app, bp) == ["engine"]


def test_merge_waits_for_the_linked_merge_and_names_its_commit():
    engine, app = pair("accepted", "in_progress")
    state.record_verify(app, "BP-004", "full", "pass", app.code_id(), "cli")
    for to in ("implemented", "in_review", "accepted"):
        state.get(app, "BP-004").log({"type": "transition", "by": "cli", "from": "x", "to": to})
    state.set_field(state.get(app, "BP-004").path, "status", "accepted")
    bp = state.get(app, "BP-004")
    why = links.merge_blockers(app, bp)
    assert why and "has to be merged first" in why[0], why
    try:
        roles.merge(app, "BP-004", push=False)
        raise AssertionError("should refuse")
    except Refused as e:
        assert "can't be merged yet" in str(e)
    assert state.get(app, "BP-004").status == "accepted", "a refused merge changes nothing"
    nxt = state.next_step(app, bp, links.status_map(app))
    assert nxt and "engine:BP-016" in nxt[1]
    # the engine merges (its own commit): same content, so the app's passes still hold
    state.get(engine, "BP-016").log({"type": "transition", "by": "cli", "from": "accepted", "to": "merged"})
    state.set_field(state.get(engine, "BP-016").path, "status", "merged")
    git(engine.top, "add", "-A")
    git(engine.top, "commit", "-q", "-m", "BP-016")
    assert links.merge_blockers(app, bp) == []
    sha = git(engine.top, "rev-parse", "--short=7", "HEAD")
    assert f"Built-against: engine@{sha} (engine:BP-016)" in gitops.commit_message(app, bp)


def test_missing_link_says_how_to_get_it_and_clones():
    engine = committed_repo()
    bare = Path(tempfile.mkdtemp()) / "engine.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(engine.top), str(bare)], check=True)
    app = committed_repo()
    where = Path(tempfile.mkdtemp()) / "Kalopsia_Engine"
    cfg = app.root / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8").replace(
        "links: {}", "links: " + json.dumps({"engine": {"path": str(where), "url": str(bare)}})), encoding="utf-8")
    app = Repo.load(app.root)
    try:
        links.linked(app, "engine")
        raise AssertionError("should refuse")
    except Refused as e:
        assert "isn't here" in str(e) and "daedalus links --clone" in str(e)
    row = links.link_rows(app)[0]
    assert not row["here"] and row["problems"]
    assert [c for c in doctor._links(app) if c.name == "link engine"][0].status == "fail"
    done = links.clone_missing(app, ask=None)
    assert done and (where / ".daedalus" / "DAEDALUS.md").is_file()
    assert links.linked(app, "engine").top == where.resolve()
    assert [c for c in doctor._links(app) if c.name == "link engine"][0].status == "ok"


def test_link_without_url_is_a_warning():
    engine, app = pair()
    c = [c for c in doctor._links(app) if c.name == "link engine"][0]
    assert c.status == "warn" and "no url" in c.fix


def test_reference_problems():
    engine, app = pair()
    blueprint(app, "BP-006", "approved", ["engine:BP-077"])
    blueprint(engine, "BP-017", "abandoned")
    blueprint(app, "BP-007", "approved", ["engine:BP-017"])
    blueprint(engine, "BP-018", "draft", extra="for: [materia:BP-004]\n")
    probs = links.reference_problems(app)
    assert any("BP-006 waits on engine:BP-077" in p for p in probs), probs
    assert any("BP-007 waits on engine:BP-017, which is abandoned" in p for p in probs), probs


def test_worker_edits_in_a_linked_repo_are_caught():
    engine, app = pair("accepted", "in_progress")
    before = links.snapshot(app)
    (engine.top / "lib.rs").write_text("pub fn op() { /* app worker was here */ }\n", encoding="utf-8")
    edits, theirs = links.edits_since(app, before)
    assert edits == {"engine": ["lib.rs"]} and theirs == {}
    state.get(app, "BP-004").log({"type": "linked_edits", "by": "worker", "edits": edits})
    (state.get(app, "BP-004").dir / "worklog.md").write_text("# worklog\n", encoding="utf-8")
    (state.get(app, "BP-004").dir / "nav-delta.yaml").write_text("nodes: []\n", encoding="utf-8")
    res = {c.name: c for c in checks.precheck(app, "BP-004")}
    assert not res["linked repos untouched"].ok and "lib.rs" in res["linked repos untouched"].detail


def test_a_linked_repos_own_worker_running_alongside_is_not_blamed():
    engine, app = pair("accepted", "in_progress")
    blueprint(engine, "BP-018", "in_progress")          # the engine's own worker runs at the same time
    before = links.snapshot(app)
    (engine.top / "Cargo.lock").write_text("# blake3, serde\n", encoding="utf-8")
    edits, theirs = links.edits_since(app, before)
    assert edits == {} and theirs == {"engine": ["BP-018"]}
    # an edit recorded before this fix: once BP-018's worker lists the file, it's no longer this run's
    bp = state.get(app, "BP-004")
    bp.log({"type": "linked_edits", "by": "worker", "edits": {"engine": ["Cargo.lock"]}})
    assert links.recorded_edits(bp, app) == {"engine": ["Cargo.lock"]}
    state.get(engine, "BP-018").log({"type": "files", "by": "worker", "files": ["Cargo.lock"]})
    assert links.recorded_edits(bp, app) == {}
    (bp.dir / "worklog.md").write_text("# worklog\n", encoding="utf-8")
    (bp.dir / "nav-delta.yaml").write_text("nodes: []\n", encoding="utf-8")
    assert {c.name: c for c in checks.precheck(app, "BP-004")}["linked repos untouched"].ok


def test_worker_pack_has_the_upstream_contract():
    engine, app = pair("accepted", "in_progress")
    (state.get(engine, "BP-016").dir / "nav-delta.yaml").write_text("nodes:\n  - id: core\n", encoding="utf-8")
    p = packs.build(app, "worker", state.get(app, "BP-004"))
    text = p.render()
    assert "upstream engine:BP-016" in text and "`blur(img, radius)`" in text and "never edit" in text


def test_engine_adrs_can_be_cited():
    engine, app = pair()
    d = engine.root / "decisions"
    (d / "ADR-001-one-device.md").write_text("---\nid: ADR-001\nstatus: locked\n---\n\n# One device\n",
                                             encoding="utf-8")
    (d / "ADR-002-draft.md").write_text("---\nid: ADR-002\nstatus: proposed\n---\n", encoding="utf-8")
    b = blueprint(app, "BP-008", "draft")
    b.path.write_text(b.path.read_text(encoding="utf-8").replace("adrs: []", "adrs: [engine:ADR-001]"),
                      encoding="utf-8")
    state.check_preconditions(app, state.get(app, "BP-008"), "approved")
    assert "# One device" in packs.build(app, "worker", state.get(app, "BP-008")).render()
    b.path.write_text(b.path.read_text(encoding="utf-8").replace("engine:ADR-001", "engine:ADR-002"),
                      encoding="utf-8")
    try:
        state.check_preconditions(app, state.get(app, "BP-008"), "approved")
        raise AssertionError("a proposed ADR can't be cited")
    except Refused as e:
        assert "engine:ADR-002 is 'proposed'" in str(e), e
    b.path.write_text(b.path.read_text(encoding="utf-8").replace("engine:ADR-002", "ADR-001"), encoding="utf-8")
    try:
        state.check_preconditions(app, state.get(app, "BP-008"), "approved")
        raise AssertionError("ADR-001 is the engine's, not this repo's")
    except Refused as e:
        assert "doesn't exist in decisions/" in str(e), e


def test_linked_line_counts_only_what_this_repo_waits_on():
    engine, app = pair()
    blueprint(engine, "BP-001", "approved")            # an old spike: not this repo's business
    line = dash.linked_lines(app)[0]
    assert "waiting on BP-016 (approved)" in line and "BP-001" not in line, line
    state.set_field(state.get(app, "BP-004").path, "status", "merged")
    assert "nothing here waits on it" in dash.linked_lines(app)[0]


def test_worker_pack_has_the_linked_route_and_digest():
    engine, app = pair("accepted", "in_progress")
    nodes = engine.root / "nav" / "nodes"
    nodes.mkdir(parents=True, exist_ok=True)
    (nodes / "core.md").write_text("---\nid: core\ngenerated:\n  files: [lib.rs]\n---\n\n# core\n",
                                   encoding="utf-8")
    routes = engine.root / "nav" / "routes"
    routes.mkdir(parents=True, exist_ok=True)
    (routes / "add-shader-pack.md").write_text("---\ntask_type: add-shader-pack\nstatus: new\n---\n\n"
                                               "1. Read core, then add the pack.\n", encoding="utf-8")
    text = packs.build(app, "worker", state.get(app, "BP-004")).render()
    assert "engine route add-shader-pack" in text and "Read core, then add the pack" in text, text[-2000:]
    assert "engine:core API digest" in text and "pub fn op" in text


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
