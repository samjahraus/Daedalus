---
name: daedalus-commands
description: The Daedalus CLI commands the steerer drives (blueprints, status, workers, verify, review, merge, notes, metrics). Load when you need a command or its options.
---

# Daedalus commands

Run each as `PYTHONIOENCODING=utf-8 uv run --project C:/Kalopsia/Daedalus/cli daedalus <command> < /dev/null` from the project root.

## Board

| Command | Does |
|---|---|
| `status` | What's in flight, what's waiting, what needs Sam |
| `resume BP-NNN` | Where one blueprint stands, its recent events and any block |
| `metrics [BP-NNN]` | Tokens, cache, steps, failed commands per blueprint or call |
| `replay BP-NNN` | A worker or reviewer run step by step (Daedalus-run agents only) |

## Blueprints

| Command | Does |
|---|---|
| `new blueprint --title "..." --risk low\|med\|high [--epic EP-NN]` | Create from the template with a real id; then fill it in |
| `new epic --title "..."` / `new spike --title "..."` | An epic folder, or a spike (deliverable: a measurement or an answer, no product code) |
| `approve BP-NNN --yes` | Approve a draft (validates it first: labelled ACs, nav, sections) |
| `mark BP-NNN <status> --by cli\|worker\|you [--note "..."]` | Move status: `in_progress` before a worker starts, `implemented` when it's done, `escalated` then `abandoned` to drop one |
| `note BP-NNN "..." [--by you\|architect\|reviewer]` | Add a note to its events (decisions, Sam's answers, a redirect). The worker and reviewer get every note in their next pack, newest last, and a later note overrides the blueprint where they conflict. Notes `--by cli` are run records and stay out of packs |
| `requeue BP-NNN` | Put a stopped blueprint back to approved if its spec is unchanged |

## Work and checks

| Command | Does |
|---|---|
| `pack BP-NNN worker` | Write the worker's context pack and show its size |
| `work BP-NNN [--cli codex\|claude] [--model M]` | Run a worker headless through Daedalus (logged, step and context caps). Use for Codex workers |
| `verify BP-NNN [tier ...]` | Run the pending gate tiers, or the named ones. `--record pass\|fail --note "..."` records a human tier (Sam's look) |
| `precheck BP-NNN` | Pre-review checks only: scope, nav delta, ACs, verify results |
| `review BP-NNN [--anyway] [--over-budget]` | Pre-review, then the reviewer (a different model) writes `review-N.md`. `--anyway` sends paperwork-only precheck failures to it as facts |
| `merge BP-NNN --no-push [--leave-out FILE ...]` | Apply the nav delta and commit only this blueprint's files |
| `push` | Push the branch. Only when Sam asks |

## Files (`.daedalus/`)

- `work/EP-NN-*/BP-NNN-*/`: `blueprint.md`, `events.jsonl` (history; never edit), `worklog.md`, `nav-delta.yaml`, `review-N.md`
- `project.md`: build and verify commands per tier, the visual checklist
- `config.yaml`: `roles` (worker, reviewer models), `routing` per risk, `limits`, `pack_budgets`
- `nav/`: the code map; `decisions/`: locked ADRs; `invariants.md`: project rules
- `templates/`: blueprint, worklog, nav-delta, review
