#!/usr/bin/env bash
set -euo pipefail
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CONFIG="${DIGEST_CONFIG:-$REPO_DIR/configs/materials/daily_research_digest.json}"
HOST="${DIGEST_WEB_HOST:-127.0.0.1}"
PORT="${DIGEST_WEB_PORT:-8769}"
PYTHONPATH="$REPO_DIR/src" python3 -m devtools.daily_research_web --config "$CONFIG" --host "$HOST" --port "$PORT"
