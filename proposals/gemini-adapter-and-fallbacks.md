# Proposal: Gemini adapter and per-role fallbacks

Status: idea, not scheduled. Written 2026-11-29.

## Goal

Run three model families with one job each:

| Role | Harness | Why |
|---|---|---|
| architect | Claude (Opus) | planning, follow-up questions, blueprint writing |
| worker | Codex (Sol / Astra) | sandboxed edits, cheap per change |
| reviewer | Gemini | a family that neither wrote the spec nor the code; large context; reads images (captures) |

When one subscription runs out, the human switches that role for the rest of the session in one step, onto a
fallback whose model **and effort** are pinned, so a fallback never lands on an expensive setting by accident.

## Part 1: the Gemini adapter

A `Gemini(Harness)` class in `harness.py`, registered as `ADAPTERS["gemini"]`, the same shape as `Codex`:

| Adapter piece | What it does for Gemini |
|---|---|
| `headless_cmd` | non-interactive prompt mode, pack on stdin, model and effort from the role config, structured (JSON / stream) output |
| `resume_cmd` | continue a session by id, if the CLI supports it; otherwise retries start fresh (resume_plan already handles "no session recorded") |
| `_lean` | no extensions or MCP servers of the user's own, only file tools, the same idea as Claude's `--strict-mcp-config` and Codex's feature switches |
| permissions | its auto-approve / sandbox mode for headless runs, the equivalent of Claude auto mode |
| `child_env` | nothing by default (it signs in with the user's Google account) |
| parser (`events.gemini_acts`) | turns its output stream into Daedalus acts: tool steps, file edits, said text, token usage, session id, final result |
| context window | from config `context_windows:` (Gemini has no local models cache like Codex) |
| `doctor` | `gemini` on PATH, version, signed in |

**Verify before writing it:** the exact flags for headless prompts, structured output, model selection, session
resume, auto-approve and disabling extensions change between Gemini CLI versions. Read `gemini --help` on the
installed version first, as was done for Claude and Codex; don't build from memory.

**Rollout: shadow review first.** The reviewer's verdict is what lets a change through, so Gemini doesn't take
the role straight away:

1. `reviewer: { cli: claude, model: opus, effort: medium, shadow: { cli: gemini, model: <id>, effort: low } }`
2. Each review runs both; the shadow writes `review-N.shadow.md`, and only the main reviewer's verdict counts.
3. `daedalus metrics --shadow` lists where they disagreed and what each caught, with tokens per review.
4. After 3 to 5 blueprints (include one visual one, to see it read captures), switch the reviewer or drop it.

## Part 2: fallbacks with pinned model and effort

### Config

```yaml
roles:
  reviewer:
    cli: gemini
    model: <gemini model id>
    effort: low
    fallback:                       # in order; each line is a full setting, never just a harness
      - { cli: claude, model: opus,   effort: low }
      - { cli: claude, model: sonnet, effort: low }
  worker:
    cli: codex
    model: gpt-6.2-sol
    effort: medium
    fallback:
      - { cli: claude, model: sonnet, effort: low }
  architect:
    cli: claude
    model: opus
    effort: medium
    fallback:
      - { cli: codex, model: gpt-6.2-astra, effort: low }
```

Rules:

- **A fallback entry must name `cli`, `model` and `effort`.** `daedalus doctor` and config loading refuse an
  entry that leaves any of them out, so a fallback can't inherit a harness default (often medium or high).
- **A fallback's effort is a ceiling** (`limits.fallback_max_effort`, default `medium`): it never runs above the
  role's own effort or that ceiling, whichever is lower.
- **Routing still applies on top.** A fallback replaces the role's base line; for a routed role
  (`routing.worker.high`, ...), `fallback_routing:` can give the tiers for the fallback harness, otherwise the
  fallback line is used for every tier. Step-ups still need the human's OK, as now.
- **Family rule:** a reviewer fallback on the same family as the worker is allowed, but Daedalus says so ("the
  reviewer is now on the worker's family; cross-model review catches more").

### Switching (session only, never written to config)

- `/use reviewer opus` in the shell, or `daedalus use reviewer 1` (the first fallback). Accepts a fallback's
  index or a model name that matches one; anything else must be given in full (`/use reviewer claude opus low`).
- Lasts until `/use reset` or the shell closes. Stored in `.daedalus/.cache/session.json`, so a `daedalus run`
  started from the same shell sees it.
- The dashboard header shows it: `override: reviewer -> opus low`. Every call event records `override: true`,
  so `/metrics` keeps the comparison honest.

### When a subscription runs out mid-run

- Each adapter recognises its CLI's usage-limit / quota / rate-limit error (exit code and message patterns, kept
  per adapter and tested with captured fixtures).
- That run is stopped as `limited`, not failed: no verify retry, no step-up count, no review cycle used. The
  blueprint stays where it was.
- Daedalus asks, in the usual format:

  ```
  1. Gemini's usage limit is reached (resets in about 3h if the CLI says). What now?
     - A: Switch the reviewer to claude opus low for this session (recommended)
     - B: Switch to claude sonnet low
     - C: Wait: stop here, and /execute picks it up after the reset
  ```

- **It never switches on its own.** Same rule as the model step-up: the human picks. In an unattended
  `daedalus run`, it stops with `NEEDS YOU: reviewer limit reached` instead.
- A resumed session can't move harness, so a switched worker starts fresh, with the handover note the context
  cap already writes.

## Build order (when it happens)

1. Session override (`/use`) and pinned fallbacks, with config validation: useful with Claude and Codex alone.
2. Limit detection for Claude and Codex, plus the "limit reached" question.
3. The Gemini adapter and parser, built from the installed CLI's help, with a fixture of its real output.
4. Shadow review, then decide on the reviewer.

## Open questions for later

1. Which Gemini model and effort for the reviewer? Pick after the shadow trial, by disagreements caught per token.
2. Does the Gemini CLI report usage per turn (exact context tracking, like Claude) or only per call (estimated,
   like Codex)? It decides how precise the context cap is for that role.
3. Should a limit-reached fallback offer apply to every remaining blueprint in an `/execute`, or ask again for
   each one? Leaning: once per session per role.
