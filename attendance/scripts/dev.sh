#!/usr/bin/env bash
# Run locally without Docker (useful for UI work; FACE_MODE=mock avoids the model).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export FACE_MODE="${FACE_MODE:-mock}"
exec python3 -m uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
