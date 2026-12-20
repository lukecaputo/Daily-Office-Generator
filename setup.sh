#!/usr/bin/env bash
# One-step setup: creates .venv, installs the Python packages and the
# Chromium browser that Playwright drives.
set -euo pipefail
cd "$(dirname "$0")"

python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium

echo
echo "Setup complete. Try:"
echo "  .venv/bin/python generate_bcp_ebook.py --date $(date +%Y-%m-%d)"
