#!/usr/bin/env bash
# Run the unittest suite with a Python 3.8-compatible interpreter when available.
set -euo pipefail

cd "$(dirname "$0")"

if [ -z "${PYTHON:-}" ]; then
  if command -v python3.8 >/dev/null 2>&1; then
    PYTHON=python3.8
  elif [ -x /tmp/python/bin/python3.8 ]; then
    PYTHON=/tmp/python/bin/python3.8
  elif [ -x /tmp/py38/bin/python3.8 ]; then
    PYTHON=/tmp/py38/bin/python3.8
  else
    PYTHON=python3
  fi
fi

echo "Using $PYTHON ($("$PYTHON" --version 2>&1))"
exec "$PYTHON" -m unittest discover -s tests -v "$@"
