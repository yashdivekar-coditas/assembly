#!/usr/bin/env bash
# Hands-off test on a testbed project, no human at any step, shaped like the real day:
# fresh workspace -> new private GitHub repo -> plan the problem -> build (in parallel) -> new stories arrive as
# GitHub issues once the first ticket is merged -> build until every issue is closed -> score the final main.
#
#   scripts/testbed-run.sh <testbed dir> <project> <new owner/name> ["<gate command>"]
#
# The gate defaults to testbed.json's "gate". Stories are projects/<p>/stories/*.md (else change-request.md).
# Needs GH_TOKEN (or gh logged in) for the owner, and .env for the models. Never sends Factory Floor `done`.
set -euo pipefail
[ $# -ge 3 ] || { sed -n 6p "$0"; exit 2; }
bed=$(cd "$1" && pwd) project=$2 repo=$3
src=$bed/projects/$project
gate=${4:-$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["gate"])' "$src/testbed.json")}
cd "$(dirname "$0")/.."
name=${repo#*/}
runs=${FACTORY_RUNS:-$HOME/factory-runs}
ws=$runs/$name

FACTORY_RUNS=$runs "$bed/new-run.sh" "$project" "$name"   # copy, install, commit, tag "baseline"
uv run --env-file .env python -c \
  'import sys; from assembly import projects; print(projects.add_local(sys.argv[1], sys.argv[2], True, sys.argv[3]))' \
  "$ws" "$repo" "$gate"
rm -f runs/floor.json runs/loop.pid  # usage and intervention totals start from zero

uv run --env-file .env assembly --project "$repo" plan "$(cat "$src/problem.md")"
uv run --env-file .env assembly --project "$repo" loop &
trap 'kill $! 2>/dev/null; pkill -f "assembly --project $repo loop" 2>/dev/null || true' EXIT

count() { gh issue list --repo "$repo" --state "$1" --json number --jq length; }
until [ "$(count closed)" -gt 0 ]; do sleep 30; done
echo "=== first ticket merged: filing new stories ==="
if [ -d "$src/stories" ]; then stories=("$src"/stories/*.md); else stories=("$src/change-request.md"); fi
for s in "${stories[@]}"; do
  gh issue create --repo "$repo" --title "$(sed -n '1s/^# //p' "$s")" --body-file "$s"
done
until [ "$(count open)" = 0 ]; do sleep 60; done
echo "=== all issues closed ==="
git -C "$ws" pull -q origin main  # the factory merged on GitHub; score what is on main
"$bed/score.py" "$project" "$ws" --stage 2 --label "assembly-$name" -v
