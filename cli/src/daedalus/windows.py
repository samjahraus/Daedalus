"""Context window sizes, for showing how full a run's context is.

Codex lists its models (with `context_window`) in `~/.codex/models_cache.json`; Claude's current models have
a 1M window. `context_windows` in config.yaml overrides either (model name -> tokens).
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

CLAUDE_DEFAULT = 1_000_000


@lru_cache(maxsize=4)
def _codex_models() -> dict[str, int]:
    out: dict[str, int] = {}
    for name in ("models_cache.json", "models_cache.codex_work_desktop.json"):
        p = Path.home() / ".codex" / name
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for m in data.get("models", []) if isinstance(data, dict) else []:
            if isinstance(m, dict) and m.get("slug") and m.get("context_window"):
                pct = m.get("effective_context_window_percent") or 100
                out.setdefault(m["slug"], int(m["context_window"]) * int(pct) // 100)
    return out


def context_window(config: dict, harness: str, model: str | None) -> int:
    override = (config.get("context_windows") or {})
    if model and model in override:
        return int(override[model])
    if harness == "codex":
        models = _codex_models()
        if model:
            return models.get(model, 0)
        return 0
    if harness == "claude":
        return CLAUDE_DEFAULT
    return 0
