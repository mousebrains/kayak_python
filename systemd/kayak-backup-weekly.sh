#!/usr/bin/env bash
# Weekly SQLite backup with retention policy.
#
# Runs via kayak-backup-weekly.timer (Sun 03:15). Chains to
# kayak-backup-offsite.service via OnSuccess= on the unit. The hourly
# counterpart kayak-backup-hourly.{sh,service,timer} keeps a separate
# 12-file window for short-RPO recovery; this script keeps the long-tail.
#
# Filenames are backup-YYYYMMDDTHHMMSSZ.db.gz (UTC, second-resolution).
# A new timestamp on every invocation makes the script idempotent under
# same-day re-runs — the gzip step never collides with an existing file.
#
# Keeps the newest 4 backups, about the last month. (It used to thin to
# positions 0, 1, 3 and 5, which can't work: every copy moves down one place
# per run, so the one at 2 was deleted before it could reach 3, and only two
# were ever kept.)
#
# Uses sqlite3 .backup for a consistent snapshot of a live database.
# Backups are gzip-compressed (level 4, ~82% size reduction).

set -euo pipefail

: "${KAYAK_HOME:=/home/pat}"
[ -r /etc/kayak/env ] && . /etc/kayak/env

DB="${SQLITE_PATH:-${KAYAK_HOME}/DB/kayak.db}"
# S8: host-configurable via /etc/kayak/env (schema: kayak.host.HostConfig).
BACKUP_DIR="${KAYAK_BACKUP_DIR:-${KAYAK_HOME}/backups}"
if [[ "$BACKUP_DIR" != /* ]]; then
    echo "Error: KAYAK_BACKUP_DIR must be an absolute path (got '${BACKUP_DIR}')" >&2
    exit 1
fi  # out of the repo (review-4 R5.6)
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
DEST="$BACKUP_DIR/backup-$STAMP.db"

mkdir -p "$BACKUP_DIR"

if [[ ! -f "$DB" ]]; then
    echo "Error: database not found at $DB" >&2
    exit 1
fi

# Clean up any uncompressed leftovers from a prior failed run *first*, so
# `set -e` doesn't skip this step if today's gzip fails for any reason.
rm -f "$BACKUP_DIR"/backup-[0-9]*T[0-9]*Z.db

# Create backup (safe for live DB — sqlite3 .backup holds a read lock)
sqlite3 "$DB" ".backup $DEST"
echo "Backed up to $DEST ($(du -h "$DEST" | cut -f1))"

# Compress with gzip level 4 (~82% reduction, fast)
gzip -4 "$DEST"
echo "Compressed to $DEST.gz ($(du -h "$DEST.gz" | cut -f1))"

# Retention: keep the newest $KEEP_WEEKLY (newest first in the listing).
KEEP_WEEKLY=4

mapfile -t backups < <(ls -1r "$BACKUP_DIR"/backup-[0-9]*T[0-9]*Z.db.gz 2>/dev/null)

for i in "${!backups[@]}"; do
    if (( i >= KEEP_WEEKLY )); then
        echo "Removing old backup: $(basename "${backups[$i]}")"
        rm -f "${backups[$i]}"
    fi
done

echo "Backups retained: $(ls -1 "$BACKUP_DIR"/backup-[0-9]*T[0-9]*Z.db.gz 2>/dev/null | wc -l)"

# Split mode (separation C, docs/PLAN_db_split_web_readonly.md): the editor
# tables (accounts, sessions, proposals) live in their own editor.db, outside
# kayak.db, so back that up too. Nothing to do while EDITOR_DATABASE_URL is unset;
# set but missing is reported, but (see below) doesn't fail this unit.
if [[ -n "${EDITOR_DATABASE_URL:-}" && ! -f "${EDITOR_DATABASE_URL#sqlite:///}" ]]; then
    # Not fatal here: failing this unit would also skip kayak.db's off-site copy
    # (kayak-backup-offsite runs OnSuccess=). The hourly backup fails, and
    # alerts, on the same missing file every hour.
    echo "Error: editor database not found at ${EDITOR_DATABASE_URL#sqlite:///} (EDITOR_DATABASE_URL); kayak.db's backup still goes off-site" >&2
elif [[ -n "${EDITOR_DATABASE_URL:-}" ]]; then
    EDB="${EDITOR_DATABASE_URL#sqlite:///}"
    EDEST="$BACKUP_DIR/editor-backup-$STAMP.db"
    rm -f "$BACKUP_DIR"/editor-backup-[0-9]*T[0-9]*Z.db
    sqlite3 "$EDB" ".backup $EDEST"
    gzip -4 "$EDEST"
    echo "Backed up the editor database to $EDEST.gz ($(du -h "$EDEST.gz" | cut -f1))"
    mapfile -t ebackups < <(ls -1r "$BACKUP_DIR"/editor-backup-[0-9]*T[0-9]*Z.db.gz 2>/dev/null)
    for i in "${!ebackups[@]}"; do
        if (( i >= KEEP_WEEKLY )); then
            echo "Removing old editor backup: $(basename "${ebackups[$i]}")"
            rm -f "${ebackups[$i]}"
        fi
    done
    echo "Editor backups retained: $(ls -1 "$BACKUP_DIR"/editor-backup-[0-9]*T[0-9]*Z.db.gz 2>/dev/null | wc -l)"
fi
