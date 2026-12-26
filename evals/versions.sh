#!/usr/bin/env bash
# Score earlier versions of the system on today's eval cases.
#
#   evals/versions.sh [k]
#
# For each version below, the commit is checked out beside this repository
# (git worktree), today's tests/ and evals/ are laid over it, and
# `python -m evals.run` is run against that code. Results go to
# evals/results/<label>.json. The working tree itself is scored last, as "final".
#
# The tests' database (<name>_test) and the sales week's database
# (<name>_market) are emptied before each version, because an older version
# has older tables. The database of real runs is never touched: a version
# whose sales week would not use a database of its own is not run.
set -euo pipefail

K="${1:-3}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="${OA_EVALS_WORK:-$(mktemp -d)}"
CONTAINER="${OA_POSTGRES_CONTAINER:-operator-agent-postgres-1}"

VERSIONS=(
  "v1-front-door 5e7a361"
  "v2-road-in af2a4b0"
  "v3-agents 8d3a9e2"
  "v4-sales-week 8867b7f"
  "v5-real-models 7d79a9f"
  "v6-ran-graded-1 0dc7677"
  "v7-ran-graded-2 95402b5"
  "v8-ran-graded-3 7258e63"
  "v9-ran-graded-4-to-6 4906fd1"
)

empty_databases() {
  for suffix in _test _market; do
    docker exec "$CONTAINER" sh -c "psql -q -U \"\$POSTGRES_USER\" -d \"\${POSTGRES_DB}$suffix\" \
      -c 'DROP SCHEMA IF EXISTS public CASCADE' -c 'CREATE SCHEMA public' \
      -c 'DROP SCHEMA IF EXISTS agent_checkpoints CASCADE'" >/dev/null 2>&1 || true
  done
}

cd "$ROOT"
for entry in "${VERSIONS[@]}"; do
  read -r label commit <<<"$entry"
  tree="$WORK/$label"
  git worktree add --force --detach "$tree" "$commit" >/dev/null 2>&1
  rm -rf "$tree/tests" "$tree/evals"
  cp -r "$ROOT/tests" "$tree/tests"
  cp -r "$ROOT/evals" "$tree/evals"
  cp "$ROOT/pyproject.toml" "$tree/pyproject.toml"   # today's pytest settings
  ln -sf "$ROOT/.env" "$tree/.env"
  if [ -d "$tree/src/operator_agent/market" ] && ! grep -q '_market"' "$tree/src/operator_agent/market/__main__.py" 2>/dev/null; then
    echo "[$label] its sales week has no database of its own: not run" >&2
    rm -rf "$tree/src/operator_agent/market"
  fi
  empty_databases
  uv run python -m evals.run --label "$label" --commit "$commit" --tree "$tree" --k "$K"
  git worktree remove --force "$tree"
done

empty_databases
uv run python -m evals.run --label final --commit "$(git rev-parse --short HEAD)+working-tree" --k "$K"
uv run python -m evals.report
