#!/usr/bin/env bash
# Builds a double-clickable "CT Transfer.app" into ./dist using PyInstaller.
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
fi
.venv/bin/pip install --upgrade pip >/dev/null
.venv/bin/pip install -r requirements.txt pyinstaller
.venv/bin/pyinstaller --noconfirm --clean --windowed \
  --name "CT Transfer" \
  --osx-bundle-identifier "com.dchesnokov.cttransfer" \
  ct_app.py
echo
echo "Built: $(pwd)/dist/CT Transfer.app  (drag it into /Applications)"
