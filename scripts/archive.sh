#!/usr/bin/env bash
# Orca archive hook (orca.yaml scripts.archive): runs before a worktree is removed, once per removal
# attempt (so idempotent) and must finish in < 120 s. D1: Langfuse scores come after cutover.
# TODO(Langfuse batch): post outcome=abandoned here when the worktree is removed un-landed.
# Keeps the worktree's gitignored tmp.* results: a failed copy fails the hook, so the removal fails and the data stays.
set -euo pipefail
wt="${ORCA_WORKTREE_PATH:-$PWD}"
dest="${ORCA_ROOT_PATH:?ORCA_ROOT_PATH unset: run me as the Orca archive hook}/tmp.archive/${wt##*/}"
for p in "$wt"/tmp.*; do
  [ -e "$p" ] || continue
  mkdir -p "$dest"
  cp -Rf "$p" "$dest/"
done
echo "archive: $wt" >&2
