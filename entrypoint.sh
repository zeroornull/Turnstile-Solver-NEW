#!/usr/bin/env bash
set -euo pipefail

export HOME=/root
export PYTHONUNBUFFERED=1

if ! python -c "import invisible_playwright, PIL" >/dev/null 2>&1; then
  python -m pip install --quiet --disable-pip-version-check invisible-playwright==79.67.0 pillow==13.0.0
fi
if ! ls /root/.cache/invisible-playwright/firefox-* >/dev/null 2>&1; then
  python -m invisible_playwright fetch
fi

Xvfb :99 -screen 0 1920x1080x24 -ac +extension GLX -extension COMPOSITE -nolisten tcp -noreset >/tmp/xvfb.log 2>&1 &
export DISPLAY=:99

exec python /app/invisible_solver.py --host 0.0.0.0 --port 5072
