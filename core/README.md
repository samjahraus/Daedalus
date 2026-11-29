# Daedalus generic core

The drop-in folder. Everything here is the same for every project except `project.md`, `invariants.md` (project section), `decisions/`, `nav/` and `work/`, which fill up per repo.

## Install into a repo

Run `daedalus setup` in the repo root. It does steps 1 and 2 below (and `git init` if needed); for an existing
codebase it then offers step 3. By hand:

1. Copy `.daedalus/` into the repo root.
2. Append the block in `POINTER-BLOCK.md` to the repo's `AGENTS.md` and `CLAUDE.md`.
3. Existing code: `daedalus init`, where the architect drafts `project.md` and the nav index; then confirm both
   (`confirmed: true`). A new, empty project skips init: fill `project.md` in as it takes shape.

## The loop

Install the CLI once (`uv tool install --editable <Daedalus repo>/cli`, see `../cli/README.md`), then run `daedalus` inside the repo. It opens a dashboard of the blueprints with plain statuses. Type an id to open one and pick from recommended options; `/execute` runs everything planned and brings any question back to you; `/create <idea>` and `/plan <idea>` hand your words to the architect. Underneath, the steps are:

```
/create "<raw requests>"   ->  architect breaks them down into an intake
/approve INTAKE-001        ->  /draft INTAKE-001  ->  architect drafts the blueprints
/approve BP-001            ->  /work BP-001       ->  worker implements, marks implemented
/verify BP-001             ->  pending gate tiers run (human tiers ask you)
/review BP-001             ->  scripted pre-review, then the reviewer's verdict
/merge BP-001              ->  nav delta applied
```

Every status change goes through the same rules, whether you type `/mark` or a role command triggers it. `scripts/daedalus.py` is a shim that forwards to the installed CLI.

What a status change enforces:

| To | Checks |
|---|---|
| `approved` | Only you; required fields valid; `nav` not empty; no open questions; every cited ADR exists and is locked |
| `in_progress` | Every `blocked_by` blueprint is accepted or merged |
| `implemented` | `worklog.md` and `nav-delta.yaml` exist; the delta covers every listed nav node |
| `in_review` | Latest run of each required verify tier (blueprint `verify` + `verify_gates` for its risk) passed in this attempt, on the same commit |
| `accepted` / `changes_requested` | Only reviewer or cli; the next `review-N.md` exists with the matching verdict |
| `merged` | Only you, from accepted |

Caps: a verify failure while `implemented` sends the blueprint back to `in_progress`. Reaching `max_verify_retries` failures, or `max_review_cycles` change requests, escalates to you. Resuming an escalated blueprint starts a fresh review budget.

## What's here

| Path | Is |
|---|---|
| `DAEDALUS.md` | Operating manual every role reads first |
| `config.yaml` | Roles, effort, limits, gates, verify tiers, pack budgets, worktree slots |
| `roles/` | Architect, worker, reviewer, gardener contracts |
| `templates/` | Epic, blueprint, spike, review, ADR, intake, worklog, nav-delta, nav node, route |
| `schemas/` | JSON Schemas for blueprint and review frontmatter and event lines (for the v1 CLI) |
| `nav/`, `decisions/`, `work/`, `archive/` | Empty until init and first work |

Design decisions behind this layout are in `../Daedalus Spec - Analysis and Optimization.md` (D-01 to D-16). D-11 (auto-approve low-risk blueprints from an approved intake) is **off**: every blueprint needs your approval until you change `gates.low.approve` in `config.yaml`.
