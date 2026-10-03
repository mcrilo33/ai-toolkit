#!/usr/bin/env bash
#
# spoke-ready.sh — emit a workflow marker tag as ONE allowlistable process (#45).
#
# Marker emission is a workflow control signal: ``ready/<N>`` means the whole
# issue is done (the hub consumes it on /land), ``gate/<N>`` means the spoke is
# parked at its PLAN gate awaiting review. Having the LLM hand-run
# ``git tag -f -a … && git push -f …`` is unreliable (#43: narrated but never
# executed), re-prompts (Claude Code's Bash matcher decomposes a compound command
# and requires every segment to be allowed, so the chain never matches a bare
# allow rule — see scripts/spoke-push.sh / #37), and wastefully fires the full
# pre-push suite to push a tag that carries no code.
#
# Collapsing emission into this single script means the model runs ONE
# allowlistable command — ``bash .ai-toolkit/scripts/spoke-ready.sh <N>`` — with
# nothing to mis-assemble or chain. worktree-new.sh seeds the matching allow rule
# ``Bash(bash .ai-toolkit/scripts/spoke-ready.sh:*)``.
#
# ready/<N> is also gated on CI (#378): the full suite runs in CI on every branch push,
# so this refuses until a CI run for HEAD's exact SHA reports success (polling, bounded
# by WT_READY_CI_WAIT seconds). --no-wait checks once; --local-gate runs the former local
# full suite once instead of waiting (offline escape hatch), recorded in the tag message.
#
# The tag is ANNOTATED and force-moved, so a re-run is IDEMPOTENT (it re-points
# the marker at the current tip and re-pushes). The push fires the pre-push hook
# exactly as a hand-typed push would (no --no-verify): the gate itself
# (test-select.sh) short-circuits a tag-only push, so emitting a marker never
# runs the suite.
#
# Usage:
#   spoke-ready.sh <issue>               # emit ready/<issue>  (whole issue done)
#   spoke-ready.sh --no-wait <issue>     # ready/<issue>: check CI once, never poll
#   spoke-ready.sh --local-gate <issue>  # ready/<issue>: run the full suite locally, not CI
#   spoke-ready.sh --gate <issue>        # emit gate/<issue>   (PLAN-gate park)
#   spoke-ready.sh --accept <issue>      # emit accept/<issue> (built+reviewed; human sign-off)
#   spoke-ready.sh --blocked <issue>     # emit blocked/<issue> (stuck; answer + re-queue)
#   spoke-ready.sh --blocked <issue> -m "<reason>"   # stamp a reason into the tag body
#   spoke-ready.sh --dispatch-capability <token> ...   # remember the preamble's capability token
#
# Under Orca (#365) --gate then BLOCKS in `orca orchestration ask` (options approve,revise) until
# the coordinator replies: exit 0 = approved (the gate tag and plan artifact are consumed here, by
# their only writer), 3 = amend the plan and re-park, 6 = the ask timed out and is STILL PENDING --
# re-run the same command to keep waiting, never proceed without an approval. ready / --blocked
# also send `worker_done` (succeeded / failed), best-effort, after the tag push.
#
set -euo pipefail

# --- telemetry (opt-in, optional) ---------------------------------------------
# Source the shared span emit layer so this control script appears as a kind=script
# trace node (Issue #54). Self-contained and gated by AI_TOOLKIT_TELEMETRY=1, so
# sourcing is a no-op when telemetry is off. Located relative to THIS script: in the
# ai-toolkit checkout under shared/hooks/lib/; in a synced target co-located in
# .ai-toolkit/scripts/. The start clock is read up front so the span's window spans
# the whole emission. This script runs IN the spoke, so the span resolves the
# spoke's own spoke_run_id / branch / repo from CWD — no cd needed.
_SR_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for _c in "$_SR_DIR/telemetry.sh" "$_SR_DIR/../shared/hooks/lib/telemetry.sh"; do
  if [ -f "$_c" ]; then . "$_c"; break; fi
done
unset _c
# The SSH-keepalive push wrapper wt_git_push and its transport-death predicate
# wt_push_transport_died (issue #119) live in worktree-lib.sh, co-located with
# this script in both layouts (toolkit scripts/, synced .ai-toolkit/scripts/).
# A missing sibling is a broken sync — fail loudly rather than fall back to a
# keepalive-less push (same stance as spoke-push.sh).
. "$_SR_DIR/worktree-lib.sh"
_SR_T0="$(command -v _telemetry_now_ms >/dev/null 2>&1 && _telemetry_now_ms || true)"

usage() {
  echo "usage: spoke-ready.sh [--gate|--accept|--blocked] [--no-wait|--local-gate] <issue> [-m <reason>]" >&2
  echo "       spoke-ready.sh --queued <primary>   # print this spoke's queued subtasks" >&2
  exit 2
}

# KIND selects the marker namespace and SUBJECT is the annotated tag's subject
# line (the state word). ready/<N> means the whole issue is done; gate/<N> is the
# non-terminal PLAN park (subject "plan"); accept/<N> and blocked/<N> are the two
# extra TERMINAL markers an unattended drain (`/afk`) emits — accept = built +
# pushed + agent-reviewed, final sign-off inherently human; blocked = stuck. A
# -m <reason> becomes the tag BODY (the trust summary / blocker the dashboard
# renders); omitted, the body is empty and the subject is the only payload.
#
# The state flags are mutually exclusive: passing two is a usage error.
KIND="ready"
SUBJECT="ready"
STATE_FLAG=""
ISSUE=""
BODY=""
PLAN_FILE=""
CAPABILITY=""   # --dispatch-capability: the Orca preamble token, remembered for later invocations
QUERY_QUEUE=0   # --queued <N>: print the queued subtasks and exit (read-only, #278)
NO_WAIT=0       # --no-wait: ready/<N> checks CI once instead of polling (#378)
LOCAL_GATE=0    # --local-gate: ready/<N> runs the full suite locally instead of waiting for CI (#378)

# set_state <kind> <subject> — select the marker namespace, rejecting a second
# state flag so e.g. `--gate --accept` can't emit an ambiguous marker.
set_state() {
  if [ -n "$STATE_FLAG" ]; then
    echo "spoke-ready: --$1 conflicts with --$STATE_FLAG (pick one)" >&2
    usage
  fi
  STATE_FLAG="$1"
  KIND="$1"
  SUBJECT="$2"
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --gate)        set_state gate plan; shift ;;
    --accept)      set_state accept accept; shift ;;
    --blocked)     set_state blocked blocked; shift ;;
    -m|--message)  [ "$#" -ge 2 ] || { echo "spoke-ready: -m needs a value" >&2; usage; }
                   BODY="$2"; shift 2 ;;
    --message=*)   BODY="${1#--message=}"; shift ;;
    --plan-file)   [ "$#" -ge 2 ] || { echo "spoke-ready: --plan-file needs a value" >&2; usage; }
                   PLAN_FILE="$2"; shift 2 ;;
    --plan-file=*) PLAN_FILE="${1#--plan-file=}"; shift ;;
    --dispatch-capability) [ "$#" -ge 2 ] || { echo "spoke-ready: --dispatch-capability needs a value" >&2; usage; }
                   CAPABILITY="$2"; shift 2 ;;
    # --queued <N> (#278): print the subtask issues still queued for this spoke and exit.
    # Read-only — it emits no marker, so merely LOOKING at the queue can never land the spoke.
    --queued)      QUERY_QUEUE=1; shift ;;
    --no-wait)     NO_WAIT=1; shift ;;
    --local-gate)  LOCAL_GATE=1; shift ;;
    -h|--help)     usage ;;
    -*)            echo "spoke-ready: unknown option: $1" >&2; usage ;;
    *)             [ -z "$ISSUE" ] || { echo "spoke-ready: unexpected argument: $1" >&2; usage; }
                   ISSUE="$1"; shift ;;
  esac
done

[ -n "$ISSUE" ] || { echo "spoke-ready: an issue number is required" >&2; usage; }
if [ "$KIND" != "ready" ] && [ "$NO_WAIT$LOCAL_GATE" != "00" ]; then
  echo "spoke-ready: --no-wait/--local-gate only apply to ready/<N>" >&2
  usage
fi
if [ "$NO_WAIT$LOCAL_GATE" = "11" ]; then
  echo "spoke-ready: --no-wait conflicts with --local-gate (pick one)" >&2
  usage
fi

# Orca hands a dispatched worker its capability token in the preamble only; ask / worker_done need
# it. Remember the one the agent passes (0600, under the gitignored .ai-toolkit/) so a later
# `--ready` finds it. A new dispatch (a restart) has a new token: passing it again overwrites.
if [ -n "$CAPABILITY" ]; then
  _cap_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
  mkdir -p "$_cap_root/.ai-toolkit"
  ( umask 077; printf '%s\n' "$CAPABILITY" > "$_cap_root/.ai-toolkit/dispatch-capability" )
fi

# ── queued-subtask channel (issue #278) ──────────────────────────────────────
# The INBOUND half of the hub<->spoke channel (the outbound half is the event spool at the
# bottom of this file). A packed spoke carries several same-scope issues on ONE branch: the
# drain, or worktree-new at spawn, queues the extras here rather than paying a whole spoke
# lifecycle for each.
#
# The queue's owner is gate-broker-markers.sh, but a spoke cannot source a hub-skill module,
# so the PATH CONTRACT is inlined — the same split _afk_emit_wake_event already lives with,
# and it honors the same AFK_STATE_DIR override. Contract: one empty file per queued issue at
# <state-dir>/queued-<primary>/<issue>. (One file per issue, not one file of lines, so the
# hub's writes and this side's clears can never race.)
_queued_dir() {
  local common
  common="$(git rev-parse --git-common-dir 2>/dev/null)" || common=".git"
  printf '%s\n' "${AFK_STATE_DIR:-$common/ai-toolkit-afk}/queued-$1"
}
# _queued_subtasks <primary> -> the issues still owed, ascending. Empty (rc 0) is the norm.
_queued_subtasks() {
  local dir f; dir="$(_queued_dir "$1")"
  [ -d "$dir" ] || return 0
  for f in "$dir"/*; do
    [ -f "$f" ] || continue
    printf '%s\n' "${f##*/}"
  done | sort -n
  return 0
}
# _branch_primary -> the issue in THIS branch's slug (feature/263-foo -> 263), or empty.
# Derived exactly as worktree-land.sh does (BSLUG="${WT_BRANCH##*/}"; "${BSLUG%%-*}"), because
# that is what decides which marker is TERMINAL: land requires ready/<primary> at the tip, and
# auto_land fires on it. The two must agree or the chain breaks.
_branch_primary() {
  local br slug num
  br="$(git rev-parse --abbrev-ref HEAD 2>/dev/null)" || return 0
  slug="${br##*/}"; num="${slug%%-*}"
  case "$num" in '' | *[!0-9]*) return 0 ;; esac
  printf '%s\n' "$num"
}

# --queued <N>: the read-only query, answered before anything can emit a marker.
if [ "$QUERY_QUEUE" -eq 1 ]; then
  _queued_subtasks "$ISSUE"
  exit 0
fi

# The plan text (a PLAN-gate park's handoff, issue #175) comes either inline (-m) or
# from a file (--plan-file); both feed BODY, so they are mutually exclusive. --plan-file
# reads the whole file, letting a spoke hand over a multi-line plan without argv quoting.
if [ -n "$PLAN_FILE" ]; then
  if [ -n "$BODY" ]; then
    echo "spoke-ready: -m and --plan-file conflict (pick one)" >&2
    usage
  fi
  [ -f "$PLAN_FILE" ] || { echo "spoke-ready: --plan-file not found: $PLAN_FILE" >&2; exit 1; }
  BODY="$(cat "$PLAN_FILE")"
fi

# Resolve HEAD up front so an empty/detached repo fails clearly rather than
# emitting a dangling marker.
if ! git rev-parse --verify -q HEAD >/dev/null; then
  echo "spoke-ready: cannot resolve HEAD — nothing to mark" >&2
  exit 1
fi

# Durability: accept/<N> CLAIMS the work is reviewable/landable, so the hub frees
# the slot and the morning report shows an EYEBALL row. If the branch commits never
# reached origin (the #43 narrated-push failure), that claim is over un-pushed work
# the hub can't see — refuse unless HEAD is contained in the branch's pushed
# upstream. gate/<N> (PLAN park) and blocked/<N> (stuck) are STOP signals over
# incomplete work that make no landable claim — and the hub itself emits blocked/<N>
# when it reaps a hung spoke whose work never landed — so they are EXEMPT. ready/<N>
# is NOT here: it has the stricter #172 precondition gate below.
case "$KIND" in
  accept)
    if ! git rev-parse --abbrev-ref --symbolic-full-name '@{upstream}' >/dev/null 2>&1; then
      echo "spoke-ready: refusing $KIND/$ISSUE — the branch has no pushed upstream." >&2
      echo "  Push it first (bash .ai-toolkit/scripts/spoke-push.sh), then re-run." >&2
      exit 1
    fi
    if ! git merge-base --is-ancestor HEAD '@{upstream}' 2>/dev/null; then
      echo "spoke-ready: refusing $KIND/$ISSUE — HEAD is ahead of the pushed branch (un-pushed work)." >&2
      echo "  Push it first (bash .ai-toolkit/scripts/spoke-push.sh), then re-run." >&2
      exit 1
    fi
    ;;
esac

# ── ready/<N> precondition gate (issue #172) ─────────────────────────────────
# ready/<N> is auto_land's ENTIRE trust basis — the drain lands it with
# --skip-tests — so "ready" must be a MECHANICALLY verified contract, not an LLM
# judgment. Refuse ready/<N> unless all three hold, naming the first unmet one and
# the command that fixes it:
#   1. clean working tree — no staged or unstaged changes (a dirty tree means the
#      pushed tip is not what's on disk);
#   2. HEAD == @{upstream} — everything is pushed, so the pre-push gates ran on
#      THIS exact commit (stricter than accept's "ancestor of upstream": a HEAD
#      behind the pushed tip is refused too);
#   3. a review artifact (.review/*.json) covers the tip.
# Escape hatch AI_TOOLKIT_READY_FORCE=1 skips the gate, logged loudly.

# _ready_artifact_verdict <file> — print a review artifact's verdict (APPROVE |
# REQUEST_CHANGES). jq when present, else a grep fallback — the same self-contained
# parse review_artifact_verdict uses in utils.sh, inlined here to avoid sourcing.
_ready_artifact_verdict() {
  local file="$1"
  if command -v jq >/dev/null 2>&1; then
    jq -r '.verdict // empty' "$file" 2>/dev/null
  else
    grep -oE '"verdict"[[:space:]]*:[[:space:]]*"[^"]*"' "$file" 2>/dev/null \
      | head -1 | sed 's/.*: *"//;s/"$//'
  fi
}

# _ready_approved_review_covers_tip — true when a .review/*.json with an APPROVE
# verdict is at least as new as the tip commit (an approving review was recorded at
# or after HEAD was committed). Verdict matters: ready/<N> is auto_land's basis and
# lands with --skip-tests, so a fresh REQUEST_CHANGES must not satisfy the gate.
#
# We deliberately do NOT source utils.sh to reuse review_diff_hash: (a) sourcing it
# has source-time side effects (it arms a per-hook telemetry span and exits when the
# toolkit is globally disabled), and (b) at ready time HEAD == @{upstream}, so its
# hash base (merge-base @{upstream} HEAD) collapses to HEAD and the range diff is
# empty — the hash can't bind a whole-branch review here anyway. So use the issue
# #172 timestamp fallback. Portable stat is GNU-first (`-c %Y`) then BSD (`-f %m`);
# the order is load-bearing (see wt_bridge_source_mtime in worktree-lib.sh, #132).
_ready_approved_review_covers_tip() {
  local root tip m f
  root="$(git rev-parse --show-toplevel 2>/dev/null)" || return 1
  [ -d "$root/.review" ] || return 1
  tip="$(git log -1 --format=%ct HEAD 2>/dev/null)" || return 1
  [ -n "$tip" ] || return 1
  for f in "$root"/.review/*.json; do
    [ -f "$f" ] || continue
    m="$(stat -c %Y "$f" 2>/dev/null || stat -f %m "$f" 2>/dev/null)" || continue
    [ "$m" -ge "$tip" ] || continue
    [ "$(_ready_artifact_verdict "$f")" = "APPROVE" ] && return 0
  done
  return 1
}

# verify_ready_preconditions <issue> — exit 1 on the first unmet precondition,
# printing what failed and the fix; return 0 when all three hold.
verify_ready_preconditions() {
  local issue="$1" upstream_sha head_sha
  if [ -n "$(git status --porcelain 2>/dev/null)" ]; then
    echo "spoke-ready: refusing ready/$issue — the working tree is not clean (uncommitted changes)." >&2
    echo "  Commit or discard them (git status), then re-run." >&2
    exit 1
  fi
  if ! upstream_sha="$(git rev-parse --verify -q '@{upstream}' 2>/dev/null)"; then
    echo "spoke-ready: refusing ready/$issue — the branch has no pushed upstream." >&2
    echo "  Push it first (bash .ai-toolkit/scripts/spoke-push.sh), then re-run." >&2
    exit 1
  fi
  head_sha="$(git rev-parse --verify HEAD 2>/dev/null)"  # HEAD verified at start
  if [ "$head_sha" != "$upstream_sha" ]; then
    echo "spoke-ready: refusing ready/$issue — HEAD is not the pushed tip (@{upstream})." >&2
    echo "  Push it first (bash .ai-toolkit/scripts/spoke-push.sh), then re-run." >&2
    exit 1
  fi
  if ! _ready_approved_review_covers_tip; then
    echo "spoke-ready: refusing ready/$issue — no APPROVED code-review artifact covers the current tip." >&2
    echo "  Review this diff (the code-review agent writes an APPROVE .review/<hash>.json), then re-run." >&2
    exit 1
  fi
}

# _orca_step <step> -> publish the cycle step on this worktree's Orca comment (#388). Spoke-only: the
# hub also runs --blocked over a spoke and must not relabel its own worktree.
_orca_step() {
  [ -n "${WT_SPOKE:-}" ] && command -v orca_step_status >/dev/null 2>&1 || return 0
  orca_step_status "$(git rev-parse --show-toplevel 2>/dev/null || pwd)" "$1"
}

# verify_ci_green <issue> — exit 1 unless CI reports success for HEAD's exact SHA (#378).
# HEAD == @{upstream} was just verified, so this is the SHA the push put on origin.
# Polls up to WT_READY_CI_WAIT seconds (default 540: under the 10-minute tool timeout; a
# re-run is idempotent), or checks once with --no-wait. Reasons come from wt_ci_refusal.
verify_ci_green() {
  local issue="$1" sha rc=0
  sha="$(git rev-parse --verify HEAD)"
  wt_ci_check "$sha" "$([ "$NO_WAIT" = 1 ] && echo 0 || echo "${WT_READY_CI_WAIT:-540}")" || rc=$?
  if [ "$rc" -eq 0 ]; then
    echo "→ CI is green for ${sha:0:9} ($WT_CI_URL)"
    return 0
  fi
  case "$rc" in 1) _orca_step "CI failed" ;; 2 | 3) _orca_step "CI pending" ;; esac
  echo "spoke-ready: refusing ready/$issue — $(wt_ci_refusal "$rc")." >&2
  case "$rc" in
    1) echo "  Fix it on the branch, push (bash .ai-toolkit/scripts/spoke-push.sh), then re-run." >&2 ;;
    2) echo "  Re-run once it finishes (bash .ai-toolkit/scripts/spoke-ready.sh $issue); the wait is bounded by WT_READY_CI_WAIT." >&2 ;;
    3) echo "  Push the branch (bash .ai-toolkit/scripts/spoke-push.sh) so CI runs on this SHA, then re-run." >&2 ;;
  esac
  exit 1
}

# --local-gate (#378): the offline escape hatch. The pre-push hook is the single executor
# of local tests (under its repo-integrity tripwire), so the suite rides the marker push as
# TEST_SELECT_CMD. A missing hook would run NOTHING and ship ungated (the #196 fail-open
# shape), so refuse without one.
require_prepush_hook() {
  local hook
  hook="$(git rev-parse --git-path hooks/pre-push 2>/dev/null || true)"
  [ -n "$hook" ] && [ -x "$hook" ] && return 0
  echo "spoke-ready: refusing --local-gate — no executable pre-push hook here, so the suite would not run." >&2
  echo "  Install it (scripts/install-git-hooks.sh), then re-run." >&2
  exit 1
}

# READY_FORCED records a force bypass so it can be stamped into the tag annotation
# below — a bypass of auto_land's trust gate must be auditable at LAND time, not just
# a line in this shell's stderr the hub never sees (issue #206).
# ── the queued-subtask gate (issue #278) ─────────────────────────────────────
# Refuse the TERMINAL ready — ready/<primary>, the issue in this branch's slug — while this
# spoke still owes queued subtasks. This is the mechanical fail-safe of the whole packing
# design, not a nicety: auto_land fires on `_ready_at_tip <path> <primary>`, so an early
# ready/<primary> would land the branch and tear down the worktree with subtasks never
# started. The drain's nudge and the kickoff text are advisory; only this stops it.
#
# Scoped to the PRIMARY on purpose. A per-subtask ready/<N> must NOT be gated: shipping a
# subtask is exactly how the queue drains, so gating it would deadlock the chain. gate/ and
# blocked/ are exempt too — they are STOP signals over incomplete work that make no landable
# claim, and suppressing them would strand a chained spoke with no way to ask for help.
#
# Exit 5 is a DISTINCT code (1 = generic refusal, 4 = spoke-push's pushed-but-unmarked): the
# spoke has not failed, it simply has more to do, and spoke-push keys off 5 to say so rather
# than raise a false pushed-but-unmarked alarm.
#
# Ordered BEFORE verify_ready_preconditions deliberately. A queue is a STRUCTURAL fact — this
# spoke has whole issues left to ship — whereas the preconditions judge whether the CURRENT
# tip is shippable. When both are unmet, "your tree is dirty" sends the spoke to tidy up and
# retry the same wrong marker, while "you still owe #265" is the actual next step; and once it
# has shipped #265 its tree is pushed and clean anyway, so the precondition complaint was
# usually moot. Pinned by test_queue_gate_outranks_an_unmet_precondition.
: "${WT_READY_QUEUED_EXIT:=5}"
if [ "$KIND" = "ready" ] && [ "$ISSUE" = "$(_branch_primary)" ]; then
  QUEUED="$(_queued_subtasks "$ISSUE" | tr '\n' ' ')"
  QUEUED="${QUEUED% }"
  if [ -n "$QUEUED" ]; then
    echo "spoke-ready: refusing the terminal ready/$ISSUE — this spoke still owes queued subtask issue(s): $QUEUED" >&2
    echo "  They are packed onto THIS branch (same scope), so they ship here rather than each paying a fresh spawn + suite seed." >&2
    echo "  For EACH: /source-task <N> to re-anchor, run its cycle, then 'bash .ai-toolkit/scripts/spoke-push.sh --ready <N>' (that clears it)." >&2
    echo "  Re-run this terminal marker once 'bash .ai-toolkit/scripts/spoke-ready.sh --queued $ISSUE' prints nothing." >&2
    exit "$WT_READY_QUEUED_EXIT"
  fi
fi

READY_FORCED=0
if [ "$KIND" = "ready" ]; then
  if [ "${AI_TOOLKIT_READY_FORCE:-}" = "1" ]; then
    READY_FORCED=1
    echo "spoke-ready: ⚠ AI_TOOLKIT_READY_FORCE=1 — emitting ready/$ISSUE WITHOUT verifying its preconditions (clean tree / pushed tip / review artifact). This bypasses auto_land's trust gate." >&2
  else
    verify_ready_preconditions "$ISSUE"
    if [ "$LOCAL_GATE" = "1" ]; then
      require_prepush_hook
    else
      verify_ci_green "$ISSUE"
    fi
  fi
fi

TAG="$KIND/$ISSUE"

# Single-writer boundary (issue #236): this script emits the git-native marker tag and
# nothing more. Mirroring the transition onto the GitHub issue's status:*/mode:*/lane:*
# labels is the HUB's job — worktree-new stamps status:in-progress at dispatch, the
# hub-ready-watch -> hub-notify watch loop flips status:* on a gate/ready/blocked marker,
# hub-afk stamps status:blocked on a supervisor escalation, and worktree-land clears them
# at close. A spoke is a non-writer of GitHub labels (it may lack hub credentials and its
# worktree can be torn down before the transition settles), so spoke-ready makes NO `gh`
# calls even though it sources worktree-lib.sh and the wt_gh_* helpers are in scope. This
# boundary is locked by tests/unit/test_spoke_ready.py::test_spoke_ready_emits_no_gh_calls.

# A force-bypassed ready/<N> stamps the bypass LOUDLY into the tag annotation
# (issue #206): the hub reads the tag body at land time (%(contents:body)), so the
# audit trail travels WITH the marker instead of living only in this shell's stderr.
if [ "$READY_FORCED" = "1" ]; then
  FORCE_NOTE="AI_TOOLKIT_READY_FORCE=1: ready-gate preconditions (clean tree / pushed tip / review artifact / CI) NOT verified — auto_land trust gate bypassed."
  if [ -n "$BODY" ]; then
    BODY="$BODY

$FORCE_NOTE"
  else
    BODY="$FORCE_NOTE"
  fi
fi

# A --local-gate ready records that the suite ran locally and CI was not consulted, so the
# land (and a human reading the tag) can tell it from a CI-green ready (#378).
if [ "$LOCAL_GATE" = "1" ]; then
  LOCAL_NOTE="LOCAL_GATE: full suite run locally (--local-gate); CI was not consulted for this ready."
  BODY="${BODY:+$BODY

}$LOCAL_NOTE"
fi

# The annotated tag carries SUBJECT (the state word) and, when a reason was
# given, BODY as a second message paragraph — read back by consumers via
# %(contents:subject) / %(contents:body). Force-move + force-push keep emission
# idempotent (a re-run re-points the marker at the current tip and re-pushes).
MSG_ARGS=(-m "$SUBJECT")
if [ -n "$BODY" ]; then
  MSG_ARGS+=(-m "$BODY")
fi

# A PLAN-gate park writes its plan to a SCRIPTED handoff artifact (issue #175) the
# gate-broker reads directly, replacing the transcript heuristic (extract_pending_question):
# a script reads what a script wrote. The plan still rides the tag annotation (BODY above);
# the artifact is the primary channel. Written before the tag push, under the gitignored
# .ai-toolkit/ dir so it never dirties the working tree.
#
# The write site OWNS the artifact's freshness (#175 review): every --gate emission either
# writes the current plan OR, when none was handed over (a bare --gate re-park after an
# escalation or an in-pane human answer), CLEARS any stale artifact from a prior park — so
# the broker never prefers an outdated plan over the current transcript.
if [ "$KIND" = "gate" ]; then
  GATE_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || true)"
  if [ -n "$GATE_ROOT" ]; then
    GATE_ARTIFACT="$GATE_ROOT/.ai-toolkit/gate-$ISSUE.md"
    if [ -n "$BODY" ]; then
      mkdir -p "$GATE_ROOT/.ai-toolkit"
      printf '%s\n' "$BODY" > "$GATE_ARTIFACT"
      echo "→ wrote plan artifact .ai-toolkit/gate-$ISSUE.md"
    elif [ -f "$GATE_ARTIFACT" ]; then
      rm -f "$GATE_ARTIFACT"
      echo "→ cleared stale plan artifact .ai-toolkit/gate-$ISSUE.md (bare --gate hands over no plan)"
    fi
  fi
fi

echo "→ git tag -f -a $TAG ${MSG_ARGS[*]}"
git tag -f -a "$TAG" "${MSG_ARGS[@]}"

# The tag push routes through wt_git_push (issue #119, the #184 residual): on the
# --ready path it runs seconds after the branch push's ~6-minute in-push gate
# staled the SSH connection, and a bare push died in the transfer phase (exit
# 141 / SIGPIPE) — the branch landed but the marker never reached origin, so the
# spoke finished without announcing itself and the drain stalled. Second line of
# defense, mirroring worktree-land: when a failed attempt is demonstrably a
# TRANSPORT death, retry exactly once. Unlike the land path there is no
# TEST_SELECT_SKIP on the retry: a tag-only push short-circuits the gate. The
# pytest-shape filter IS kept — a STALE installed pre-push hook (predating the
# tag-only short-circuit) can still run the suite inside this push, and a red
# suite quoting a transport phrase must read as a failed gate, not staleness.
# The first push runs the local gate when asked: TEST_SELECT_CMD is exported only inside
# this subshell, so the transport-death retry below (which only happens AFTER the hook
# passed) re-pushes without re-running the suite.
_push_tag() {
  (
    # unset first: an inherited TEST_SELECT_SKIP would make the hook exit 0 without the suite
    if [ "$LOCAL_GATE" = "1" ]; then unset TEST_SELECT_SKIP; TEST_SELECT_CMD="$(wt_local_gate_cmd)"; export TEST_SELECT_CMD; fi
    wt_git_push -f origin "$TAG"
  )
}
echo "→ wt_git_push -f origin $TAG (SSH keepalive, issue #119)"
# The capture file exists only to classify a failure; a host without a writable
# TMPDIR degrades to an uncaptured keepalive push (classification then rests on
# exit 141 alone) rather than dying under set -e before any push is attempted.
PUSH_LOG="$(mktemp "${TMPDIR:-/tmp}/spoke-ready-push.XXXXXX" 2>/dev/null || true)"
PUSH_RC=0
if [ -n "$PUSH_LOG" ]; then
  # tee streams the output live AND captures it; PIPESTATUS[0] keeps git's own
  # exit code even if tee itself fails (pipefail would report tee's rc, turning
  # a landed marker into a spurious "rejected").
  _push_tag 2>&1 | tee "$PUSH_LOG" || PUSH_RC="${PIPESTATUS[0]}"
  # The hook must report running the local gate, else exit 0 proves nothing (disabled hook,
  # persistent skip config): refuse rather than stamp "ran locally" over it.
  if [ "$PUSH_RC" -eq 0 ] && [ "$LOCAL_GATE" = "1" ] \
     && ! grep -q 'running custom suite (TEST_SELECT_CMD)' "$PUSH_LOG"; then
    echo "spoke-ready: refusing --local-gate — the pre-push hook did not report running the suite (disabled or skipped by config?); the marker is NOT trusted" >&2
    git push origin ":refs/tags/$TAG" >/dev/null 2>&1 || true
    git tag -d "$TAG" >/dev/null 2>&1 || true
    rm -f "$PUSH_LOG"
    exit 1
  fi
else
  echo "spoke-ready: warning — cannot create a capture file under ${TMPDIR:-/tmp}; pushing uncaptured" >&2
  _push_tag || PUSH_RC=$?
fi
RETRY_TRANSPORT=0
# A bare exit 141 is NOT proof the gate passed (a killed gate shares it), so a local-gate
# marker is never retried on transport shape alone.
if [ "$PUSH_RC" -ne 0 ] && [ "$LOCAL_GATE" != "1" ] \
   && wt_push_transport_died "$PUSH_RC" "${PUSH_LOG:-/dev/null}" \
   && ! grep -qE '[0-9]+ (failed|error)|Interrupted' "${PUSH_LOG:-/dev/null}" 2>/dev/null; then
  RETRY_TRANSPORT=1
fi
if [ -n "$PUSH_LOG" ]; then rm -f "$PUSH_LOG"; fi
if [ "$PUSH_RC" -ne 0 ]; then
  if [ "$RETRY_TRANSPORT" -eq 1 ]; then
    echo "spoke-ready: push transport died (SSH staleness, issue #119) — retrying ONCE" >&2
    if ! wt_git_push -f origin "$TAG"; then
      echo "spoke-ready: retry push failed — $TAG did not reach origin" >&2
      exit 1
    fi
  else
    echo "spoke-ready: push of $TAG rejected — the marker did not reach origin" >&2
    # The hub reads the LOCAL tag: a ready that never passed its gate must not linger in the
    # shared ref store as if the spoke were landable.
    [ "$KIND" != "ready" ] || git tag -d "$TAG" >/dev/null 2>&1 || true
    exit "$PUSH_RC"
  fi
fi

echo "✓ spoke-ready: emitted $TAG at $(git rev-parse --short HEAD)"

# --- event-driven wake (issue #176) -------------------------------------------
# Now that the marker reached origin, ANNOUNCE it to a live /afk supervisor: drop a
# content-free <epoch>-<issue>-<kind> file in the event spool and SIGUSR1 the heartbeat
# pid, so a parked answer/land fires in seconds instead of waiting the backstop tick.
# Gated on a LIVE supervisor (the heartbeat pid is a running process) so an attended run
# leaves no spool artifact and signals nothing. Events are WAKE-UPS, not state — the
# supervisor re-derives via slot_state — so this is best-effort: a missed signal is caught
# by the next sweep, and the writer never fails the emission. The spool path + filename
# mirror the reader (afk_event_dir / afk_drain_event_issues in gate-broker.sh) and honor
# the same AFK_HEARTBEAT / AFK_STATE_DIR overrides; the emit is inlined here (not shared)
# because a spoke deploys spoke-ready.sh to a different dir than the hub reader.
_afk_emit_wake_event() {
  local issue="$1" kind="$2" common hb pid dir
  common="$(git rev-parse --git-common-dir 2>/dev/null)" || return 0
  hb="${AFK_HEARTBEAT:-$common/.afk-heartbeat}"
  [ -f "$hb" ] || return 0
  pid="$(head -n1 "$hb" 2>/dev/null | awk '{print $1}')"
  case "$pid" in '' | *[!0-9]*) return 0 ;; esac
  kill -0 "$pid" 2>/dev/null || return 0   # no live supervisor -> nothing to wake
  dir="${AFK_STATE_DIR:-$common/ai-toolkit-afk}/events"
  mkdir -p "$dir" 2>/dev/null || return 0
  : > "$dir/$(date +%s)-$issue-$kind" 2>/dev/null || return 0
  kill -USR1 "$pid" 2>/dev/null || true
}
# An Orca worker's gate question reaches the coordinator's inbox only once the `ask` below is sent,
# so that wake is deferred a few seconds; every other wake is immediate.
if [ "$KIND" = gate ] && [ -n "${WT_SPOKE:-}" ] && [ -n "${ORCA_TERMINAL_HANDLE:-}" ]; then
  ( sleep "${AFK_GATE_WAKE_DELAY:-3}"; _afk_emit_wake_event "$ISSUE" "$KIND" ) >/dev/null 2>&1 &
else
  _afk_emit_wake_event "$ISSUE" "$KIND"
fi

# #300 writer: record the lifecycle transition this marker REPRESENTS. The tag is
# the transport; this is the record — same actor, same instant, plus the `cause`
# and (for a gate) the plan-artifact evidence a tag cannot carry. Shadow-only:
# slot_state still derives from the tag-at-tip, nothing decides on the log yet.
# The kind->state map is explicit rather than reusing $KIND verbatim, so the log's
# vocabulary is the #300 state table's, not the marker namespace's — notably
# `accept` is a DISTINCT state from `ready` (the #292 conflation this fixes).
_tlog_state_for_kind() {
  case "$1" in
    gate)    printf 'parked-gate\n' ;;
    ready)   printf 'ready\n' ;;
    accept)  printf 'accepted\n' ;;
    blocked) printf 'blocked\n' ;;
    *)       printf '%s\n' "$1" ;;
  esac
}
wt_tlog_transition "$ISSUE" "$(_tlog_state_for_kind "$KIND")" spoke-ready.sh \
  "--$KIND" "{\"tip\":\"$(git rev-parse --short HEAD 2>/dev/null || echo unknown)\"}"
_orca_step "$([ "$KIND" = gate ] && echo "plan gate" || { [ "$KIND" = accept ] && echo accepted || echo "$KIND"; })"

# --- drain this subtask from the queue (issue #278) ---------------------------
# A per-subtask ready/<N> that REACHED origin is the proof that subtask shipped, so drop its
# entry: the queue is what gates the terminal ready/<primary>, and an un-cleared entry would
# refuse it forever. Done only after the tag push above succeeded (a marker that never landed
# proves nothing), and only for a ready/ — a gate/ or blocked/ park is not completion.
#
# Never clears the primary's own entry, because the primary is never queued (worktree-new and
# the drain both refuse to self-queue it). Unlinking one file cannot disturb the others, so
# this can never race the hub's concurrent writes. Best-effort: a failure here just leaves the
# terminal ready refused, which is the safe direction — it never lands unfinished work.
if [ "$KIND" = "ready" ]; then
  rm -f "$(_queued_dir "$(_branch_primary)")/$ISSUE" 2>/dev/null || true
fi

# Trace node: this run as a kind=script span, tagged with the marker namespace it
# emitted (phase = ready|gate|accept|blocked) so the trace tells a completion
# marker apart from a PLAN-gate park. emits stays null on push (parser-filled).
# An `if` (not `&&`) so a missing emit layer leaves the script's exit status 0.
if command -v telemetry_emit_span >/dev/null 2>&1; then
  telemetry_emit_span --kind script --name spoke-ready \
    --phase "$KIND" --status success --start-ms "$_SR_T0"
fi

# --- Orca: tell the coordinator (#365) ---------------------------------------
# ready / --blocked end the worker's task: send worker_done succeeded / failed, AFTER the tag push
# (the tag is the durable record; this is the notification). Only a spoke session (WT_SPOKE, the
# role tag) sends it -- the hub emits blocked/<N> over a spoke too -- and only for the PRIMARY
# issue: a packed subtask's per-issue ready must not complete the whole task. Best-effort.
if [ -n "${WT_SPOKE:-}" ] && command -v orca_worker_done >/dev/null 2>&1 \
   && { [ "$KIND" = blocked ] || { [ "$KIND" = ready ] && [ "$ISSUE" = "$(_branch_primary)" ]; }; }; then
  _done_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
  orca_worker_done "$_done_root" "$([ "$KIND" = ready ] && echo succeeded || echo failed)" "$KIND/$ISSUE" \
    >/dev/null 2>&1 || echo "spoke-ready: note -- could not send worker_done for $TAG (the tag is the record)" >&2
fi

# --- PLAN gate: block in `ask` until the coordinator replies (#365) -----------
# The gate/<N> tag and the plan artifact stay the durable git-side record; the question itself
# travels through Orca, which gives a durable, acknowledged answer. A timeout leaves the question
# PENDING: the id is kept in .ai-toolkit/gate-<N>.ask so a re-run RESUMES it (never asks twice).
if [ "$KIND" = gate ]; then
  _gate_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
  _gate_ask="$_gate_root/.ai-toolkit/gate-$ISSUE.ask"
  if [ -z "${WT_SPOKE:-}" ] || [ -z "${ORCA_TERMINAL_HANDLE:-}" ] || ! command -v orca_ask >/dev/null 2>&1; then
    echo "spoke-ready: parked $TAG tag-only -- this is not an Orca worker session, so nothing will answer the gate" >&2
    exit 0
  fi
  _gate_out="$(mktemp "${TMPDIR:-/tmp}/spoke-gate.XXXXXX")"
  _gate_ms="${AFK_GATE_ASK_TIMEOUT_MS:-110000}"
  _gate_rc=0
  _gate_disp="$(_orca_identity "$_gate_root" orca_dispatch_id)"
  # The pending id is bound to the dispatch that asked it: a restarted worker (a new dispatch) owns
  # a new terminal, so the old question is dead and must be asked afresh.
  if [ -s "$_gate_ask" ] && [ "$(awk '{print $2}' "$_gate_ask")" != "$_gate_disp" ]; then rm -f "$_gate_ask"; fi
  if [ -s "$_gate_ask" ]; then
    _gate_qid="$(awk '{print $1}' "$_gate_ask")"
    echo "→ resuming the pending PLAN-gate question $_gate_qid (timeout ${_gate_ms}ms)"
    orca_ask_resume "$_gate_root" "$_gate_qid" "$_gate_ms" >"$_gate_out" || _gate_rc=$?
  else
    echo "→ asking the coordinator to approve the PLAN (options approve,revise; timeout ${_gate_ms}ms)"
    orca_ask "$_gate_root" "PLAN gate for #$ISSUE -- approve or revise the plan below.

${BODY:0:3000}" approve,revise "$_gate_ms" >"$_gate_out" || _gate_rc=$?
  fi
  _gate_reply="$(cat "$_gate_out")"; rm -f "$_gate_out"
  if [ "$_gate_rc" -eq 3 ]; then
    [ -z "${ORCA_ASK_ID:-}" ] || printf '%s %s\n' "$ORCA_ASK_ID" "$_gate_disp" > "$_gate_ask"
    echo "spoke-ready: the PLAN-gate question is still PENDING (no reply within ${_gate_ms}ms). Re-run this exact command to keep waiting; do NOT start implementing and do NOT ask again." >&2
    exit "${WT_GATE_PENDING_EXIT:-6}"
  fi
  if [ "$_gate_rc" -ne 0 ]; then
    rm -f "$_gate_ask"   # a failed ask leaves nothing worth resuming
    echo "spoke-ready: the PLAN-gate ask failed (${ORCA_ERR:-$ORCA_OUT}) -- if the dispatch capability is missing or stale, re-run with --dispatch-capability <token from your preamble>" >&2
    exit 1
  fi
  rm -f "$_gate_ask"
  printf '%s\n' "$_gate_reply"
  case "$(printf '%s' "$_gate_reply" | tr '[:upper:]' '[:lower:]')" in
    approve*)
      # Approved: this spoke consumes its own gate tag and artifact (their only writer), so the
      # plan-gate guard needs no transcript to know the gate is open.
      git tag -d "$TAG" >/dev/null 2>&1 || true
      git push origin ":refs/tags/$TAG" >/dev/null 2>&1 || true
      rm -f "$_gate_root/.ai-toolkit/gate-$ISSUE.md"
      echo "✓ spoke-ready: PLAN approved -- $TAG consumed; proceed to GREEN" ;;
    *)
      echo "spoke-ready: the plan needs changes (reply above). Amend it, then re-park with --gate." >&2
      exit 3 ;;
  esac
fi
