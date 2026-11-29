"""Offline checks for model routing by risk. Run: uv run python tests/test_routing.py"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daedalus import roles, state  # noqa: E402

CONFIG = {
    "roles": {"worker": {"cli": "codex", "model": "gpt-6.2-sol", "effort": "medium"},
              "reviewer": {"cli": "claude", "model": "opus", "effort": "medium"},
              "architect": {"cli": "claude", "model": "opus", "effort": "medium"}},
    "routing": {"worker": {"low": {"model": "gpt-6.2-sol", "effort": "low"},
                           "med": {"model": "gpt-6.2-sol", "effort": "medium"},
                           "high": {"model": "gpt-6.2-astra", "effort": "low"}},
                "reviewer": {"low": {"model": "opus", "effort": "low"},
                             "med": {"model": "opus", "effort": "medium"},
                             "high": {"model": "opus", "effort": "medium"}}},
}


class FakeRepo:
    def __init__(self, config):
        self.config = config

    def role(self, name):
        return dict(self.config["roles"].get(name) or {})


def bp(risk, events=()):
    d = Path(tempfile.mkdtemp())
    (d / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    return state.Blueprint(d, {"id": "BP-001", "status": "in_progress", "risk": risk}, "")


START = [{"type": "transition", "to": "approved"}, {"type": "transition", "from": "approved", "to": "in_progress"}]


def test_each_risk_gets_its_row():
    r = FakeRepo(CONFIG)
    got = {risk: (roles.role_cfg(r, "worker", bp(risk))["model"], roles.role_cfg(r, "worker", bp(risk))["effort"])
           for risk in ("low", "med", "high")}
    assert got == {"low": ("gpt-6.2-sol", "low"), "med": ("gpt-6.2-sol", "medium"), "high": ("gpt-6.2-astra", "low")}
    assert roles.role_cfg(r, "reviewer", bp("low"))["effort"] == "low"
    assert roles.role_cfg(r, "reviewer", bp("high"))["effort"] == "medium"
    assert roles.role_cfg(r, "architect", bp("high"))["effort"] == "medium"     # not routed: base line
    assert roles.role_cfg(r, "worker", None)["model"] == "gpt-6.2-sol"         # no blueprint: base line


FAIL = {"type": "verify", "result": "fail"}


def test_struggling_never_escalates_without_consent():
    r = FakeRepo(CONFIG)
    b = bp("low", START + [FAIL, FAIL])
    c = roles.role_cfg(r, "worker", b)
    assert (c["model"], c["effort"], c["_tier"]) == ("gpt-6.2-sol", "low", "low")   # still the cheap tier
    s = roles.step_up_pending(r, b)
    assert s and (s["from"], s["to"], s["to_label"]) == ("low", "med", "gpt-6.2-sol medium") and "twice" in s["why"]
    assert roles.step_up_pending(r, bp("low", START + [FAIL])) is None            # one failure isn't struggling
    assert roles.step_up_pending(r, bp("high", START + [FAIL, FAIL])) is None     # nowhere higher to go
    changes = bp("med", START + [{"type": "transition", "to": "changes_requested"}])
    changes.meta["status"] = "changes_requested"
    assert roles.step_up_pending(r, changes)["to_label"] == "gpt-6.2-astra low"


def test_consent_up_then_stay():
    r = FakeRepo(CONFIG)
    up = bp("low", START + [FAIL, FAIL, {"type": "route", "by": "you", "choice": "up", "tier": "med"}])
    c = roles.role_cfg(r, "worker", up)
    assert (c["effort"], c["_tier"]) == ("medium", "med") and "you agreed" in c["_tier_why"]
    assert roles.step_up_pending(r, up) is None                                  # asked and answered
    assert roles.role_cfg(r, "reviewer", up)["effort"] == "low"                  # reviewer follows risk only
    stay = bp("low", START + [FAIL, FAIL, {"type": "route", "by": "you", "choice": "stay", "tier": "low"}])
    assert roles.role_cfg(r, "worker", stay)["_tier"] == "low" and roles.step_up_pending(r, stay) is None
    again = bp("low", START + [FAIL, FAIL, {"type": "route", "choice": "stay", "tier": "low"}, FAIL, FAIL])
    assert roles.step_up_pending(r, again)["to"] == "med"                        # new trouble: ask again
    higher = bp("low", START + [FAIL, FAIL, {"type": "route", "choice": "up", "tier": "med"}, FAIL, FAIL])
    assert roles.step_up_pending(r, higher)["to"] == "high"                      # one step at a time


def test_without_routing_effort_by_risk_still_works():
    cfg = {"roles": CONFIG["roles"], "effort_by_risk": {"high": 1}}
    c = roles.role_cfg(FakeRepo(cfg), "worker", bp("high"))
    assert c["effort"] == "high" and "_tier" not in c


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
