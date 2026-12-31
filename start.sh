#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
PORT="${PORT:-8765}"
echo "=== Craftland Control Center (VPS / Railway / Termux) ==="
echo "Login: admin / craftland123"
echo "URL:   http://0.0.0.0:${PORT}"
exec python3 ui_server.py --host 0.0.0.0 --port "${PORT}" --no-browser
