#!/bin/bash
# Put another version of the bot live, on a migrated copy of its database.
#
#   ops/upgrade.sh GIT_REF [HOME_GUILD_ID] [APPROVAL]
#   ops/upgrade.sh --reopen
#
# Every version has its own folder, packages and database settings under releases/, and
# `current` points to the one in use. The version that is running is never changed, and nor is its
# database, except that it is closed just before it is given up: then it refuses new results.
#
# There is one point of no return: pointing `current` at the new version. Before it, the new
# version has only been checked, without a connection to Discord, and every failure ends with
# the old one running. After it, the new one may have stored results, so nothing here ever
# starts the old one again, whatever went wrong. Which side it is on is never read from a log.
# ops/RUNBOOK.md has the rest.
set -euo pipefail
trap '' PIPE                # whoever was watching may be gone: that is no reason to die half way

REF=${1:?git ref to deploy}
HOME_GUILD=${2:-}           # only for a database from before there were several servers
APPROVAL=${3:-}             # of exactly the changes to the data that it listed before
ROOT=${CROWNLE_ROOT:-/opt/crownle}
BACKUPS=${CROWNLE_BACKUPS:-/var/backups/crownle}
WAIT=${CROWNLE_WAIT:-120}   # seconds for a version to come up
PYTHON=${PYTHON:-/usr/bin/python3.12}
SERVICE=crownle.service
CHECK=crownle-check.service
OLD_SERVICE=${OLD_SERVICE:-$SERVICE}        # differs the first time only

exec 9> "$ROOT/upgrade.lock"
flock -n 9 || { echo "another upgrade is running"; exit 1; }
# `current` can be lost, or put back by mistake. So the script keeps its own record of the version in
# use, and of the next one from just before the old database is closed until the switch is done.
record() {
    printf 'release=%s\nnext=%s\n' "$1" "${2:-}" > "$ROOT/in-use~"
    sync "$ROOT/in-use~" && mv -T "$ROOT/in-use~" "$ROOT/in-use" && sync -f "$ROOT"
}
recorded=$(sed -n 's/^release=//p' "$ROOT/in-use" 2>/dev/null || true)
next=$(sed -n 's/^next=//p' "$ROOT/in-use" 2>/dev/null || true)
old=
if [ -L "$ROOT/current" ]; then
    old=$(readlink "$ROOT/current")
    if [ "$OLD_SERVICE" != "$SERVICE" ]; then
        echo "$SERVICE has taken over already. Leave out OLD_SERVICE: $OLD_SERVICE must never run again."
        exit 1
    fi
    # The next one, if it was cut off after the switch and before that was recorded.
    if [ -z "$old" ] || { [ "$old" != "$recorded" ] && [ "$old" != "$next" ]; }; then
        echo "$ROOT/current names ${old:-nothing}, but $ROOT/in-use says ${recorded:-nothing}. See ops/RUNBOOK.md."
        exit 1
    fi
# Without the link this may be the first upgrade, or the link was lost. Then the first database is
# an old one that must stay closed.
elif [ -e "$ROOT/current" ] || [ -n "$recorded" ] || [ "$OLD_SERVICE" = "$SERVICE" ] ||
        [ "$(systemctl is-enabled "$SERVICE" 2>/dev/null)" != disabled ]; then
    echo "$ROOT/current doesn't say which version is in use, and this isn't a first upgrade with OLD_SERVICE. See ops/RUNBOOK.md."
    exit 1
fi
# The last attempt may have closed the database and not have switched. Only then may it be opened.
cut_off=
[ -z "$next" ] || [ "$old" != "$recorded" ] || cut_off=yes
# RDS_DBNAME and DATABASE_IDENTITY of the database in use, and CROWNLE_REVISION of the version
# that uses it. Nobody has to know that one the first time.
unset RDS_DBNAME DATABASE_IDENTITY CROWNLE_REVISION
source "${old:-$ROOT}/release.env"
: "${RDS_DBNAME:?}" "${DATABASE_IDENTITY:?}"

as_postgres() {
    (cd "$new" && sudo -n -u postgres env CROWNLE_UPGRADE=locked RDS_DBNAME="$RDS_DBNAME" DATABASE_IDENTITY="$DATABASE_IDENTITY" \
        CROWNLE_BACKUPS="$BACKUPS" CROWNLE_REVISION="${CROWNLE_REVISION:-}" CROWNLE_TOOL_REVISION="${sha:-}" \
        "$new/venv/bin/python" -m "$@")
}

# ops/upgrade.sh --reopen: the version in use finds its database closed, after a power cut for
# example. It only opens the one that `current` names, and never during an upgrade.
if [ "$REF" = --reopen ]; then
    [ -n "$cut_off" ] || { echo "No upgrade was cut off before its switch, so there is nothing to open."; exit 1; }
    new=${old:-$(ls -d "$ROOT"/releases/*/ | tail -1)}      # whose tools to use
    as_postgres db.recovery reopen
    record "$old"
    echo "$RDS_DBNAME is open. Nothing was started."
    exit 0
fi

for unit in "$SERVICE" "$CHECK" "$OLD_SERVICE"; do
    [ "$(systemctl show -p LoadState --value "$unit")" = loaded ] || { echo "$unit is not installed"; exit 1; }
done
cd "$ROOT/repo"
git fetch -q origin
sha=$(git rev-parse --verify --quiet "$REF^{commit}") || { echo "there is no $REF"; exit 1; }
sudo -n true
free_mb=$(df --output=avail -m "$ROOT" | tail -1)
[ "$free_mb" -gt 1000 ] || { echo "only ${free_mb} MB free"; exit 1; }

state() { systemctl show -p ActiveState --value "$1" || echo unknown; }

# Stopped means that systemd says so, not that the command gave no error.
stop() {
    sudo systemctl stop "$1" && case $(state "$1") in inactive | failed) return 0 ;; esac
    echo "!! $1 could not be stopped: it is $(state "$1")."
    return 1
}

# Running for three seconds in a row. With Type=notify that is after the bot said it works.
start() {
    local up=0 down=0
    sudo systemctl reset-failed "$1" || true
    sudo systemctl start --no-block "$1" || return 1
    for _ in $(seq "$WAIT"); do
        case $(state "$1") in
            active) up=$((up + 1)) down=0 ;;
            activating) up=0 down=0 ;;
            *) up=0 down=$((down + 1)) ;;       # it may take a moment to begin
        esac
        [ $up -lt 3 ] || return 0
        [ $down -lt 5 ] || return 1
        sleep 1
    done
    return 1
}

echo "== build, while the bot goes on"
new=$ROOT/releases/$(date -u +%Y%m%dT%H%M%S)-${sha:0:7}
# Runs whenever the script ends early.
side=building
closing=
finish() {
    set +e
    # The switch itself failed. Nothing was started yet, and if the link is as it was, nothing changed.
    # Once it has worked, what becomes of the link later says nothing any more.
    if [ $side = switching ]; then
        side=new
        if [ -n "$old" ]; then
            [ "$(readlink "$ROOT/current")" != "$old" ] || side=old
        else
            [ -L "$ROOT/current" ] || [ -e "$ROOT/current" ] || side=old
        fi
    fi
    case $side in
    building)
        rm -rf "$new"
        echo "!! Stopped before the bot was. Nothing has changed."
        exit 1 ;;
    old)
        echo "!! Going back to the previous version, on its own database."
        sudo systemctl stop "$CHECK"
        if [ -n "$closing" ]; then
            if ! as_postgres db.recovery reopen; then
                # It would look as if it worked, and lose every result.
                echo "!! NO BOT IS RUNNING: $RDS_DBNAME could not be opened again. Look at it now: see ops/RUNBOOK.md."
                exit 4
            fi
            record "$old"
        fi
        [ "$OLD_SERVICE" = "$SERVICE" ] || sudo systemctl enable -q "$OLD_SERVICE"
        if start "$OLD_SERVICE"; then
            echo "!! It is running again."
            exit 1
        fi
        echo "!! IT DID NOT COME UP: $OLD_SERVICE is $(state "$OLD_SERVICE"). Look at it now, there may be no bot running."
        exit 4 ;;
    new)
        echo "!! The new version is live but not healthy: $SERVICE is $(state "$SERVICE"). See /var/log/wordle-bot/bot.log."
        echo "!! It may have stored results, so the previous version was NOT started again. Its database is closed."
        exit 3 ;;
    esac
}
mkdir "$new"         # fails if it exists: then it isn't ours to remove
trap finish EXIT
git archive "$sha" | tar -x -C "$new"
"$PYTHON" -m venv "$new/venv"
"$new/venv/bin/python" -m pip install -q --disable-pip-version-check --require-hashes -r "$new/requirements.txt"
"$new/venv/bin/python" -m pip check -q
"$new/venv/bin/python" -m compileall -q "$new"/{bot,config}.py "$new"/{aws,cogs,db,utils}
# Closed, and not by an attempt that was cut off: then it was given up, and another one is in use.
[ -n "$cut_off" ] || as_postgres db.recovery is-open

# From here on it can't be interrupted. bash can't be trusted to clean up after Ctrl+C, and it
# takes a few minutes at most: it ends with one version running, or with an explanation.
trap '' HUP INT TERM
side=old
echo "== stop and back up (from here on, Ctrl+C is ignored)"
stop "$OLD_SERVICE"
if [ -n "$cut_off" ]; then
    closing=yes
    as_postgres db.recovery reopen
    record "$old"
    closing=
fi
as_postgres db.backup "$BACKUPS"

echo "== migrate a copy"
as_postgres db.recovery upgrade "$HOME_GUILD" "$APPROVAL" | tee "$new/upgrade.log"
copied=$(sed -n 's/^COPIED=//p' "$new/upgrade.log")
{ grep -E '^(RDS_DBNAME|DATABASE_IDENTITY)=' "$new/upgrade.log"; echo "CROWNLE_REVISION=$sha"; } > "$new/release.env"

echo "== check the new version, without connecting it"
ln -sfn "$new" "$ROOT/next"
sudo systemctl start "$CHECK"       # waits for its end, and has its exit status
case $(state "$OLD_SERVICE") in inactive | failed) ;; *) echo "!! $OLD_SERVICE was started again."; exit 1 ;; esac
[ "$OLD_SERVICE" = "$SERVICE" ] || sudo systemctl disable -q "$OLD_SERVICE"     # nor after a reboot
sync -f "$ROOT"
# The old version may have been started meanwhile, and have stored results that the copy lacks. That
# it isn't running now wouldn't show it, so the database is compared with what was copied. In the
# same moment it is closed: from then on it stores nothing, whoever starts what, until `reopen`.
record "$old" "$new"
closing=yes
as_postgres db.recovery close "$copied"

echo "== switch: from here on there is no way back"
side=switching
mv -T "$ROOT/next" "$ROOT/current"
side=new
sync -f "$ROOT"                     # before the first result, so that a power cut can't undo it
record "$new"
sudo systemctl enable -q "$SERVICE"         # before anything that can fail, so that a repair needn't think of it
stop "$OLD_SERVICE"                 # if it was started in the last moment: it is still the old version
echo "== start"
start "$SERVICE"
trap - EXIT
echo "== done: $sha on $(grep -m1 RDS_DBNAME "$new/release.env"). The previous database, $RDS_DBNAME, is still there, and closed."
