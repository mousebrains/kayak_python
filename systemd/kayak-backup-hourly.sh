#!/usr/bin/env bash
# Hourly SQLite backup with WAL checkpoint — RPO ≤ 1 hour.
#
# Runs via kayak-backup-hourly.timer (every hour at :38 with 2min jitter).
# Companion to kayak-backup-weekly.{sh,service,timer}; the weekly chains
# to kayak-backup-offsite.service for the long-term off-site copy. The
# hourly is local-only — its job is RPO, not durability.
#
# Filenames are hourly-YYYYMMDDTHHMMSSZ.db.gz (UTC, second-resolution).
# The hourly- prefix keeps the rotation glob orthogonal to the weekly's
# backup-* glob — the two cohabit /home/pat/backups without ever
# mistaking each other's files.
#
# `PRAGMA wal_checkpoint(TRUNCATE)` runs before .backup so the snapshot
# includes any uncommitted WAL frames. sqlite3 .backup is safe for a
# live DB (holds a read lock only).
#
# Retention: keep newest 12 .db.gz by mtime. Measured 2026-11-28: the DB is
# ~1 GB and each copy ~190 MB compressed, so ~2.3 GB in all (24 copies had
# grown to ~4.5 GB of the host's 38 GB disk). RPO stays ≤ 1 h; restores reach
# back 12 h, and the weekly copies cover longer.

set -euo pipefail

: "${KAYAK_HOME:=/home/pat}"
[ -r /etc/kayak/env ] && . /etc/kayak/env

DB="${SQLITE_PATH:-${KAYAK_HOME}/DB/kayak.db}"
# /home/pat/backups, OUTSIDE the repo (review-4 R5.6): a git clean/checkout in
# the live editable tree must never reach backups. Weekly/offsite + the two
# .service ReadWritePaths use the same dir; SETUP.md provisions it before the
# timers run (ReadWritePaths needs it to exist at unit start).
# S8: host-configurable via /etc/kayak/env (schema: kayak.host.HostConfig).
BACKUP_DIR="${KAYAK_BACKUP_DIR:-${KAYAK_HOME}/backups}"
if [[ "$BACKUP_DIR" != /* ]]; then
    echo "Error: KAYAK_BACKUP_DIR must be an absolute path (got '${BACKUP_DIR}')" >&2
    exit 1
fi
KEEP=12
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
DEST="$BACKUP_DIR/hourly-$STAMP.db"

mkdir -p "$BACKUP_DIR"

if [[ ! -f "$DB" ]]; then
    echo "Error: database not found at $DB" >&2
    exit 1
fi

# Clean up any uncompressed leftovers from a prior failed run *first*, so
# set -e doesn't skip this if today's gzip fails.
rm -f "$BACKUP_DIR"/hourly-[0-9]*T[0-9]*Z.db

# Checkpoint the WAL into the main DB so the .backup sees a fully-merged
# state. TRUNCATE shrinks the WAL file back to zero afterward.
sqlite3 "$DB" 'PRAGMA wal_checkpoint(TRUNCATE);' >/dev/null

# Create the snapshot (safe for live DB — sqlite3 .backup holds a read lock)
sqlite3 "$DB" ".backup $DEST"
echo "Backed up to $DEST ($(du -h "$DEST" | cut -f1))"

# Compress with gzip level 4 (~82% reduction, fast)
gzip -4 "$DEST"
echo "Compressed to $DEST.gz ($(du -h "$DEST.gz" | cut -f1))"

# Retention: keep the newest $KEEP .db.gz files; remove the rest.
mapfile -t backups < <(ls -1r "$BACKUP_DIR"/hourly-[0-9]*T[0-9]*Z.db.gz 2>/dev/null)
for i in "${!backups[@]}"; do
    if (( i >= KEEP )); then
        echo "Removing old backup: $(basename "${backups[$i]}")"
        rm -f "${backups[$i]}"
    fi
done

echo "Hourly backups retained: $(ls -1 "$BACKUP_DIR"/hourly-[0-9]*T[0-9]*Z.db.gz 2>/dev/null | wc -l)"

# Split mode (separation C, docs/PLAN_db_split_web_readonly.md): the editor
# tables (accounts, sessions, proposals) live in their own editor.db, outside
# kayak.db, so back that up too. Nothing to do while EDITOR_DATABASE_URL is unset;
# set but missing is an error, since then the editor data has no backup.
if [[ -n "${EDITOR_DATABASE_URL:-}" ]]; then
    EDB="${EDITOR_DATABASE_URL#sqlite:///}"
    if [[ ! -f "$EDB" ]]; then
        echo "Error: editor database not found at $EDB (EDITOR_DATABASE_URL)" >&2
        exit 1
    fi
    EDEST="$BACKUP_DIR/editor-hourly-$STAMP.db"
    rm -f "$BACKUP_DIR"/editor-hourly-[0-9]*T[0-9]*Z.db
    sqlite3 "$EDB" 'PRAGMA wal_checkpoint(TRUNCATE);' >/dev/null
    sqlite3 "$EDB" ".backup $EDEST"
    gzip -4 "$EDEST"
    echo "Backed up the editor database to $EDEST.gz ($(du -h "$EDEST.gz" | cut -f1))"
    mapfile -t ebackups < <(ls -1r "$BACKUP_DIR"/editor-hourly-[0-9]*T[0-9]*Z.db.gz 2>/dev/null)
    for i in "${!ebackups[@]}"; do
        if (( i >= KEEP )); then
            echo "Removing old editor backup: $(basename "${ebackups[$i]}")"
            rm -f "${ebackups[$i]}"
        fi
    done
    echo "Editor hourly backups retained: $(ls -1 "$BACKUP_DIR"/editor-hourly-[0-9]*T[0-9]*Z.db.gz 2>/dev/null | wc -l)"
fi
