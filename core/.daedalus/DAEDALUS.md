# Daedalus operating manual

This repo uses Daedalus. Work moves through files in `.daedalus/`, not through chat. Read this file and your role file before doing anything.

## Roles

| Role | File | Acts on statuses | Produces |
|---|---|---|---|
| Architect | `roles/architect.md` | `draft` (and intake) | intake, epics, blueprints, ADR drafts, spikes |
| Worker | `roles/worker.md` | `approved`, `in_progress`, `changes_requested` | code on the blueprint branch, `worklog.md`, `nav-delta.yaml` |
| Reviewer | `roles/reviewer.md` | `in_review` | `review-N.md` |
| Gardener | `roles/gardener.md` | health reports | one maintenance blueprint |
| Human | - | approve, merge, escalations | decisions |

Never act on a blueprint whose status isn't in your row. If you are asked to, stop and say so.

## Status is not yours to edit

Status lives in each blueprint's frontmatter, but **no agent edits `status`**. You produce your artifact; the `daedalus` CLI checks it and moves the status. Every transition is appended to the blueprint's `events.jsonl`.

```
draft --you--> approved --worker--> in_progress --artifacts valid--> implemented
implemented --verify passed--> in_review --reviewer--> accepted --you--> merged
in_review --reviewer--> changes_requested --worker--> in_progress
any open status --cycle cap or blocked--> escalated --you--> draft | approved | in_progress | abandoned
```

Caps come from `config.yaml` (`max_verify_retries`, `max_review_cycles`). Hitting one means escalation, not another try.

## Hierarchy

| Level | Is | Maps to |
|---|---|---|
| Epic | A system: goal, architecture, interface contracts, child blueprints | A milestone, no code |
| Blueprint | One reviewable change with acceptance criteria | One branch, one PR |
| Task | A step inside a blueprint | One commit |
| Patch | Typo, config, one-line fix | A commit; verify only, no blueprint |

- **Size rule.** If a reviewer can't judge the diff in one pass, split the blueprint.
- **Contract first.** An epic's first blueprint lands the interfaces; later ones build against them.
- **Dependencies.** `blocked_by` in frontmatter. A blueprint depending on an unmerged one branches from it.
- **Across repos.** A repo names its neighbours in `config.yaml` (`links: {engine: {path: ../Kalopsia_Engine, url:
  ...}}`), and a blueprint names another repo's blueprint as `engine:BP-016`, in `blocked_by` (and the other side
  may say `for: [materia:BP-004]`). Each repo keeps its own blueprints; status is read live from the other repo. A
  dependent starts once its linked blocker is accepted and builds against that repo as it is on disk; its checks
  record the linked code they ran on, so a later change there makes them stale; it merges only after the linked
  blocker is merged, and its commit names the linked commit (`Built-against:`). A worker never edits a linked
  repo: that work is a blueprint there. A linked repo's ADRs that bind this one are cited as
  `engine:ADR-001` in `adrs`. `daedalus links` shows the links; `--clone` fetches a missing one.

## Knowledge

| Tier | Holds | Loaded |
|---|---|---|
| Hot | `nav/NAVIGATION.md`, `invariants.md`, ADR index, active blueprint | Every call |
| Warm | Nav nodes, routes, epic summary, cited ADRs | When the blueprint lists them |
| Cold | `archive/`, closed blueprints, superseded ADRs | Never by default |

- **Locked ADRs stay locked.** Cite the ones that apply; never contradict one. Changing one needs a new ADR the human approves.
- **Invariants** apply to every change and every review.
- **Nav nodes** have two layers. The `generated` block (files, dependencies, symbols) comes from `nav sync` and is never hand-edited. The `curated` block (purpose, entry, gotchas) changes only through a blueprint's `nav-delta.yaml`, applied on merge.
- **Routes** are one file per task type in `nav/routes/`.

## Navigation protocol

1. Read `nav/NAVIGATION.md`, then the nodes your blueprint's `nav` field lists.
2. Check `nav/routes/` for a matching task type.
3. Search only inside a node's `files` globs. A repo-wide search is a last resort and must be recorded in `nav-delta.yaml` as a new node, gotcha or route.

## Context packs

Each call gets a pack in this order, most stable first. Don't reorder it and don't add timestamps or run IDs to the first four layers; a stable prefix keeps prompt caching effective.

1. `DAEDALUS.md` + your role file
2. `invariants.md` + ADR index
3. `project.md` + `nav/NAVIGATION.md`
4. Epic summary, cited ADRs, listed nav nodes, matching routes
5. Blueprint, latest review or verify errors, diff

Layer sizes are capped by `pack_budgets` in `config.yaml`. An oversized pack is a sign that something should be split or compacted, not a reason to raise the cap.

## Verify

`project.md` defines verify tiers (`fast`, `full`, `visual`). Workers iterate on `fast`; `full` (and `visual` where the blueprint lists it) must pass on the exact commit before review. Verify output is compacted to deduplicated `file:line: message` entries; the raw log path is given for anything more.

## Visual work

A blueprint tagged `visual` (its look matters: UI, rendering, materials, textures) runs at high risk. If the project has a `capture` verify tier, it runs too: scripted, off-screen or headless captures that save images (how is in `visual.md`). The reviewer looks at those captures with the code. The human does the final look after the review accepts, just before merge.

**Never drive the screen.** No mouse or keyboard control, no desktop screenshots, no launching windows to look at. Every capture is a command in `visual.md` that renders off-screen or headless. If a change can't be captured that way, say so in the worklog; the human looks.

## Git

Workers and reviewers never branch, commit or push. Git goes through Daedalus, so it only ever touches a blueprint's own files:

- `daedalus merge BP-NNN [--push | --no-push] [--leave-out FILE ...]` merges an accepted blueprint. It applies the nav delta and commits only what that blueprint changed: the files its worker runs edited, its folder under `.daedalus/work/`, and the nav it updated. Anything else uncommitted stays where it is.
- `daedalus push` pushes the current branch (never forced). `git.push` in config.yaml can be `ask`, `auto` or `never`.
- `daedalus cleanup` lists merged `bp/` branches, stale worktree records, deleted remote branches and old run caches; `--yes` removes them.

A session driving Daedalus for the human (for example their own Claude session) may run these when the human asks for a merge, push or cleanup. Pushing is outward-facing: push only when the human asked for it or `git.push: auto` is set.

## When you're unsure

Saying you don't know is always allowed. The architect lists open questions instead of guessing. The worker writes a `## Blocked` section in `worklog.md` and stops. The reviewer marks an item `unverified` rather than passing it.

Every question for the human uses one format, so Daedalus can show it as a pick-one choice on the dashboard:

```
1. <the decision, in one sentence>
   - A: <option> (recommended): <why, briefly>
   - B: <option>
```

Two to four options; the human can always answer in their own words. The answer is written under `## Decisions` in the same document (for a worker's block: in the blueprint), and the question is removed. Treat Decisions as settled.
