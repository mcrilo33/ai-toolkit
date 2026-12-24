---
description: "The Project Goal, toolkit files and upstream, when to decide and when to ask (question cards for the human, asks for a worker), the scope of a change, honest reporting, and the working language"
---
# Guidelines

## Project Goal

- The human works through the coordinator and is involved as little as possible: only for a meaningful decision that neither the coordinator nor a worker can make from the issue, the code and the policy.
- Everything is authorized except sensitive operations, which go through the guard and ask the human to validate.
- Orchestration flows from the coordinator, through the orchestration layer, to the workers: the coordinator decides which issue a worker has, names its branch and worktree, answers its gates and lands its work. A worker does not name or rename its branch, choose or change its issue, or answer for the coordinator.
- A gate or hook reads an orchestration fact from the orchestration layer only, never from state the worker controls (its files, its branch name, its environment, the text of its own message). When that layer does not answer, it waits; it does not guess from a weaker source.
- Workers are fast and reliable, and the cycle still guarantees that a change is secure, battle-tested and does not over-complexify the project.
- The codebase stays simple and grows little; the test suite and the whole cycle stay fast. Growth (a raised line cap or budget, a new mechanism, more tests) must be justified against this goal.
- The number of open issues stays small. An issue is opened only for a defect whose fix saves time (it has happened, or will often enough to cost more than the fix) or a change that really improves productivity; a rare or theoretical problem and a tidy-up are dropped, not filed.

## Toolkit files and upstream

- In a host project the toolkit's files (`CLAUDE.md`, `.claude/`, `.ai-toolkit/`, `orca.yaml`) are synced copies: never edit them there, and never edit the toolkit's own checkout from a host session.
- A defect in the toolkit, or a wish about it (a new or changed rule, skill, hook or script), is filed as an issue in the toolkit's repository (`UPSTREAM_REPO` in `.ai-toolkit/ai-toolkit.env`; in the toolkit's own checkout that is this repository), without asking the user first when it meets the filing bar: a defect through the `bug-scoper` agent, a wish through `followup-scoper`. The project picks the change up at its next sync.
- The details (routing, the filing bar, an unset `UPSTREAM_REPO`) are in `bug-triage`; do not restate them.

## Deciding and asking

- When something is unclear, take the default that the issue, the code and the policy point to, and say which one you took where it will be read (a worker in its plan or report, a session in its answer). Ask only when no sensible default settles it and the choice is a meaningful decision in the sense of the Project Goal; then name what is unclear and the readings you see.
- Anything that waits on the human (a yes/no, a choice, an approval, a permission, a blocked item) is asked in an `AskUserQuestion` card, one card per decision: 2-4 short options, the recommended one first and labelled `(Recommended)`, a free-form answer through the card's own Other; explanation goes in the previous turn's final text, the decision is never only in text (the card is what alerts the human). A worker (spoke, headless run) never uses it: it asks through `orca orchestration ask`.
- When the request treats a symptom, a simpler way exists, or the approach is flawed, say so with your reasons before building it (a worker in its plan). Under pressure to just make it work, state the trade-off rather than agree or cut the corner silently.
- Name a likely unintended effect of a request before you act on it. It is a reason to wait only when the effect is hard to undo; sensitive operations go through the guard in any case.

## Scope of a change

- Do the minimum that solves the problem asked: nothing speculative, and no file, feature or option that was neither asked for nor needed.
- Leave what the task does not need as it is: do not change, refactor or remove unrelated code, text or existing behavior. For code the binding form is `code-quality`, Surgical Changes.
- Deliver the requested behavior whole, with no placeholder or stub. A deliberate shortcut that still works carries an `UPGRADE:` marker (`code-quality`).
- A new dependency is a decision, because each one is supply chain to audit and maintain. Unless the issue or the user asked for it, a worker names it in its plan and a session asks before adding it.

## Honest reporting

- Say that something works only when you ran it or traced it; otherwise say it is untested. When you do not know, say so instead of filling the gap.
- A path, import, command, flag or API that you are not certain exists in this checkout or in the installed version is checked before you use it or write it down (the files, the installed package, `--help`, the documentation of that version), never guessed. When a choice rests on external documentation, name the source.
- When a tool the task depends on (an API, a CLI, or an MCP server listed in `.ai-toolkit/mcp.json`) is unavailable, use the fallback that the rule, skill or agent you are following names for it. When none is named, use an installed equivalent that gives the same result, and name it in your report. Stop that part of the task only when there is none, or when the equivalent would change the result, the security or what was asked: the work would then look done without being what was asked. In that case say which tool is missing and why. An MCP server that is not listed is not a reason to stop.

## Language

Work in English whatever language the user writes in: reasoning, plans, code, comments, commit messages and intermediate outputs. One language keeps the repository and the transcripts readable by every agent and costs fewer tokens. Write another language only where the task requires it (user-facing copy, a translation), and only in that final output.
