#!/usr/bin/env bash
# permission-relay: PermissionRequest(*). In a worker (the spoke marker) every tool-permission dialog, whatever raised it (a PreToolUse "ask", an `ask`
# rule, a prompt Claude Code raises itself in bypass mode, a subagent's), is put to the Run with `orca orchestration ask --wait` (orca 1.4.246 returns at once without it: the reply would be "Question ... sent.", never allow) and resolved with the reply:
# exactly `allow` lets the call through, anything else denies. Outside a worker: no output, the local prompt stays. Measured on claude 2.1.289: the event
# fires in bypass mode and an allow/deny from it dismisses the dialog, but a hook that hits its own timeout is killed with NO decision and the dialog stays
# waiting, so the ask is bounded by a kill timer below the hook timeout (settings: 600 s) and every failure (no handle, no Run, orca erroring, timeout (the worker may ask again, up to 3 requests),
# unparsable payload, no jq) answers deny. AskUserQuestion and ExitPlanMode are denied without asking: a hook allow does not resolve ExitPlanMode and
# AskUserQuestion needs the user's answers, not a yes. Each field of the request is cut at PERMISSION_RELAY_CAP (30000 characters; orca 1.4.282 sets no question limit, only 1 MiB on the whole request). `--wait` also returns, exit 0, on Orca's stopped-coordinator notice (seen on orca 1.4.277; with --json: .result.notice and no .result.answer). That is not an answer: the
# relay resumes the same question for the rest of the budget (--resume does not repeat the notice). Only a reply (.result.answer) decides, and it settles the question for good, so any other word is a final deny; a notice is never read, since any message on the thread can show up as one. A denied Bash `orca orchestration send --type worker_done` gets its own message (never resend it in any form, ask the coordinator): the generic one tells the worker to send worker_done again. The question's first line, PERMISSION REQUEST, is what coordinator.sh and the coordinate skill key on.
set -eo pipefail
root="${CLAUDE_PROJECT_DIR:-$PWD}"
[ -e "$root/.ai-toolkit/spoke-run-id" ] || exit 0
deny() { printf '{"hookSpecificOutput":{"hookEventName":"PermissionRequest","decision":{"behavior":"deny","message":"permission relay: denied (%s). %s"}}}\n' "$1" "${2:-Do not retry the same call; say so in your worker_done report.}"; exit 0; }
trap 'deny "the relay itself failed"' ERR; late="You may make the same call again, up to 3 requests in total; if the third is also unanswered, treat it as denied and say so in your worker_done report." # an unanswered request can come back, an explicit deny cannot
in="$(cat)"; tool="$(jq -er .tool_name <<< "$in")"; refused=""; jq -e '.tool_name == "Bash" and (.tool_input.command // "" | test("orca +orchestration +send") and test("--type[ =]+[\"\\x27]?worker_done\\b"))' <<< "$in" > /dev/null && refused="The Run refused this worker_done. Do not send it again in any form (a reworded or shortened resend is the same refusal); ask the coordinator with your preamble's orchestration ask what to do next."
case "$tool" in AskUserQuestion | ExitPlanMode) deny "$tool is not a permission: ask the coordinator with your preamble's orchestration ask";; esac
h="${ORCA_TERMINAL_HANDLE:-}"; [ -n "$h" ] || deny "no Orca terminal handle"
reason=unknown; rf="$root/.ai-toolkit/ask-reasons/$(jq -cS '[.tool_name,.tool_input]' <<< "$in" | shasum -a 256 | cut -d' ' -f1)" # why a PreToolUse ask raised it (danger-guard records it)
if [ -f "$rf" ]; then ts="$(head -n1 "$rf")"; case "$ts" in '' | *[!0-9]*) ts=0;; esac; ts=$((10#${ts:0:10})) # a corrupt epoch is stale, never an arithmetic error
  age=$(($(date +%s) - ts)); if [ "$age" -ge 0 ] && [ "$age" -le 600 ]; then reason="$(tail -n +2 "$rf" | tr -s '[:space:]' ' ' | cut -c1-300)"; fi; rm -f "$rf"; fi # one capped line: it cannot pose as a request field
issue="$(sed -n '1s/^# *//p' "$root/.ai-toolkit/task.md" 2> /dev/null || :)"
q="$(jq -r --arg root "$root" --arg issue "${issue:-unknown}" --arg reason "$reason" --argjson cap "${PERMISSION_RELAY_CAP:-30000}" '
  def show: tostring | if length > $cap then .[:$cap] + "\n[truncated: \(length) chars in all]" else . end;
  "PERMISSION REQUEST (not a plan gate: reply allow or deny)", "issue: \($issue)", "worktree: \($root)", "tool: \(.tool_name)", "cwd: \(.cwd // "?")",
  "mode: \(.permission_mode // "?")", "reason: \($reason)",
  (.tool_input // {} | if type == "object" then to_entries[] else {key: "input", value: .} end | "\(.key | gsub("\n"; " ")):", (.value | if type == "string" then . else tojson end | show | split("\n") | map("  " + .) | join("\n")))' <<< "$in" | LC_ALL=C tr -d '\000-\010\013-\037\177')" # no control bytes (ESC, CR, BEL): the question must not rewrite the approver's terminal
ms="${PERMISSION_RELAY_ASK_MS:-540000}"; left="$ms"; ask=(--question "$q" --options "allow,deny"); SECONDS=0   # one ask budget and one kill deadline, shared by every round
while :; do
  o="$(mktemp)"; orca orchestration ask --from "$h" "${ask[@]}" --wait --json --timeout-ms "$left" > "$o" 2> "$o.err" & p=$!
  k=$((${PERMISSION_RELAY_KILL_S:-570} - SECONDS)); { sleep $((k > 0 ? k : 1)) && touch "$o.killed" && kill -9 $p; } > /dev/null 2>&1 & w=$!   # && : a sleep killed on the normal path must not go on to kill; at least 1 s, whole-second SECONDS must not kill an ask that is only starting
  rc=0; wait $p 2> /dev/null || rc=$?; pkill -P $w 2> /dev/null || :; kill $w 2> /dev/null || :; wait $w 2> /dev/null || :
  out="$(cat "$o")"; killed=0; [ ! -e "$o.killed" ] || killed=1; late_ask=0; grep -q 'ask timeout after' "$o.err" 2> /dev/null && late_ask=1; rm -f "$o" "$o.killed" "$o.err" # measured on orca 1.4.246: a --wait ask that times out exits 1 with "error: ask_timeout: ask timeout after <n>ms; question <id> is still pending. ..." on stderr and a non-empty stdout (unanchored: the older bare line matches too)
  [ "$killed$late_ask" = 00 ] || deny "nobody answered in time" "$late"
  [ "$rc" = 0 ] || deny "the ask failed: no Run to ask, or orca erroring"
  ! jq -e '.result.answer | type == "string"' <<< "$out" > /dev/null 2>&1 || break
  id="$(jq -er .result.messageId <<< "$out")"; ask=(--resume "$id"); left=$((ms - SECONDS * 1000))
  [ "$left" -gt 0 ] || deny "nobody answered in time" "$late"
done
reply="$(jq -er .result.answer <<< "$out")"
reply="${reply#"${reply%%[![:space:]]*}"}"; reply="${reply%"${reply##*[![:space:]]}"}"
[ "$reply" = allow ] || deny "the Run did not answer allow" "$refused"
printf '{"hookSpecificOutput":{"hookEventName":"PermissionRequest","decision":{"behavior":"allow"}}}\n'
