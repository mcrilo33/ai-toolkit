---
name: land
description: "Land a finished task from the hub: independent review, green CI on the exact tip, merge into the base branch, close the issue, release the worker, and remove the worktree. Use on the hub when the user says /land <id>, 'land it', or a spoke sent worker_done succeeded."
argument-hint: "[issue number]"
---
# Land

`.ai-toolkit/scripts/land.sh <n>` runs the whole landing, in order; each step must pass before the next:

1. `review.sh <n> <tip>` (only `--no-review` skips it): independent review on `origin/<base>...<tip sha>`, the exact commit that lands (a branch
   that moves during the review is refused); REQUEST_CHANGES stops here.
2. CI green for the exact tip (`gh run list --commit <sha>`; with `CI_DISPATCH` set, `land.sh` starts that run itself); `--local-gate` runs `$CHECK_CMD` instead
   (no CI yet).
3. Base moved? merge it into the spoke branch and push, then wait for CI again.
4. `git merge --ff-only`, `git push origin <base>`, `gh issue close -c "landed in <sha>"`, delete the remote branch.
   With `POST_LAND_CMD` set and a `Tracker:` footer, `<cmd> <n> <key> <sha>` runs right after the push (never on `--cleanup-only`); a failure only comments.
5. `orca orchestration worker-release`, then it removes this repo's worktree for #n with `--run-hooks` (`worktree_of`, a `path:` selector, never the cross-repo `issue:<n>`).

`MAIN_BRANCH` (empty = the base) is where an issue is done. Different from the base (an integration branch), step 4 still pushes the base but leaves the issue open as `status:awaiting-main`, opens or updates one rolling PR base -> `MAIN_BRANCH`
(`Closes #<n>` per waiting issue), skips `POST_LAND_CMD`, and exits 7. `LAND_MODE=pr` (protected base): no push, one PR per issue (a draft while CI gates the tip), branch and worktree kept, exit 7. Humans merge; `land.sh --merged <n>`
(the loop runs it) proves the merge from the PR, closes the issues, runs `POST_LAND_CMD` and cleans up. Landed means merged into `MAIN_BRANCH`.

Run it on the main worktree only (it refuses elsewhere). The coordinator calls it itself on
`worker_done succeeded`; run it by hand for an attended land.

- Exit codes: review blocked, CI red or timed out, merge conflict. On a conflict or REQUEST_CHANGES the fix
  goes back to the spoke (`worker-start --task <T> --terminal <h> --spec "address: …"`), max 2 rounds, then
  label the issue `blocked`.
- Never force a land past a red review or red CI; fix the cause.
