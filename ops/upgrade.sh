#!/bin/bash
# Put another version of the bot live, on a migrated copy of its database.
#
#   ops/upgrade.sh GIT_REF [HOME_GUILD_ID] [APPROVAL]
#
# Every version has its own folder, packages and database settings under releases/, and
# `current` points to the one in use. The version that is running, and its database, are only
# ever read. So up to the moment the new bot connects to Discord, going back means pointing
# `current` at the old one again. After that there is no way back without losing results:
# the script then stops and says so. ops/RUNBOOK.md has the rest.
set -euo pipefail
trap '' PIPE                # whoever was watching may be gone: that is no reason to die half way

REF=${1:?git ref to deploy}
HOME_GUILD=${2:-}           # only for a database from before there were several servers
APPROVAL=${3:-}             # of exactly the changes to the data that it listed before
ROOT=${CROWNLE_ROOT:-/opt/crownle}
BACKUPS=${CROWNLE_BACKUPS:-/var/backups/crownle}
LOG=${CROWNLE_LOG:-/var/log/wordle-bot/bot.log}
PYTHON=${PYTHON:-/usr/bin/python3.12}
SERVICE=crownle.service
OLD_SERVICE=${OLD_SERVICE:-$SERVICE}        # differs the first time only

exec 9> "$ROOT/upgrade.lock"
flock -n 9 || { echo "another upgrade is running"; exit 1; }
cd "$ROOT/repo"
git fetch -q origin
sha=$(git rev-parse --verify --quiet "$REF^{commit}") || { echo "there is no $REF"; exit 1; }
sudo -n true
free_mb=$(df --output=avail -m "$ROOT" | tail -1)
[ "$free_mb" -gt 1000 ] || { echo "only ${free_mb} MB free"; exit 1; }
old=$(readlink "$ROOT/current" || true)
# RDS_DBNAME and DATABASE_IDENTITY of the database in use, and CROWNLE_REVISION of the version
# that uses it. Nobody has to know that one the first time.
unset RDS_DBNAME DATABASE_IDENTITY CROWNLE_REVISION
source "${old:-$ROOT}/release.env"
: "${RDS_DBNAME:?}" "${DATABASE_IDENTITY:?}"

echo "== build, while the bot goes on"
new=$ROOT/releases/$(date -u +%Y%m%dT%H%M%S)-${sha:0:7}
# Runs when the script ends early, and makes sure that a bot is running.
stage=building
finish() {
    set +e
    # It may have connected in the last second, unnoticed so far.
    if [ $stage = starting ]; then connected && stage=open || stage=switching; fi
    case $stage in
    building)
        rm -rf "$new"
        echo "!! Could not build $sha. Nothing has changed."
        exit 1;;
    switching)
        echo "!! Going back to the previous version. Neither it nor its database was changed."
        sudo systemctl stop "$SERVICE"
        if [ -n "$old" ]; then point_to "$old"; else rm -f "$ROOT/current"; fi
        sudo systemctl start "$OLD_SERVICE"
        exit 1;;
    open)
        echo "!! The new version is connected but not healthy: see $LOG."
        echo "!! It may have stored results, so the previous version was NOT started again."
        exit 3;;
    esac
}
trap finish EXIT
mkdir "$new"
git archive "$sha" | tar -x -C "$new"
"$PYTHON" -m venv "$new/venv"
"$new/venv/bin/python" -m pip install -q --disable-pip-version-check --require-hashes -r "$new/requirements.txt"
"$new/venv/bin/python" -m pip check -q
"$new/venv/bin/python" -m compileall -q "$new"/{bot,config}.py "$new"/{aws,cogs,db,utils}

as_postgres() {
    (cd "$new" && sudo -n -u postgres env RDS_DBNAME="$RDS_DBNAME" DATABASE_IDENTITY="$DATABASE_IDENTITY" \
        CROWNLE_BACKUPS="$BACKUPS" CROWNLE_REVISION="${CROWNLE_REVISION:-}" CROWNLE_TOOL_REVISION="$sha" "$new/venv/bin/python" -m "$@")
}

point_to() {        # in one step: there is always a whole version behind `current`
    ln -sfn "$1" "$ROOT/next" && mv -T "$ROOT/next" "$ROOT/current"
}

said() { sudo tail -c +"$((before + 1))" "$LOG"; }
connected() { said | grep -q "Startup checks passed"; }     # the last thing the bot says before it connects

# From here on it can't be interrupted. bash can't be trusted to clean up after Ctrl+C, and it
# takes a minute or two at most: it ends with one version running, or with an explanation.
trap '' HUP INT TERM
stage=switching
echo "== stop and back up (from here on, Ctrl+C is ignored)"
sudo systemctl stop "$OLD_SERVICE"
as_postgres db.backup "$BACKUPS"

echo "== migrate a copy"
as_postgres db.recovery upgrade "$HOME_GUILD" "$APPROVAL" | tee "$new/upgrade.log"
{ grep -E '^(RDS_DBNAME|DATABASE_IDENTITY)=' "$new/upgrade.log"; echo "CROWNLE_REVISION=$sha"; } > "$new/release.env"

echo "== start"
before=$(sudo cat "$LOG" | wc -c)
point_to "$new"
stage=starting
sudo systemctl start "$SERVICE"
for _ in $(seq "${CROWNLE_WAIT:-90}"); do
    if said | grep -q "Heartbeat"; then
        stage=done
        echo "== done: $sha on $(grep -m1 RDS_DBNAME "$new/release.env"). The previous database, $RDS_DBNAME, is still there."
        exit 0
    fi
    connected || systemctl is-active -q "$SERVICE" || break
    sleep 1
done
exit 1          # `finish` finds out which of the two it is
