#!/bin/bash
# Double-click to ask a real AI to do the desk's job. Close the window to stop; run it again to continue.
set -euo pipefail
cd "$(dirname "$0")"
[ -f pyproject.toml ] || cd ../..

PYTHON=""
for candidate in /opt/homebrew/opt/python@3.12/bin/python3.12 /usr/local/bin/python3.12 python3.12; do
  if command -v "$candidate" >/dev/null 2>&1; then PYTHON="$candidate"; break; fi
done
if [ -z "$PYTHON" ]; then echo "Python 3.12 was not found. Install it with: brew install python@3.12"; exit 1; fi

if [ ! -f .venv/ready ]; then
  echo "First start: installing the Python packages. This happens once."
  "$PYTHON" -m venv .venv
  .venv/bin/python -m pip install -q --disable-pip-version-check -e ".[app]"
  touch .venv/ready
fi
# Keep the Mac awake while the test runs.
AWAKE=""; command -v caffeinate >/dev/null 2>&1 && AWAKE="caffeinate -i"
$AWAKE .venv/bin/python -m examples.pod_shop.ai_test || true
echo; read -r -p "Press Return to close." _
