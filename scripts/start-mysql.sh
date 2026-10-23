#!/usr/bin/env bash
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
exec python "$ROOT_DIR/scripts/local_mysql.py" "$@"
