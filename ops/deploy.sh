#!/usr/bin/env bash
#
# Deploy main to the live app. Run on the server, as the ubuntu user, by the
# self-hosted GitHub Actions runner (.github/workflows/deploy.yml) or by hand.
# By hand, run a copy so the pull below can't rewrite the script while bash
# is still reading it:
#   cp /home/ubuntu/attendance/ops/deploy.sh /tmp/deploy.sh && bash /tmp/deploy.sh
#
#   bash deploy.sh --check   stop after the checks: no backup, no pull, no
#                            migration, no restart. Says what would be deployed.
#
# Order matters: check, back up the database, pull, migrate, collectstatic,
# restart, health-check. Any failure stops the run; nothing is rolled back
# automatically (a migration that half-applied needs a human).
#
# So everything that can be known in advance is checked first, while stopping
# still costs nothing. Each check is a state this server was actually found in
# on 7 Dec 2026, before this script had ever run:
#   - 17,000 files in the app folder belonged to root, left by sessions run as
#     root. git, pip and collectstatic would have replaced some files and been
#     refused on others: new code on disk, half of it, under the old running app.
#   - sudo asked ubuntu for a password. The restart comes after the migration,
#     so the app would have gone on running old code against a migrated database.
#   - the server ran two commits that GitHub main did not have.
#
# The commit deployed is the one the tests ran on (GITHUB_SHA, which GitHub
# Actions sets), not whatever main has become by the time the job starts. By
# hand it is the tip of main.
#
# DEPLOY_APP, DEPLOY_SERVICE, DEPLOY_HEALTH_URL and DEPLOY_SETTINGS point the
# script at another copy of the app: a scratch folder in the tests
# (attendance/tests_deploy_script.py), the verification copy for a rehearsal.
# Unset, they mean the live app.
#
set -euo pipefail

APP=${DEPLOY_APP:-/home/ubuntu/attendance}
SERVICE=${DEPLOY_SERVICE:-attendance}
HEALTH_URL=${DEPLOY_HEALTH_URL:-http://127.0.0.1:8001/login/}
SETTINGS=${DEPLOY_SETTINGS:-attendance_project.settings.production}

stop() { echo "deploy STOPPED: $*" >&2; exit 1; }

# A mistyped, extra or empty option must not turn into a deploy.
case "$#:${1-}" in
  0: | 1:--check) ;;
  *) stop "the only option is --check, and this was given: '$*'" ;;
esac

cd "$APP"

# ---- Checks. Nothing after this block runs unless the deploy can finish. ----

me=$(id -un)
owner=$(stat -c %U "$APP")
[ "$me" = "$owner" ] || stop "run this as $owner, who owns $APP, not as $me"

# media/ holds uploads, which a deploy never writes.
foreign() {
  find "$APP" -path "$APP/media" -prune -o \
       \( ! -user "$me" -o -type d ! -writable \) -print 2>/dev/null || true
}
count=$(foreign | wc -l)
if [ "$count" -gt 0 ]; then
  echo "deploy STOPPED: $count files or folders in $APP do not belong to $me, or $me cannot write to them. The first few:" >&2
  foreign | sed -n '1,5p' >&2
  echo "Fix once, as root:  chown -R $owner: $APP" >&2
  exit 1
fi

# On its own line so that a git failure stops the run instead of reading as "clean".
dirty=$(git status --porcelain --untracked-files=no) \
  || stop "git cannot read $APP as $me; its own message is above."
if [ -n "$dirty" ]; then
  echo "deploy STOPPED: uncommitted changes on the server:" >&2
  echo "$dirty" >&2
  exit 1
fi

# `sudo -l` prints one rule per line, and sudo obeys the LAST rule that names a
# command. So that is the one judged: it must run the command as root, with
# NOPASSWD, with no other tag (PASSWD:) in between, and must not take the
# command away again (!command).
rules=$(sudo -n -l 2>/dev/null || true)
passwordless() {
  local runas='^[[:space:]]*\((root|ALL)( : [^)]*)?\)' entry="(ALL|$1)(,|\$)" last
  last=$(grep -E "$runas(.*[:,])? !?$entry" <<<"$rules" | tail -n 1) || true
  grep -Eq "$runas( [A-Z_]+:)* NOPASSWD:( [A-Z_]+:)*( [^:,]*,)* $entry" <<<"$last" \
    && ! grep -Eq "[:,] !$entry" <<<"$last"
}
if ! passwordless "$APP/ops/backup_db.sh" || ! passwordless "(/usr)?/bin/systemctl restart $SERVICE"; then
  stop "$me needs password-free sudo for the backup and for the restart, and has not got it.
As root, run  visudo -f /etc/sudoers.d/attendance-deploy  (rules in that folder come last, and the last one wins) and add this one line:
  $me ALL=(root) NOPASSWD: $APP/ops/backup_db.sh, /usr/bin/systemctl restart $SERVICE"
fi

echo "== before: $(git rev-parse --short HEAD)"
GIT_TERMINAL_PROMPT=0 git fetch --quiet origin main || stop "cannot fetch main from GitHub.
If the repository is private, this folder needs read access of its own: a read-only deploy key."

ahead=$(git rev-list --count origin/main..HEAD)
if [ "$ahead" -gt 0 ]; then
  echo "deploy STOPPED: this server runs $ahead commit(s) that GitHub main does not have:" >&2
  git log --oneline origin/main..HEAD >&2
  echo "A deploy would leave them behind. Get them into main first." >&2
  exit 1
fi

wanted=${GITHUB_SHA:-origin/main}
target=$(git rev-parse --verify --quiet "$wanted^{commit}") \
  || stop "commit $wanted is not on main; only main is deployed"
git merge-base --is-ancestor "$target" origin/main \
  || stop "commit $wanted is not on main; only main is deployed"
if [ "$target" != "$(git rev-parse HEAD)" ] && git merge-base --is-ancestor "$target" HEAD; then
  # An old job run again. Nothing to pull, so no backup and no restart either.
  echo "== $(git rev-parse --short "$target") is older than what this server already runs. Nothing to deploy."
  exit 0
fi
git merge-base --is-ancestor HEAD "$target" \
  || stop "commit $wanted is on main, but this server cannot reach it by moving forward. Deploy the tip of main instead: run the workflow by hand from the Actions tab."
echo "== to deploy: $(git rev-parse --short "$target")"

if [ "${1:-}" = --check ]; then
  echo "== check OK: this server is ready to deploy. Nothing was changed."
  exit 0
fi

# ---- The deploy. ----

echo "== backup"
sudo -n "$APP/ops/backup_db.sh"   # prints its own "backup ok: <file>" line

echo "== pull"
git merge --ff-only "$target"
echo "== after: $(git rev-parse --short HEAD)"

source venv/bin/activate
pip install -q -r requirements.txt

echo "== migrate"
DJANGO_SETTINGS_MODULE=$SETTINGS python manage.py migrate --noinput
DJANGO_SETTINGS_MODULE=$SETTINGS python manage.py collectstatic --noinput -v0

echo "== restart"
sudo -n systemctl restart "$SERVICE"
sleep 5
systemctl is-active "$SERVICE" \
  || { echo "deploy FAILED: $SERVICE is not running after the restart. See  journalctl -u $SERVICE -n 50" >&2; exit 1; }

code=$(curl -s --max-time 20 -o /dev/null -w '%{http_code}' "$HEALTH_URL" || true)
echo "== $HEALTH_URL -> $code"
[ "$code" = 200 ] || { echo "deploy FAILED: login page returned ${code:-nothing}" >&2; exit 1; }
echo "== deploy OK"
