#!/usr/bin/env bash
# Lance la radio (crée l'environnement Python au premier lancement)
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

[ -d .venv ] || python3 -m venv .venv
STAMP=.venv/.requirements.sha256
REQ_HASH=$(sha256sum requirements.txt | cut -d' ' -f1)
if [ "$(cat "$STAMP" 2>/dev/null || true)" != "$REQ_HASH" ]; then
    .venv/bin/pip install --quiet -r requirements.txt
    echo "$REQ_HASH" > "$STAMP"
fi

export PYTHONUNBUFFERED=1
exec .venv/bin/python server.py
