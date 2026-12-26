---
name: solo-cycle
description: "Per-subtask cycle for a dispatched spoke, PR-less: anchor to the issue, PLAN gate (full lane), RED test, GREEN implementation, REFACTOR, one in-spoke code-review per subtask, push, then worker_done. Use when working a task from .ai-toolkit/task.md, when the user says /cycle, or wants commit+push per subtask."
argument-hint: "[subtask description or issue number]"
---
# Solo Cycle

The cycle of a **spoke**: one Orca worktree, one branch `<n>-<slug>`, one issue. There is no PR: the push is
the ship gate for a subtask, and `worker_done` ends the task. The coordinator (`coordinator.sh`, see `coordinate`)
then runs the independent review, waits for CI, and lands it (`land`). A spoke never merges, never lands,
and never pushes the base branch.

## What you start with

- `.ai-toolkit/task.md` — the issue (title, body, `Scope:` / `Gate:` / `Model:` footer). Read it first; it is
  the contract. Stay inside `Scope:`; flag anything that needs more.
- Your preamble from Orca carries the exact `ask` and `worker_done` commands for this dispatch (handle,
  task id, dispatch id). Run them verbatim. There is no other channel to the coordinator: a question or
  a result left in your terminal never reaches it.

## The PLAN gate (`Gate: plan`, the default)

Before any code: explore, then run your preamble's `ask` with the **complete plan as the question** (files,
approach, test strategy, open questions) and `--options approve,revise`. The test strategy lists the tests
extended, the tests new, and the net count (`pytest-conventions`, Test economy). It blocks until the coordinator
(`answer.sh` or the human) replies.

Paid spend (eval draws, model calls, a raised spend cap) is priced in the plan, and in the round report if it changed. A plan that prices a paid step names the cheaper way to the same result, if one exists (a cached replay, a 0 USD subscription reader, fewer draws, an off-peak price, a model already measured equivalent), and takes it unless it loses quality, in one line. Below `SPEND_APPROVE_USD` (read that one line with `grep -m1 '^SPEND_APPROVE_USD='` on the main checkout's `.ai-toolkit/ai-toolkit.local.env`, else on its `.ai-toolkit/ai-toolkit.env`, not the worktree's; unreadable, missing or not a number = 0) for the issue's whole priced total, you raise your own ceiling and its `--max-usd` guards without an `ask`, whatever the issue or your plan says about asking, and say so in the report. At or above it, spend up to the ceiling the human approved in the issue body (at filing or a dated `## Amendments` entry) is routine: report spend so far against that ceiling at each milestone (each round report or subtask push note), and `ask` again when your projected total passes it or, with no approved ceiling, reaches the threshold. The local env file holds per-machine secrets (`NOTIFY_WEBHOOK_URL`): read a key with a single-key `grep`, never `Read` or `cat` the file, or the secret lands in your transcript. When the spend draws on a prepaid provider account (OpenRouter, DeepSeek, Gemini prepay...), read each account's balance (where the provider exposes it) and whether its key is set (presence only: never print the key) before the PLAN gate, and ask for the round's whole top-up, key or account setting in that same plan question, never mid-round.

| Reply | You |
|-------|-----|
| `approve` | start the cycle |
| `approve with: <change>` | apply the change to the plan and start the cycle; never `ask` again. If you cannot apply it without altering the approach, say so in your `worker_done` report |
| `revise: …` | amend the plan, `ask` again (max 2 rounds, then `worker_done --outcome failed` naming the blocker) |
| the call times out | the question is still pending: `orca orchestration ask --resume <message id>` (the id is in the timeout output) and keep waiting; never re-ask, never start coding unanswered |
| any other message on the question, e.g. Orca's "coordinator stopped without answering … Decide it yourself" notice (with `--json`: `.result.notice` and no `.result.answer`) | it is not an answer: `orca orchestration ask --resume <message id>` (the question's id) and keep waiting; never decide the plan yourself, never start coding unanswered |

`Gate: none` is the **light lane**, set only by the user for that issue: it skips this gate and the in-spoke
`code-review` (step 5); anchor, RED/GREEN, push and the independent review at land all stay. Never edit code, tests, or config before `approve` on a `plan` issue.

## Parallelise within the task

At the PLAN gate, group the plan's steps into **concurrency groups** and name them: every step that consumes no other step's output (independent paid runs, evaluations, replays, subagent passes, reads and greps) starts at the same time. Only a data dependency, a shared file being written, or a provider rate limit serialises.

- **Spend ceilings hold when concurrent.** Each concurrent paid run gets its own explicit share of the ceiling (e.g. `--max-usd`); the shares sum to at most the approved ceiling, the plan states the split, and the `SPEND_APPROVE_USD` test is on that sum.
- **Rate limits.** Runs on different providers or models go in parallel; calls to the same model on the same key respect its limit (e.g. an OpenRouter key at 20 requests/minute on Sonnet), so they are bounded or serial.
- **Detach long paid runs**: one `nohup` process per run with its own log, watched by a monitor or an until-loop, never a foreground `sleep`, or they die with the session. Do the docs and report work while they run; on resume, read the logs rather than re-launching.
- **Subagents**: at most `SPOKE_SUBAGENT_CAP` at once, read like `SPEND_APPROVE_USD` (`grep -m1 '^SPOKE_SUBAGENT_CAP='`, same two files; unset or not a number = 2). A helper call names its model: Sonnet for reading, searching, extraction and mechanical replays, your own model only where the step needs your judgment. An issue that names a model for a step wins; an agent whose definition sets a model (`code-review`, `security-reviewer`, the scopers) keeps it.

## The cycle (per subtask)

| # | Step | Outcome |
|---|------|---------|
| 1 | ANCHOR | commits reference the issue (`#<n>` in the message; `commit-msg` checks the format) |
| 2 | RED | a failing test, committed alone as `test:`; you saw it fail for the right reason |
| 3 | GREEN | the minimal implementation in a `feat:`/`fix:` commit with no test file; the new test and the existing suite pass |
| 4 | REFACTOR | tidy with tests green; no behavior change |
| 5 | REVIEW | full lane only: the `code-review` subagent on the subtask's diff; fix every blocker, then re-review |
| 6 | PUSH | `git push -u origin <branch>`, plain, one per subtask |

Then the next subtask, from step 2.

### RED and GREEN

Extend the test that covers the area, or write a new failing test, first, and run it. Commit RED and GREEN
separately, and stage GREEN by path. Only a `test:` commit may change a test file (`commit-msg` rejects the rest, `land.sh` rechecks every pushed commit): a test fix made while going green goes in its own `test(<scope>): ... #<n>` commit. Never weaken a test to get green: no deleted or loosened assertions (removing a test is weakening unless `code-review` Tests and TDD allows it; say why in the commit), no `skip`/`xfail`, no
`sys.exit(0)`. The independent reviewer reports `tdd_followed` and `tests_weakened`, and either one blocks
the land.

Non-TDD subtasks (docs, config, chores) skip RED; anchor, review, and push still apply.

### REVIEW

Spawn `code-review` once per subtask on `git diff origin/<base>...HEAD`. It is advisory in the spoke (no
artifact, no gate): its job is to cut the rounds of the real review, which the coordinator runs on your
pushed branch with a different model. REQUEST_CHANGES: fix and re-run it. Any commit after a review means
the next push needs a fresh one.

### PUSH

`git push -u origin <branch>` as its own command (no pipes, no `&&` chains, so the exit code is the push's).
Push without asking: it is your own ephemeral branch and nothing merges from it until the land. `push-guard`
denies the base branch, `--force*`, and `--no-verify`; a denial is by design, so change the approach.
CI runs on your branch; format and lint before committing so it stays green.

## Finishing

When every acceptance criterion in `task.md` holds and the last subtask is pushed, run your preamble's
`worker_done --outcome succeeded` with a 3-sentence body: what you did, what you found, what is left.
Then stop; do not poll and do not start new work.

A question with no reply yet is not a blocker: resume the pending `ask` and keep waiting; never send `--outcome failed` for it. A permission request nobody answered in time is not final either: the relay says so, and you make the same call again, up to 3 requests in total; after the third, report it in `worker_done` or ask the coordinator, and that question waits like any other.

A step only the human can do (a credential, a token or account setting, a browser or SSO login) is an `ask` that names the exact action (the URL, the device code, the setting to change), never an escalation: wait for the reply like any gate, resuming on a timeout, and never escalate, send `--outcome failed` (unless the reply says the human is away) or end your turn on it. When a CLI can start the flow (`aws sso login`, `gcloud auth login --no-launch-browser`), start it in the background first so the human only validates, and poll for success after the reply (`operational-gotchas`). For gcloud the `ask` carries the URL and the reply carries the code (`approve with: code <code>`), which you write into the waiting flow's pipe before you poll. If the started flow expired before the reply came, or the poll after the reply still fails, restart the flow and send a new `ask` with the fresh URL or device code; keep waiting as for any gate, under the same rule just above.

If you are stuck (ambiguity you cannot resolve, a failing dependency you do not own, a scope breach), send
`--outcome failed` with the blocker. The coordinator labels the issue `blocked` and tells the human.

If the coordinator re-engages you with `address: …`, that is the independent review (or a CI/merge
conflict): fix exactly those items, run steps 5-6, and send `worker_done` again.

On a `Land: human` issue (your seed or address text says so, and so does the issue's `Land:` footer) each `worker_done --outcome succeeded` ends a round, not the task: its body is the round report (measurements, acceptance items still open left for a next round and never marked Deferred, absolute paths of the artefacts to look at, gitignored ones included). An `address: …` there is the human's guidance for the next round: follow it, then report again. Never land; the human decides when.

## Rules of thumb

- Rulings of the same kind that are ready together go in one `ask`: a numbered list, a recommendation for each (`approve` takes them all). A ruling that blocks work now is sent at once, never held back to wait for others. A reply settles only the rulings listed: a later batch is a new `ask`.
- Push once per subtask; commit granularity inside it is free (RED + GREEN minimum for TDD).
- Strong criteria ("tests X, Y pass") beat weak ones ("make it work"); state them in the plan.
- A session todo list is fine scratch for the live subtask; nothing reads it. The issue is the contract.
- Never touch `.github/workflows/`, `orca.yaml`, or `~/.claude`; `danger-guard` denies it.
- Format and lint locally; the suite is CI's job, run the tests of the code you touched.

## Related

`land` (what happens after `worker_done`).
