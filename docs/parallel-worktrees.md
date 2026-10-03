# Parallel worktrees workflow

Run several Claude Code sessions at once — one git worktree per task — so concurrent
edits never collide, with [Orca](https://github.com/stablyai/orca) as the surface that
shows every worktree and agent. The `scripts/worktree-*.sh` helpers automate creation,
config propagation, and teardown.

## The model

One invariant makes the whole flow clean: **the main checkout always stays on `main`
and never holds task work.** It is your launcher and merge hub. Every task lives in its
own worktree, on its own branch, driven by its own Claude in its own Orca terminal.

The mirror invariant governs pushes: **a spoke pushes only its own branch** — its
`origin/<branch>` is ephemeral staging, deleted at teardown once merged — and **`main`
is published exclusively from the hub**. The `push-scope-guard` hook enforces both
directions (hard deny on Cursor, advisory elsewhere).

```
~/Repos/ai-toolkit          MAIN CHECKOUT — always on `main`. Launch + merge here.
│
├── Orca  ◄──── `orca worktree create` registers every worktree (your review surface)
│
├─ 42-…  feature/42-…  ◄─ Orca terminal → claude   ┐
├─ 57-…  feature/57-…  ◄─ Orca terminal → claude   │ N isolated tasks
└─ 63-…  feature/63-…  ◄─ Orca terminal → claude   ┘
```

| Concept | Maps to |
|---------|---------|
| One task | one issue → one branch → one Orca worktree → one Orca terminal → one Claude |
| Isolation unit | a git worktree (separate working tree, staging area, `.claude/` gates) |
| Review surface | Orca: every worktree, its agent state and its diff |
| Merge hub | the main checkout, kept on `main` |

## Planning hub and execution spokes

Organize your Claude sessions as one long-lived **planning hub** and many short-lived
**execution spokes**. The hub is a persistent session on the main checkout where you
think, decide, and decompose; it stays read-only on the repo and its output is GitHub
issues. Each spoke is a worktree session that implements one issue under the gates.

```
 PLANNING HUB  (main checkout, one persistent session)   think → decide → write issue
        │  hands off via an issue + start-task
        ▼
 worktree-new.sh N → SPOKE N  (Orca worktree + terminal + seeded claude)  /source → /cycle
```

| Aspect | Planning hub | Execution spoke |
| ------ | ------------ | --------------- |
| Lives on | the main checkout (`main`) | its own worktree + branch |
| Lifespan | long — reused across tasks | short — created, worked, merged, destroyed |
| Touches code | no — explores and decides | yes — gated RED / GREEN / REVIEW / PUSH |
| Produces | GitHub issues + the launch command | commits on the task branch |

The **issue is the contract** between hub and spoke: the spoke starts with a fresh,
focused context containing just that issue, so planning noise never leaks in. When scope
is clear, the `start-task` skill does the handoff in one step — it drafts and creates the
issue, then runs `worktree-new.sh <id> --prompt …` to spawn the spoke and seed its first
message. The `source-task` guard nudges you back to this split if you start coding on the
hub.

## Orca prerequisites

Orca is a prerequisite of this repo and of every synced repo: `worktree-new.sh` and
`worktree-quick.sh` create worktrees with the `orca` CLI and there is no tmux fallback.

- Orca **>= 1.4.218** (`orca --version`); the scripts refuse older versions.
- This repo is registered in Orca (`orca repo add`), and its `orca.yaml` setup hook runs
  `provision-worktree.sh`.
- Orca's **branch prefix is `none`** and **auto-rename is off**, so the branch the script
  renames to `<type>/<n>-<slug>` stays put.
- Claude **trusts the Orca workspaces dir** once: set
  `projects["<workspaces dir>"].hasTrustDialogAccepted` to `true` in `~/.claude.json`
  (trust cascades from a non-home parent; a worktree-by-worktree dialog would block every
  agent, so the script fails loud on `agent-trust-workspace` and never auto-answers it).
- Dispatch runs from an **Orca terminal** with a **bound Run**:
  `orca orchestration run-create --objective "<what this session coordinates>"`. The seed
  prompt is delivered by `orca orchestration worker-start`, which refuses any other caller.

### What Orca shows for a spoke

- **Notifications.** Orca's native agent notifications cover a spoke that is waiting, done or
  asking permission (Settings). ai-toolkit sends none for spokes: the global
  osascript `Notification` hook in `~/.claude/settings.json` is user-owned, so remove it by
  hand to avoid doubles; `hub-notify.sh` only pings drain-level events (`blocked/<N>`,
  warnings, test-budget breaches, drain complete).
- **Step status.** At each cycle step (plan gate, RED, GREEN, review, pushed, CI pending or
  failed, ready, accepted, blocked) `orca_step_status` in `scripts/orca-lib.sh` runs
  `orca worktree set --worktree path:<wt> --comment "cycle: <step>" --workspace-status <column>`,
  so the sidebar shows the step. Columns: `in-progress` while building, `in-review` from review
  onward. It is best-effort and spoke-only; the GitHub `status:*` labels stay. Landing tears the
  worktree down, so there is no `landed` step.
- **Keep awake.** `keepComputerAwakeWhileAgentsRun` is a GUI-only Orca setting (Settings): the
  `orca` CLI has no config command and `orca.yaml` has no key for it. Turn it on before an
  unattended `/afk` window; `/afk` no longer runs `caffeinate`.
- **Agent-session search.** Enable the agent-session index in Orca Settings, then search every
  past session's full text from the app or the CLI: `orca search "<query>" [--scope conversation]
  [--agent claude] [--since <iso>] [--sort newest]`, and `orca search --index-status` to check
  the index.

> [!NOTE]
> The skills and the `planning-hub` rule invoke the helpers at the canonical
> `.ai-toolkit/scripts/` path so the same reference resolves in this checkout and in any
> synced target. `sync-to-repo.sh` installs them there (see
> [Installing into another repo](#installing-the-workflow-into-another-repo)); the
> ai-toolkit checkout gets them by syncing into itself. The hub commands run on the main
> checkout, where `.ai-toolkit/scripts/` lives — spokes never invoke them directly.

## The scripts

| Script | Role |
|--------|------|
| `scripts/worktree-new.sh` | Dispatch one task: `orca worktree create`, rename the branch, provision, launch `claude` in an Orca terminal, deliver the seed with `orca orchestration worker-start` |
| `scripts/orca-lib.sh` | The only caller of the `orca` CLI: version floor, `--json` capture, settle-after-timeout (never re-issues a mutation), field extractors |
| `scripts/provision-worktree.sh` | Provision a worktree's policy layer (git exclude, `.testmondata` pre-warm, `.ai-toolkit/*`, `.claude/`, `settings.local.json` allow/deny + spoke OTel env); shared by `worktree-new.sh`, `worktree-quick.sh` and Orca's setup hook (`ORCA_*` env or explicit flags), idempotent, fail-loud |
| `scripts/worktree-land.sh` | Land a pushed branch from the hub: guards → CI green → merge → push → teardown → issue close |
| `scripts/worktree-done.sh` | Resolve a worktree by issue / slug / branch / path and tear it down safely |
| `scripts/worktree-lib.sh` | Shared slugify + main-root + worktree-resolution helpers (sourced by the others) |

The paths above are the **source** locations in this repo. In a synced target the same
four scripts (plus `hub-status.sh`) live under `.ai-toolkit/scripts/` — see below.

## Installing the workflow into another repo

The hub/spoke/land flow is not specific to the ai-toolkit checkout: `sync-to-repo.sh`
installs it into **any** repo, with no manual steps afterwards.

```bash
./scripts/sync-to-repo.sh ~/Repos/my-project
```

This copies `worktree-{new,land,done,lib}.sh` and `hub-status.sh` into
`my-project/.ai-toolkit/scripts/` (executable, manifest-tracked, consistent with the
`.ai-toolkit/mcp/` convention). The `hub`, `start-task`, and `land` skills and the
`planning-hub` rule all invoke the scripts via that canonical `.ai-toolkit/scripts/`
path, which resolves identically in the ai-toolkit checkout and in the synced target —
so no sync-time path rewrite is needed.

The scripts locate the main checkout by git introspection (`wt_main_root` via
`git worktree list`), look task worktrees up through `orca worktree list` (identity.sh
rides along for the issue column), and source their siblings by their own directory, so they run
unmodified from `.ai-toolkit/scripts/` in a foreign repo. After a sync, run `/hub` in
`my-project` and the dashboard, dispatch, and land commands work there directly.

## Configurable base branch

By default the workflow integrates on the repo's default branch (`origin/HEAD`,
falling back to `main`/`master`). A repo that integrates on `develop` or a release
branch sets it once, per clone:

```bash
git config ai-toolkit.base-branch develop
```

Or set it declaratively in `settings/ai-toolkit.yml` (`base_branch: develop`) and
re-sync — sync writes it to the same `git config ai-toolkit.base-branch`, so it is
version-pinnable alongside the model config. An empty/absent `base_branch` clears the
setting on the next sync, restoring the auto-detection below.

That single setting makes `worktree-new.sh` branch new spokes from the base
(`origin/develop` when it exists, else the local branch), `worktree-land.sh` merge
into it, `worktree-done.sh` measure merged-ness against it, `hub-status.sh` /
`hub-ready-watch.sh` / `hub-afk.sh` compare against it, and the guard hooks
(`hub-guard`, `spoke-main-guard`, `push-scope-guard`) protect it instead of literal
`main` — no other setup.

All of them resolve the base through one canonical resolver, `wt_base_branch`
(defined in `shared/hooks/lib/base-branch.sh`, re-exported by `worktree-lib.sh`),
with this precedence:

1. `git config ai-toolkit.base-branch` — per-clone, survives sync, no tracked file.
2. `AI_TOOLKIT_BASE_BRANCH` env — one-shot override. `hub-afk.sh` keeps its
   historical `AFK_DEFAULT_BRANCH` as a deprecated top-precedence alias.
3. `origin/HEAD` — what a clone gets for free (today's behavior when nothing is
   configured).
4. `init.defaultBranch`, only when that local ref exists.
5. Local `main`, then `master`; finally the literal `main`.

The configured value is trusted without an existence check (it is explicit operator
intent); the call sites that need a real ref fail loudly on a typo —
`worktree-new.sh` refuses to create a spoke when neither `origin/<base>` nor a local
`<base>` exists.

## The daily loop

### 1. Start a task

```bash
# from the main-checkout terminal
scripts/worktree-new.sh 42              # <id> = GitHub issue number (slug from the title)
scripts/worktree-new.sh fix-parser      # ad-hoc: the first arg IS the slug → feature/fix-parser
```

Each run automatically:

1. creates an Orca worktree (`orca worktree create --setup skip`) from the resolved base
   and renames its branch to `feature/<id>-<slug>`,
2. provisions it (`provision-worktree.sh`): the gitignored `.claude/` runtime config
   (skills + hooks + gates), the spoke's command allowlist, `WT_SPOKE` and the OTel env,
   and the identity record (mode, lane, Orca worktree/dispatch/run ids),
3. launches `claude` in an Orca terminal with the model/effort pinned and the OTel env
   as real process env (Claude ignores it in `settings.local.json`),
4. delivers the seed prompt with `orca orchestration worker-start --terminal` and prints
   the terminal handle.

Open the worktree in Orca (or `orca terminal show --terminal <handle>`) and drive
Claude — typically `/source` then `/cycle`.

### 2. Work and review

Each session is fully isolated: its own files, branch, staging area, and `.claude/`
gates. In Orca, the worktree list shows **one entry per
worktree**, so you review every task's diff without leaving the window.

### 3. Land

When a task's branch is committed, pushed, **and signalled complete**, land it from the
hub — `/land 42` in the hub session (the `land` skill), or directly:

```bash
cd ~/Repos/ai-toolkit            # merge hub, already on main
scripts/worktree-land.sh 42      # guards → CI green → ff-merge → push origin main →
                                 # teardown → close issue #42
```

Completion is explicit: a per-subtask push is indistinguishable from a finished issue,
so a numbered branch must carry a `ready/<issue>` git tag at its tip — the marker the
spoke emits after its FINAL subtask's push via the canonical emitter
(`bash .ai-toolkit/scripts/spoke-ready.sh 42`, also reached by `spoke-push.sh --ready
42`). Without it the land refuses (the branch reads `pushed (in progress)` on the
dashboard); pass `--force-land` only for an express/ad-hoc branch that never carries
one. A successful land consumes the marker (deletes the local + remote tag).

**CI is the gate** (issue #378; see [`test-gate.md`](./test-gate.md)). The full suite runs
in CI on every branch push, so neither side re-runs it locally:

- `spoke-ready.sh <N>` refuses to emit `ready/<N>` until CI reports **success for HEAD's exact
  SHA** — `CI pending (url)`, `CI failed (url, failing jobs)` or `no CI run for this SHA (was it
  pushed?)` otherwise. It polls for up to `WT_READY_CI_WAIT` seconds; `--no-wait` checks once.
- `worktree-land.sh` requires CI green on the branch tip and runs **no tests of its own**. When
  the tip already contains `main` the land is a pure fast-forward of that CI-green SHA. When
  `main` moved, it merges `main` **into the spoke branch, on the spoke**, pushes it, waits for CI
  on the new SHA, and only then fast-forwards `main` — so the SHA that reaches `main` is always
  one CI passed, and a conflict is the spoke's to resolve (exit 4).
- The spoke's own `git push` still runs the **fast tier** (mapped tests, the meta-test and
  incremental testmon) in seconds; never the whole suite.
- **Offline escape hatch:** `--local-gate` on either script runs the former local full suite once
  (`-n auto`) instead of waiting for CI, and records that in the land log and the ready tag
  message. Use it only when CI is unreachable.

One command runs the whole landing: it refuses with a precise reason unless the hub is
clean on `main` and the spoke is clean, fully pushed, marked ready and CI-green; a rejected
push rolls `main` back (`git reset --keep`) with nothing pushed. Pushes the worktree scripts
perform carry SSH keepalive options (`ServerAliveInterval`, issue #119) — the
completion-marker tag push stays plain, since tag-only pushes skip the gate. On success it
releases the spoke's Orca worker (`worker-release`, which closes its terminal) and calls
`worktree-done.sh --no-hooks` — an `orca worktree rm` — then the now-merged branch is
pruned local + origin. An unmerged branch is never pruned. It then closes the issue via
`gh`. Orca refusing the removal exits 3 (shipped, cleanup incomplete), never 1.

Landing is hub-owned by **role**, not directory. `worktree-new.sh` stamps each spoke
session with a `WT_SPOKE=<issue-or-slug>` env var that rides every command it runs, so
even a spoke that `cd`s into the main checkout is refused by `worktree-land.sh` and
`worktree-done.sh` before any work — there is no override flag. A spoke that is finished
emits its `ready/<issue>` marker and hands off; the hub (started directly by you, never
carrying `WT_SPOKE`) does the merge and teardown.

## `worktree-new.sh` reference

```
scripts/worktree-new.sh <issue> [slug] [type] [flags]
```

| Argument | Meaning |
|----------|---------|
| `<issue>` | GitHub issue number (slug derived from the issue title via `gh`), or a bare slug for ad-hoc work |
| `[slug]` | explicit branch slug; always slugified, so spaces/odd characters can't break the ref |
| `[type]` | `feature` (default), `fix`, or `chore` |

| Flag | Effect |
|------|--------|
| `-t, --type <t>` | branch type (`feature`/`fix`/`chore`) — unambiguous, beats the positional `[type]` slot |
| `--prompt <text>` | the seed prompt (e.g. `/source` or a task kickoff); required for an ad-hoc slug, defaults to "read `.ai-toolkit/task.md`" for a numbered issue |
| `--mode <m>` | `attended` (default) or `afk`, stamped on the identity record and the trace |
| `--subtasks N,M` | extra issues this one spoke ships on the same branch (#278) |

The spawned agent's model and effort are pinned at dispatch time
(`claude --model claude-sonnet-5-5 --effort high` by default) so a spoke stays
deterministic even when user-global settings change. The default comes from the
declarative config (`settings/ai-toolkit.yml`, key `model.spoke`): sync emits it into
`.ai-toolkit/scripts/spoke-model.env`, which `worktree-new.sh` sources, falling back to
reading the config directly in the hub, then to the literal above. Override precedence,
highest first:

1. `WT_AGENT_MODEL` / `WT_AGENT_EFFORT` env vars — one-shot override at dispatch.
2. A `Model: <id>` line in the issue body — pins that spoke's driver model, parsed
   from the numbered issue like the `Scope:` / `Gate:` lines (first match,
   case-insensitive).
3. The config default (`model.spoke`) via the emitted env file or the hub config.
4. The literal `claude-sonnet-5-5` / `high`.

See [metadata and sync](./metadata-and-sync.md) for the config schema.

Branch naming: `feature/<id>-<slug>` for numeric issues, `<type>/<slug>` for ad-hoc.
This convention matches the `source-task` and `solo-cycle` skills and the
`commit-quality` issue-anchor gate.

Names are normalized: lowercased, every run of non-`[a-z0-9]` becomes a single `-`,
edges trimmed, and only the first four hyphen-separated segments are kept (so
`Refactor_The_Whole_Sync_Engine` → `refactor-the-whole-sync`). Non-ASCII letters are
dropped. `[type]` must be `feature` (default), `fix`, or `chore`.

> [!WARNING]
> Arguments are positional as `<issue> [slug] [type]`, so `[type]` is the **third** one.
> For ad-hoc work the first argument is already the slug, so
> `worktree-new.sh fix-parser fix` makes `fix` the *slug* (branch `feature/fix`) and
> discards `fix-parser` — it does **not** set the type. To set a type on ad-hoc work,
> pass an empty slug: `worktree-new.sh fix-parser "" fix` → `fix/fix-parser`.

## `worktree-done.sh` reference

```
scripts/worktree-done.sh <issue|slug|branch|path> [--force] [--no-hooks]
```

Resolves the target against `orca worktree list` — by issue (Orca's `linkedIssue`, else the
identity record), full branch, branch leaf, Orca display name, or path — and removes it with
`orca worktree rm`. On no match or an ambiguous match it **lists the existing worktrees**
instead of failing with a dead-end error. If Orca cannot answer (missing, unreachable, repo
unregistered) it stops loudly: an empty list is never assumed.

The branch is pruned **only when it is fully merged** into the hub's base branch — local
*and* `origin/<branch>` are deleted. Orca may delete the local branch of its own accord, so
the tip and merged-ness are recorded before the removal and an unmerged branch is put back
afterwards, with a push/merge-first hint. If Orca refuses the removal the script exits
non-zero with Orca's error; a CLI drop (`runtime_unavailable`) is settled by checking that the
worktree is gone, never by re-issuing the removal.

| Flag | Effect |
|------|--------|
| `--force` | remove a worktree with uncommitted or untracked changes |
| `--no-hooks` | skip Orca's archive hook (`worktree-land.sh` passes it: land ingested already) |

Both flags are position-independent. Removals outside a land (abandoning a spoke) run the
archive hook, which spools the spoke's raw bodies for the telemetry consumer.

## tmux

> [!NOTE]
> Dispatch no longer uses tmux (#363): `worktree-new.sh` launches in an Orca terminal. The
> The /afk drain no longer uses it either (#365): it reads and writes spokes through Orca. The
> section below describes the legacy hub tooling that S8 still migrates (`hub-status.sh`,
> `hub-agent.sh`).

Each project gets **one tmux session**, and every spoke lives as a window of it.
The session name is derived from the repo root — the parent directory plus the repo
basename (`<parent>-<base>`, e.g. `Repos-ai-toolkit`), with tmux's forbidden `.` and
`:` mapped to `-`. Two checkouts that share a basename under different parents
therefore get distinct sessions, and `tmux ls` reads as a per-project portfolio
with each project's spokes nested under it. The script targets the session
explicitly (creating it detached when missing), regardless of which tmux session —
or none — you invoke it from, so a spoke can never land in a stray per-task session
with no client attached. Each run prints the exact jump command:
`tmux switch-client -t '<sess>:<window>'` from inside tmux, or
`tmux attach -t '<sess>' \; select-window -t '<sess>:<window>'` from a plain shell.
Inside a project session, switch between task windows with `prefix` + number.

The agent launch (pinned model/effort plus the seeded `--prompt`) is passed to
`new-window` as the window's own shell command — never typed into an interactive
shell, where `send-keys` raced zsh init and lost the trailing Enter (issue #15).
The command ends with `; exec $SHELL`, so the window drops back to a shell prompt
instead of closing when claude exits.

To re-seed a prompt into an **existing** pane manually (e.g. a claude sitting at
its input without the kickoff), send the text literally and the Enter separately:

```bash
tmux send-keys -t '<sess>:<window>' -l '/source'   # -l = literal text, no key-name parsing
tmux send-keys -t '<sess>:<window>' Enter          # separate Enter, not a trailing C-m
```

## Notes and gotchas

- **`.claude/` is copied, not symlinked.** A plain `git worktree add` checks out only
  tracked files, and `.claude/` is gitignored, so the script copies it (excluding
  `.review/`, `worktrees/`, and `*.bak`). `.review/` must start empty per checkout, or a
  push could pass on another worktree's approval.
- **`.worktreeinclude` does not apply here.** Claude Code's native `.worktreeinclude`
  only runs for native `claude -w` worktrees, not the `git worktree add` these scripts
  use — hence the explicit copy.
- **Removal needs `--force` only when dirty.** Because `.claude/` is gitignored, a copied
  config does not make the worktree dirty, so a clean task removes without `--force`.

## The `/afk` drain runs from a frozen, complete copy

An armed `/afk` drain re-execs itself from a private temp copy of its scripts dir
(`/T/hub-afk-self.XXXXXX`) so a land rewriting `hub-afk.sh` mid-tick cannot corrupt the
running interpreter — bash lazily re-reads the script past `main()` on the exit path (#133).
The copy must be a *complete* snapshot: the drain resolves its sibling modules and the
rendered `spoke-model.env` from that dir, so a missing file silently degrades it (a
config-less copy fell to the priciest model tier and cost real money — #291/#305/#306).

Two invariants keep an incomplete runtime from ever running (issue #316):

- **Complete by construction.** The copy is the *whole* scripts dir (`cp -R`), not a
  filtered `*.sh` glob plus a hand-listed config seed. Every co-located sibling — `.sh`
  modules, `spoke-model.env` / `ai_toolkit_config.py`, and any future file of any extension
  — rides along automatically. There is no per-file manifest to forget.
- **Loud, never a silent worse-default.** `cp -R` is not atomic, so before the drain execs
  into the copy it asserts the copy carries every top-level file of the source
  (`_afk_self_copy_complete`, dotfiles included). An incomplete copy is recorded in the
  decision journal (durable — the nohup'd respawn/resume launches send stderr to `/dev/null`,
  so a bare `wt_warn` alone would vanish), warned, and reclaimed; the drain then runs from the
  *original* checkout (complete by definition) — it never execs a partial runtime and never
  refuses to arm (AFK Design Principle 2).

Self-update (#250) and watchdog respawn rebuild the copy through the same path
(`env -u AFK_RUNNING_COPY`), so a recycled runtime is as complete as the armed one. This is
orthogonal to the watchdog's stale-daemon guard (#296): that path proves a daemon out of
date by hashing the *origin* source bundle, never the self-copy's contents.

## Task triage — three lanes

Every task is classified on the hub (~10 seconds) before any worktree or issue is created:

| Lane | Executor | Contract | Gates |
|------|----------|----------|-------|
| 1 — Micro-spoke | Subagent in a temp worktree (no issue, no tmux window, no session) | The prompt | Hub diff-review before merge |
| 2 — Express spoke | Full spoke via `worktree-new.sh <slug>` (ad-hoc, no issue) | Kickoff prompt | All push gates, single cycle, no ledger |
| 3 — Full | Full spoke from a GitHub issue | The issue | Everything (current flow) |
| Express-interactive (`/quick`) | The hub session itself, in a `worktree-quick.sh` worktree — no separate session | The conversation | All push gates; no issue, ledger, PLAN, RED, or review artifact |

**Triage heuristic:** Does the change touch executable behavior? No → Lane 1. A small fix to
drive interactively from the hub session right now? → `/quick` (express-interactive). One
subtask, obvious approach, small diff, worth its own spoke session? → Lane 2. Otherwise → Lane 3.

### Micro-spoke lifecycle (lane 1)

Lane 1 is restricted to **non-executable paths only**: docs, comments, and wording.
It must never touch `scripts/`, `shared/hooks/`, `tests/`, or any skill script.

1. Hub spawns a subagent with `isolation: worktree` and a tight prompt (files, exact
   change, commit as `docs:`/`chore:` with plain `git add <files>` + standalone
   `git commit -m`, return branch + diff summary).
2. Subagent edits and commits inside the temp worktree. The `docs:`/`chore:` commit
   passes the `commit-quality` no-issue-anchor exemption because the entire staged set is
   non-executable documentation outside the restricted directories.
3. Hub reviews the diff.
4. Hub lands it:

   ```bash
   scripts/worktree-land.sh <branch> --local
   ```

   `--local` skips upstream guards (micro-spokes never push to origin), accepts a bare
   local branch whose temp worktree may already be gone, refuses any branch that has an
   upstream ("not a micro-spoke"), and refuses the default branch itself. No issue to
   close. The branch is deleted after the merge.

5. Cleanup: nothing is left behind — no branch, no worktree, no tmux window. None were
   created beyond the temp worktree managed by `isolation: worktree`.

**Hub-guard note.** `shared/hooks/hub-guard.sh` is path-anchored: it denies only on the
main checkout on the default branch and is a no-op in any linked worktree. A
worktree-isolated subagent therefore passes it by construction — no carve-outs exist or
are needed.

**No-issue commit path.** `docs:`/`chore:` commits whose entire staged set is
non-executable documentation (`.md`/`.markdown`/`.txt`/`.rst`, regular file mode,
outside `scripts/`, `shared/hooks/`, `tests/`, and any `*/scripts/` dir) pass the
`commit-quality` gate without an issue anchor — see that hook for the exact file-set
rules. This is the sanctioned path for lanes 1 and 2.

### Express-interactive lifecycle (`/quick`)

The express-interactive lane builds a small fix *conversationally from the hub session*
on its own branch/worktree — keeping the push gates, dropping the spoke process ceremony
(no issue, no `source-task`, no Orca terminal, no PLAN gate, no RED-first, no review
artifact). `main` is never edited directly.

1. From the hub: `scripts/worktree-quick.sh <slug>` (or `-t chore`). It creates an Orca
   worktree (`orca worktree create`, no agent) on `quick/<slug>` (or `chore/<slug>`) with
   no upstream, provisions it as `lane=quick`, and drops a `hub-guard-allow` marker in the
   common git-dir — then prints the worktree path. No issue, prompt, terminal, or separate
   agent.
2. The **current session** `cd`s into the printed path and iterates: edit, run
   lint/typecheck/tests, commit. The marker lets the hub session commit into the worktree
   (hub-guard otherwise denies a commit run with the hub's cwd on the default branch).
3. Land from the hub: `scripts/worktree-land.sh <slug> --local` (unpushed) or
   `scripts/worktree-land.sh <slug>` (if pushed). A non-numbered branch needs no
   `ready/<issue>` marker and no `--force-land`. Teardown **revokes** the `hub-guard-allow`
   marker.

**Hub-guard note.** The `hub-guard-allow` marker bypasses *every* hub-guard check while
present (incl. on `main`) — the conscious escape hatch. It is a single global toggle, so a
teardown of one `/quick` lane revokes the bypass for any other concurrent lane until
re-granted; quick lanes are short interactive one-offs, so this is rarely a problem.

## Related

- `shared/skills/quick/SKILL.md` — the `/quick` express-interactive lane (above)
- `shared/skills/source-task/SKILL.md` — anchors a task to an issue; warns when you run
  `/source` on the shared main checkout instead of a worktree
- `shared/skills/solo-cycle/SKILL.md` — the per-subtask RED / GREEN / REVIEW / PUSH cycle
- `docs/metadata-and-sync.md` — how `shared/` propagates into the live `.claude/` config
