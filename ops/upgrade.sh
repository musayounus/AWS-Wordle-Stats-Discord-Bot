#!/bin/bash
# Put another version of the bot live, on a migrated copy of its database.
#
#   ops/upgrade.sh GIT_REF [HOME_GUILD_ID] [EXPECTED_CHANGES]
#
# Every version has its own folder, packages and database settings under releases/, and
# `current` points to the one in use. The version that is running, and its database, are only
# ever read. So up to the moment the new bot connects to Discord, going back means pointing
# `current` at the old one again. After that there is no way back without losing results:
# the script then stops and says so. ops/RUNBOOK.md has the rest.
set -Eeuo pipefail

REF=${1:?git ref to deploy}
HOME_GUILD=${2:-}           # only for a database from before there were several servers
EXPECTED=${3:-}             # changes to existing rows, exactly as the script reported them
ROOT=${CROWNLE_ROOT:-/opt/crownle}
BACKUPS=${CROWNLE_BACKUPS:-/var/backups/crownle}
LOG=${CROWNLE_LOG:-/var/log/wordle-bot/bot.log}
PYTHON=${PYTHON:-/usr/bin/python3.12}
SERVICE=crownle.service
OLD_SERVICE=${OLD_SERVICE:-$SERVICE}        # differs the first time only

cd "$ROOT/repo"
git fetch -q origin
sha=$(git rev-parse --verify --quiet "$REF^{commit}") || { echo "there is no $REF"; exit 1; }
sudo -n true
free_mb=$(df --output=avail -m "$ROOT" | tail -1)
[ "$free_mb" -gt 1000 ] || { echo "only ${free_mb} MB free"; exit 1; }
old=$(readlink "$ROOT/current" || true)
# RDS_DBNAME and DATABASE_IDENTITY of the database in use.
source "${old:-$ROOT}/release.env"
: "${RDS_DBNAME:?}" "${DATABASE_IDENTITY:?}"

echo "== build, while the bot goes on"
new=$ROOT/releases/$(date -u +%Y%m%dT%H%M%S)-${sha:0:7}
mkdir "$new"
trap 'rm -rf "$new"; echo "!! Could not build $sha. Nothing has changed."; exit 1' ERR
git archive "$sha" | tar -x -C "$new"
"$PYTHON" -m venv "$new/venv"
"$new/venv/bin/python" -m pip install -q --disable-pip-version-check --require-hashes -r "$new/requirements.txt"
"$new/venv/bin/python" -m pip check -q
"$new/venv/bin/python" -m compileall -q "$new"/{bot,config}.py "$new"/{aws,cogs,db,utils}

as_postgres() {
    (cd "$new" && sudo -n -u postgres env RDS_DBNAME="$RDS_DBNAME" DATABASE_IDENTITY="$DATABASE_IDENTITY" \
        CROWNLE_REVISION="$sha" "$new/venv/bin/python" -m "$@")
}

point_to() {        # in one step: there is always a whole version behind `current`
    ln -sfn "$1" "$ROOT/next"
    mv -T "$ROOT/next" "$ROOT/current"
}

go_back() {
    trap - ERR
    echo "!! Going back to the previous version. Neither it nor its database was changed."
    sudo systemctl stop "$SERVICE" || true
    if [ -n "$old" ]; then point_to "$old"; else rm -f "$ROOT/current"; fi
    sudo systemctl start "$OLD_SERVICE"
    exit 1
}
trap go_back ERR

echo "== stop and back up"
sudo systemctl stop "$OLD_SERVICE"
as_postgres db.backup "$BACKUPS"

echo "== migrate a copy"
as_postgres db.recovery upgrade "$HOME_GUILD" "$EXPECTED" | tee "$new/upgrade.log"
{ grep -E '^(RDS_DBNAME|DATABASE_IDENTITY)=' "$new/upgrade.log"; echo "CROWNLE_REVISION=$sha"; } > "$new/release.env"

echo "== start"
before=$(sudo cat "$LOG" | wc -c)
point_to "$new"
sudo systemctl start "$SERVICE"
open=
for _ in $(seq "${CROWNLE_WAIT:-90}"); do
    said=$(sudo tail -c +"$((before + 1))" "$LOG")
    # The bot says this last, just before it connects.
    if [ -z "$open" ] && grep -q "Startup checks passed" <<<"$said"; then open=1; trap - ERR; fi
    if grep -q "Heartbeat" <<<"$said"; then
        echo "== done: $sha on $(grep -m1 RDS_DBNAME "$new/release.env"). The previous database, $RDS_DBNAME, is still there."
        exit 0
    fi
    [ -n "$open" ] || systemctl is-active -q "$SERVICE" || go_back
    sleep 1
done
[ -n "$open" ] || go_back
echo "!! The new version is connected but not healthy: see $LOG."
echo "!! It may have stored results, so the previous version was NOT started again."
exit 3
