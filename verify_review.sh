#!/usr/bin/env bash
# Run the review-draft feature test suite (contract + disk + in-flight + crash).
# Uses /workspace/.venv when present (dependencies installed there), otherwise
# the active python3.
set -euo pipefail
cd /workspace

if [ -x /workspace/.venv/bin/python ]; then
  PY=/workspace/.venv/bin/python
else
  PY="$(command -v python3)"
fi

export PYTHONPATH="/workspace${PYTHONPATH:+:$PYTHONPATH}"
exec "$PY" -m pytest tests/test_review_drafts.py -q "$@"
