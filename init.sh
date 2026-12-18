#!/bin/bash
set -e

echo "=== Harness Initialization ==="

if [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
  RUFF=".venv/bin/ruff"
  MYPY=".venv/bin/mypy"
else
  PY="uv run python"
  RUFF="uv run ruff"
  MYPY="uv run mypy"
fi

echo "=== Lint & Security Check (ruff) ==="
$RUFF check .

echo "=== Static Type Check (mypy) ==="
$MYPY

echo "=== Bytecode Compile Check ==="
$PY -m compileall -q app.py assets components core data_factory scripts utils tests

echo "=== Python Unit Tests ==="
$PY -m unittest discover -s tests -q

echo "=== Browser Component Syntax & Outbox Harness ==="
node --check assets/identity/identity.js
node --check assets/map/map.js
node --check assets/journey/journey.js
node tests/journey_browser_test.cjs

echo "=== Verification Complete ==="
echo ""
echo "Next steps:"
echo "1. Read feature_list.json and progress.md to see current feature state"
echo "2. Pick ONE unfinished feature whose dependencies are done"
echo "3. Implement only that feature within scope invariants"
echo "4. Re-run ./init.sh before claiming done"
