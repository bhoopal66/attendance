#!/usr/bin/env bash
#
# Nightly dump of the live payroll database.
#
# This instance became the sole production deployment on 2026-09-30 (see the
# warning at the top of CLAUDE.md). There is no second instance and no second
# copy of the data, so the only thing between a bad migration or a disk
# failure and the payroll history is this file.
#
# Credentials come from the app's own .env — deliberately not a second copy of
# the password in a cron-owned file, which is one more thing to leak and one
# more thing to forget when the password changes. They are passed to mysqldump
# through a 0600 defaults-file in a root-only temp dir, never on the command
# line (argv is world-readable in `ps`).
#
# Keeps KEEP_DAYS of dumps. A dump is only rotated into place once mysqldump
# exits cleanly, gzip verifies, and the content actually holds tables, so a
# failed run can never replace a good backup with a truncated one.
#
# Install (run as root):
#   chmod +x /home/ubuntu/attendance/ops/backup_db.sh
#   printf '%s\n' 'SHELL=/bin/bash' 'PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin' \
#     '17 2 * * * root /home/ubuntu/attendance/ops/backup_db.sh >> /var/log/attendance-backup.log 2>&1' \
#     > /etc/cron.d/attendance-db-backup
#   chmod 644 /etc/cron.d/attendance-db-backup
#
# Verify it works before trusting it:
#   sudo /home/ubuntu/attendance/ops/backup_db.sh
#
set -euo pipefail

ENV_FILE=/home/ubuntu/attendance/.env
DEST=/home/ubuntu/db_backups/nightly
KEEP_DAYS=21

[ -r "$ENV_FILE" ] || { echo "backup FAILED: cannot read $ENV_FILE" >&2; exit 1; }

get() { sed -n "s/^$1=//p" "$ENV_FILE" | head -1; }
DB=$(get DB_NAME); USER=$(get DB_USER); PASS=$(get DB_PASSWORD)
HOST=$(get DB_HOST); PORT=$(get DB_PORT)
[ -n "$DB" ] && [ -n "$USER" ] || { echo "backup FAILED: DB_NAME/DB_USER missing from .env" >&2; exit 1; }

WORK=$(mktemp -d); trap 'rm -rf "$WORK"' EXIT
CNF=$WORK/my.cnf
umask 077
cat > "$CNF" <<CNF
[client]
user=$USER
password=$PASS
host=${HOST:-localhost}
port=${PORT:-3306}
CNF

STAMP=$(date +%Y-%m-%d_%H%M)
TMP=$DEST/.$DB.$STAMP.sql.gz.partial
OUT=$DEST/$DB.$STAMP.sql.gz
mkdir -p "$DEST"

fail() { rm -f "$TMP"; echo "backup FAILED: $*" >&2; exit 1; }

# --single-transaction keeps the dump consistent without locking the app out.
# --no-tablespaces: dumping tablespace info needs the PROCESS privilege, which
# the app's DB user does not have and does not need — without the flag every
# run prints an access-denied warning that looks like a failure but isn't.
mysqldump --defaults-file="$CNF" --single-transaction --routines --triggers --events \
    --no-tablespaces "$DB" | gzip > "$TMP" || fail "mysqldump/gzip error"

gzip -t "$TMP" || fail "gzip integrity check"

# A dump with no tables in it is not a backup, however well it gzips.
tables=$(gunzip -c "$TMP" | grep -c '^CREATE TABLE' || true)
[ "$tables" -ge 50 ] || fail "dump holds only $tables tables"

mv "$TMP" "$OUT"
chmod 600 "$OUT"
find "$DEST" -name "$DB.*.sql.gz" -type f -mtime +$KEEP_DAYS -delete
find "$DEST" -name '.*.partial' -type f -mtime +1 -delete

echo "$(date '+%F %T') backup ok: $OUT ($(du -h "$OUT" | cut -f1), $tables tables), $(ls -1 "$DEST"/$DB.*.sql.gz 2>/dev/null | wc -l) kept"
