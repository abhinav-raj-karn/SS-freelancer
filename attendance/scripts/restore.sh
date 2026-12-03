#!/usr/bin/env bash
# Restore a backup created by backup.sh.
# Usage: scripts/restore.sh data/backups/attendance-backup-YYYYmmdd-HHMMSS.tar.gz
set -euo pipefail

if [ $# -ne 1 ]; then
  echo "Usage: $0 <backup.tar.gz>" >&2
  exit 1
fi

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DATA="$ROOT/data"
ARCHIVE="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"

if [ ! -f "$ARCHIVE" ]; then
  echo "Backup not found: $ARCHIVE" >&2
  exit 1
fi

echo "Stop the app first (docker compose down)."
read -r -p "This will replace data/attendance.db, data/reports, and pending review snapshots. Continue? [y/N] " answer
case "$answer" in
  y|Y) ;;
  *) echo "Aborted."; exit 1 ;;
esac

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
tar -xzf "$ARCHIVE" -C "$TMP"

if [ ! -f "$TMP/attendance.db" ]; then
  echo "Backup does not contain attendance.db" >&2
  exit 1
fi

if [ -f "$DATA/attendance.db" ]; then
  cp "$DATA/attendance.db" "$DATA/attendance.db.before-restore"
fi
cp "$TMP/attendance.db" "$DATA/attendance.db"

rm -rf "$DATA/reports"
mkdir -p "$DATA/reports"
if [ -d "$TMP/reports" ]; then
  cp -a "$TMP/reports/." "$DATA/reports/" 2>/dev/null || true
fi

rm -rf "$DATA/review"
mkdir -p "$DATA/review"
if [ -d "$TMP/review" ]; then
  cp -a "$TMP/review/." "$DATA/review/" 2>/dev/null || true
fi

echo "Restore complete. Start the app with: docker compose up -d"
