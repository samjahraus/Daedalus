# Daedalus: Agent Software Factory Spec

Nov 27, 2026 · @Sam

## Overview

Daedalus is a drop-in, model-agnostic operating system for AI-built software: an architect designs blueprints with you, a worker implements them, and a reviewer checks the result against the blueprint. It sits above existing harnesses (Claude Code, Codex, Pi) and never replaces them.

Core principles:

- **Roles, not models.** Any model can fill any role; one config file maps them.
- **Files, not chat.** Every handoff, status and decision lives in the repo, so work survives model swaps, restarts and automation.
- **Generic core, project profile.** Everything is identical across projects except one profile file and the work history.
- **Verify with facts.** Builds, tests and render diffs gate progress; opinions come second.
- **Navigate, don't search.** A cached repo graph replaces repo-wide grep.
- **Locked decisions stay locked.** Approved architecture is recorded and agents build forward from it.

&#91;embedded content: Daedalus at a glance · 5 stages, knowledge loop, health\]

Work flows left to right; every merge writes back into shared knowledge, which feeds the next blueprint, and the health check keeps that knowledge lean.

## Roles and config

Three roles with hard contracts; the defaults are Claude as architect and reviewer, Codex as worker.

| Role | Default | Does | Never |
| --- | --- | --- | --- |
| Architect | Claude | Writes blueprints and epics with you, fills nav context, records decisions | Writes implementation code |
| Worker | Codex | Implements an approved blueprint, runs verify, logs deviations, updates nav nodes it touched | Edits the blueprint or decisions |
| Reviewer | Claude | Reviews the diff against acceptance criteria, invariants and nav, issues a verdict | Fixes code itself |
| Human (you) | Sam | Approves blueprints, breaks ties, approves merges | Gets skipped on a gate |

The reviewer should be a different model from the worker where possible, so their errors don't overlap.

```yaml
# .daedalus/config.yaml
roles:
  architect: { cli: claude, model: opus }
  worker:    { cli: codex }
  reviewer:  { cli: claude, model: opus }
limits:
  max_review_cycles: 3
  max_verify_retries: 5
risk_gates:
  high: [blueprint_review, human_approval]
```

## Drop-in structure

Drag `.daedalus/` into a repo, append the pointer block to AGENTS.md and CLAUDE.md, run init. Only `project.md`, `decisions/`, `nav/` and `work/` become project-specific.

```
.daedalus/
  DAEDALUS.md        # operating manual: lifecycle, gates, protocols (generic)
  config.yaml        # role to model mapping, limits, risk gates
  project.md         # project profile, written by init, confirmed by you
  invariants.md      # system-wide rules every review checks
  roles/
    architect.md
    worker.md
    reviewer.md
  templates/
    epic.md
    blueprint.md
    spike.md
    review.md
    adr.md
  decisions/         # ADR-001-*.md, locked architecture
  nav/
    NAVIGATION.md    # root index
    nodes/           # one file per module
    routes.md        # learned task pathways
  work/
    EP-01-<slug>/    # epic folder
      epic.md
      BP-001-<slug>/
        blueprint.md
        worklog.md
        review-1.md
  scripts/           # nav staleness check, later the orchestrator
AGENTS.md            # pointer block (Codex, Pi, most harnesses)
CLAUDE.md            # pointer block (Claude Code)
```

The pointer block is three lines: this repo uses Daedalus; read `.daedalus/DAEDALUS.md` and your role file before any work; never act on a blueprint outside your role's statuses.

**Init procedure.** When `project.md` is empty, the architect inspects the repo and drafts the profile: stack and engine version, build, test and verify commands, conventions found, no-go zones. It also builds the nav skeleton (for UE: `.uplugin`, `.Build.cs` and module folders give nodes and edges). You confirm both once.

## Blueprint lifecycle

Status lives in the blueprint's frontmatter, and each role acts only on its own statuses: `draft`, `approved`, `in_progress`, `implemented`, `in_review`, `accepted`, `merged`, with `changes_requested` as the loop back.

&#91;embedded content: blueprint lifecycle · 7 states, 2 loops\]

Verify failures loop back with parsed errors; review issues loop back as numbered changes. Hitting either cycle cap stops the loop and escalates to you.

## Blueprints and PRs

One blueprint = one branch = one PR is the right default, and it is not too restrictive as long as blueprints sit inside a hierarchy. The restriction only bites when a single blueprint tries to hold a whole system; the fix is to split upward, not to break the 1:1 rule.

| Level | Is | Maps to | Reviewed as |
| --- | --- | --- | --- |
| Epic | A system or large feature: goal, architecture, interface contracts, child blueprint list | A tracking issue or milestone, no code | Architecture review with you |
| Blueprint | One reviewable change with acceptance criteria | One branch, one worktree, one PR | Full review cycle |
| Task | A step inside a blueprint | One commit | Covered by the blueprint review |
| Patch | A trivial fix (typo, config, one-line bug) | A commit or tiny PR | Verify only, no blueprint |

Rules that keep the mapping healthy:

- **Size rule.** If the reviewer can't judge a blueprint's diff in one pass, the architect splits it into sibling blueprints under the epic.
- **Contract first.** For an epic, the first blueprint lands the interfaces (headers, shader parameter structs, data formats). Later blueprints implement against them and can run in parallel.
- **Stacked PRs.** A blueprint that depends on an unmerged one branches from it; the dependency is declared in frontmatter (`blocked_by`).
- **Patch lane.** Small fixes skip the blueprint, so the ceremony never costs more than the change.

## Intake: many requests at once

One message can carry many requests: the architect splits it into a breakdown you approve, then drafts each blueprint from it, and a traceability table makes sure nothing is dropped.

1. **Paste.** `/create` takes the raw message: a list, a brain dump, a client email.
2. **Extract.** Every discrete request becomes a numbered item, in your wording.
3. **Map.** Each item is checked against the nav graph (modules touched), open blueprints (duplicate or extension) and locked ADRs (conflict).
4. **Group.** Items cluster into proposed epics, blueprints and patches, with `blocked_by` between them.
5. **Approve the breakdown.** You merge, split, reorder or drop before anything is drafted.
6. **Draft.** Each approved blueprint is drafted, in parallel headless calls or one at a time with you, all from the same intake file.
7. **Queue.** Drafts land with dependencies set; `/status` shows the batch as a graph.

**Grouping rules (in `roles/architect.md`)**

| Group when items | Split when items |
| --- | --- |
| Touch the same nav nodes and would conflict as separate PRs | Are independent: different modules, no shared contract |
| Share a new interface or contract | Carry different risk tiers |
| Can't ship or be tested alone | Would make one diff too big to review in a pass |

Trivial items go to the patch lane. Anything that needs a new interface becomes an epic with a contract-first blueprint.

**The intake file.** `work/INTAKE-NNN.md` keeps the original message verbatim plus a traceability table:

| # | Request | Outcome |
| --- | --- | --- |
| 1 | Add wind response to ivy | BP-031 |
| 2 | Expose growth seed in UI | Merged into BP-031 |
| 3 | Fix typo in tooltip | Patch |
| 4 | Bake to static mesh at runtime | Rejected: conflicts with ADR-004 |

The reviewer checks each blueprint against its intake items, so every request is either delivered or explicitly rejected.

- **Open questions.** Ambiguous items are listed as questions in the intake file and held until you answer; the architect never guesses.
- **Waves.** Large batches are ordered into waves: contracts first, then parallel implementation, then integration. This feeds the v3 parallel workers directly.

## Navigation graph

Agents read a small graph of the repo and follow cached routes; grep is the fallback, scoped to one node, and every fallback writes a new node or route.

| Layer | File | Holds |
| --- | --- | --- |
| Index | `nav/NAVIGATION.md` | One line per module: purpose, entry point, link to its node. Read on every task. |
| Nodes | `nav/nodes/<module>.md` | Files glob, entry, `depends_on`, `used_by`, key symbols, gotchas, `verified_at` commit |
| Routes | `nav/routes.md` | Task type to ordered file path, with the blueprint it was learned from |

```yaml
id: ssdm-render
files: [Source/SSDM/Private/Render/*]
entry: SSDMRenderPass.cpp
depends_on: [ssdm-core, shaders-ssdm]
used_by: [ssdm-editor]
verified_at: a1b2c3d
```

Protocol:

1. Read the index, then the nodes the blueprint's `nav:` section names.
2. Check routes for a matching task type.
3. Grep only inside a node's `files` scope. Repo-wide grep is a last resort and must be followed by a nav update.
4. Worker updates every node its diff touches and bumps `verified_at`.
5. Reviewer gates on nav matching the diff.
6. On accept, the route for that task type is recorded or refined.

A staleness script compares each node's `verified_at` with `git diff` on its files; stale nodes are hints, not truth. Symbol-level lookups go to clangd (UBT can generate the compile database), exposed as an MCP tool.

## Gates and verification

No stage advances on a model's say-so alone: each gate has a checker and a defined failure path.

| Gate | Before | Checked by | On fail |
| --- | --- | --- | --- |
| Blueprint approval | Implementation starts | You (+ second-model critique if risk is high) | Back to architect |
| Verify | Review starts | Commands from `project.md` (UBT build, shader compile, automation tests, render diff) | Back to worker with parsed errors, up to `max_verify_retries` |
| Review | Merge | Reviewer: acceptance criteria, invariants, scope, nav updated | `changes_requested` with numbered issues, up to `max_review_cycles` |
| Escalation | Another cycle | Cycle cap hit | Stops and hands you a summary of what failed |
| Merge | Main branch | You | Stays open |

Scope check: the reviewer compares the nav nodes the diff touched with the nodes the blueprint listed. Anything outside that list is flagged as scope creep, even if it works.

Risk tier in the blueprint frontmatter (`low`, `med`, `high`) sets which gates apply, so a shader refactor gets more scrutiny than a docs change.

## Features for large systems

These turn Daedalus from a feature pipeline into something that can carry a multi-month system without drifting.

- **Decision records (ADRs).** Every architectural choice gets an `ADR-NNN` in `decisions/` with status `locked`. Agents must cite relevant ADRs in blueprints and may not contradict a locked one; changing it takes a new ADR that you approve.
- **Invariants.** `invariants.md` holds system-wide rules (for example: no GPU readback on the game thread, all passes go through RDG, no editor-only code in runtime modules). Every review checks them.
- **Interface contracts.** Epics define the seams first: headers, parameter structs, file formats. Child blueprints implement against frozen contracts, which makes parallel work safe.
- **Blueprint dependency graph.** `blocked_by` / `blocks` in frontmatter. A status script shows what is ready, so independent blueprints can run on separate workers in separate worktrees.
- **Spikes.** A time-boxed blueprint whose output is knowledge, not mergeable code: a findings note plus a recommendation that feeds an ADR. Ideal for "will this RDG approach hold up at scale?"
- **Impact analysis.** The architect walks `used_by` edges from the nodes a blueprint touches and lists downstream modules at risk, before any code exists.
- **Context packs.** Each role gets an assembled pack per blueprint: the blueprint, cited ADRs, invariants, listed nav nodes and routes. Nothing else enters context by default.
- **Baselines.** Golden render captures and perf numbers per test map, so the reviewer can catch visual and performance regressions, not only compile errors.
- **Lessons loop.** On accept, gotchas go into nav nodes, the route goes into `routes.md`, and repeated review issues get promoted to invariants or role rules.
- **Run metrics.** Per blueprint: verify retries, review cycles, tokens, wall time. Over time this shows which model suits which role and which blueprints were under-specified.
- **Handoff notes.** A worker that stops mid-blueprint writes a structured handoff in `worklog.md`, so any model can resume.

## Health and pruning

Every piece of Daedalus knowledge has a lifecycle: it earns its place by being used, gets promoted when it proves itself, and is archived when it stops paying for its tokens. A health check enforces this so the repo's knowledge stays lean as the project grows.

**Three tiers**

| Tier | Holds | Loaded |
| --- | --- | --- |
| Hot | Nav index, invariants, locked ADRs, active blueprints | Every task |
| Warm | Nav nodes, routes, epic summaries | When a blueprint cites them |
| Cold | Closed blueprints, superseded ADRs, retired routes | Never by default; `archive/` or git history |

**Promote** (new knowledge earns a place)

- A review issue that repeats across blueprints becomes an invariant or a role rule.
- A spike's finding becomes an ADR.
- A route reused successfully is marked stable; an ad-hoc grep path that worked becomes a route.

**Cull** (old knowledge leaves)

- On merge, a blueprint's worklog and reviews compact into a short summary in the epic's changelog; the raw files move to `archive/` (git keeps everything).
- A superseded ADR is archived with a pointer to its replacement.
- Routes not used across many blueprints, and nodes pointing at deleted files, are flagged for removal.
- Duplicate or contradictory rules are merged into one.

**Budgets.** Hot files have size caps set in `config.yaml` (for example, the nav index and invariants each stay on one screen; a node stays on one page). Going over a cap is a health failure, which forces consolidation instead of endless appending.

**Health check (`daedalus health`)**

| Check | Flags |
| --- | --- |
| Stale nodes | `verified_at` behind changes to its files |
| Dead references | Nodes, routes or blueprints pointing at files or ADRs that no longer exist |
| Orphans | Source files no nav node covers |
| Unused knowledge | Routes and nodes no recent blueprint cited |
| Budget overruns | Hot files over their caps |
| Conflicts | Rules or invariants that contradict each other or a locked ADR |
| Idle work | Blueprints stuck in one status |
| Code rot | Dead code, aging TODOs, dependency drift (via the project's own tools) |

The report gives a short score per area and a list of fixes.

**Gardener role.** A fourth role, which can run on a cheaper model, turns the health report into a maintenance blueprint: proposed promotions, compactions and culls in one PR. It follows the normal review path, you approve, and it never touches locked ADRs without a new ADR.

**Cadence.** A light check on every accept (nav and routes for that blueprint), a full check when an epic closes, and a scheduled sweep (weekly or monthly) for long-running projects.

## Daedalus CLI

A small interactive CLI is the single entry point: you type `daedalus`, pick a slash command, and it drives Claude Code and Codex, validates every file they produce, and offers only the next legal step.

| Command | Does | Drives |
| --- | --- | --- |
| `/init` | Profiles the repo, builds the nav skeleton | Architect, interactive |
| `/create` | Takes raw input, runs intake, drafts epics and blueprints | Architect, interactive |
| `/approve` | Moves a draft to `approved` after you read it | You |
| `/work` | Implements an approved blueprint in a worktree | Worker, headless |
| `/verify` | Runs the project's verify commands | Scripts |
| `/review` | Reviews the diff, writes `review-N.md` | Reviewer, headless |
| `/status` | Shows blueprints, dependencies and what's ready | Reads files |
| `/nav` | Shows or checks the nav graph | Reads files |
| `/health` | Runs the health check, offers a gardener PR | Scripts + gardener |
| `/resume` | Picks up any blueprint mid-flight from its files | Any role |

**The file is the handoff.** The CLI never reads chat output to decide what happened. After each call it validates the expected file (frontmatter, required sections, status) against its template. Pass: it offers the next step ("Blueprint BP-031 ready. Send to Codex?"). Fail: it sends the specific errors back to the same role.

**How each role is called**

- **Interactive roles** (`/create`, `/init`): launch a Claude Code session with the role file and context pack preloaded; Daedalus resumes when the expected file validates. Later option: run the conversation inline through the Claude Agent SDK.
- **Headless roles** (`/work`, `/review`): `codex exec` and `claude -p` with structured output, progress streamed, safe to cancel because work happens in a worktree.
- **Context packs**: assembled by the CLI per call from the blueprint, cited ADRs, invariants, listed nav nodes and routes.

**Implementation**

- **Python first**: Claude Agent SDK, prompt\_toolkit or Textual for the prompt, fast iteration while the flow settles. Distribute via `uv tool` or `pipx`.
- **Rust later, if Daedalus ships as a product**: one binary, no runtime, true drag-and-drop. All state lives in files, so a rewrite never touches the system.
- **Logging**: every call records role, model, tokens, retries and duration into the blueprint's worklog, feeding run metrics.
- **Test on Windows terminals early**, since UE work runs there.

## Orchestrator roadmap

Automation comes last and stays thin, because the file-based system already holds all state.

1. **v0, manual.** You prompt each role by hand ("work BP-004", "review BP-004"). Tunes the templates and role rules.
2. **v1, CLI.** A small `daedalus` script: `init`, `new`, `status`, `nav check`, `pack BP-004` (builds the context pack).
3. **v2, loop.** `daedalus run BP-004` drives worker, verify and review headless (`codex exec`, `claude -p`) until accept or escalation, then pings you.
4. **v3, parallel.** Runs ready blueprints from the dependency graph on separate worktrees, and runs verify in CI on every push.

The orchestrator only reads and writes the same files the roles use. It never holds state of its own, so you can drop back to manual at any point.

## Rollout plan

Pilot on one plugin repo, then generalize.

- [ ] Write the generic core: DAEDALUS.md, three role files, templates, config, invariants starter
- [ ] Drop into SSDM, run init, confirm `project.md` and the nav skeleton
- [ ] Ship 3 to 5 blueprints by hand (v0), including one spike and one epic with a contract-first blueprint
- [ ] Tighten templates and role rules from what review cycles reveal
- [ ] Build v1 CLI and the nav staleness script
- [ ] Drop into a second project (UE\_IVY or a non-UE repo) to prove the core is truly generic
- [ ] Build v2 loop once v0 runs feel mechanical
