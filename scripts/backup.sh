#!/usr/bin/env bash
# =============================================================================
# Nightly backup: database + uploaded files, kept on the VPS AND copied off it.
#
#   scripts/backup.sh              # normal run (from cron)
#   scripts/backup.sh --full       # also export ALL uploaded files now
#
# Cron (VPS, as the deploy user), every night at 02:30:
#   30 2 * * * /srv/construction-erp/scripts/backup.sh >> /srv/construction-erp/logs/backup.log 2>&1
#
# Off-site copy: set BACKUP_REMOTE in .env to an rclone remote, e.g.
#   BACKUP_REMOTE=gdrive:codia-backups      (Google Drive)
#   BACKUP_REMOTE=b2:codia-backups          (Backblaze B2 / any S3)
# and configure it once with `rclone config`. Without it the backup stays on
# the VPS only and this script exits with an error so the problem is noticed.
#
# What is kept:
#   backups/daily/db-YYYYmmdd-HHMM.dump         every night (pg_dump -Fc)
#   backups/daily/media-full-YYYYmmdd.tar.gz    every Sunday (all uploaded files)
#   backups/daily/media-new-YYYYmmdd.tar.gz     other nights (files of the last 2 days)
# Local copies are deleted after KEEP_DAYS (30), remote ones after REMOTE_KEEP_DAYS (120).
#
# Restore the database:
#   docker compose exec -T db sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists' < db-....dump
# Restore files: unpack the newest media-full archive, then the media-new ones
# after it, and copy the files back to the same paths in MinIO / MEDIA_ROOT.
# =============================================================================
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP_DIR"
COMPOSE=(docker compose)   # reads COMPOSE_FILE from .env
log() { echo "[$(date '+%F %T')] $*"; }

env_value() {  # read one KEY=value from .env without sourcing it
    [ -f .env ] && sed -n "s/^$1=//p" .env | tail -n1 | sed -e 's/^["'\'']//' -e 's/["'\'']$//'
}
BACKUP_DIR="${BACKUP_DIR:-$APP_DIR/backups/daily}"
KEEP_DAYS="${KEEP_DAYS:-30}"
REMOTE="${BACKUP_REMOTE:-$(env_value BACKUP_REMOTE || true)}"
REMOTE_KEEP_DAYS="${REMOTE_KEEP_DAYS:-120}"
FULL=0
[ "${1:-}" = "--full" ] && FULL=1
[ "$(date +%u)" = "7" ] && FULL=1                                  # Sundays
ls "$BACKUP_DIR"/media-full-*.tar.gz >/dev/null 2>&1 || FULL=1     # first run

mkdir -p "$BACKUP_DIR" logs
exec 9>"$APP_DIR/.backup.lock"
flock -n 9 || { log "Another backup is running - exiting."; exit 1; }

STAMP="$(date +%Y%m%d-%H%M)"
DAY="$(date +%Y%m%d)"

# 1. Database ---------------------------------------------------------------
DB_FILE="$BACKUP_DIR/db-$STAMP.dump"
log "Database -> $DB_FILE"
"${COMPOSE[@]}" exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -Fc "$POSTGRES_DB"' > "$DB_FILE.part"
[ -s "$DB_FILE.part" ] || { log "ERROR: database dump is empty"; rm -f "$DB_FILE.part"; exit 1; }
# A dump that pg_restore can't list is broken - fail now, not on restore day
"${COMPOSE[@]}" exec -T db pg_restore --list < "$DB_FILE.part" > /dev/null \
    || { log "ERROR: database dump is not readable by pg_restore"; rm -f "$DB_FILE.part"; exit 1; }
mv "$DB_FILE.part" "$DB_FILE"

# 2. Uploaded files ---------------------------------------------------------
if [ "$FULL" -eq 1 ]; then
    MEDIA_FILE="$BACKUP_DIR/media-full-$DAY.tar.gz"
    SINCE_ARGS=()
else
    MEDIA_FILE="$BACKUP_DIR/media-new-$DAY.tar.gz"
    SINCE_ARGS=(--since "$(date -d '2 days ago' +%F)")
fi
log "Files -> $MEDIA_FILE"
"${COMPOSE[@]}" exec -T erp python manage.py export_media "${SINCE_ARGS[@]}" > "$MEDIA_FILE.part"
gzip -t "$MEDIA_FILE.part" || { log "ERROR: file archive is corrupt"; rm -f "$MEDIA_FILE.part"; exit 1; }
mv "$MEDIA_FILE.part" "$MEDIA_FILE"

( cd "$BACKUP_DIR" && sha256sum "$(basename "$DB_FILE")" "$(basename "$MEDIA_FILE")" >> SHA256SUMS )

# 3. Local retention --------------------------------------------------------
find "$BACKUP_DIR" -maxdepth 1 -type f \( -name 'db-*.dump' -o -name 'media-*.tar.gz' \) \
     -mtime +"$KEEP_DAYS" -delete

# 4. Off-site copy ----------------------------------------------------------
if [ -z "$REMOTE" ]; then
    log "ERROR: BACKUP_REMOTE is not set - backup is ONLY on this VPS. Set it in .env (see top of this script)."
    exit 2
fi
command -v rclone >/dev/null || { log "ERROR: rclone is not installed (apt install rclone)"; exit 2; }
log "Copying to $REMOTE"
rclone copy "$BACKUP_DIR" "$REMOTE" --include 'db-*.dump' --include 'media-*.tar.gz' --include 'SHA256SUMS' \
       --max-age 3d --transfers 2
rclone delete "$REMOTE" --min-age "${REMOTE_KEEP_DAYS}d" --include 'db-*.dump' --include 'media-*.tar.gz'
log "Done: $(du -h "$DB_FILE" | cut -f1) database, $(du -h "$MEDIA_FILE" | cut -f1) files"
