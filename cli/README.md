# daedalus CLI (v1)

One entry point for a repo that has `.daedalus/` in it. It drives the architect, worker and reviewer through their harnesses (Claude Code, Codex), checks every file they produce, and offers only the next legal step.

## Install

```powershell
uv tool install --editable <path to this repo>\cli
```

Editable means source changes apply without reinstalling. Run `daedalus` from anywhere inside a repo that contains `.daedalus/`.

## Requirements

Run **`daedalus doctor`** in a repo: it checks each of these and prints the fix for anything missing (`--login` also makes one tiny call per agent CLI to prove the login).

| Needs | For | Install |
|---|---|---|
| git | code ids, diffs, scope checks | `winget install Git.Git` |
| uv | installing and updating daedalus | `powershell -c "irm https://astral.sh/uv/install.ps1 \| iex"` |
| Claude Code, signed in | the architect and the reviewer | `irm https://claude.ai/install.ps1 \| iex`, then `claude` and `/login` |
| Codex CLI, signed in | the worker | `npm install -g @openai/codex`, then `codex login` |
| rtk (optional) | only if your `~/.codex/AGENTS.md` tells agents to use it | Headroom installs it in `~/.headroom/bin`; Daedalus puts that on its agents' PATH, add it to your own PATH for other tools |
| Headroom (optional) | only when a role has `proxy: headroom` or `ab` | `uv tool install headroom-ai` |
| the project's own tools | the verify tiers in `project.md` | the doctor checks each tier's program exists |

Install the CLI itself from a normal terminal, not from inside a packaged app (see Known limits).

## Visual work

Tag a blueprint `tags: [visual]` when it's judged by how it looks (UI, rendering, materials, textures). It then:

1. **Runs at high risk.** The worker gets the top routing tier (Astra low in the default table) with nothing above it to escalate to, and the high-risk gates apply.
2. **Gets captured.** If `project.md` has a `capture` verify tier, it runs with the machine tiers. Its commands render off-screen or headless and save images in `$DAEDALUS_CAPTURE_DIR` (`$DAEDALUS_BP` names the blueprint). Daedalus keeps the newest 4 (`visual.max_captures`) on the verify event. A capture tier that writes no images fails.
3. **Is reviewed with its captures.** The reviewer opens each image once, alongside the diff.
4. **Gets your look last.** Human tiers (`visual`) now come after the reviewer accepts and before merge: the dashboard shows **Needs your check**, a pass goes straight to the merge question, and a fail sends your note back to the worker. Merge is refused until it passes.

How a project captures is written in `.daedalus/visual.md` (template in `templates/visual.md`): the commands, what to look at, baselines, and a Learned section agents add to. It goes into the pack only for visual blueprints. Nothing ever drives the screen, mouse or keyboard.

The review pack is grouped by nav node for every blueprint: each node's purpose, its files' diffs and new contents together, so the reviewer judges related edits in one pass.

## Keeping tokens down

Each agent turn re-sends the whole conversation, so a run costs roughly turns x context. Daedalus works on both:

- **Lean sessions.** Agents run without your MCP servers, skills, plugins and slash commands, with only the tools their role uses (Claude: `--strict-mcp-config --disable-slash-commands --tools ...`; Codex: plugins, apps and your config's MCP servers off for the run). Per-machine sections move out of Claude's system prompt so it stays cached across calls. Measured on one call: the fixed context went from 43.6k to 7.2k tokens. `lean: false` on a role gives it your full setup.
  - **Keeping things a project needs:** list them under `lean.keep` in config.yaml for every role, or as `keep: {...}` on one role's line (lists add up): `mcp` (server names from `~/.claude.json`, this repo's `.mcp.json` or your Codex config), `tools` (extra Claude built-ins like `WebFetch`), `skills: true` (Claude's skills and slash commands), `codex_features` (like `browser_use`, or `plugins` for a plugin's server). Kept MCP servers are pre-approved for headless runs. `daedalus doctor` flags names it can't find. Each server costs its tool list on every turn: tokensave alone took a call from 7.2k to 33.5k tokens, so keep a server on the one role that uses it.
- **Auto mode.** Claude runs with `--permission-mode auto` (its classifier approves safe actions and refuses risky ones), Codex with its automatic approval reviewer (`approvals_reviewer = "auto_review"`, what `--approve-for-me` does), so a headless run doesn't stall on a prompt nobody can answer. `permission_mode:` or `auto_review: false` on a role changes it.
- **Shared pack prefix.** The manual, invariants, ADR index, project and nav index come first and are the same for every role; the role file comes after. The architect and reviewer use the same tool list, so on the same model they share that cached prefix.
- **Short prose for low-risk work.** Low-risk and patch packs ask the worker and reviewer for a few bullets instead of paragraphs (output tokens cost several times input). Code and tests are unchanged. `limits.terse: false` turns it off.
- **API digests.** The worker's pack lists each nav node's declarations (functions, classes, signatures) as they are now, up to `pack_budgets.digest` tokens per node (1200), so it doesn't open files to find names. Python, C/C++ headers, HLSL, TS/JS, C#, Rust and Go. `limits.digest: false` turns it off.
- **Resume across related blueprints.** A blueprint's first worker run continues the session of a related one (it's `blocked_by` it, or they share a nav node or intake) when that run finished cleanly on the same model within two hours and used under 35% of the window. Only that blueprint's part of the pack is sent. Never two hand-offs in a row. `limits.resume_across: false` turns it off.
- **Housekeeping on a smaller model.** Architect calls that only edit a doc as you told them (applying a chosen option, filling gaps) run on `routing.architect.housekeeping` (Sonnet low). Breakdowns, drafts, plans and blocked-work options stay on the architect's model.
- **The pack is sent once.** It goes in on stdin, and agents are told not to re-read the saved copy.
- **Retries resume.** After a verify failure or a change request, the worker's last session continues with only what changed (the compacted errors, the review, your answers), instead of a fresh run that re-reads the pack and the repo. Same model only, after a clean finish, at most `limits.max_resumes` times in a row (default 2). `limits.resume: false` turns it off.
- **Named files come in the pack.** Small files the blueprint names (worker) or the diff changed (reviewer) are included as they are now, within `pack_budgets.files` (8000 tokens), so they cost one cached prefix instead of a turn each.
- **Simple requests take one architect call.** When `/create` comes back as a single blueprint with nothing to ask, it's drafted in the same call.
- **Context caps.** A run whose context passes `limits.max_context_pct` of the model's window (50%) is stopped before every later turn re-sends all of it. The worker then starts once more in a fresh session with a short handover: the files already changed and the stopped run's last words, not its history. A second cap stops it for you. A retry or hand-off resumes a session only if it used under `limits.resume_max_context_pct` (35%).
- **Architect packs stay in budget.** The repo-wide lists in an architect pack (open blueprints, plans) shrink to ids and titles past the budget, related blueprints first, at most 30 rows each. If the pack is still over, it's sent with a note naming the layer.
- **Step caps.** `limits.max_steps` (worker 60, reviewer 25, architect 30) stops a run going in circles and hands it back to you.
- **Model changes need your OK** (see `routing`). Switching models costs one uncached first turn, about one pack.
- **Context is tracked.** The run panel shows the context in use against the model's window (`context 45k/475k (9%)`; `~` marks Codex, which is estimated because Codex reports usage once per turn). `/metrics` shows each call's peak context, % of the window and how many times it was re-sent, and warns past 60% of the window or above about 25 re-sends. Windows come from `~/.codex/models_cache.json` and Claude's 1M, or `context_windows:` in config.
- **Effectiveness per token.** `/metrics` and the Headroom A/B show tokens per accepted blueprint, which counts retries.

## Use

`daedalus` opens the **dashboard**: every open blueprint with a plain status (Draft, Needs answers, Planned, In progress, Built, Needs your check, Blocked, Ready to merge, Waiting), what is running now, your plans, and recent work. Empty, it asks what you want to work on. After every action it comes back to the dashboard.

- **Type an id** (`BP-003`, `INTAKE-002`, or a plan's name) to open it: why it's where it is, a recommendation and a choice of options. **Enter takes the recommended option**, a letter picks another, or type your own answer. A blocked blueprint offers the architect's options; your answer is written under the blueprint's Decisions and it's unblocked. A draft offers approve-and-execute; a built one asks for your visual check; an accepted one offers the merge.
- **`/execute [BP]`** runs everything planned (or one blueprint) through worker, verify and review. Anything Claude or Codex asks along the way, and your visual checks, come up right there as the same choice of options.
- **`/create <idea>`**, or just type what you want in plain words: the architect reads the repo, proposes the breakdown and asks its follow-up questions; then it drafts the blueprints and you approve and execute them in one step.
  - Daedalus creates each blueprint from its breakdown row before the architect fills it in: a short title (the full row text goes to the architect as the scope), risk from the row's risk column, `tags: [visual]` when that column says visual, `blocked_by` from the ids or the A/B/C letters the breakdown uses, the epic of the work it builds on (its folder goes there too), and intake refs.
  - A drafting call gets 20 + 25 steps per blueprint and is told its budget, so it writes each blueprint before reading further. If it still runs out, the drafts aren't offered for approval: the recommended option is to have the architect finish them (on its own model, 50 steps each).
- **`/patch <tiny fix>`** goes straight to the worker with your words as the whole brief: no architect call, approved because you asked for it, reviewed by a cheaper model (`routing.<role>.patch`, Sonnet low by default). It stays low risk and can't be visual. If the change touches more than `limits.patch_max_files` files (5), the pre-review fails and tells you to `/create` it instead.
- **`/plan <idea>`** starts a plan document in `.daedalus/plans/`, or changes the one you mean ("add to the rewrite plan that we should include ..."). A plan becomes blueprints when you open it and pick "Turn it into blueprints".

Questions from any agent use one format (a numbered question, lettered options, one marked `(recommended)`; see `DAEDALUS.md`), so they always appear as a choice of options. These architect calls run headless (`claude -p`) with file edits and `daedalus new` allowed. Every command also works one-shot (`daedalus status`, `daedalus execute BP-001`, `daedalus open BP-003`, `daedalus verify BP-001 full`); `/help` shows the shell's verbs, `/commands` the full list.

**`/run <BP>`** (what `/execute` uses for each blueprint) drives a blueprint unattended: worker, then the pending machine verify tiers, then the scripted pre-review and the reviewer, and around again on a verify failure or change request, inside the retry and review caps. It stops with one line, `NEEDS YOU: ...` or `STOPPED: ...`, when the blueprint needs a human (a draft, a human tier, a merge, an escalation) or stops moving. **`/record <BP> visual pass|fail --note "..."`** records your verdict for a human tier; a failing note goes into the worker's next pack.

A status changed by hand in a blueprint file no longer matches its `events.jsonl`, and every status change and `run` refuses it until it's put back.

| Command | Does |
|---|---|
| `daedalus setup [folder] [--init\|--no-init] [--no-git] [--core PATH]` | Puts Daedalus into a project (run it outside one): copies the core `.daedalus/` in, adds the pointer block to `AGENTS.md` and `CLAUDE.md` (kept, or created), and runs `git init` if the folder isn't a repo. No tokens. With 5 or more source files it's an existing codebase, so it offers `init`; otherwise it writes a starter `project.md`. Refuses a folder that already has `.daedalus/` or isn't the repo root |
| `/init` | The architect profiles an existing codebase: drafts `project.md` (stack, verify commands, conventions, no-go zones) and one nav node per module, and asks what it can't tell. One Claude session |
| `/status` | Inbox: what needs you, what's in flight, what's ready |
| `/run <BP>` | Drive a blueprint unattended until it needs you |
| `/record <BP> <tier> pass\|fail [--note]` | Your result for a human tier |
| `/create <text or file>` | New intake with the message verbatim; the architect breaks it down (interactive) |
| `/approve <BP or INTAKE>` | Shows the decision view (risk, nodes, impact, ADRs, criteria), then approves |
| `/draft <INTAKE>` | Architect drafts every blueprint in an approved breakdown |
| `/work <BP> [--interactive]` | Builds the worker pack, runs the worker (headless by default), marks `implemented` if the worklog and nav delta are valid |
| `/verify <BP> [tiers]` | Runs the pending gate tiers from `project.md`, compacts errors, records results; human tiers show the checklist and ask |
| `/precheck <BP>` | The scripted pre-review: scope, nav delta, ADRs, gates on current code, criteria |
| `/review <BP>` | Pre-review, then the reviewer writes `review-N.md`; the verdict moves the status |
| `/merge <BP> [--push\|--no-push] [--leave-out F ...]` | Marks merged, applies the nav delta (gotchas, routes) and commits only that blueprint's files (what its worker changed, its records, the nav it updated) with a message from its title, goal and review. Files that already had your changes when the worker edited them are flagged, and the dashboard asks whether to include them. Pushes per `git.push` (`ask` asks on the dashboard, `auto`, `never`) |
| `/push` | Pushes the current branch to `git.remote` (sets the upstream the first time; never forced). The dashboard header shows the branch and how many commits are waiting |
| `/btw [BP] <words>` | A quick chat, like asking in passing. Without an id the architect answers about the project; with a reviewed blueprint (`/btw BP-001 why issue 3?`) its reviewer answers about its review. Read-only (it can look things up but never edits), low effort, up to 15 steps a turn. Follow-ups continue the same session; Enter on its own ends it. When what you said points at work ("I don't like this feature"), the answer ends with a suggestion as the usual choice: create a blueprint, a patch, a plan, a change to that blueprint, or nothing, and picking one runs the normal flow with its gates |
| `/requeue <BP>` | Puts a stopped or escalated blueprint back to Planned without a new approval, but only when its text is exactly what you approved, none of its worker's edits are still in the checkout, and it isn't waiting on an answer. Otherwise it says why it needs you. The dashboard offers it as "Back to the queue" on a blueprint that qualifies |
| `/cleanup [--yes] [--days N]` | Lists, then with `--yes` does: delete merged `bp/` branches (`git branch -d`, so unmerged ones are refused), prune stale worktree records and deleted remote branch refs, drop run transcripts, packs and logs older than `git.cache_days` (14) |
| `/resume <BP>` | Recent events, blocked/handoff notes, latest review, next step |
| `/watch [BP]` | Follow a run in progress from another terminal (Ctrl-C stops watching, not the run) |
| `/replay [BP] [n\|list]` | Replay a finished run step by step; 1 is the latest |
| `/pack <BP> [role]` | Builds a context pack and shows tokens per layer against budget |
| `/nav check\|sync\|impact` | Paths and coverage; recompute edges from `#include`s; downstream nodes |
| `/doctor [--login]` | Checks git, the agent CLIs and logins, rtk, Headroom and the verify programs, with fixes |
| `/proxy [status\|start\|stop]` | The Headroom proxy: whether it answers, tokens it has saved, which roles use it |
| `/metrics [BP]` | Tokens, cache %, spend, orientation, tool output, failed commands and raw builds per blueprint, plus "worth a look" hints. With a BP: one row per agent call and its largest outputs |
| `/mark`, `/note`, `/call`, `/new` | Direct state changes, notes, manual usage, templates |

Add `--dry-run` to any model command to see the exact harness command, pack size and prompt without running it.

## What you see

- **The board** (`/status`, and when the shell opens): blueprints grouped into NEEDS YOU, IN FLIGHT, READY and OTHER. Each row shows a stage strip (`●●●◉···`), its gate tiers (`✓` passed, `↻` passed on older code, `✗` failed, `·` not run), the tokens or dollars spent, and the next step.
- **The live run panel** (headless `/work`, `/review`, `/draft`): the stage strip, then elapsed time, tokens, cache hit rate, context size and cost. Below that, a feed of every read, edit, command and search as it happens. Edits outside the blueprint's nav nodes are flagged `⚠ outside scope` as they happen. The panel also shows the agent's plan and its latest message. Ctrl-C stops the agent cleanly and leaves the blueprint where it was.
- **The summary card** after each run: the outcome, files changed with `+/−` counts and scope flags, failed commands, any `## Blocked` notes from the worklog, and the next step.
- **The verify view**: one row per command in the tier (spinner, time, line count, last line), and compacted `file:line: message` findings as they are parsed. Human tiers show their checklist in a panel.

Outside a terminal (pipes, logs) every view prints plain lines instead.

## Token metrics

Each headless call stores a `metrics` block on its `call` event. Calls logged before metrics existed are recomputed from their transcripts.

| Metric | Meaning | When it's high |
|---|---|---|
| orientation | Steps before the first edit to code outside `.daedalus/` | Over 10: the pack or the nav node's Entry and Gotchas don't say where to start |
| tool out | Estimated tokens (chars / 4) that command output and tool results put into context | One big output dominates: see the largest outputs in `/metrics BP` |
| raw builds | Commands that run a verify-tier program (e.g. `Build.bat`) outside `daedalus verify` | The full log went into context; the live panel flags them as they happen |
| failed commands | Commands with a non-zero exit | Each one costs a turn that re-sends the whole context |
| cache % | Cached share of input tokens | Under 50% on a big call: something in the pack changes between calls |

## Headroom A/B

Set a role's `proxy:` in `config.yaml`:

- `off` (the default) sends calls straight to the provider.
- `headroom` sends every call through the [Headroom](https://github.com/chopratejas/headroom) proxy.
- `ab` assigns each blueprint to one arm, Headroom or off, from a stable hash of its id. It stays there for its whole life, so retries and review cycles never mix arms.

`--proxy off|headroom|ab` on `/work` or `/review` overrides the setting for one call.

- **Routing is per child process.** Claude gets `ANTHROPIC_BASE_URL`. Codex gets `-c model_provider=...` overrides, with `requires_openai_auth` when you sign in with ChatGPT. Your global Codex and Claude config is never touched.
- **The proxy** listens on `127.0.0.1:8787`, set under `proxy.headroom` in config. With `start: auto`, Daedalus starts it when a call needs it and leaves it running. `daedalus proxy status|start|stop` manages it, and `stop` only stops a proxy Daedalus started. If it can't be reached, the call is refused before the blueprint's status changes. A silent fallback would mislabel the data.
- **Each call records** its arm (`proxy`, `proxy_reason`) and the proxy's own count of tokens saved during the call (`proxy_saved_tokens`, read from its `/stats`).
- **`daedalus metrics --ab`** compares the arms per role:
  - input and output tokens per call, cache %, orientation, failed commands, time and spend;
  - per blueprint: verify failures per worker run, first-pass accept rate and review cycles.

  It won't call a result until each arm has 5 or more blueprints, and it flags it when Headroom's arm fails verify noticeably more often.

Keep the reviewer off: compression is lossy, and the reviewer should read the exact code. Calls logged before this existed count as `off`.

Programs that count as raw builds come from `project.md`'s verify tiers, skipping generic ones like `powershell` or `python`, plus any listed under `raw_commands:` in `config.yaml`.

## How it works

- **The file is the handoff.** After each agent call the CLI checks files (worklog, nav delta, `review-N.md` verdict), never chat output. Status only changes through the rules in `state.py`.
- **Packs** (`.daedalus/.cache/packs/`) are ordered most stable first and checked against `pack_budgets`. Headless calls get the pack on stdin; interactive ones get a prompt pointing at the file.
- **Code identity** for verify is `HEAD` plus a hash of uncommitted changes outside `.daedalus/`, so recording events never makes a verify result stale, but editing code does.
- **Calls are logged** to the blueprint's `events.jsonl` with tokens, cost (Claude), duration and transcript path. Transcripts and raw verify logs live in `.daedalus/.cache/` (gitignored).
- **One event model for both harnesses** (`events.py`). Claude runs with `--output-format stream-json --verbose` and Codex with `exec --json`. Each line is written to `.cache/runs/<BP>-<role>-<time>.jsonl` as it arrives, next to a `.meta.json`. `watch` tails that file and `replay` re-reads it.

## Config keys it reads (`.daedalus/config.yaml`)

`roles.<role>.{cli, bin, model, effort, permission_mode, sandbox}` (`bin` pins the exact executable instead of searching PATH), `routing.<role>.<low|med|high>.{model, effort}` (model and effort by blueprint risk, shown as "runs on: ..." in the approval view; a worker that failed verify twice or got changes requested stops as **Needs your call**, and only steps up a tier when you agree, recorded as a `route` event), `effort_by_risk` (used only for roles with no routing), `limits`, `verify_gates`, `human_tiers` (default `[visual]`), `warnings_fail`, `pack_budgets`, `base_branch`, `nav.{cover, ignore}`. Codex workers default to `--sandbox workspace-write`; a project whose build writes outside the repo (Unreal's host project) may need `roles.worker.sandbox: danger-full-access`.

## Known limits

- Token counts in packs are estimates (about 4 characters per token).
- Not yet built: parallel workers, worktree slots, the health check and gardener, notifications.
- On Windows, install from a normal terminal. A process inside a packaged (MSIX) app, such as the Claude desktop app's agent shell or the Python install manager's `python`, gets a private, virtualized copy of `%APPDATA%`. The tool environment then lands where your terminal can't see it, and `daedalus` fails with "uv trampoline failed to canonicalize script path". Fix: run `uv tool install --editable <path>\cli --force` from Windows Terminal or the app's Terminal panel.

## Tests

```powershell
uv run python tests/test_parsing.py
uv run python tests/test_ui.py
uv run python tests/test_proxy.py
uv run python tests/test_dash.py
uv run python tests/test_routing.py
uv run python tests/test_savings.py
uv run python tests/test_visual.py
uv run python tests/test_patch.py
```

`tests/fixtures/codex-exec.jsonl` is a real (sanitized) Codex stream. `claude-stream.jsonl` follows the documented stream-json shape and isn't yet checked against a live Claude run. `fake_agent.py` replays a stream, so the harness can be tested without a model.
