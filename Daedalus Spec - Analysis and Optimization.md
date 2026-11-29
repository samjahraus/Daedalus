# Daedalus: Analysis and Optimization

Nov 27, 2026 · companion to *Daedalus Agent Software Factory Spec*

This document reviews the base spec before any code exists. It covers three things: where the design is weak, how to get the most out of the models, and how to make the system feel fluid to use. Each proposed change has an ID (`D-NN`) so it can be accepted, changed or rejected on its own. Accepted changes are then folded into the base spec and the generic core.

---

## 1. Summary

The base spec is sound. Files as the handoff, roles over models, fact-based gates and a cached nav graph are the right foundations. Its weak spots come from three assumptions:

1. **Agents keep shared state correct.** Agents edit status frontmatter, nav nodes and `routes.md` directly. That works for one worker in v0. It breaks under retries, crashes and the v3 parallel workers.
2. **The LLM checks everything.** Scope checks, nav-vs-diff checks, ADR citation checks and template validation are written as reviewer duties. Most of them can be done by a script, which is cheaper, faster and never wrong.
3. **Each step runs only after the previous one finishes.** Most of the user's time goes to waiting: for a context pack, a UBT build, a review, or a session to open. Much of that work can start earlier, in the background.

The biggest wins, in order:

| # | Change | Gain |
|---|---|---|
| 1 | The CLI is the only writer of status and shared knowledge (D-01, D-02) | Correct under crashes and parallel work; agents cannot make illegal transitions |
| 2 | Deterministic checks run before the LLM review (D-07) | Reviewer tokens go to judging the work; scope creep is caught every time |
| 3 | Context packs built for caching, with token budgets (D-04, D-05) | Lower cost and faster first token on every call |
| 4 | Compacted verify errors (D-08) | Verify retries converge faster; raw UBT logs never fill a context |
| 5 | Warm worktree slots for Unreal (D-10) | Avoids a full plugin rebuild for each blueprint |
| 6 | An inbox as the default screen, with background pre-work (D-13, D-14) | You only see what needs you, and it's ready when you get there |
| 7 | A replay eval set from v0 onward (D-12) | Template and model changes are judged by measurement, not by feel |

---

## 2. Key areas: risks and fixes

### 2.1 State ownership

**Risk.** Every role writes the `status` frontmatter. If a worker crashes after editing code but before setting `implemented`, or a reviewer writes `accepted` on a diff that verify never passed, the files no longer match reality. Nothing stops a model from skipping a state.

**D-01: The CLI owns every state transition.** Agents produce artifacts (`blueprint.md`, `worklog.md`, `review-N.md`). They never edit `status`. The CLI validates the artifact, then moves the status. The transition table becomes code and is enforced in one place:

```
draft --approve(you)--> approved --work--> in_progress --artifact valid--> implemented
implemented --verify pass--> in_review --review: accept--> accepted --merge(you)--> merged
in_review --review: changes--> changes_requested --work--> in_progress
any --cycle cap--> escalated
```

In v0, when you drive the roles by hand, a tiny `daedalus mark BP-004 implemented` script does the same job. Role files then say: "never edit `status`."

**D-02: Append-only events log per blueprint.** `work/.../BP-NNN/events.jsonl` gets one line per transition and per agent call: timestamp, role, model, effort, tokens in/out/cached, duration, result. Status in frontmatter becomes a cached view of the last event. This gives `/resume` an exact position, gives run metrics a source, and still keeps all state in files. It keeps the "orchestrator holds no state" rule: the state is in the repo, not in a process.

### 2.2 Shared knowledge under concurrency

**Risk.** Workers update `nav/nodes/*.md` and the CLI appends to `routes.md`. Two parallel blueprints that touch the same node create merge conflicts in the knowledge files, even when their code doesn't conflict.

**D-03: Knowledge changes are deltas applied on merge.** A worker writes `nav-delta.yaml` in its blueprint folder (node changes, new gotchas, a proposed route). On merge, the CLI applies the delta to `nav/` in its own commit. Routes are stored one file per route (`nav/routes/<task-type>.md`) so parallel additions never touch the same file. The reviewer gates on the delta matching the diff, as the base spec already intends.

### 2.3 The nav graph: generate the facts, curate the meaning

**Risk.** The base spec has agents hand-maintain `files`, `depends_on`, `used_by` and key symbols. Agents will forget, the staleness script will flag it, and the reviewer will spend tokens on it. The structural facts already exist in the code.

**D-06: Split each node into a generated layer and a curated layer.**

| Layer | Fields | Source | Maintained by |
|---|---|---|---|
| Generated | `files`, `depends_on`, `used_by`, public symbols, `verified_at` | `.uplugin` / `.Build.cs` parsing, clangd compile DB, or a code graph indexer (tokensave already runs here) | `daedalus nav sync`, never an agent |
| Curated | purpose, entry point, gotchas, invariants that apply locally | Agents, via `nav-delta.yaml` | Worker and reviewer |

Staleness then only applies to the curated layer, and a generated field is never wrong. For Unreal, module edges come from `PublicDependencyModuleNames` / `PrivateDependencyModuleNames`, which is exact and cheap to parse.

### 2.4 Verification on Unreal

**Risk.** UBT builds take minutes, shader compiles longer, and render diffs need the editor. A five-retry verify loop can cost an hour of wall time and a lot of tokens if raw logs go back to the worker.

**D-08: Compact verify output before any model sees it.** A parser per tool (UBT/MSVC, shader compiler, automation tests) turns raw logs into a short list: deduplicated errors, `file:line`, the message, and the first frame only. Cap it at about 30 entries and send a count for the rest. Store the raw log on disk and give the worker its path. This is the single biggest token saving in the worker loop.

**D-09: Tiered verify.** `project.md` defines verify tiers, and the risk tier picks which ones gate:

| Tier | Runs | When |
|---|---|---|
| `fast` | Incremental build of the touched modules (from nav), unit tests for those modules | Every worker retry |
| `full` | Full build, all automation tests | Before review |
| `visual` | Render diff and perf against baselines | Before review, `med`/`high` risk, or nav nodes tagged `render` |

The worker iterates on `fast` and only pays for `full` and `visual` once.

**D-10: Warm worktree slots.** A fresh worktree for a UE plugin means a cold `Intermediate/` and a full rebuild. Instead, keep a small pool of persistent worktrees (`slot-1..N`) and switch them to the blueprint's branch, so incremental builds stay warm. Keep the pool on a short path (for example `C:\dw\s1`), because UE builds on Windows hit path-length limits quickly. Slot count equals the parallel worker limit in `config.yaml`.

### 2.5 Review

**Risk.** The reviewer's job in the base spec mixes mechanical checks with judgment. LLMs are unreliable at the mechanical ones, such as "did the diff touch files outside the listed nodes?", and those checks waste tokens.

**D-07: Run a deterministic pre-review before the LLM reviewer.** A script checks:

- Scope: touched files against the listed nodes' `files` globs (scope creep is flagged by code, not by judgment)
- Nav: `nav-delta.yaml` exists and covers every touched node
- References: every cited ADR exists and is `locked`; no superseded ADR is cited
- Template: required sections present in every artifact
- Verify: the required tiers passed on the exact commit being reviewed

Failures go straight back to the worker without an LLM call. The reviewer receives the check results as facts and spends its effort on acceptance criteria, invariants and design quality.

The cross-model reviewer rule in the base spec is good. Keep it, and record the reviewer's model in `events.jsonl` so you can measure whether it actually catches more.

### 2.6 Human gates

**Risk.** Every blueprint waits on you twice (approve, merge). With many small blueprints, you become the bottleneck, and the patch lane only helps trivial fixes.

**D-11: Gate policy by risk tier, set in config.**

```yaml
gates:
  low:  { approve: auto_if_from_intake, merge: you }   # breakdown already approved at intake
  med:  { approve: you, merge: you }
  high: { approve: you + second_model_critique, merge: you }
```

The intake breakdown approval in the base spec already covers what each blueprint will do. For low-risk items that came from an approved breakdown, a second approval adds friction without adding safety. Merges always stay with you.

### 2.7 Harness adapters

**Risk.** "Model-agnostic" depends on every CLI behaving the same, and they don't. `claude -p` and `codex exec` differ in output format, usage reporting, sandbox flags and session resume.

**D-15: One adapter interface, one adapter per harness.**

```python
class Harness(Protocol):
    def run_headless(self, role: Role, pack: ContextPack, cwd: Path) -> RunResult: ...
    def run_interactive(self, role: Role, pack: ContextPack, cwd: Path) -> RunResult: ...
# RunResult: exit status, artifact paths, usage (in/out/cached tokens), duration, transcript path
```

Each adapter maps the role's sandbox policy to its harness's flags. For example, the worker may write only inside its worktree slot, with no network beyond package mirrors. A new harness (Pi or another) is one file.

---

## 3. AI performance

### 3.1 Context packs are the main lever

What goes into each call decides quality, cost and latency more than the model choice does. The base spec defines what goes in a pack but not its order, size or caching.

**D-04: Fixed pack order, most stable content first.** Prompt caches match on prefix, so content that rarely changes goes at the front and content that changes every call goes at the end:

| Order | Content | Changes |
|---|---|---|
| 1 | `DAEDALUS.md` + role file | Rarely (core release) |
| 2 | `invariants.md` + ADR index (one line per locked ADR) | Per decision |
| 3 | `project.md` + `NAVIGATION.md` | Per epic, roughly |
| 4 | Epic summary, cited ADRs in full, listed nav nodes, matching routes | Per blueprint |
| 5 | Blueprint, latest review or compacted verify errors, diff | Per call |

Rules: render each layer deterministically (sorted keys, no timestamps, stable file order) and never put a date or run ID in layers 1 to 4. Through `claude -p` and `codex exec`, Daedalus doesn't set cache breakpoints itself, but a stable prefix still lets each harness's own caching work. When the Agent SDK path arrives (D-16), place cache breakpoints after layers 2 and 4.

**D-05: Token budgets per pack layer, enforced by the CLI.** `config.yaml` caps each layer. If a pack goes over, the CLI refuses to build it and says which layer is too big. This connects the health budgets in the base spec to the cost of each call: a bloated node now shows up as a failed pack, not only as a health warning.

```yaml
pack_budgets:        # tokens
  core: 6000         # layers 1-2
  project: 4000      # layer 3
  blueprint: 20000   # layer 4
  call: 40000        # layer 5 (diff + errors), larger diffs mean the blueprint should be split
```

A layer-5 overflow is also a useful signal for the size rule: a diff that doesn't fit in the review budget is a blueprint that should have been split.

### 3.2 Model and effort per role

Set effort per role explicitly instead of relying on harness defaults, which differ between models and change between releases.

```yaml
roles:
  architect: { cli: claude, model: opus,   effort: high }    # design quality pays for itself
  worker:    { cli: codex }                                  # harness default; tune from metrics
  reviewer:  { cli: claude, model: opus,   effort: high }
  gardener:  { cli: claude, model: haiku,  effort: low }     # mechanical compaction and culls
  intake:    { cli: claude, model: sonnet, effort: medium }  # extraction and grouping
effort_by_risk: { high: +1 }   # one step up for high-risk blueprints
```

Notes:

- Try the strong model at lower effort before adding a cheaper model. A single model often gives the same quality at lower cost, and keeps one cache namespace.
- Judge cost per **accepted blueprint**, not per call. A cheap worker that needs two extra review cycles costs more.
- The architect and reviewer are where quality compounds. A vague blueprint makes every later step more expensive.

### 3.3 Role files and templates

- Keep role files short and stated as rules with reasons. Recent models follow intent well and get worse with long, rigid prompts. If a rule needs a paragraph to explain, it belongs in an invariant or an ADR.
- Write templates so that the parts a machine reads are frontmatter (typed, validated with a schema) and the parts a model reads are prose sections. Validating markdown headings works; parsing prose doesn't.
- Make "I don't know" a legal output. Blueprints get an `open_questions` section and workers get a `blocked` artifact. A model with a legal way to stop guesses less.

### 3.4 Measure from v0

**D-12: Replay evals.** From the first hand-run blueprints, keep 5 to 10 finished ones as a golden set (blueprint, starting commit, accepted diff, review outcome). When you change a role file, template, model or effort level, replay the set and compare:

| Metric | Means |
|---|---|
| First-pass accept rate | Blueprint and worker quality |
| Verify retries, review cycles | Specification gaps |
| Tokens and cost per accepted blueprint | Efficiency |
| Wall time to `accepted` | Speed |
| Human minutes per blueprint | Fluidity (the number that matters most to you) |
| Scope flags, escaped defects (found after merge) | Review strength |

Without this, changes to templates and role rules can only be judged by feel. The events log (D-02) already records most of these numbers.

---

## 4. User fluidity

Fluidity here means you spend your time on decisions only, never on waiting, re-explaining or bookkeeping.

### 4.1 Open to an inbox

**D-13: `daedalus` with no arguments shows what needs you, in priority order.**

```
NEEDS YOU
  ! BP-031  escalated   review cycle cap hit: 2 issues unresolved      [o]pen summary
  ? INTAKE-004          3 open questions                               [a]nswer
  ✓ BP-029  accepted    ready to merge (verify full+visual passed)      [m]erge
  · BP-033  draft       ready for approval (low risk, 1 node)           [v]iew
RUNNING
  ⟳ BP-032  worker      fast verify, retry 2/5                         3m
READY
  BP-034, BP-035 (unblocked by BP-029 merge)
```

Slash commands stay for direct control, but the default loop is: open, handle the top item, repeat. Each item offers only legal next actions, as the base spec already intends.

### 4.2 Have the work ready before you ask

**D-14: Background pre-work.** While you read one item, the CLI prepares the next:

- When a blueprint is approved: build its context pack, prepare its worktree slot, and start the warm build.
- While a worker runs: build the reviewer's pack layers 1 to 4.
- While you read a review: run the pre-review checks (D-07) on the next implemented blueprint.
- During intake: the architect drafts the clear blueprints while open questions wait on you.

None of this needs extra state: it is file work, and it is safe to throw away.

### 4.3 Approvals that take seconds

The approval view puts the decision first: risk tier, nav nodes touched, impact list (`used_by`), ADRs cited, open questions, then acceptance criteria. The full blueprint is one key away. Keys: approve, edit (opens your editor), split, reject with a reason. A rejection reason goes back to the architect as input.

### 4.4 Interruptions only when they help you

- Notify (Windows toast) on: escalation, ready to merge, open questions. Never on progress.
- Progress streams as one line per phase ("worker: editing 3 files", "verify fast: 2 errors"), not raw model output. The transcript path is always available.
- An escalation summary always answers: what was tried, what still fails, and the decision you need to make (narrow scope, change approach, or take over).

### 4.5 Interactive sessions without context switching

**D-16: Run interactive roles inline through the Claude Agent SDK earlier than planned.** Launching a separate Claude Code session for `/create` and `/init` means switching windows and losing the CLI's validation loop until the session ends. Python-first already points to the Agent SDK. Running the architect conversation inside `daedalus` keeps intake, questions and drafting in one place, with the CLI validating files as they appear. Keep the "open in Claude Code" option for long design sessions.

### 4.6 Low cost to stop or undo

- Every transition is a git commit plus an event, so `daedalus undo` reverts the last transition.
- Cancelling a running worker is always safe because it works in its own slot.
- Dropping back to manual at any point still works, as the base spec requires.

### 4.7 Fast first value

`/init` should take under ten minutes on SSDM. Generated nav (D-06) makes that realistic: the skeleton comes from the module files, and the architect only writes purposes and the profile. You confirm both on one screen.

---

## 5. Revised roadmap

The base roadmap stays. These changes move work earlier where it reduces later rework:

| Stage | Adds |
|---|---|
| v0 (manual) | Schemas for frontmatter; `mark` script (D-01); events log by hand or via the script (D-02); golden set begins (D-12) |
| v1 (CLI) | Pack builder with ordering and budgets (D-04, D-05); `nav sync` (D-06); verify parsers for UBT and shaders (D-08); pre-review checks (D-07); inbox (D-13) |
| v2 (loop) | Harness adapters (D-15); tiered verify (D-09); warm slots (D-10); gate policy (D-11); background pre-work (D-14); Agent SDK intake (D-16) |
| v3 (parallel) | Delta-based knowledge merges (D-03), required before two workers run at once |

## 6. Decisions to confirm

| ID | Decision | Recommendation |
|---|---|---|
| D-01 | The CLI owns status; agents never edit it | Accept |
| D-02 | `events.jsonl` per blueprint | Accept |
| D-03 | Knowledge changes as deltas, applied on merge | Accept (required for v3) |
| D-04 | Fixed, cache-friendly pack order | Accept |
| D-05 | Token budgets per pack layer | Accept |
| D-06 | Generated plus curated nav layers | Accept |
| D-07 | Deterministic pre-review | Accept |
| D-08 | Compacted verify errors | Accept |
| D-09 | Tiered verify | Accept |
| D-10 | Warm worktree slots | Accept for UE projects |
| D-11 | Gate policy by risk tier (auto-approve low risk from intake) | Your call: trades a safety check for speed |
| D-12 | Replay evals from v0 | Accept |
| D-13 | Inbox as the default screen | Accept |
| D-14 | Background pre-work | Accept in v2 |
| D-15 | Harness adapter interface | Accept |
| D-16 | Agent SDK for interactive roles in v2, not "later" | Accept |
