#!/bin/bash
# Runs in the containers of testing/check_systemd.sh. Installs everything as the runbook says.
#   inside.sh going-live | going-back
set -euo pipefail
systemctl --version | head -1
echo "127.0.0.1 $(hostname)" >> /etc/hosts
for user in crownle deploy; do useradd -m "$user"; done
echo 'deploy ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/deploy
install -d -o deploy /opt/crownle /opt/crownle/releases /srv/git
install -d -o postgres -m 700 /var/backups/crownle
install -d /etc/crownle /var/log/wordle-bot
cp ops/crownle*.service /etc/systemd/system/
printf '[Service]\nExecStart=/bin/sleep infinity\n[Install]\nWantedBy=multi-user.target\n' > /etc/systemd/system/wordle-bot.service
: > /etc/crownle/backup.env

as() { sudo -u "$1" -H env "${@:2}"; }
git config --system user.name t; git config --system user.email t@t; git config --system safe.directory '*'
cp -r bot.py config.py requirements.txt aws cogs db ops utils /srv/git/ && chown -R deploy /srv/git
as deploy bash -c 'cd /srv/git && git init -q -b main . && git add -A && git commit -q -m one && git clone -q /srv/git /opt/crownle/repo'

# The single-server bot's database, with something in it.
sudo -u postgres psql -qXc "CREATE ROLE crownle LOGIN PASSWORD 'synthetic'" -c 'CREATE DATABASE wordle OWNER crownle'
export PGPASSWORD=synthetic
psql -qX -h 127.0.0.1 -U crownle wordle -f db/migrations/000_baseline.sql
psql -qX -h 127.0.0.1 -U crownle wordle -c "INSERT INTO scores (user_id, username, wordle_number, date, attempts) VALUES (1, 'Sam', 1800, '2026-05-24', 3)"
sudo -u postgres psql -qXAt wordle -c "SELECT 'RDS_DBNAME=wordle' UNION ALL SELECT 'DATABASE_IDENTITY=' || system_identifier || '/' || (SELECT oid FROM pg_database WHERE datname = 'wordle') FROM pg_control_system()" > /opt/crownle/release.env

# Discord is replaced where Python starts, so that the unit can run the bot itself.
mkdir /opt/stub && cp testing/systemd/discord_stub.py /opt/stub/sitecustomize.py
bot_env() { printf 'DISCORD_BOT_TOKEN=synthetic\nDATABASE_URL=postgres://crownle:synthetic@127.0.0.1/x\nPYTHONPATH=/opt/stub\nTHEN=%s\n' "$1" > /etc/crownle/bot.env; }
chmod 755 /opt/stub; bot_env works
systemctl daemon-reload && systemctl enable -q --now wordle-bot

upgrade() {     # WANTED_STATUS ARGS...
    local wanted=$1 status=0; shift
    out=$(as deploy PYTHON=/usr/local/bin/python PIP_NO_INDEX=1 PIP_FIND_LINKS=/wheels PIP_NO_COMPILE=1 CROWNLE_WAIT="${WAIT:-60}" ${OLD:+OLD_SERVICE=$OLD} bash /opt/crownle/repo/ops/upgrade.sh "$@" 2>&1) || status=$?
    [ "$status" = "$wanted" ] || { echo "$out"; tail -40 /var/log/wordle-bot/bot.log; echo "FAIL status $status, not $wanted"; exit 1; }
}
says() { grep -qF "$1" <<<"$out" || { echo "$out"; echo "FAIL it doesn't say: $1"; exit 1; }; }
is() {          # UNIT STATE ENABLED
    local now; now="$(systemctl show -p ActiveState --value "$1") $(systemctl is-enabled "$1" 2>/dev/null || true)"
    [ "$now" = "$2 $3" ] || { journalctl -u "$1" --no-pager | tail -20; echo "FAIL $1 is $now, not $2 $3"; exit 1; }
}
results() { source /opt/crownle/current/release.env; sudo -u postgres psql -qXAt "$RDS_DBNAME" -c "SELECT COUNT(*) FROM scores"; }

OLD=wordle-bot.service rows=1
upgrade 1 origin/main 999; says "not approved"; says "running again"
is wordle-bot active enabled; is crownle inactive disabled
echo "ok  a first upgrade without an approval leaves the old bot running"
approval=$(grep -oE '[0-9a-f]{64}' <<<"$out" | tail -1)

if [ "$1" = going-back ]; then
cat > /opt/stub/once-more.sh <<'AGAIN'
systemctl start wordle-bot
PGPASSWORD=synthetic psql -qX -h 127.0.0.1 -U crownle wordle -c "INSERT INTO scores (user_id, username, wordle_number, date, attempts) VALUES (1, 'Sam', 1801, '2026-05-25', 4)"
systemctl stop wordle-bot
AGAIN
mkdir /etc/systemd/system/crownle-check.service.d
printf '[Service]\nExecStartPre=+/bin/bash /opt/stub/once-more.sh\n' > /etc/systemd/system/crownle-check.service.d/once-more.conf
systemctl daemon-reload
upgrade 1 origin/main 999 "$approval"; says "has changed since it was copied"; says "running again"
is wordle-bot active enabled; is crownle inactive disabled; [ ! -e /opt/crownle/current ]
rm -r /etc/systemd/system/crownle-check.service.d; systemctl daemon-reload
rows=2
echo "ok  a result that the old bot stored in between is noticed"
fi

upgrade 0 origin/main 999 "$approval"; says "== done"
is wordle-bot inactive disabled; is crownle active enabled; [ "$(results)" = $rows ]
echo "ok  the approved one replaces it, also after a reboot"
systemctl start wordle-bot
said=$(psql -X -h 127.0.0.1 -U crownle wordle -c "INSERT INTO scores (user_id, username, wordle_number, date, attempts) VALUES (1, 'Sam', 1802, '2026-05-26', 4)" 2>&1) || true
grep -q "stores nothing any more" <<<"$said" || { echo "FAIL the old database said: $said"; exit 1; }
systemctl stop wordle-bot
echo "ok  the old bot, started by hand, can't store anything in the old database"
unset OLD

if [ "$1" = going-live ]; then
systemctl start crownle-backup && ls /var/backups/crownle | grep -c json | grep -qx 3
echo "ok  the nightly backup follows"

bot_env store-and-crash; current=$(readlink /opt/crownle/current)
WAIT=10 upgrade 3 origin/main; says "NOT started again"       # systemd goes on trying, for longer than that
[ "$(readlink /opt/crownle/current)" != "$current" ] && [ "$(results)" = 2 ]; is wordle-bot inactive disabled
echo "ok  a version that stored a result and crashes is not replaced by the old one"
: > /var/log/wordle-bot/bot.log; rm /var/log/wordle-bot/bot.log
bot_env works; upgrade 0 origin/main; [ "$(results)" = 2 ]; is crownle active enabled
echo "ok  repairing forward keeps the result, without a log to read"

else
as deploy bash -c 'cd /srv/git && echo "raise RuntimeError(1)" > cogs/crowns.py && git commit -qam broken'
current=$(readlink /opt/crownle/current)
upgrade 1 origin/main; says "running again"; [ "$(readlink /opt/crownle/current)" = "$current" ]; is crownle active enabled
echo "ok  a broken version never goes live, and the old one is back"
as deploy bash -c 'cd /srv/git && git reset -q --hard HEAD~1 && sed -i "s/^async def check():/async def check():\n    import time; time.sleep(900)/" bot.py && git commit -qam hangs'
sed -i 's/^TimeoutStartSec=2min/TimeoutStartSec=5/' /etc/systemd/system/crownle-check.service && systemctl daemon-reload
upgrade 1 origin/main; says "running again"; is crownle active enabled
echo "ok  a check that never ends is ended by systemd"
fi
