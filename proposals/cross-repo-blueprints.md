# Proposal: blueprints across repos

Status: agreed with Sam 2026-12-07 (all four questions answered A, see Decisions). Nothing here is built yet.

## The case

Kalopsia splits into an engine repo (`Kalopsia_Engine`) and one repo per app (Materia first), per the engine's
ADR-005. The app's Cargo workspace names engine crates by sibling path (`../Kalopsia_Engine/crates/...`), so an
engine edit on disk builds into the app at once. A feature such as "a new Materia node plus the engine compute
op it needs" is two blueprints: one in the engine, one in the app, the app's waiting on the engine's.

Today each repo has its own `.daedalus/`, and a blueprint can only name, edit, verify, review and merge inside its
own repo. `blocked_by` resolves ids with `state.get(repo, id)`, which only looks under the local `work/`.

Three facts about how Daedalus already works shape the design:

- **Workers work in place.** No worktrees: a blueprint's edits sit uncommitted in the checkout until merge, and a
  dependent may start once its blocker is `accepted` (`DONE_FOR_DEPS`). With sibling path dependencies the same
  holds across repos for free: the app build reads whatever the engine checkout holds, committed or not.
- **The feature flow commits on accept.** An accepted blueprint is committed locally straight away, so "engine
  accepted but not merged" is a short window in the feature flow and a long one only in the blueprint flow or
  when Sam holds a merge.
- **Verify passes are tied to `code_id`** (HEAD plus a hash of uncommitted changes, `.daedalus/` excluded), per
  repo. An app pass knows nothing about the engine code it built against. That is the main gap to close.

## Recommendation in one paragraph

Each repo keeps its own ledger. A repo declares its neighbours by alias in `config.yaml` (`links: {engine:
../Kalopsia_Engine}`), and a blueprint names another repo's blueprint as `engine:BP-016`, in `blocked_by` and
anywhere else an id goes. Status is always read live from the other repo's files, never copied, so there is
nothing to go stale except the reference itself, which `doctor` checks. An app blueprint may start once its
engine blocker is accepted and builds against the engine as it is on disk; its verify passes record the
engine's tree id, so any later engine change makes them stale; it may merge only after the engine blocker is
merged, and its commit names the engine commit it was built against. The worker gets the engine blueprint's
goal, contract and nav delta in its pack and may not edit the engine. The architect can write the linked pair
in one step from the app repo, each blueprint landing in its own ledger.

## 1. Naming a blueprint in another repo

**Recommended: `<alias>:BP-NNN`, the alias declared per repo in `config.yaml`.**

```yaml
# app repo's .daedalus/config.yaml
links:
  engine:
    path: ../Kalopsia_Engine                       # relative to the repo root, like the Cargo path dependency
    url: https://github.com/samjahraus/Kalopsia_Engine.git   # where to clone it from when it isn't here
```

- The alias is local, like a git remote name. Renaming `C:\Kalopsia\Kalopsia` to `Kalopsia_Engine` edits one
  line per app repo; no blueprint changes.
- Ids stay numbered per repo. `BP-016` alone still means this repo's BP-016.
- `blocked_by: [BP-003, engine:BP-016]` mixes local and linked blockers.
- **Every link names its git repo** (`url`), so a fresh machine or clone can get the neighbour. When `path`
  doesn't exist, Daedalus never guesses: `doctor` and every command that needs the link say so, with the fix
  (`daedalus links --clone`). `daedalus links` lists each link: its path, whether it is there and is a git repo
  with a `.daedalus/`, its branch, and whether its `origin` matches `url`. `--clone` clones the missing ones into
  their `path` (it asks first; it only clones, never pushes or creates a remote). A link without `url` is allowed
  while the neighbour has no remote yet; `doctor` warns about it.
- Links are not directional. The engine lists its apps the same way (`links: {materia: ../Kalopsia_Materia}`)
  only so it can show who waits on it; it never builds against them.

Rejected:

| Option | Why not |
|---|---|
| Globally unique ids (one number sequence across repos, or UUIDs) | Needs a shared counter or unreadable ids; every existing BP-NNN would have to change |
| The folder name as the prefix (`Kalopsia_Engine:BP-016`) | Breaks on every rename; the engine rename is already pending |
| An absolute path in the reference | Machine-specific; the repos are public and may be cloned elsewhere |

## 2. Where the shared knowledge lives

**Recommended: no shared registry. Each ledger holds its own blueprints; references point one way (the app names
the engine blueprint) and the reverse view is computed by scanning linked repos.**

- The engine blueprint gets an informational back-link, `for: [materia:BP-004]`, written when the pair is
  authored together (section 3). It changes nothing in the engine's flow; it is there so the engine's board can
  say why the blueprint exists without scanning.
- A linked status is read from the other repo's `blueprint.md` and `events.jsonl` each time it is needed. It is
  never cached in the referring repo, so it cannot drift.
- Stale references are what can go wrong, and `doctor` checks them (section 5): an unknown alias, a link path that
  doesn't exist or has no `.daedalus/`, an id that no longer resolves, a blocker that was abandoned, a cycle
  across repos, a `for:` back-link the app blueprint no longer matches.

Rejected:

| Option | Why not |
|---|---|
| A registry in `Kalopsia_Shared` | A third repo that must be committed in step with two others; it duplicates status, which is the thing that goes stale; Shared holds brand, legal and playbook, not work state |
| A user-level index (under `~/.daedalus/`) | Not in git, so a fresh clone or a second machine loses it; workers in a sandbox may not see it |
| Mirror the engine blueprint into the app ledger | Two copies of one blueprint, edited in two places |

## 3. What the app worker learns, and authoring the pair

**The worker's pack.** Layer 4 (warm) gets an "Upstream" block per linked blocker:

- the engine blueprint's Goal, its contract section (Approach or an `## Interface` section when it has one) and its
  acceptance criteria;
- its `nav-delta.yaml` (new nodes, entry points, gotchas), which says what the engine change added;
- the list of engine files it changed, and the public signatures from the digest of the engine nodes it touched
  (the digest already exists for local nodes).

Not the engine diff: it is large and the worker should build against the contract, not the implementation. The
app blueprint may also list engine nodes in `nav` as `engine:kalopsia-compute`; they load read-only into the pack.

**The worker may not edit the engine.** Today the scope check only sees the app checkout, so an edit through
`../Kalopsia_Engine/...` would pass unseen. The run snapshots each linked repo's dirty files before and after (the
same `dirty_now` it uses locally); anything the run changed there is recorded as out of scope, and precheck fails
with "this edits the engine: it belongs in an engine blueprint". Worker role text says the same.

**Authoring the pair: yes, from the repo where the feature is asked for.** `create` in the app repo gives the
architect the hot layer of each linked repo too (its `NAVIGATION.md`, invariants and ADR index). Its breakdown may
mark a blueprint `repo: engine`; Daedalus writes that one into the engine's `work/` with the engine's next id, sets
`for:` on it and `blocked_by: [engine:BP-NNN]` on the app one, and shows both in the same quick look. Any yes
approves both. The engine blueprint has to stand alone: it cites engine ADRs and is reviewed with the engine's
pack only, so an app reason never overrides an engine rule.

Rejected: one blueprint spanning both repos (one diff, two commits). It breaks per-repo scope, nav, review against
one set of ADRs and the one-blueprint-one-commit rule, and ADR-005 already says two blueprints.

## 4. Verify and merge order

**Start:** an app blueprint with a linked blocker may start once the blocker is `accepted` or `merged`, the same
rule as in one repo. It builds against the engine as it is on disk.

**Verify records the engine it built against.** Each verify event of a blueprint with linked blockers gets
`upstream: {engine: <tree id>}`. The tree id is a content id of the engine working tree (`git write-tree` on a
throwaway index after `git add -A`, `.daedalus/` excluded), not `code_id`: the same content gives the same id
whether it is uncommitted or committed, so the engine's local commit on accept does not make the app's passes
stale, but any real engine change does. `pending_tiers` treats a pass whose upstream id differs from now as stale.

**Merge:** the app blueprint may move to `merged` only when

1. every linked blocker is `merged`, and
2. the engine tree id equals the one its last passes recorded (otherwise: "the engine changed since BP-004 was
   verified; verify again").

The commit gets a trailer, `Built-against: engine@<sha> (engine:BP-016)`, which is the commit a release pins.

**Push:** `daedalus push` in the app warns when a trailer names an engine commit the engine remote doesn't have yet,
and says to push the engine first. It never pushes the engine itself.

**Order in a run:** when the app's run reaches an approved app blueprint whose engine blocker is approved and not
started, it runs the engine blueprint first, in the engine repo (its own worker, verify, review and commit, its
events in the engine ledger), then continues. Only one background run at a time across linked repos: the run
takes the live lock in both.

## 5. What `status`, the board and `doctor` show

- **status / show:** `blocked_by engine:BP-016 (accepted, Kalopsia_Engine)`. The next step for a waiting app
  blueprint reads "waiting on engine:BP-016 (in review in the engine)". An engine blueprint shows `for
  materia:BP-004 (approved)`.
- **board:** an app card carries a chip "needs engine:BP-016: in review"; an engine card carries "for
  materia:BP-004". A one-line strip names each linked repo with its open count and whether a run is going there.
  No combined board for now.
- **doctor:** per link: the path exists, is a git repo and has `.daedalus/DAEDALUS.md`; it has a `url`, and its
  `origin` matches it (a mismatch is a warning, since the url is only used to clone). Per reference: the alias is known, the id
  resolves, the blocker isn't abandoned, no cycle across repos, `for:` back-links match. Per merged app blueprint:
  its `Built-against` engine commit exists in the engine repo.

## Code changes it would need

Phase 1 (references, order, safety):

- `repo.py`: `links` (`path`, `url`) in the default config; `Repo.linked(alias) -> Repo`, refusing with the
  clone hint when the path is missing; `parse_ref("engine:BP-016")`;
  `tree_id()`.
- `state.py`: `resolve(repo, ref) -> (Repo, Blueprint)` used by `check_preconditions` (`in_progress`) and
  `next_step`; `validate` accepts `alias:BP-NNN` with a known alias; the `merged` precondition (blockers merged,
  upstream tree unchanged); `record_verify` writes `upstream`; `pending_tiers` compares it.
- `cli.py`, `dash.py`, `feature.py`: a `dep_status(repo, ref)` helper in place of the local `status_of` lookups;
  the chips and the linked-repos strip.
- `roles.py`: `work()` snapshots linked repos and records edits there; `merge()` adds the trailer.
- `checks.py`: precheck "linked repos untouched" and "verified against the current engine".
- `pack.py`: the Upstream block; `alias:node` entries in `nav`.
- `gitops.py`: the trailer; the push warning.
- `doctor.py`: the link and reference checks.
- `cli.py`: `daedalus links [--clone]`.
- `core/.daedalus`: DAEDALUS.md (Dependencies), `roles/worker.md` (never edit a linked repo),
  `roles/architect.md`, `config.yaml` (`links:` example), the blueprint template comment on `blocked_by`.
- Tests for each of the above, with two temp repos linked by path.

Phase 2 (one step for the pair):

- `roles.py` `create`/`draft`: linked repos' hot layer in the architect pack; `repo: <alias>` in the breakdown
  writes into the linked ledger with its next id and the back-link.
- `loop.py`: run a linked blocker in its own repo before the app blueprint; the live lock across linked repos.

## Decisions

Sam, 2026-12-07:

1. When the app's run reaches a blueprint whose engine half hasn't run yet, it runs the engine blueprint in the
   engine repo first, then continues.
2. A feature that spans both repos is asked for in the app repo; the architect writes the engine blueprint into
   the engine ledger.
3. Any engine content change makes the app's verify passes stale.
4. Phase 1 is built first; phase 2 after phase 1 has run on a real pair.
5. Every link names its git repo (`url`) so a missing neighbour can be cloned; Daedalus checks that linked repos
   exist locally.

## State of the repos (updated 2026-12-07)

| Repo | Local | Git | Remote |
|---|---|---|---|
| Engine | `C:\Kalopsia\Kalopsia_Engine` | yes, `main` | `samjahraus/Kalopsia_Engine` |
| Materia (new) | `C:\Kalopsia\Kalopsia_Materia` | yes, `main` | `samjahraus/Kalopsia_Materia` |
| Materia (old) | `C:\Kalopsia\Kalopsia_Materia_Legacy` | yes | `samjahraus/Kalopsia_Materia_Legacy` |
| Kalopsia_Shared | `C:\Kalopsia\Kalopsia_Shared` | yes | `samjahraus/Kalopsia_Shared` |

The new Materia repo links the engine with its url (`daedalus links` reports it clean).
