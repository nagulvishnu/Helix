#!/usr/bin/env bash
# Install Helix's dependencies, including the Chromium build used for real
# browser observation.  Safe to re-run.
set -euo pipefail

cd "$(dirname "$0")/.."
PY=${PYTHON:-python3}

echo "▸ installing python dependencies"
$PY -m pip install --upgrade pip
$PY -m pip install --retries 10 --timeout 120 -r requirements.txt

echo "▸ installing chromium for Playwright"
$PY -m playwright install chromium || {
  echo "  chromium download failed — retrying once"; $PY -m playwright install chromium; }

if command -v sudo >/dev/null 2>&1; then
  echo "▸ installing chromium system libraries (may prompt for sudo)"
  sudo $PY -m playwright install-deps chromium || \
    echo "  skipped: install the libs manually if the browser probe reports missing shared libraries"
fi

echo "▸ verifying the browser probe"
$PY - <<'PYEOF'
from helix.observe import browser
ok, detail = browser.available(force=True)
print(("  ✓ " if ok else "  ✗ ") + detail)
PYEOF

echo "▸ running the test suite"
$PY -m pytest

cat <<'MSG'

Setup complete.

  Start the control centre :  python3 -m helix            (http://127.0.0.1:8080)
  Headless end-to-end run  :  python3 scripts/demo_run.py "Build a dark analytics dashboard with a sidebar, stat cards, a chart and an activity feed"
  Reference-driven run     :  python3 scripts/demo_run.py "Build a web page that matches this design" tests/fixtures/reference_dashboard.png

No API keys are required: Helix falls back to its built-in deterministic engine.
Add provider keys in the UI (⚙ Providers) or via environment variables to route
work to cloud, OpenAI-compatible or local models.
MSG
