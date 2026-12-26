#!/usr/bin/env bash
# ai-toolkit v2 shared helpers: source me. No `set` here, the caller owns the shell options.
# Every script finds its own directory as below, without a dirname process: ${p%"${p##*/}"} is the path less its last word ("" for a bare name), then ".".
AI_TOOLKIT_LIB_DIR="$(cd "${BASH_SOURCE[0]%"${BASH_SOURCE[0]##*/}"}." && pwd)"

die() { printf '%s: %s\n' "${0##*/}" "$*" >&2; exit 1; }
warn() { printf '%s: warning: %s\n' "${0##*/}" "$*" >&2; }

# KEY=VALUE lines; a variable that is already set is never overwritten. Assigned, NOT exported:
# the local file may hold secrets, and a caller that needs a key in a child env exports it itself.
_load_env_file() {
  local line k v
  [ -f "$1" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in '' | \#*) continue ;; esac
    k="${line%%=*}"; v="${line#*=}"
    case "$k" in '' | *[!A-Z0-9_]*) continue ;; esac
    v="${v#\"}"; v="${v%\"}"
    if ! eval "[ -n \"\${$k+set}\" ]"; then printf -v "$k" %s "$v"; fi
  done < "$1"
}

# Precedence: caller env > local override (main checkout, gitignored) > shipped defaults, which
# sit in settings/ in the ai-toolkit repo and next to scripts/ (.ai-toolkit/) in a synced target.
load_env() {
  local d="$AI_TOOLKIT_LIB_DIR" root
  root="${ORCA_ROOT_PATH:-}"
  if [ -z "$root" ]; then root="$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null || echo ./.git)"; root="${root%/*}"; fi
  _load_env_file "${AI_TOOLKIT_LOCAL_ENV:-$root/.ai-toolkit/ai-toolkit.local.env}"
  if [ -n "${AI_TOOLKIT_ENV:-}" ]; then _load_env_file "$AI_TOOLKIT_ENV"
  elif [ -f "$d/../settings/ai-toolkit.env" ]; then _load_env_file "$d/../settings/ai-toolkit.env"
  else _load_env_file "$d/../ai-toolkit.env"; fi
}

# orca_json <args...>: a read; prints the --json reply.
orca_json() { orca "$@" --json; }

# orca_mutate <args...>: one mutation. The CLI drops a long call at ~30 s while Orca carries on
# (03 #12), so an unsettled result is replayed with the SAME --retry-request id and can never
# double-apply. A definite failure is returned at once. Only for verbs that take --retry-request.
orca_mutate() {
  local rid out err rc=0
  rid="$(uuidgen 2>/dev/null || printf '%s-%s' "$(date +%s)" "$RANDOM")"
  err="$(mktemp)"
  for _ in 1 2 3; do
    out="$(orca "$@" --retry-request "$rid" --json 2>"$err")" && rc=0 || rc=$?
    [ "$rc" -eq 0 ] && break
    case "$out $(< "$err")" in
      *runtime_unavailable* | *outcome_unknown* | *"closed the connection"*) sleep "${ORCA_RETRY_SLEEP:-2}" ;;
      *) break ;;
    esac
  done
  [ ! -s "$err" ] || cat "$err" >&2; rm -f "$err"
  printf '%s\n' "$out"
  return "$rc"
}

# gh: AI_TOOLKIT_GH (caller env or the local env file) swaps the binary. The e2e stubs GitHub this way, because
# Orca's setup terminal does not inherit the caller's PATH.
gh() { command "${AI_TOOLKIT_GH:-gh}" "$@"; }

# gh_issue <n>: {number,title,body} of one issue.
gh_issue() { gh issue view "$1" --json number,title,body; }

# The one definition of .ai-toolkit/task.md text: task_md renders {number,title,body} (stdin) to it. setup.sh writes the file with it; the
# gates put the same text in their prompt (issue_text) and never read or write the file.
task_md() { jq -r '"# #\(.number) \(.title)\n\n\(.body)"'; }

# issue_of <worktree> [tries]: the issue a worktree belongs to, from Orca's link ONLY. Which issue a worktree is for is set by the coordinator and read
# back from Orca; the branch name and task.md are the worker's to rewrite, so a gate never reads them. An Orca that cannot answer (error, non-JSON, no
# worktree object) is retried every AI_TOOLKIT_POLL seconds, ORCA_LINK_TRIES times (default 40, about 2 minutes), never guessed around; an answer of "no
# link" is final. rc 0 prints the number; 1 Orca has no usable link; 2 Orca never answered. Each failure names the worktree and the cause on stderr.
_orca_link_once() {   # prints only on success: wait_until's caller captures every attempt's stdout
  local o
  o="$(orca_json worktree show --worktree "path:$1" 2> /dev/null | jq -er '.result.worktree | if type == "object" then .linkedIssue // "" else error("no worktree") end' 2> /dev/null)" && printf '%s' "$o"
}
issue_of() {
  local n
  n="$(wait_until "${2:-${ORCA_LINK_TRIES:-40}}" "${AI_TOOLKIT_POLL:-3}" _orca_link_once "$1")" || { printf '%s: Orca could not answer for %s: no issue number is guessed\n' "${0##*/}" "$1" >&2; return 2; }
  [ -n "$n" ] || { printf '%s: no issue linked in Orca for %s\n' "${0##*/}" "$1" >&2; return 1; }
  case "$n" in *[!0-9]*) printf "%s: Orca's link '%s' for %s is not an issue number\n" "${0##*/}" "$n" "$1" >&2; return 1 ;; esac
  printf '%s' "$n"
}

# worktree_of <n>: the `path:<p>` selector of this repo's one worktree linked to issue n (the inverse of issue_of). The list is scoped to the
# main checkout's repo (--repo), and rows are kept only when their repoId matches the main checkout's row, so another Orca project's worktree
# linked to the same number is never matched (#531). rc 1 when Orca could not answer, or when this repo has zero or several matches: the
# caller fails closed instead of falling back to the cross-repo `issue:<n>` selector.
worktree_of() {
  local main rows k
  main="$(git rev-parse --path-format=absolute --git-common-dir)" || return 1; main="${main%/*}"
  rows="$(orca_json worktree list --repo "path:$main" 2> /dev/null | jq -c --arg p "$main" --argjson n "$1" \
    '.result.worktrees as $all | ([$all[] | select(.path == $p)][0].repoId) as $r | [$all[] | select(.repoId == $r and .linkedIssue == $n) | .path]')" \
    && [ -n "$rows" ] || { printf '%s: Orca could not list the worktrees of %s\n' "${0##*/}" "$main" >&2; return 1; }
  k="$(jq length <<< "$rows")"
  [ "$k" = 1 ] || { printf '%s: %s worktrees of this repo are linked to #%s in Orca\n' "${0##*/}" "$k" "$1" >&2; return 1; }
  printf 'path:%s' "$(jq -r '.[0]' <<< "$rows")"
}

# issue_text <n>: the live issue text for a gate's prompt, from GitHub only. The worker's worktree copy is its own to rewrite, so no gate judges it
# and none falls back to it. A gh that fails (or returns nothing) is retried every AI_TOOLKIT_POLL seconds, ORCA_LINK_TRIES times (the same bound as
# issue_of: about 2 minutes), then rc 1 names the issue on stderr: the gate declines rather than judging a weaker source.
_issue_text_once() {   # prints only on success (a failed try leaks nothing); a failure leaves gh's first stderr line in _ISSUE_ERR for the decline message
  local t e; e="$(mktemp)"
  if t="$({ gh_issue "$1" | task_md; } 2> "$e")" && [ -n "$t" ]; then rm -f "$e"; printf '%s' "$t"; return 0; fi
  _ISSUE_ERR="$(head -n 1 "$e")"; rm -f "$e"; return 1
}
issue_text() {
  local _ISSUE_ERR=""
  wait_until "${ORCA_LINK_TRIES:-40}" "${AI_TOOLKIT_POLL:-3}" _issue_text_once "$1" || { printf '%s: cannot read issue %s from GitHub (%s); nothing is judged\n' "${0##*/}" "$1" "${_ISSUE_ERR:-gh failed or returned nothing}" >&2; return 1; }
}

# status_label <add|remove> <issue> [label]: the one `status:in-progress` marker follows the worker (label: status:awaiting-main for an issue waiting on its merge into MAIN_BRANCH).
# A failure only warns: the work it marks is already done.
# shellcheck disable=SC2034  # read by land.sh, dispatch.sh and coordinator.sh
AWAITING_LABEL="status:awaiting-main"
status_label() {
  local l="${3:-status:in-progress}"
  if [ "$1" = add ]; then
    gh issue edit "$2" --add-label "$l" > /dev/null 2>&1 \
      || { gh label create "$l" --color FBCA04 > /dev/null 2>&1 || true; gh issue edit "$2" --add-label "$l" > /dev/null || warn "cannot label #$2 $l"; }
  else gh issue edit "$2" --remove-label "$l" > /dev/null || warn "cannot remove $l from #$2"; fi
}

# resolve_main: sets MAIN_BRANCH (the true main, where an issue is done) and main_kind: "" = done at land (MAIN_BRANCH empty or = BASE_BRANCH), integration (MAIN_BRANCH != BASE_BRANCH:
# the toolkit pushes BASE_BRANCH, humans merge into MAIN_BRANCH), pr (LAND_MODE=pr: the base is protected, each issue is a PR into it). rc 1 = an incoherent pair.
resolve_main() {
  local base="${BASE_BRANCH:-}"
  case "${LAND_MODE:-}" in
    pr) [ -z "${MAIN_BRANCH:-}" ] || [ "$MAIN_BRANCH" = "$base" ] || return 1; MAIN_BRANCH="$base"; main_kind="pr" ;;
    "") MAIN_BRANCH="${MAIN_BRANCH:-$base}"; main_kind=""; [ "$MAIN_BRANCH" = "$base" ] || main_kind=integration ;;
    *) return 1 ;;
  esac
}
# pr_of <n>: the PR into MAIN_BRANCH (integration: from BASE_BRANCH) whose body says `Closes #n`, as one JSON object: the merged one if any, else the newest; rc 1 = none, or gh failed.
pr_of() {
  local hd=(); [ "$main_kind" != integration ] || hd=(--head "$BASE_BRANCH")
  gh pr list --base "$MAIN_BRANCH" ${hd[@]+"${hd[@]}"} --state all --limit 100 --json number,url,state,reviewDecision,mergeCommit,body,headRefOid,reviews \
    | jq -ce --argjson n "$1" '[.[] | select(.body | test("Closes #\($n)([^0-9]|$)"))] | sort_by(.number) | (map(select(.state == "MERGED")) | last) // last // empty'
}
# pr_changes_requested <pr json>: a CHANGES_REQUESTED review made on the PR's current head (GitHub keeps the decision after new commits, until the reviewer reviews again).
# `reviews` (not `latestReviews`) carries commit{oid}; each reviewer's latest non-comment review decides, as in GitHub's own reviewDecision.
pr_changes_requested() {
  jq -e '.reviewDecision == "CHANGES_REQUESTED" and (.headRefOid as $h | [.reviews[]? | select(.state | IN("APPROVED", "CHANGES_REQUESTED", "DISMISSED"))]
    | group_by(.author.login) | map(max_by(.submittedAt)) | any(.state == "CHANGES_REQUESTED" and .commit.oid == $h))' <<< "$1" > /dev/null
}

# issue_footer <body> <Key>: value of the last `Key: value` line (Scope:, Gate:, Model:).
issue_footer() { printf '%s\n' "$1" | sed -n "s/^$2:[[:space:]]*//p" | tail -n 1; }

valid_run() { [[ "$1" =~ ^run_[a-z0-9]+$ ]]; }   # an Orca Run id: it names a directory, so nothing else gets near the spool path
# spool_dir <run-id>: the coordinator's only state, outside every worktree (AITK_STATE_DIR relocates it): replies/ queued human answers,
# holder.<pid> = "<handle> <mode>" of a live coordinator.sh (the --stop wait signal, and --status's mode),
# dispatch/<id> = the issue number dispatch.sh gave that dispatch (ctx() checks Orca's worker-writable link against it).
spool_dir() { valid_run "$1" || die "bad run id '$1'"; echo "${AITK_STATE_DIR:-$HOME/.ai-toolkit/coordinator}/$1"; }
_dispatch_id_ok() { [[ $1 =~ ^[A-Za-z0-9_-]+$ ]]; }   # the id names a file
record_dispatch() {   # <run> <dispatch> <issue>
  _dispatch_id_ok "$2" || die "bad dispatch id '$2'"
  local d; d="$(spool_dir "$1")/dispatch"; (umask 077; mkdir -p "$d"; printf '%s\n' "$3" > "$d/$2")
}
# usage_limit_reset <escalation body>: rc 0 when the body is Orca's report of a usage-limit stop, prints the reset text (empty when the body gives none). Orca's body is its worker line ("Worker <term> hit an error while running task ..."), then the line "Error: Claude hit its usage limit.", then "Details from the agent: ... resets 6pm (Europe/Paris)", or "... resets Nov 28, 6pm (Europe/Paris)" / "... resets Dec 7 at 6pm (Europe/Paris)" when the reset is days away, as a weekly limit's is; a date prints as "Dec 7, 6pm (Europe/Paris)" whichever form it came in.
# The one detection of this stop: the account failover (#556) and the model fallback (#551) both use it, so a change in Orca's wording is fixed in one place (until then the stop is left to the sweep, as any escalation of a live worker is).
usage_limit_reset() {
  local head=${1%%$'\n'Details from the agent:*}
  [[ ${1%%$'\n'*} == "Worker "*" hit an error while running task "* && $'\n'$head$'\n' == *$'\n'"Error: Claude hit its usage limit."$'\n'* ]] || return 1   # Orca's framing only: what follows "Details from the agent:" is the agent's text, and a worker quoting the phrase must not move an account
  _reset_text "${1:${#head}}"
  return 0
}
# _reset_text <text>: the reset a usage-limit text names ("resets 6pm (Europe/Paris)", "resets Dec 7 at 6pm (Europe/Paris)"), as reset_epoch reads it; empty when it names none.
_reset_text() {
  local re='resets (([A-Z][a-z]{2} [0-9]{1,2})(, | at ))?([0-9]{1,2}(:[0-9]{2})?[ap]m( \([A-Za-z0-9_/+-]+\))?)'
  if [[ $1 =~ $re ]]; then printf '%s' "${BASH_REMATCH[2]:+${BASH_REMATCH[2]}, }${BASH_REMATCH[4]}"; fi
  return 0
}
# _civil_days <y> <m> <d>: days since 1970-01-01 of a Gregorian date, by arithmetic alone (no `date -j`/`-d`: BSD and GNU alike).
_civil_days() {
  local y=$1 m=$((10#$2)) d=$((10#$3)) era yoe doy
  [ "$m" -gt 2 ] || y=$((y - 1))
  era=$((y / 400)); yoe=$((y - era * 400)); doy=$(((153 * (m > 2 ? m - 3 : m + 9) + 2) / 5 + d - 1))
  echo $((era * 146097 + yoe * 365 + yoe / 4 - yoe / 100 + doy - 719468))
}
# reset_epoch <"6pm (Europe/Paris)" | "Nov 28, 6pm (Europe/Paris)">: the epoch of the next such time of day in that zone, or of that date and time (the zone's own calendar: its days from today, next year's date when this year's is long past, as January named in December; a date more than half a year ahead is a December read in January, passed); a dated reset already passed is a short hold, a text it cannot read (or an unknown zone) a one-hour hold, never an unbounded one. Arithmetic on the zone's own clock, no `date -j`/`-d`.
reset_epoch() {
  local re='^(([A-Z][a-z]{2}) ([0-9]{1,2}), )?([0-9]{1,2})(:([0-9]{2}))?([ap]m) \(([A-Za-z0-9_/+-]+)\)$' now h m z hh mm ss delta mon md=0 i y cm dom today days
  local -a months=(Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec)
  if [[ $1 =~ $re ]] && [ -e "/usr/share/zoneinfo/${BASH_REMATCH[8]}" ] && [ "$((10#${BASH_REMATCH[4]}))" -ge 1 ] && [ "$((10#${BASH_REMATCH[4]}))" -le 12 ]; then
    h=$((10#${BASH_REMATCH[4]} % 12)); m=$((10#${BASH_REMATCH[6]:-0})); z="${BASH_REMATCH[8]}"; [ "${BASH_REMATCH[7]}" != pm ] || h=$((h + 12))
    mon="${BASH_REMATCH[2]}"; dom=$((10#${BASH_REMATCH[3]:-0}))
    if [ -n "$mon" ]; then
      for i in "${!months[@]}"; do if [ "${months[i]}" = "$mon" ]; then md=$((i + 1)); fi; done
      if [ "$md" -eq 0 ] || [ "$dom" -lt 1 ] || [ "$dom" -gt 31 ]; then printf '%s' $(($(date +%s) + 3600)); return; fi
    fi
    read -r now hh mm ss y cm today <<< "$(TZ="$z" date '+%s %H %M %S %Y %m %d')"   # one call: the instant and the zone's clock and date at it, so a second ticking between reads cannot skew the reset
    delta=$((h * 3600 + m * 60 - (10#$hh * 3600 + 10#$mm * 60 + 10#$ss)))
    if [ -n "$mon" ]; then
      days=$(( $(_civil_days "$y" "$md" "$dom") - $(_civil_days "$y" "$cm" "$today") ))
      if [ "$days" -lt -180 ]; then days=$(( $(_civil_days "$((y + 1))" "$md" "$dom") - $(_civil_days "$y" "$cm" "$today") ))   # January named in December
      elif [ "$days" -gt 180 ]; then days=-1; fi   # December's date read in January: passed, not next December
      delta=$((days * 86400 + delta)); [ "$delta" -gt 0 ] || delta=300   # a date already passed: the reset is now (a short hold), the time of day's roll to tomorrow does not apply
    elif [ "$delta" -le -900 ]; then delta=$((delta + 86400)); elif [ "$delta" -le 0 ]; then delta=300; fi   # passed by under 15 minutes: the loop read the message late, the reset is now (a short hold), not tomorrow's
    printf '%s' $((now + delta))
  else printf '%s' $(($(date +%s) + 3600)); fi
}
mark_exhausted() { local d; d="$(spool_dir "$1")/exhausted"; (umask 077; mkdir -p "$d"; printf '%s\n' "$3" > "$d/$2"); }   # <run> <account> <epoch of its reset>
record_account() {   # <run> <dispatch> <account> [failover]: the account the loop launched a dispatch on (account/<d>); failover/<d> marks a relaunch that only moved to another account (coordinator.sh's rounds() leaves it out)
  _dispatch_id_ok "$2" || die "bad dispatch id '$2'"
  local d; d="$(spool_dir "$1")"; (umask 077; mkdir -p "$d/account"; printf '%s\n' "$3" > "$d/account/$2"; [ -z "${4:-}" ] || { mkdir -p "$d/failover"; : > "$d/failover/$2"; })
}
recorded_issue() { local n; _dispatch_id_ok "$2" && n="$(head -n 1 "$(spool_dir "$1")/dispatch/$2" 2> /dev/null)" && [[ $n =~ ^[0-9]+$ ]] && printf '%s' "$n"; }   # <run> <dispatch>: rc 1 = none

# Accounts (#556, #580). <ID>_ACCOUNTS is the project's ordered list of the accounts it may use on an agent (per machine, .ai-toolkit/ai-toolkit.local.env); the first is the default.
# An account is used for a project only if the project lists it: the launchers and dispatch.sh both check, and the loop only ever picks from the list. The list helpers read CLAUDE_ACCOUNTS, the cycle's agent, when given none.
valid_account() { [[ "$1" =~ ^[a-z0-9][a-z0-9-]*$ ]]; }   # the name goes into a typed command line and a directory name: lower case, digits and - only, so one name is one directory (macOS paths ignore case)
account_listed() { case " ${2-${CLAUDE_ACCOUNTS:-}} " in *" $1 "*) return 0 ;; esac; return 1; }
first_account() { local a; read -r a _ <<< "${1-${CLAUDE_ACCOUNTS:-}}"; printf '%s' "$a"; }
multi_account() { local a b; read -r a b _ <<< "${1-${CLAUDE_ACCOUNTS:-}}"; [ -n "$b" ]; }   # 2+ entries: the only lists a failover can use

# Agent providers (#580). What an agent is, is data: PROVIDER_<ID>_<FIELD> (ai-toolkit.env describes the fields), <ID> its Orca agent id upper-cased with - as _. What a machine sets for it is <ID>_<NAME>. No code names a provider.
agent_key() { printf '%s' "$1" | tr 'a-z-' 'A-Z_'; }
provider_field() { local v; v="PROVIDER_$(agent_key "$1")_$2"; printf '%s' "${!v:-}"; }
agent_setting() { local v; v="$(agent_key "$1")_$2"; printf '%s' "${!v:-}"; }
# set_vars <name|prefix*>...: those of the named variables that are set, one per line. A prefix matches in any case: an agent may read its variables that way (vibe does).
set_vars() {
  local p
  for p in "$@"; do
    case "$p" in
      *'*') (shopt -s nocasematch; for v in $(builtin compgen -v); do [[ $v != "${p%'*'}"* ]] || printf '%s\n' "$v"; done) ;;
      *) [ -z "${!p+x}" ] || printf '%s\n' "$p" ;;
    esac
  done
}
unset_vars() { local v; for v in $(set_vars "$@"); do unset "$v"; done; }
# scrub_identities <agent>: unset what says WHOSE login any provider uses (SCRUB), and where every OTHER provider's traffic goes (ROUTE; the agent's own route is its launcher's call).
scrub_identities() {
  local v own n scrub_names re='^[A-Za-z_][A-Za-z0-9_]*[*]?$'
  own="PROVIDER_$(agent_key "$1")_ROUTE"
  for v in $(builtin compgen -v PROVIDER_); do
    case "$v" in *_SCRUB | *_ROUTE) ;; *) continue ;; esac
    read -r -a scrub_names <<< "${!v}"
    for n in ${scrub_names[@]+"${scrub_names[@]}"}; do
      [[ $n =~ $re ]] || die "$v holds '$n', not a variable name or prefix*: nothing is started on a half-scrubbed environment"
    done
    [ "$v" = "$own" ] || unset_vars ${scrub_names[@]+"${scrub_names[@]}"}
  done
}
# _keychain_secret <agent> <account> <list>: the account's key from the Keychain, on stdout, for the caller to capture; every way it cannot be that account's own is refused.
_keychain_secret() {
  local item secret var
  item="$(provider_field "$1" KEYCHAIN)"; var="$(provider_field "$1" KEY_VAR)"
  [ -n "$item" ] || die "no PROVIDER_$(agent_key "$1")_KEYCHAIN: the Keychain item that holds $var"
  [[ $item == *'{account}'* ]] || ! multi_account "$3" || die "PROVIDER_$(agent_key "$1")_KEYCHAIN ($item) must contain {account} when 2+ accounts are listed: two accounts never share one key"
  item="${item//'{account}'/$2}"
  secret="$(security find-generic-password -a "${USER:-$(id -un)}" -s "$item" -w 2> /dev/null)" && [ -n "$secret" ] \
    || die "no Keychain item '$item' for account '$2' ($var): add it with: security add-generic-password -a \"\$USER\" -s $item -w ; no other key is used instead"
  printf '%s' "$secret"
}
# _share_account <base> <dir> <name> <entry>...: link into the account's directory what it shares with ~/<base>, only where it has nothing of its own.
_share_account() {
  local base="$1" dir="$2" name="$3" src="$HOME/$1" n; shift 3
  for n in "$@"; do
    [ -e "$src/$n" ] || continue
    [ "$(readlink "$dir/$n" 2> /dev/null)" != "$src/$n" ] || continue
    if [ -e "$dir/$n" ] || [ -L "$dir/$n" ]; then warn "$dir/$n is not a link to ~/$base/$n: kept, so account $name does not share it"
    else ln -sn "$src/$n" "$dir/$n" 2> /dev/null || [ "$(readlink "$dir/$n" 2> /dev/null)" = "$src/$n" ] || die "cannot link $dir/$n"; fi   # -n: two launches may start together, and the loser must not link inside the winner's link (that would write into the base directory)
  done
}
# use_account <agent> <account>: make this process's environment that one account's, or die: no other account is ever used instead. Every refusal comes before anything is changed; then every provider's identity variables are
# dropped, the account's directory is linked and exported (ACCOUNT_DIR, empty for the stored login, which exports no directory) and its Keychain key, if the agent takes one, is exported: in the environment only, never in a file, an argument or a message.
use_account() {
  local agent="$1" name="$2" key list home_var base scrub stored dir login login_cmd key_var secret="" share var_name='^[A-Z_][A-Z0-9_]*$'
  { set +x; } 2> /dev/null   # the key passes through here: never traced
  key="$(agent_key "$agent")"; list="$(agent_setting "$agent" ACCOUNTS)"
  home_var="$(provider_field "$agent" HOME_VAR)"; base="$(provider_field "$agent" BASE)"; scrub="$(provider_field "$agent" SCRUB)"
  [ -n "$home_var" ] && [ -n "$base" ] && [ -n "$scrub" ] || die "incomplete descriptor for agent '$agent': PROVIDER_${key}_HOME_VAR, PROVIDER_${key}_BASE and PROVIDER_${key}_SCRUB are all needed"
  key_var="$(provider_field "$agent" KEY_VAR)"
  # checked before any key is read: bash prints the whole name=value of an export whose name it rejects. Upper case only, so a name never lands on one of this function's own variables
  [[ $home_var =~ $var_name ]] || die "PROVIDER_${key}_HOME_VAR is not a variable name (upper case, digits, _): '$home_var'"
  [ -z "$key_var" ] || [[ $key_var =~ $var_name ]] || die "PROVIDER_${key}_KEY_VAR is not a variable name (upper case, digits, _): '$key_var'"
  valid_account "$name" || die "'$name' is not an account name (lower case letters, digits and - only)"
  account_listed "$name" "$list" || die "account '$name' is not listed in ${key}_ACCOUNTS (${list:-empty}): this project may not use it"
  stored="$(agent_setting "$agent" STORED_ACCOUNT)"; stored="${stored:-$(provider_field "$agent" STORED)}"
  dir="$HOME/$base-$name"
  if [ "$name" = "$stored" ]; then dir=""
  elif [ -d "$dir" ]; then
    login="$(provider_field "$agent" LOGIN_FILE)"
    [ -z "$login" ] || jq -e "$(provider_field "$agent" LOGIN_JQ)" "$dir/$login" > /dev/null 2>&1 || die "no login in $dir: run $home_var=$dir $(provider_field "$agent" LOGIN_CMD)"
  else
    login_cmd="$(provider_field "$agent" LOGIN_CMD)"
    die "account '$name' is neither the stored login (${key}_STORED_ACCOUNT=${stored:-none}) nor a config directory $dir: create it${login_cmd:+ and log in with $home_var=$dir $login_cmd}, no other account is used instead"
  fi
  [ -z "$key_var" ] || secret="$(_keychain_secret "$agent" "$name" "$list")" || exit 1
  scrub_identities "$agent"
  if [ -n "$dir" ]; then
    read -r -a share <<< "$(provider_field "$agent" SHARE)"
    _share_account "$base" "$dir" "$name" ${share[@]+"${share[@]}"}
    export "$home_var=$dir"
  fi
  if [ -n "$key_var" ]; then printf -v "$key_var" '%s' "$secret"; export "${key_var?}"; fi
  # shellcheck disable=SC2034  # read by bin/claude-spoke
  ACCOUNT_DIR="$dir"
}
# free_account <run>: the first listed account not known (the Run's spool, exhausted/<account> = the epoch of its reset) to be at its usage limit; a record whose reset has passed is dropped. rc 1 = every one is exhausted.
free_account() {
  local a f e
  for a in ${CLAUDE_ACCOUNTS:-}; do
    valid_account "$a" || continue
    f="$(spool_dir "$1")/exhausted/$a"
    e="$(head -n 1 "$f" 2> /dev/null)"; [[ $e =~ ^[0-9]+$ ]] || e=0   # a record that is no epoch is no hold
    if [ "$e" -gt "$(date +%s)" ] && [ "$e" -le "$(($(date +%s) + 691200))" ]; then continue; fi   # a record more than 8 days ahead is no reset of a session or weekly window: dropped
    rm -f "$f"; printf '%s' "$a"; return 0
  done
  return 1
}
# _claude_limit <stream text>: rc 0 when a headless claude's whole stream is its usage-limit line ("You've hit your weekly limit · resets Dec 7 at 6pm (Europe/Paris)"): one line, nothing else (a model's reply that quotes the phrase is longer and exits 0, so it never moves an account).
_claude_limit() {
  local t re='^[[:space:]]*You[^[:space:]]{0,4}ve hit your .*limit'
  t="$(printf '%s' "$1" | sed '/^[[:space:]]*$/d')"
  [[ $t != *$'\n'* && $t =~ $re ]]
}
# on_free_account <run> <cmd...>: the stdin goes to cmd on the first listed account not exhausted (free_account, then use_account in a subshell), so a loop's own headless claude follows CLAUDE_ACCOUNTS like a worker does. Fails with a usage-limit line
# (on stdout or on stderr, exit not 0): that account is recorded exhausted until its reset and cmd runs once more, on the next free account. Any other failure, a second failure or no free account is the command's own, as today; a project that lists
# fewer than two accounts, a call with no run id and a Run whose accounts are all exhausted run cmd as it is.
on_free_account() {
  local run="$1" in acct of ef rc try f msg
  shift
  if ! valid_run "$run" || ! multi_account; then "$@"; return; fi
  in="$(cat)"
  if ! acct="$(free_account "$run")"; then rc=0; printf '%s' "$in" | "$@" || rc=$?; return "$rc"; fi
  of="$(mktemp)"; ef="$(mktemp)"
  for try in 1 2; do
    rc=0; msg=""; : > "$of"; : > "$ef"   # a try that never reaches the command (use_account refused) must not leave the previous try's limit line to be read as its own
    printf '%s' "$in" | ( use_account claude "$acct" && "$@" > "$of" 2> "$ef" ) || rc=$?   # use_account's own words (stderr) reach the caller, never the text tested below
    if [ "$rc" != 0 ]; then for f in "$of" "$ef"; do if _claude_limit "$(< "$f")"; then msg="$(< "$f")"; break; fi; done; fi
    [ -n "$msg" ] || break
    mark_exhausted "$run" "$acct" "$(reset_epoch "$(_reset_text "$msg")")"
    [ "$try" = 1 ] && acct="$(free_account "$run")" || break
  done
  cat "$of"; cat "$ef" >&2; rm -f "$of" "$ef"
  return "$rc"
}

# usage_exit <msg>: caller misuse, exit 2 (die is exit 1: a failed operation).
usage_exit() { printf '%s: %s\n' "${0##*/}" "$*" >&2; exit 2; }

# wait_until <tries> <sleep-seconds> <cmd...>: poll until cmd succeeds; false when the tries run out.
wait_until() {
  local t="$1" s="$2" i; shift 2
  for ((i = 0; i < t; i++)); do "$@" && return 0; sleep "$s"; done
  return 1
}

# spawn_claude <worktree> <title> <model> <effort> [account]: the two-step launch (docs/architecture.md): a terminal running bin/claude-spoke
# (OTel env), waited on until claude is up; prints its handle. The first run in a repo root meets Claude's trust dialog
# (default "No, exit"): Down+Enter. A shell startup prompt (oh-my-zsh's update question) can eat the typed launch line's first byte and leave
# the shell failing to run the launcher: the line is re-typed once, never on a timeout alone (it would land in claude's TUI). dispatch.sh uses it for a new worker and for a retry, so a retried worker keeps the shim's env.
# The choice the keys below act on is SELECTED ("No, exit" with the marker on it): were Yes selected first, Down+Enter would pick "No, exit". The bypass-mode dialog has it selected too, and Down+Enter is its accept.
_NO_EXIT_SELECTED='.result.terminal | select((.source // "screen") != "screen-unavailable") | .tail | any(.[]; test("^[\\s│┃║|]*[❯›>]\\s*([0-9]+\\.\\s*)?No, exit"))'
# $2: any layout whose screen text matches it; without it, the selected-"No, exit" test. The rendered screen: a plain read of a live TUI comes back blank (#599)
_trust_dialog_up() { orca_json terminal read --terminal "$1" --screen | jq -e --arg re "${2:-}" 'if $re != "" then .result.terminal.tail | join(" ") | test($re) else '"$_NO_EXIT_SELECTED"' end' > /dev/null; }
_trust_folder_dialog_up() { orca_json terminal read --terminal "$1" --screen | jq -e "($_NO_EXIT_SELECTED) and (.result.terminal.tail | join(\" \") | test(\"trust this folder\"))" > /dev/null; }   # the folder-trust dialog in the layout the keys are known for (#602): not the bypass-mode dialog
_trust_dialog_gone() { ! _trust_dialog_up "$1" "trust this folder"; }
# A Claude startup question (fullscreen renderer, auto mode as default...) is recognised by its shape, not its title: a selected choice, numbered or not (a marker,
# leading blanks or a box border before it), and an "enter to confirm · esc to cancel|decline" footer. The footer carries the recognition: the launch line and Claude's
# input box start with the marker too. The folder-trust and bypass-mode dialogs have that shape too, and Esc exits claude there.
_startup_question_up() {
  orca_json terminal read --terminal "$1" --screen | jq -e '.result.terminal
    | select((.source // "screen") != "screen-unavailable") | .tail
    | (any(.[]; test("^[\\s│┃║|]*[❯›>]\\s*\\S")) and any(.[]; test("enter to confirm.{1,5}esc to (cancel|decline)"; "i")))
      and (join(" ") | test("No, exit|trust this folder|Bypass Permissions"; "i") | not)' > /dev/null 2>&1
}
dismiss_startup_question() { if _startup_question_up "$1"; then orca terminal send --terminal "$1" --text $'\e' --json > /dev/null || true; fi; }   # once, never a second key; a failed send must not fail a dispatch Orca already started. Orca keeps waiting on the dispatch and types the brief when the question is gone
_answer_trust_dialog() {
  orca terminal send --terminal "$1" --text $'\e[B' --json > /dev/null; sleep "${AI_TOOLKIT_POLL:-3}"
  orca terminal send --terminal "$1" --enter --json > /dev/null
}
trust_root_exit() { echo "${0##*/}: trust the repo root first: run claude once in ${main:-the repo root} and accept the folder-trust dialog, then dispatch again" >&2; exit 4; }   # exit 4: no issue is at fault
_agent_up() {
  [ "$(orca_json terminal show --terminal "$1" | jq -r '.result.terminal.agentIdentity // empty')" = claude ] && return 0
  if _trust_dialog_up "$1"; then _answer_trust_dialog "$1"
  elif _trust_dialog_up "$1" "trust this folder"; then trust_root_exit   # a layout the keys are not known for
  elif [ -z "$retyped" ] && orca_json terminal read --terminal "$1" \
    | jq -e '.result.terminal.tail | any(.[]; test("claude-spoke"; "i") and test("no such file or directory|not found"; "i"))' > /dev/null; then
    retyped=1; orca terminal send --terminal "$1" --text "$2" --enter --json > /dev/null
  fi
  return 1
}
spawn_claude() {
  local h bin line retyped=   # retyped: _agent_up's once-only flag (dynamic scope), fresh per spawn
  bin="$(cd "$AI_TOOLKIT_LIB_DIR/../bin" && pwd -P)/claude-spoke"
  line="$(printf %q "$bin") --model $3 --effort $4 --dangerously-skip-permissions${5:+ --account $5}"   # only the account name goes on the line: the launcher picks the login itself
  h="$(orca_json terminal create --worktree "path:$1" --title "$2" --command "$line" | jq -r '.result.terminal.handle // empty')"
  [ -n "$h" ] || die "terminal create returned no handle"
  wait_until "${DISPATCH_TRIES:-60}" "${AI_TOOLKIT_POLL:-3}" _agent_up "$h" "$line" || die "claude did not start in terminal $h"
  printf '%s' "$h"
}
