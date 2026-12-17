#!/usr/bin/env bash
# dispatch.sh [--run R] (<issue> | --next [--dry-run] [<issue>]): one issue -> one supervised worker (06 section 4 steps 2, 3, 5, 6).
# The Run is explicit (--run or $RUN, never inferred: a coordinator's Run must not be picked up by accident).
# --retry-of D --task T <issue>: relaunch the issue's worker (a new claude-spoke terminal in its worktree) on the same task; Orca re-seeds the spec.
# --address "<spec>" <issue>: same fresh terminal, but a NEW task whose spec is the text (a review/CI round: worker-start refuses --task with --spec,
# and Orca does not accept a new task on an idle two-step terminal: agent_unconfigured). Both first refresh the worktree's installed
# copies from the main checkout (setup.sh --refresh), keeping its spoke-run-id; a failed refresh starts no agent.
# --round (with --address): the new task is titled "#<n> round", a round the human asked for (coordinator.sh counts the retry budget from the last one).
# --account <name>: the Claude account the worker runs on, one the project lists (CLAUDE_ACCOUNTS, #556); with --retry-of it is a failover after a usage limit, which coordinator.sh's rounds() does not count. Without it a list of 2+ accounts uses the first one not exhausted;
# the launch line carries the name and the Run's spool records it (account/<dispatch>, failover/<dispatch>).
# --model <id>: with --retry-of/--address, the model the worker runs on instead of the issue's Model: footer (#551: the fallback after a usage limit); a --retry-of without it keeps the model recorded for the dispatch it retries. The model of
# every dispatch is recorded in the Run's spool (model/<dispatch>), and a --model retry is marked failover/<dispatch> like an account failover: it only moved the task, so coordinator.sh's rounds() does not count it.
# --next <issue>: the same pick restricted to that issue, so it starts only if it is ready (exit 3 and a message when it is not).
# POST_DISPATCH_CMD (a project's own command, empty by default) runs once after a first dispatch of an issue with a Tracker: footer, never for --retry-of or --address: <cmd> <issue> <key>, BASE_BRANCH in its environment, output to stderr; a failure only warns.
# Records the issue given to the dispatch (lib.sh spool_dir). Prints one JSON line {issue,dispatch,worktree,terminal} (--dry-run: just the picked number). Exit: 0 dispatched, 1 error, 2 usage, 3 --next: nothing ready, 4 Claude's folder-trust dialog blocks the start (still up after one answer, or a layout the keys are not known for): the repo root is not trusted, no issue is at fault.
set -euo pipefail
here="$(cd "${BASH_SOURCE[0]%"${BASH_SOURCE[0]##*/}"}." && pwd -P)"
# shellcheck source=lib.sh
. "$here/lib.sh"
load_env
run="${RUN:-}"; n=""; only=""; next=0; dry=0; retry_of=""; task=""; address=""; round=0; account=""; named=""; model_opt=""; tries="${DISPATCH_TRIES:-60}"; poll="${AI_TOOLKIT_POLL:-3}"
while [ $# -gt 0 ]; do
  case "$1" in
    --run) run="${2:-}"; shift ;;
    --next) next=1 ;;
    --dry-run) dry=1 ;;
    --retry-of) retry_of="${2:-}"; shift ;;
    --task) task="${2:-}"; shift ;;
    --address) address="${2:-}"; shift ;;
    --round) round=1 ;;
    --account) account="${2:-}"; named=1; shift ;;
    --model) model_opt="${2:-}"; [ -n "$model_opt" ] || usage_exit "--model needs an id"; shift ;;
    [0-9]*) n="$1" ;;
    *) usage_exit "usage: dispatch.sh [--run R] <issue> | --next" ;;
  esac; shift
done
[ -n "$run" ] || usage_exit "no Run: pass --run or set RUN"
[ "$next" = 1 ] || [ -n "$n" ] || usage_exit "usage: dispatch.sh [--run R] <issue> | --next | --retry-of D --task T <issue>"
[ -z "$retry_of" ] || [ -n "$task" ] || usage_exit "--retry-of needs --task"
[ -z "$model_opt" ] || [ -n "$retry_of$address" ] || usage_exit "--model needs --retry-of or --address"
: "${ORCA_TERMINAL_HANDLE:?run me from the coordinator Orca terminal}"
main="$(git rev-parse --path-format=absolute --git-common-dir)"; main="${main%/*}"
base="origin/$BASE_BRANCH"

# Ready = not hold/blocked/awaiting-main (merged into BASE_BRANCH or in a PR, waiting for MAIN_BRANCH), blockers closed, not in flight, Scope disjoint from every in-flight Scope
# (a missing or `*` scope is exclusive and collides with everything); `priority` first, then number.
# shellcheck disable=SC2016
PICK='def scope: [(.body // "") | split("\n")[] | select(test("^\\s*[Ss]cope:"))] | .[-1]
    | if . == null then null else (sub("^\\s*[Ss]cope:"; "") | gsub(","; " ") | [splits(" +")] | map(select(. != "")))
      | if length == 0 or index("*") != null then null else . end end;
  def clash($a; $b): $a == null or $b == null or (($a - ($a - $b)) | length > 0);
  def names: [.labels.nodes[].name];
  (map(select(.number as $x | ($busy | index($x)) != null) | scope)) as $held
  | [.[] | . as $i | scope as $s
      | select($only == null or $i.number == $only)
      | select(($busy | index($i.number)) == null)
      | select($label == "" or (names | index($label)) != null)
      | select(names | any(. == "hold" or . == "blocked" or . == "status:awaiting-main") | not)
      | select([$i.blockedBy.nodes[] | select(.state != "CLOSED")] | length == 0)
      | select($held | all(clash($s; .) | not))
      | {n: $i.number, p: (if (names | index("priority")) == null then 1 else 0 end)}]
  | sort_by([.p, .n]) | (.[0].n // empty)'
pick_next() {   # $only: restrict the pick to that issue (--next <issue>)
  local nodes busy by_label=()
  [ -z "${DISPATCH_LABEL:-}" ] || by_label=(-f "labels[]=$DISPATCH_LABEL")   # filtered server-side: foreign issues must not fill the 100-issue window
  # shellcheck disable=SC2016
  nodes="$(gh api graphql -F owner='{owner}' -F name='{repo}' -F limit=100 ${by_label[@]+"${by_label[@]}"} --jq '.data.repository.issues.nodes' -f query='
    query($owner:String!, $name:String!, $limit:Int!, $labels:[String!]) { repository(owner:$owner, name:$name) { issues(states: OPEN, labels: $labels, first: $limit, orderBy: {field: CREATED_AT, direction: ASC}) {
      nodes { number body labels(first: 20) { nodes { name } } blockedBy(first: 50) { nodes { number state } } } } } }')" || die "gh api graphql failed"
  busy="$(orca_json worktree list --repo "path:$main" | jq -c '[.result.worktrees[].linkedIssue | select(. != null)]')" || die "worktree list failed"
  printf '%s' "$nodes" | jq -r --argjson busy "$busy" --argjson only "${only:-null}" --arg label "${DISPATCH_LABEL:-}" "$PICK"
}

ROUND_NOTE="Land: human. The issue is worked in rounds and only the human decides when it lands. Each round ends with worker_done --outcome succeeded whose body is a round report instead of the 3-sentence summary: the measurements, which acceptance items are still open (left for a next round, never marked DEFERRED), and the absolute paths of the artefacts the human should look at (gitignored ones included). Never land or merge. An address: re-engagement is the human's guidance for the next round: follow it, then report the new round the same way."
seed() {   # $1 = gate: plan = full cycle; none = light lane (no PLAN gate, no in-worker review)
  local s="Read .ai-toolkit/task.md. Run /solo-cycle." review=" -> in-spoke code-review" key="" rounds=""
  [ -z "$tracker" ] || key="Put the tracker key in every commit subject, keeping the #$n anchor: type(scope): subject ($tracker, #$n). "
  [ "$1" = none ] || s="$s Gate: plan. Explore, write the plan, then run your preamble's ask command with the plan as the question and options approve,revise; do not edit code before approve. The reply is one of: approve (start work); approve with: <change> (apply the change and start work, do NOT ask again; if you cannot apply it without altering the approach, say so in your worker_done report instead of re-asking); revise: <change>, amend the plan and ask again (max 2 rounds). Any other message on the plan question, such as Orca's 'Decide it yourself' notice, is not an answer: run orca orchestration ask --resume <message id> (the question's id) and keep waiting; never decide the plan yourself."
  [ "$1" != none ] || review=""
  [ "$land" != human ] || rounds=" $ROUND_NOTE"
  printf '%s' "$s A confirmed defect or deliberately deferred follow-up found outside the issue's Scope is handed to its scoper agent to file, per .ai-toolkit/rules/bug-triage.md, not just mentioned in worker_done. Anything you deliberately leave unfiled goes in worker_done on its own line, \"DEFERRED: <item>\", one item per line: only those lines are routed after the land, so never mark one you already filed. Send no heartbeat messages: report only with worker_done, a question, or an escalation. An ask that times out is still pending: resume it with orca orchestration ask --resume <message id> and keep waiting; never send worker_done --outcome failed because a question got no reply yet (also for a question raised after a permission request nobody answered). In a recursive delete, write the target as a literal path inside the worktree or the scratch directory, never a variable or a command substitution: the guard allows the first and asks for the second. ${key}Cycle per subtask: RED -> GREEN -> REFACTOR${review} -> git push -u origin HEAD. When the acceptance criteria hold: push, then send worker_done --outcome succeeded with a 3-sentence summary. Never merge or push the base branch.$rounds"
}

start_worker() {   # worker-start with the common flags; $@ = placement flags. Sets $disp.
  local out what=(--task-title "#$n $title" --spec "$(seed "$gate")")
  [ -z "$retry_of" ] || what=(--task "$task" --retry-of "$retry_of")
  [ -z "$address" ] || what=(--task-title "#$n $([ "$round" = 1 ] && echo round || echo address)" --spec "$address$([ "$land" != human ] || echo " $ROUND_NOTE")")   # a fresh agent reads no seed: a Land: human issue repeats the report reminder
  local tried=0
  until out="$(orca_mutate orchestration worker-start --run "$run" --from "$ORCA_TERMINAL_HANDLE" "$@" "${what[@]}" --timeout-ms 120000)"; do
    # worker-start met the folder-trust dialog (#547): Orca may report claude while it is still up, or it ignored the keys sent as it opened. Answered once
    # (only the layout the keys are known for), then the root needs trusting by hand: exit 4, never a defect of the issue.
    if [ -n "${term:-}" ] && [ "$(jq -r '.result.failedStage // empty' <<< "$out" 2> /dev/null)" = agent_readiness ] && _trust_dialog_up "$term" "trust this folder|No, exit"; then
      if [ "$tried" = 0 ] && _trust_dialog_up "$term"; then tried=1; _answer_trust_dialog "$term"; continue; fi
      trust_root_exit
    fi
    die "worker-start failed: $(printf '%s' "$out" | jq -c '{state: .result.state, stage: .result.failedStage}' 2> /dev/null)"
  done
  disp="$(printf '%s' "$out" | jq -r '.result.dispatchId // empty')"
  # Exit 0 is also a start whose turn Orca has not observed (state starting, or outcome_unknown): a startup question may be holding claude (#599). One Escape; the override launch has no terminal to read.
  # The folder-trust dialog is answered instead, once, and read again (#602): Orca still holds this dispatch and types the brief when claude is ready, so worker-start is not run again.
  # Still up, or a layout the keys are not known for: no other key, Orca's dispatch is stopped (it is not recorded here yet) and the root needs trusting by hand. The bypass-mode dialog gets no key.
  if [ -n "${term:-}" ] && [ "$(jq -r '.result.state // "ready"' <<< "$out" 2> /dev/null)" != ready ]; then
    if _trust_dialog_up "$term" "trust this folder"; then
      { _trust_folder_dialog_up "$term" && _answer_trust_dialog "$term" && wait_until 5 "${AI_TOOLKIT_POLL:-3}" _trust_dialog_gone "$term"; } \
        || { [ -z "$disp" ] || orca_mutate orchestration worker-stop --dispatch "$disp" > /dev/null 2>&1 || true; trust_root_exit; }
    else dismiss_startup_question "$term"; fi
  fi
  [ -n "$disp" ] || die "worker-start returned no dispatch id: nothing could verify this worker"
}
# --- launch path (06 Q1): DISPATCH_LAUNCH=twostep. After Orca's agentCmdOverrides.claude
# points at bin/claude-spoke, flip the default below to `override` (a single worker-start, no terminal step).
launch_twostep() {
  local o
  o="$(orca_json worktree create --repo "path:$main" --name "$name" --base-branch "$base" --issue "$n" --setup run)" || die "worktree create failed: $o"
  wt="$(printf '%s' "$o" | jq -r '.result.worktree.path // empty')"; [ -n "$wt" ] || die "worktree create returned no path: $o"
  wait_until "$tries" "$poll" test -f "$wt/.ai-toolkit/setup-done" || die "setup did not finish in $wt (see its Orca setup terminal)"
  term="$(spawn_claude "$wt" "$name-agent" "$model" "$effort" "$account")"
  start_worker --worktree "path:$wt" --terminal "$term"; sel="path:$wt"
}
launch_retry() {
  local s
  s="$(worktree_of "$n")" || die "retry: no worktree of this repo for issue $n"   # never the cross-repo issue:<n> selector (#531)
  wt="${s#path:}"
  # A kept worktree still holds the copies it was created with: bring them up to date first, as a new worktree's setup does.
  # stderr, so a host's setup.local.sh output never precedes dispatch's one JSON line.
  ORCA_ROOT_PATH="$main" ORCA_WORKTREE_PATH="$wt" bash "$here/setup.sh" --refresh >&2 || die "refresh of $wt failed: no agent was started in it"
  term="$(spawn_claude "$wt" "$name-agent" "$model" "$effort" "$account")"
  start_worker --worktree "path:$wt" --terminal "$term"; sel="path:$wt"
}
launch_override() {
  [ -z "$account" ] || [ "$account" = "$(first_account)" ] || die "the override launch cannot carry account '$account' (Orca's own agent launch): use the two-step launch"
  start_worker --worktree new-top-level --repo "path:$main" --name "$name" --base-branch "$base" --agent claude --model "$model" --effort "$effort"
  sel="name:$name"; term=""
  wt="$(orca_json worktree show --worktree "$sel" | jq -r '.result.worktree.path // empty')"
}
# ---

dispatch() {
  local issue body slug
  n="$1"
  issue="$(gh_issue "$n")" || die "cannot read issue $n"
  title="$(printf '%s' "$issue" | jq -r .title)"; body="$(printf '%s' "$issue" | jq -r '.body // ""')"
  gate="$(issue_footer "$body" Gate | tr '[:upper:]' '[:lower:]')"; gate="${gate:-$GATE_DEFAULT}"
  read -r model effort _ <<< "$(issue_footer "$body" Model)"
  model="${model:-$SPOKE_MODEL}"; effort="${effort:-$SPOKE_EFFORT}"
  case "$model_opt" in *[!A-Za-z0-9._-]*) die "bad Model '--model $model_opt'" ;; esac
  if [ -n "$model_opt" ]; then model="$model_opt"
  elif [ -n "$retry_of" ] && _dispatch_id_ok "$retry_of"; then local kept=""; read -r kept < "$(spool_dir "$run")/model/$retry_of" 2> /dev/null || true; model="${kept:-$model}"; fi   # the model recorded for the dispatch this one replaces: a plain relaunch after a fallback must not go back to the model at its limit (an --address round starts on the footer model unless --model names one: coordinator.sh's redispatch() keeps the fallback for an automatic round, named() leaves a human-requested one on the footer)
  # The model/effort end up in a shell command typed into a terminal: allow nothing but id characters.
  case "$model$effort" in *[!A-Za-z0-9._-]*) die "issue $n: bad Model footer '$model $effort'" ;; esac
  land="$(issue_footer "$body" Land | LC_ALL=C tr -d '[:space:]' | LC_ALL=C tr '[:upper:]' '[:lower:]')"; land="${land:-auto}"
  case "$land" in auto | human) ;; *) die "issue $n: bad Land footer '$land'" ;; esac
  tracker="$(issue_footer "$body" Tracker)"; tracker="${tracker%"${tracker##*[![:space:]]}"}"   # a body edited on GitHub comes back with CRLF
  case "$tracker" in *[!A-Za-z0-9._/#-]*) die "issue $n: bad Tracker footer '$tracker'" ;; esac
  slug="$(printf '%s' "$title" | LC_ALL=C tr '[:upper:]' '[:lower:]' | LC_ALL=C tr -cs 'a-z0-9' '-' | cut -c1-40 | sed 's/^-*//; s/-*$//')"
  name="$n-${slug:-issue}"
  if [ -n "$named" ]; then valid_account "$account" || die "'$account' is not an account name"; account_listed "$account" || die "account '$account' is not listed in CLAUDE_ACCOUNTS (${CLAUDE_ACCOUNTS:-empty})"
  elif multi_account; then account="$(free_account "$run")" || die "every account of CLAUDE_ACCOUNTS (${CLAUDE_ACCOUNTS}) is exhausted: nothing is started until a reset"; fi
  if [ -n "$retry_of$address" ]; then launch_retry; else "launch_${DISPATCH_LAUNCH:-twostep}"; fi
  status_label add "$n"
  [ -z "$retry_of$address" ] || gh issue edit "$n" --remove-label "$AWAITING_LABEL" > /dev/null 2>&1 || true   # a reviewer asked for changes: the issue is worked again
  orca_json worktree set --worktree "$sel" --issue "$n" --workspace-status in-progress > /dev/null || die "worktree set failed for $sel"
  [ -z "$account" ] || record_account "$run" "$disp" "$account" "$([ -z "$retry_of" ] || [ -z "$named" ] || echo 1)"   # a retry that names its account is a failover
  record_dispatch "$run" "$disp" "$n"   # what coordinator.sh's ctx() checks Orca's link against: the worker can relink its worktree, not rewrite this
  (umask 077; d="$(spool_dir "$run")"; mkdir -p "$d/model"; printf '%s\n' "$model" > "$d/model/$disp"   # the id passed record_dispatch's check just above
    [ -z "$model_opt" ] || [ -z "$retry_of" ] || [ -n "$named" ] || { mkdir -p "$d/failover"; : > "$d/failover/$disp"; })   # a --model retry only moved the task (a named account already marked it)
  [ -z "$tracker" ] || [ -z "${POST_DISPATCH_CMD:-}" ] || [ -n "$retry_of$address" ] || {   # a first dispatch only: a review round must not run the project's start step again
    BASE_BRANCH="$BASE_BRANCH" bash -c "$POST_DISPATCH_CMD \"\$@\"" post-dispatch "$n" "$tracker" >&2 || echo "dispatch: warning: POST_DISPATCH_CMD failed for $tracker (the worker is started)" >&2; }
  jq -nc --argjson issue "$n" --arg dispatch "$disp" --arg worktree "$wt" --arg terminal "$term" \
    '{issue: $issue, dispatch: $dispatch, worktree: $worktree, terminal: $terminal}'
}

if [ "$next" = 1 ]; then
  only="$n"; n="$(pick_next)"
  [ -n "$n" ] || { if [ -n "$only" ]; then echo "dispatch: #$only is not ready (on hold, blocked, in flight, an open blocker, or a Scope that overlaps an in-flight issue${DISPATCH_LABEL:+, or lacks the $DISPATCH_LABEL label})" >&2; else echo "dispatch: nothing ready" >&2; fi; exit 3; }
  [ "$dry" = 0 ] || { echo "$n"; exit 0; }
elif [ -n "${DISPATCH_LABEL:-}" ] && [ -z "$retry_of$address" ]; then   # an explicit dispatch bypasses the pick: it still refuses an issue the toolkit did not file
  v="$(gh issue view "$n" --json labels)" || die "cannot read issue $n"
  jq -e --arg l "$DISPATCH_LABEL" '.labels | map(.name) | index($l)' <<< "$v" > /dev/null || die "issue $n lacks the $DISPATCH_LABEL label: not a toolkit issue"
fi
dispatch "$n"
