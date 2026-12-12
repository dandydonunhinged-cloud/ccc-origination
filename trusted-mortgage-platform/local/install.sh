#!/usr/bin/env bash
# Trusted Mortgage Platform - local install for macOS / Linux / WSL.   bash local/install.sh [APEX_URL]
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd)"
PY="$(command -v python3.13 || command -v python3.12 || command -v python3)"
"$PY" -c 'import sys; assert sys.version_info >= (3, 12), "Python 3.12+ needed"'
[ -x .venv/bin/python ] || "$PY" -m venv .venv
.venv/bin/python -m pip install --quiet --upgrade pip
.venv/bin/python -m pip install --quiet -e ".[dev]"
touch .env
add() { grep -q "^$1=" .env || { echo "$1=$2" >> .env; echo "   .env: set $1"; }; }
add TMAP_SECRET_KEY "$(.venv/bin/python -c 'from tmap.kernel.crypto import new_key; print(new_key())')"
add DATABASE_URL "sqlite:///$ROOT/tmap-local.db"
add TMAP_INSECURE_COOKIES 1
APEX="${1:-}"
if [ -z "$APEX" ] && curl -sf -m 5 http://127.0.0.1:11434/api/version >/dev/null; then APEX=http://127.0.0.1:11434; fi
[ -n "$APEX" ] && add APEX_URL "$APEX" || echo "   APEX not found on port 11434; set APEX_URL in .env"
.venv/bin/python -m pytest -q
.venv/bin/python scripts/apex_check.py --write || true
echo "Done. Owner: .venv/bin/python scripts/create_owner.py --email you@example.com --name 'Your Name'"
echo "Start: .venv/bin/python -m tmap.worker & .venv/bin/uvicorn tmap.app:create_app --factory --port 8000"
