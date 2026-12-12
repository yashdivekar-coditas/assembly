#!/usr/bin/env bash
# Rehearse a full run: copy a repo's default branch into a fresh private repo, register it, reset the Factory
# Floor totals, plan the problem statement into issues, then build hands-off (Ctrl-C, then `finish`, to end).
#
#   scripts/trial.sh <source owner/name> <new owner/name> <problem.md> "<gate command>"
#
# Needs .env (models, GH_TOKEN, ASSEMBLY_PUSH_MAIN=1, optional FLOOR_URL/FLOOR_TOKEN).
set -euo pipefail
[ $# -eq 4 ] || { sed -n 5p "$0"; exit 2; }
src=$1 new=$2 problem=$3 gate=$4
cd "$(dirname "$0")/.."
run() { uv run --env-file .env "$@"; }

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
run gh repo clone "$src" "$tmp/src" -- -q --single-branch  # only the default branch, none of the old factory branches
run gh repo create "$new" --private --source "$tmp/src" --remote copy --push

# Clones it into workspace/, records the gate, creates the factory labels.
run python -c 'import sys; from assembly import projects; print(projects.add_existing(sys.argv[1], sys.argv[2]))' "$new" "$gate"
rm -f runs/floor.json runs/loop.pid  # a rehearsal starts its usage and intervention totals from zero

run assembly --project "$new" plan "$(cat "$problem")"
exec uv run --env-file .env assembly --project "$new" loop
