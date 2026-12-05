# Daedalus

A file-based software factory for AI agents. You say what you want; an **architect** (Claude) turns it into
blueprints and asks what it can't settle, a **worker** (Codex) builds each one, the project's own build and tests
verify it, and a **reviewer** (Claude) checks it against the blueprint. You hold the gates: approving work,
answering questions, looking at anything visual, merging and pushing.

Everything lives in plain files inside your repo (`.daedalus/`): blueprints, decisions, the navigation map of
the code, every event. Nothing is hidden in a service, so any agent or person can read where things stand,
and git keeps the history.

```
you ── /create "add an edit command" ──▶ architect: breakdown + questions ──▶ you answer (Enter = recommended)
                                                    │
                                                    ▼
          blueprint (goal, acceptance criteria, nav nodes, risk) ──▶ you approve ──▶ /execute
                                                    │
        worker (Codex, sandboxed) ──▶ verify tiers (build, tests, package) ──▶ reviewer (Claude) ──▶ accepted
                                                    │
                                 your visual check, if it's visual ──▶ /merge: commits only its files ──▶ /push
```

## What's in this repo

| Path | Is |
|---|---|
| [`cli/`](cli/) | The `daedalus` command: dashboard, agent harnesses, verify, routing, git. [Its README](cli/README.md) is the full reference |
| [`core/.daedalus/`](core/) | The drop-in folder you copy into a repo: manual, roles, templates, default config. [How to install it](core/README.md) |
| `Daedalus Agent Software Factory Spec.md` | The original spec |
| `Daedalus Spec - Analysis and Optimization.md` | The design decisions behind the layout (D-01 to D-16) |
| `assets/` | Logo work in progress |

## Quick start

Requirements: git, [uv](https://docs.astral.sh/uv/), [Claude Code](https://claude.com/claude-code) signed in
(architect and reviewer), the [Codex CLI](https://github.com/openai/codex) signed in (worker), and whatever your
project builds and tests with. `daedalus doctor` checks all of it and prints the fix for anything missing.

```powershell
git clone https://github.com/samjahraus/Daedalus
uv tool install --editable .\Daedalus\cli
```

Then, in your project's root folder (new or existing):

```powershell
daedalus setup
```

It copies `core/.daedalus/` in, adds the Daedalus pointer to `AGENTS.md` and `CLAUDE.md` (creating them if
needed, keeping what's there), and makes the folder a git repo if it isn't one. It costs no tokens.

- **Existing codebase:** setup offers to run `daedalus init` next. The architect reads the code and drafts
  `.daedalus/project.md` (stack, conventions, build and test commands per verify tier) and the nav map of the code.
- **New project:** nothing to profile yet, so setup writes a starter `project.md`. Fill it in as the project
  takes shape (at least the build and verify commands before the first blueprint runs).

Review `project.md` and set `confirmed: true`, run `daedalus doctor`, then `daedalus`.

## Using it

`daedalus` opens a dashboard of every open blueprint with a plain status (Planned, In progress, Needs your
check, Ready to merge ...). From there:

- **Steer it in plain words**, like talking to a project manager. Daedalus itself (a small read-only call on
  Sonnet, `roles.daedalus`) reads what you say with the board in front of it and does it right away: "approve
  BP-003 & 004", "drop the copies" (undo with "restore"), "BP-001 looks good, merge it", "give me the
  questions for BP-002" (a wizard). Your words are the go-ahead; it does only what you asked, then looks at
  what happened and finishes the job or tells you what's left. Its questions stay in the **For you** block at
  the bottom until you answer them. Design and code go to the architect: new work becomes a `/create`.
- **Wizards** take a letter, Enter for the recommended option, or your own words, always.
- **`/create <idea>`**: the architect proposes blueprints and asks its questions as a choice of options.
  **Enter takes the recommended one**, a letter picks another, or type your own.
- **`/execute`** runs everything planned, in dependency order, in the background: keep steering meanwhile, and
  For you shows when something needs you (`/stop` stops it).
- **`/patch <tiny fix>`** goes straight to the worker for small, low-risk changes, with no architect call.
- **`/plan <idea>`** writes or edits a plan document.
- **Type an id** (`BP-003`) to see why it's where it is and what to do next.
- **`/btw <words>`** is a quick chat with the architect, or with a blueprint's reviewer (`/btw BP-001 why
  did you flag that?`). If it points at new work, it offers to create it.
- **`/merge`**, **`/push`**, **`/cleanup`** handle git: a merge commits only that blueprint's files.

Every command also works one-shot (`daedalus execute BP-001`, `daedalus merge BP-001 --push`), so your own AI
session can drive Daedalus too.

## Design choices

- **Speed with checks and balances (the feature flow).** You look a feature's blueprints over once and any yes
  approves them all. Each is then built, verified and reviewed by a different model, and committed locally when
  the reviewer accepts it, so the next one starts without waiting on you. You take one look at the built
  feature, and pushing is yours. It stops for you only on a real problem (a blocked worker, verify still failing
  after its retries, a model step-up, which always asks). Every blueprint is its own commit, so any one can be
  undone. `flow: blueprint` in config brings back gates on each blueprint. Agents never edit a status; every
  change is checked against its event history.
- **Tokens are budgeted.** Agents run lean (no MCP servers, skills or plugins of your own unless the project
  keeps them), get one context pack with the files they need, resume sessions instead of re-reading, and stop at
  step and context caps. Measured on a small feature: about 284k tokens and $0.36 end to end.
- **Routing by risk.** Each blueprint's risk (patch, low, med, high, or `visual`) picks the worker's and
  reviewer's model and effort, from `routing:` in config.
- **Never drives your screen.** Visual work is checked from off-screen captures and your own look; no agent
  moves the mouse or keyboard.
- **Auto mode.** Claude runs in its auto permission mode and Codex with its automatic approval reviewer, so
  headless runs don't stall on prompts nobody can answer.

## Status

Early: being piloted on two Unreal Engine plugin projects. The CLI is tested offline (scripted fake agents)
and in real trials; expect rough edges, and see the [CLI README](cli/README.md) for known limits. Windows is the
main platform so far.

## License

[MIT](LICENSE)
