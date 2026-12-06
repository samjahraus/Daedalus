"""Offline checks for the parsers that read tool output. Run: python -m pytest tests (or python tests/test_parsing.py)."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daedalus.harness import _find_usage  # noqa: E402
from daedalus.verify import parse  # noqa: E402


def test_claude_json_usage():
    out = {"type": "result", "subtype": "success", "is_error": False, "result": "done", "total_cost_usd": 0.12,
           "usage": {"input_tokens": 12, "cache_creation_input_tokens": 3000, "cache_read_input_tokens": 41000,
                     "output_tokens": 900}}
    assert _find_usage(out["usage"]) == {"in": 12, "out": 900, "cached": 41000}


def test_codex_turn_usage_summed():
    lines = [{"type": "thread.started"},
             {"type": "turn.completed", "usage": {"input_tokens": 5000, "cached_input_tokens": 4000, "output_tokens": 300}},
             {"type": "turn.completed", "usage": {"input_tokens": 7000, "cached_input_tokens": 6000, "output_tokens": 200}}]
    usage = _find_usage([e["usage"] for e in lines if "usage" in e])
    assert usage == {"in": 12000, "out": 500, "cached": 10000}


def test_msvc_and_shader_and_dedupe():
    log = "\n".join([
        r"C:\Kalopsia\SSDM\Source\SSDM\Private\SSDMPasses.cpp(181): error C2065: 'Foo': undeclared identifier",
        r"C:\Kalopsia\SSDM\Source\SSDM\Private\SSDMPasses.cpp(181): error C2065: 'Foo': undeclared identifier",
        r"C:\Kalopsia\SSDM\Source\SSDM\Private\SSDMShaders.h(55,3): warning C4100: 'X': unreferenced parameter",
        "LogShaders: Error: Shader parameter TargetSize could not be bound to FSSDMDisplacePS's shader parameter structure FParameters",
        "Fatal error: Failed to compile global shader FSSDMDisplacePS",
        "/Plugin/SSDM/Private/SSDM.usf(171,5): error X3004: undeclared identifier 'Prev'",
        "UnrealEditor-SSDM.dll : error LNK2019: unresolved external symbol",
        "LogInit: Display: nothing to see here",
        "c1xx: fatal error C1076: compiler limit: internal heap limit reached",
    ])
    found = parse(log, ["msvc", "ubt", "shader"])
    errors = [f for f in found if f.severity == "error"]
    warnings = [f for f in found if f.severity == "warning"]
    assert len(warnings) == 1 and warnings[0].line == "55"
    msgs = " | ".join(f.render() for f in errors)
    assert msgs.count("C2065") == 1, msgs                    # deduplicated
    assert "could not be bound" in msgs and "Failed to compile global shader" in msgs
    assert "SSDM.usf:171" in msgs and "LNK2019" in msgs
    assert "C1076" in msgs, msgs                             # the compiler's own fatal line, with no file
    assert len(errors) == 6, msgs


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
