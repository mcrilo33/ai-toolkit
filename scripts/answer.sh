#!/usr/bin/env bash
# answer.sh <worktree> < question: the auto-answerer for a spoke's gate (06 section 4 step 7, D5). Headless, read-only claude
# in the spoke's worktree, driven by the afk-answering rule. stdout = the reply body (`approve` | `approve with: <change>` | `revise: <change>`; attended also `human: <reason>`), then any
# `WARN:` lines for the human. Exit 0 answered; 3 (ANSWER_MODE=attended only) `human: <reason>`, a plan for the human: the loop leaves it open and queues it; 1 no usable answer (garbage, claude failed, rule missing, no issue in Orca's link, issue unreadable): the caller escalates
# to the human, never a blind approve. Runs with no setting source, no MCP config and no auto-memory, so nothing a worker can write (its CLAUDE.md, rules, ~/.claude/projects/*/memory) reaches the model
# that approves its plan. Auto-memory is switched off twice, independently: --settings autoMemoryEnabled=false and CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 in the environment (an unknown settings key is
# ignored silently, so a CLI rename would fail open; see review.sh).
set -euo pipefail
here="$(cd "${BASH_SOURCE[0]%"${BASH_SOURCE[0]##*/}"}." && pwd -P)"
# shellcheck source=lib.sh
. "$here/lib.sh"
load_env
wt="${1:-}"; [ -d "$wt" ] || usage_exit "usage: answer.sh <worktree> < question"
rule="${ANSWER_RULE:-}"
if [ -z "$rule" ]; then   # the one place of this install layout, never a path above its root
  case "$here" in */.ai-toolkit/scripts) rule="$here/../rules/afk-answering.md" ;; *) rule="$here/../shared/rules/on-demand/afk-answering.md" ;; esac
fi
[ -f "$rule" ] || die "answer rule (afk-answering.md) not found"
case "${ANSWER_MODE:-auto}" in auto | attended) mode="${ANSWER_MODE:-auto}" ;; *) die "ANSWER_MODE takes auto or attended" ;; esac   # a typo must not turn into the mode that always answers
spend="${SPEND_APPROVE_USD:-}"; [[ $spend =~ ^[0-9]+$ ]] || spend=0   # from load_env only; a non-number fails closed: no spend is auto-approved
q="$(cat)"; t="${q#"${q%%[![:space:]]*}"}"   # a worker's permission prompt (permission-relay.sh) is never answered here: the loop denies it, only the user allows it
[[ $t != "PERMISSION REQUEST"* ]] || die "a permission question is never auto-answered (the coordinator denies it; only the user can allow it)"
# The answerer judges the issue as it is now, from GitHub, and puts its text in the prompt. The number comes from Orca's link only (the worker can rewrite
# task.md and its branch name) and the text never from the worktree: when either cannot be had (issue_of / issue_text waited and said why on stderr),
# nothing is judged (exit 1: the caller's unanswered path).
n="$(issue_of "$wt")" || exit 1
issue="$(issue_text "$n")" || exit 1
q="$q

Issue #$n (the only contract, as fetched now; never a task.md in the worktree):
$issue

Mode: $mode
Spend auto-approve: below $spend USD"   # the answerer's own last two lines, written here and never from the worker: the rule keys on them (attended = the loop's routine test and a hand-over, auto = always answer; spend = the priced total below which a spend raise is routine)
out="$(cd "$wt" && printf '%s' "$q" | on_free_account "${RUN:-}" env CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 claude -p --model "$ANSWER_MODEL" --append-system-prompt-file "$rule" --allowedTools Read,Grep,Glob \
  --setting-sources "" --strict-mcp-config --settings '{"autoMemoryEnabled":false}' --no-session-persistence)" || die "claude failed"
last="$(printf '%s\n' "$out" | sed '/^[[:space:]]*$/d' | tail -n 1)"
body="$(printf '%s' "$last" | sed -n 's/^ANSWER:[[:space:]]*\(.*[^[:space:]]\)[[:space:]]*$/\1/p')"; rc=0
case "$(printf '%s' "$body" | tr '[:upper:]' '[:lower:]')" in
  approve) body=approve ;;
  approve*with*:*[![:space:]]*)   # only exactly `approve`, blanks, `with`, `:`, then a non-empty change
    grep -Eiq '^approve[[:space:]]+with[[:space:]]*:[[:space:]]*[^[:space:]]' <<< "$body" || die "no usable ANSWER line: '$last'"
    body="approve with: $(printf '%s' "${body#*:}" | sed 's/^[[:space:]]*//')" ;;
  revise:*[![:space:]]*) body="revise: $(printf '%s' "${body#*:}" | sed 's/^[[:space:]]*//')" ;;
  human:*[![:space:]]*) [ "$mode" = attended ] || die "no usable ANSWER line: '$last'"; body="human: $(printf '%s' "${body#*:}" | sed 's/^[[:space:]]*//')"; rc=3 ;;
  *) die "no usable ANSWER line: '$last'" ;;
esac
printf '%s\n' "$body"
printf '%s\n' "$out" | sed -n 's/^\(WARN:.*[^[:space:]]\)[[:space:]]*$/\1/p'
exit "$rc"
