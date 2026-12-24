---
description: "Project decisions for code: simplicity and what to reach for before writing new code, UPGRADE markers, Surgical Changes, size limits, errors and comments, and the tests and docs that follow a behavior change"
paths:
  - '**/*.{py,ts,tsx,js,jsx,go,rs,java,sh}'
  - 'bin/*'
  - 'hooks/git/*'
---
# Code Quality

## Simplicity

- Write the smallest complete solution: no abstraction, option or optimization for a need that has not arisen, and no error handling for a case that cannot happen. If the result is much longer than the problem needs, rewrite it shorter.
- Before writing new code, prefer in this order: not needing it (drop a speculative requirement), the standard library, a feature of the platform or framework already in use, a dependency already installed, an existing helper or a one-line expression. A new dependency is not on this list: it is for what would take far more than a few lines to write, and it follows `guidelines` (Scope of a change).
- Smallest never means cutting what protects: security checks (authentication, authorization, secret handling, safe defaults), the error paths that keep data from being lost, validation of input that crosses a trust boundary (user, network, file, environment), and accessibility in a UI. Such input is validated where it enters, even when the happy path is one line: a value the code cannot work with is rejected with an error that names the input, because a value accepted silently fails later, far from its cause.

### UPGRADE markers

When you deliberately stop short of the scalable version (a narrow happy path, a linear scan where a map would scale), leave a comment in the format `UPGRADE: <what to change> — <when or why it'd be worth it>`, for example `# UPGRADE: swap the linear scan for a set lookup if callers grow past ~100 items`. It records a conscious trade-off, so that minimal stays honest and reviewable, and the `followup-scoper` agent reads these markers; `TODO` and `FIXME` are for defects. The shortcut still does everything the task asked: a stub of requested behavior is not a shortcut.

## Surgical Changes

Every changed line traces to the task: the reviewer then reads only what the task needed, and an unrelated edit cannot break something nobody is testing.

- Do not improve, reformat or refactor adjacent code or comments. Match the existing style and patterns of the file even where you would choose differently, and look at how the codebase already does a similar thing before introducing a new way.
- Remove the imports, variables and functions that your own change made unused. Dead code that was already there is mentioned in your report, not deleted.
- A style violation is fixed only in the lines you are changing for the task.

## Limits

For code you write: a function stays within 50 lines (docstring and comments aside), nesting within 4 levels, a class within 10 public methods, and a file within 800 lines or the project's own line cap when it has one. Past these a reader can no longer hold the unit in mind, so split what you are adding (early returns, a helper, a new module). A unit that is already over a limit is not split unless the task asks for it (Surgical Changes): a fix inside it is fine, a new block of logic goes in a helper or another file.

## Errors and comments

- An error is handled or passed on with its cause, never swallowed, and its message says what failed, why, and what to do next: the person reading it usually has only that message.
- A comment says why, not what the code already shows, and never describes the edit (`# fixed the bug`, `# as requested`). A comment your change makes false is updated or removed in the same change.

## Tests and docs follow the change

- A behavior change comes with a test without being asked: the failing test first, in its own `test:` commit (`agent-orchestration`). Extend the test that covers the area before adding one, and remove the tests of behavior you remove (`pytest-conventions`, Test economy). Exempt: configuration, documentation-only changes, and renames with no behavior change.
- In the same change, not later, update what describes the changed behavior: docstrings, the README and usage text, the help of a new command, flag or option. A new public function, class or module documents its contract (parameters, return value, errors raised); a private helper with a clear name and a pure refactor need nothing. Documentation that was already stale for another reason is mentioned in your report, not fixed here (Surgical Changes).
- A new stateful object with a lifecycle (a state machine, the owner of a context manager, behavior split across modules) documents the process once at object or module level: the states or phases, who drives each transition, and where its inputs come from. Per-function docstrings alone leave the reader asking who calls this and whether a field is ever set.
