#!/usr/bin/env bash
# Launch the review-draft enabled WsgiDAV single-instance service.
#
# Usage: start_review.sh [config.yaml] [extra cli args...]
# Default config: /workspace/review_wsgidav.yaml
set -euo pipefail

WORKSPACE="/workspace"
CONFIG="${1:-$WORKSPACE/review_wsgidav.yaml}"
if [ "$#" -ge 1 ]; then
  shift
fi

if [ -x "$WORKSPACE/.venv/bin/python" ]; then
  PYTHON="$WORKSPACE/.venv/bin/python"
else
  PYTHON="$(command -v python3)"
fi

export PYTHONPATH="$WORKSPACE${PYTHONPATH:+:$PYTHONPATH}"
export REVIEW_STATE_ROOT="${REVIEW_STATE_ROOT:-}"

echo "Starting review-draft WsgiDAV with $PYTHON"
echo "  config: $CONFIG"
exec "$PYTHON" -m wsgidav.review.cli serve "$CONFIG" "$@"
