#!/bin/bash
# Upgrade a running single-server install to the multi-server schema.
#
#   ops/upgrade.sh <home_guild_id> <backup_bucket> <git_ref>
#
# Stops the bot, takes a backup it can roll back to, migrates, and starts again. Any
# failure restores the previous code and database.
set -euo pipefail

HOME_GUILD=${1:?home guild id}
BUCKET=${2:?backup bucket}
REF=${3:?git ref to deploy}
REPO=/home/ec2-user/wordle
DB=postgres
SAFE=/home/ec2-user/pre-upgrade-$(date -u +%Y%m%dT%H%M%S).dump
PY=/usr/bin/python3.12

cd "$REPO"
git fetch -q origin
OLD=$(git rev-parse HEAD)
sudo -n true
[ -z "$(git status --porcelain --untracked-files=no)" ] || { echo "uncommitted changes in $REPO"; exit 1; }
free_mb=$(df --output=avail -m / | tail -1)
[ "$free_mb" -gt 500 ] || { echo "only ${free_mb} MB free"; exit 1; }

# One transaction: either the whole backup is back, or nothing was touched.
restore() {
    {
        echo 'DROP SCHEMA public CASCADE;'
        echo 'CREATE SCHEMA public AUTHORIZATION pg_database_owner;'
        echo 'GRANT ALL ON SCHEMA public TO wordleadmin;'
        echo 'SET ROLE wordleadmin;'
        sudo -u postgres pg_restore --no-owner --no-acl -n public -f - < "$1" |
            grep -vE '^(CREATE SCHEMA public;|COMMENT ON SCHEMA public|SET transaction_timeout)'
    } | (cd / && sudo -u postgres psql -q -v ON_ERROR_STOP=1 --single-transaction -d "$DB" >/dev/null)
}

rollback() {
    trap - ERR
    echo "!! FAILED: restoring $OLD and $SAFE"
    sudo systemctl stop wordle-bot.service || true
    git reset -q --hard "$OLD"
    # $SAFE only exists once the dump has finished and been checked.
    if [ -f "$SAFE" ]; then
        restore "$SAFE" || { echo "!! RESTORE FAILED: bot left stopped, backup is $SAFE"; exit 2; }
    fi
    sudo systemctl start wordle-bot.service
    echo "!! Rolled back."
    exit 1
}
trap rollback ERR

echo "== stop and back up"
sudo systemctl stop wordle-bot.service
(cd / && sudo -u postgres pg_dump -Fc --no-acl "$DB") > "$SAFE.partial"
tables=$(sudo -u postgres pg_restore --list < "$SAFE.partial" | grep -c 'TABLE DATA')
[ "$tables" -ge 11 ]
mv "$SAFE.partial" "$SAFE"

echo "== code and schema"
git merge -q --ff-only "$REF"
$PY -m pip install -q --user -r requirements.txt
$PY -m compileall -q bot.py config.py utils cogs db aws
$PY -m db.migrate "$HOME_GUILD"

echo "== backups and logs"
sudo install -m 755 db/backup.py /usr/local/bin/wordle-db-backup.py
sudo mkdir -p /etc/systemd/system/wordle-db-backup.service.d
printf '[Service]\nEnvironment=BACKUP_BUCKET=%s\n' "$BUCKET" |
    sudo tee /etc/systemd/system/wordle-db-backup.service.d/bucket.conf >/dev/null
sudo install -m 644 ops/wordle-bot.logrotate /etc/logrotate.d/wordle-bot
sudo systemctl daemon-reload
sudo systemctl start wordle-db-backup.service

echo "== start"
mark=$(sudo wc -l < /var/log/wordle-bot/bot.log)
sudo systemctl start wordle-bot.service
for _ in $(seq 1 30); do
    new=$(sudo tail -n +"$((mark + 1))" /var/log/wordle-bot/bot.log)
    grep -q "Heartbeat" <<<"$new" && break
    sleep 2
done
grep -q "Slash commands synced" <<<"$new"
grep -q "Heartbeat" <<<"$new"
[ "$(grep -c "Failed loading" <<<"$new")" -eq 0 ]
trap - ERR
echo "== done. Backup kept at $SAFE"
