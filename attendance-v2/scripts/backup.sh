#!/usr/bin/env bash
# Safe backup of the SQLite database and generated reports.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DATA="$ROOT/data"
BACKUPS="$DATA/backups"
STAMP="$(date +%Y%m%d-%H%M%S)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

mkdir -p "$BACKUPS"

if command -v sqlite3 >/dev/null 2>&1; then
  sqlite3 "$DATA/attendance.db" ".backup '$WORK/attendance.db'"
else
  cp "$DATA/attendance.db" "$WORK/attendance.db"
fi

mkdir -p "$WORK/reports"
if [ -d "$DATA/reports" ]; then
  cp -a "$DATA/reports/." "$WORK/reports/" 2>/dev/null || true
fi

mkdir -p "$WORK/review"
if [ -d "$DATA/review" ]; then
  cp -a "$DATA/review/." "$WORK/review/" 2>/dev/null || true
fi

TARGET="$BACKUPS/attendance-backup-$STAMP.tar.gz"
tar -czf "$TARGET" -C "$WORK" .
echo "Backup written to: $TARGET"
