#!/usr/bin/env bash
# One-time machine setup: checks the prerequisites and prints what Orca needs to launch the OTel
# shim and the account launcher of any other agent. It installs no PATH shim and never writes Orca's settings (that needs the user's OK).
set -euo pipefail
here="$(cd "${BASH_SOURCE[0]%"${BASH_SOURCE[0]##*/}"}.." && pwd -P)"
# shellcheck source=lib.sh
. "$here/scripts/lib.sh"
load_env

miss=""
for t in orca gh git jq python3; do command -v "$t" > /dev/null || miss="$miss $t"; done
case "$miss" in *" jq"*) warn "jq is required: the Claude hooks fail closed (deny every tool call) without it" ;; esac
[ -z "$miss" ] || die "missing prerequisite(s):$miss"

cur="$(orca --version | grep -Eo '[0-9]+(\.[0-9]+)+' | head -1)"
[ "$(printf '%s\n%s\n' "$ORCA_MIN_VERSION" "$cur" | sort -V | head -1)" = "$ORCA_MIN_VERSION" ] \
  || die "orca $cur is older than $ORCA_MIN_VERSION"
grep -qE 'TERM_PROGRAM.*Orca|ORCA_PANE_KEY' "$HOME/.zshrc" 2> /dev/null \
  || warn "$HOME/.zshrc does not skip tmux autostart in Orca terminals; Orca cannot see agents inside tmux"
chmod +x "$here/bin/claude-spoke" "$here/bin/agent-spoke" "$here"/scripts/*.sh
# Native git hooks (commit-msg, pre-commit): wired on ONE repo, the target (argument, default: the repo this runs in),
# never globally. Linked worktrees share the repo config. The hooks come from the target's own synced copy.
if root="$(git -C "${1:-.}" rev-parse --show-toplevel 2> /dev/null)"; then
  if [ -d "$root/.ai-toolkit/hooks/git" ]; then
    chmod +x "$root"/.ai-toolkit/hooks/git/*
    git -C "$root" config --local core.hooksPath "$root/.ai-toolkit/hooks/git"
    echo "native git hooks: $root core.hooksPath=$root/.ai-toolkit/hooks/git"
  else
    warn "$root has no .ai-toolkit/hooks/git: run sync.sh into it first, then re-run install.sh"
  fi
  # The labels the loop relies on, so a new project needs no manual step; an existing one is left as it is.
  missing=""
  for spec in ${DISPATCH_LABEL:+"$DISPATCH_LABEL:0E8A16"} hold:D4C5F9 blocked:B60205 priority:D93F0B status:in-progress:FBCA04 "$AWAITING_LABEL:FBCA04"; do
    out="$(cd "$root" && gh label create "${spec%:*}" --color "${spec##*:}" 2>&1)" || case "$out" in *"already exists"*) ;; *) missing="$missing ${spec%:*}" ;; esac
  done
  [ -z "$missing" ] || die "could not create the labels:$missing (run gh label create <name> in $root, then install again)"
else
  warn "not in a git repository: run install.sh <repo> to wire its native git hooks"
fi
echo "ok. Dispatch launches spokes through $here/bin/claude-spoke (terminal create --command)."
echo "For every session of your own to have the toolkit guards (a synced project's hooks), set Orca > Settings > Agents > Claude command = $here/bin/claude-spoke: one path for all projects, plain claude in an unsynced one. A session not started through it has no guards."
# Any other agent (a descriptor with no launcher of its own: ai-toolkit.env, or the target repo's local env) reaches a project's accounts through the generic launcher.
[ -z "$root" ] || _load_env_file "$root/.ai-toolkit/ai-toolkit.local.env"
for v in $(compgen -v PROVIDER_); do
  case "$v" in *_CLI) ;; *) continue ;; esac
  id="${v#PROVIDER_}"; id="$(printf '%s' "${id%_CLI}" | tr 'A-Z_' 'a-z-')"
  [ -z "$(provider_field "$id" LAUNCHER)" ] || continue
  echo "To run $id on a project's account: Orca > Settings > Agents > $id command = $here/bin/agent-spoke $id (accounts: $(agent_key "$id")_ACCOUNTS in .ai-toolkit/ai-toolkit.local.env, with FEATURE_SESSIONS=1). Such a session has no toolkit guards."
done
echo "Orca passes no --account: a session it starts (a chat, or an automation switched with orca automations edit <id> --provider <agent> --extra-agent-args=) takes the first listed account; --account <name> picks another on a command line."
