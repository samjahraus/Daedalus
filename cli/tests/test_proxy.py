"""Offline checks for proxy arms, routing and the A/B verdict. Run: uv run python tests/test_proxy.py"""
import http.server
import io
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rich.console import Console  # noqa: E402

from daedalus import harness, proxy, ui  # noqa: E402
from daedalus.repo import Refused  # noqa: E402


class FakeRepo:
    def __init__(self, cfg=None, cache=None):
        self.config = cfg or {}
        self.cache = cache


def test_arm_choice():
    r = FakeRepo({"proxy": {"headroom": {"port": 9911}}})
    assert proxy.choose(r, {}, "BP-001").name == "off"
    on = proxy.choose(r, {"proxy": "headroom"}, "BP-001")
    assert on.on and on.url == "http://127.0.0.1:9911" and on.reason == "config"
    arms = {proxy.choose(r, {"proxy": "ab"}, f"BP-{i:03d}").name for i in range(1, 30)}
    assert arms == {"headroom", "off"}                     # both arms get used
    assert proxy.ab_arm("BP-007") == proxy.ab_arm("bp-007")  # stable, case-insensitive
    assert proxy.choose(r, {"proxy": "headroom"}, "BP-001", "off").name == "off"   # --proxy off wins
    assert proxy.choose(r, {}, "BP-001", "headroom").reason == "flag"
    try:
        proxy.choose(r, {"proxy": "maybe"}, "BP-001")
        raise AssertionError("bad mode accepted")
    except Refused:
        pass


def test_routing_is_child_only():
    arm = proxy.Arm("headroom", "ab", "http://127.0.0.1:8787")
    assert harness.ClaudeCode().child_env({"_arm": arm}) == {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8787"}
    assert harness.ClaudeCode().child_env({}) == {}
    args = harness.Codex()._common({"_arm": arm})
    joined = " ".join(args)
    assert 'model_provider="headroom"' in joined and 'base_url="http://127.0.0.1:8787/v1"' in joined
    assert "model_provider" not in " ".join(harness.Codex()._common({}))
    env = harness._child_env({"ANTHROPIC_BASE_URL": "x"})
    assert env["ANTHROPIC_BASE_URL"] == "x" and "PATH" in {k.upper() for k in env}
    plain = harness._child_env({})
    first = plain["PATH"].split(harness.os.pathsep)
    assert "daedalus-self" in first[0]                       # the running daedalus comes first, then rtk
    shim = Path(first[0])                                    # Git Bash ignores PATHEXT: an extension-less launcher too
    assert sys.executable.replace("\\", "/") in (shim / "daedalus").read_text(encoding="utf-8")
    if harness.os.name == "nt":
        assert (shim / "daedalus.cmd").is_file()
    if harness.rtk_dir():
        assert first[1] == str(harness.rtk_dir())
    assert "ANTHROPIC_BASE_URL" not in plain or plain["ANTHROPIC_BASE_URL"] != "x"


class _Stats(http.server.BaseHTTPRequestHandler):
    saved = 1000

    def do_GET(self):
        if self.path == "/livez":
            body = b"ok"
        elif self.path == "/stats":
            _Stats.saved += 250
            body = ('{"summary": {"tokens_saved": %d, "requests": 3}}' % _Stats.saved).encode()
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def test_health_and_stats_against_a_local_server():
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Stats)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        assert proxy.healthy(url)
        a, b = proxy.tokens_saved(url), proxy.tokens_saved(url)
        assert b - a == 250
        proxy.ensure(FakeRepo(), proxy.Arm("headroom", "ab", url))      # answering: nothing to start
    finally:
        srv.shutdown()
    assert not proxy.healthy("http://127.0.0.1:9")                     # nothing listens on port 9
    r = FakeRepo({"proxy": {"headroom": {"start": "never"}}})
    try:
        proxy.ensure(r, proxy.Arm("headroom", "ab", "http://127.0.0.1:9"))
        raise AssertionError("should refuse when the proxy is down and start is never")
    except Refused as e:
        assert "--proxy off" in str(e)


def test_find_number_shapes():
    assert proxy._find_number({"tokens_saved": 5}, ("tokens_saved",)) == 5
    assert proxy._find_number({"a": {"b": {"total_tokens_saved": 7}}}, ("tokens_saved", "total_tokens_saved")) == 7
    assert proxy._find_number({"tokens_saved": True}, ("tokens_saved",)) is None


def test_verdict_and_view():
    import daedalus.cli as cli
    groups = [{"role": "worker", "arm": "headroom", "calls": 6, "blueprints": 6, "in": 120000, "out": 3000,
               "cache": 88, "orientation": 4.0, "steps": 20, "failed": 1.0, "tool_out": 9000, "duration": 300,
               "cost": 0, "saved": 400000},
              {"role": "worker", "arm": "off", "calls": 6, "blueprints": 6, "in": 200000, "out": 3100, "cache": 90,
               "orientation": 4.5, "steps": 21, "failed": 1.2, "tool_out": 9100, "duration": 310, "cost": 0,
               "saved": None}]
    outcomes = {"headroom": {"blueprints": 6, "verify_fails_per_run": 0.9, "first_pass_accept": 0.5, "reviewed": 4,
                             "review_cycles": 1.5},
                "off": {"blueprints": 6, "verify_fails_per_run": 0.3, "first_pass_accept": 0.75, "reviewed": 4,
                        "review_cycles": 1.2}}
    v = cli._ab_verdict(groups, outcomes)
    assert any("-40%" in x for x in v), v
    assert any("worse on Headroom" in x for x in v), v
    assert not any("Too early" in x for x in v)
    few = {"headroom": {**outcomes["headroom"], "blueprints": 2}, "off": outcomes["off"]}
    assert any("Too early" in x for x in cli._ab_verdict(groups, few))
    assert "No blueprint has run" in cli._ab_verdict([], {"headroom": {}, "off": {}})[0]
    con = Console(file=io.StringIO(), width=160, color_system=None, legacy_windows=False)
    con.print(ui.ab_view({"groups": groups, "outcomes": outcomes, "verdict": v}, "proxy: answering"))
    text = con.file.getvalue()
    assert "Headroom A/B" in text and "400.0k" in text and "first-pass accept" in text and "75%" in text


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
