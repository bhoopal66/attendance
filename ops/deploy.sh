#!/usr/bin/env bash
#
# Deploy main to the live app. Run on the server, as the ubuntu user, by the
# self-hosted GitHub Actions runner (.github/workflows/deploy.yml) or by hand.
# By hand, run a copy so the pull below can't rewrite the script while bash
# is still reading it:
#   cp /home/ubuntu/attendance/ops/deploy.sh /tmp/deploy.sh && bash /tmp/deploy.sh
#
# Order matters: refuse a dirty tree, back up the database, pull, migrate,
# collectstatic, restart, health-check. Any failure stops the run; nothing is
# rolled back automatically (a migration that half-applied needs a human).
#
set -euo pipefail

APP=/home/ubuntu/attendance
SETTINGS=attendance_project.settings.production
cd "$APP"

if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "deploy STOPPED: uncommitted changes on the server:" >&2
  git status --short --untracked-files=no >&2
  exit 1
fi

echo "== before: $(git rev-parse --short HEAD)"
echo "== backup"
sudo -n "$APP/ops/backup_db.sh"
ls -lh /home/ubuntu/db_backups/nightly | tail -1

echo "== pull"
git fetch origin main
git merge --ff-only origin/main
echo "== after: $(git rev-parse --short HEAD)"

source venv/bin/activate
pip install -q -r requirements.txt

echo "== migrate"
DJANGO_SETTINGS_MODULE=$SETTINGS python manage.py migrate --noinput
DJANGO_SETTINGS_MODULE=$SETTINGS python manage.py collectstatic --noinput -v0

echo "== restart"
sudo -n systemctl restart attendance
sleep 5
systemctl is-active attendance

code=$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8001/login/)
echo "== /login/ -> $code"
[ "$code" = 200 ] || { echo "deploy FAILED: login page returned $code" >&2; exit 1; }
echo "== deploy OK"
