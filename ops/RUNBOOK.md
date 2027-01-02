# Runbook

How Crownle is installed, upgraded, backed up and recovered on its one server. Names of
servers, buckets, accounts and people are left out on purpose.

## What is where

| Path | What | Readable by |
|---|---|---|
| `/opt/crownle/repo` | A clone, only used to fetch versions | everyone |
| `/opt/crownle/releases/<time>-<commit>/` | One version: code, its own packages in `venv/`, and `release.env` | everyone |
| `/opt/crownle/current` | Link to the version in use | everyone |
| `/opt/crownle/in-use` | The script's own record of the same, and of a switch that isn't finished. Never edit it to get going again | everyone |
| `current/release.env` | `RDS_DBNAME`, `DATABASE_IDENTITY`, `CROWNLE_REVISION` | everyone |
| `/etc/crownle/bot.env` | Discord token, database server, where its password is kept | root |
| `/etc/crownle/backup.env` | `BACKUP_BUCKET`, `AWS_REGION` | root |
| `/var/backups/crownle` | Backups of the last 14 days | postgres |
| `/var/log/wordle-bot/bot.log` | The log. Alarms read it | root |

The units and the log rotation are in this folder. When an upgrade changes a unit, install it by hand
first: `crownle-check.service` and `crownle.service` have to go together. The bot and its nightly backup read the
database's name and identity from the same `release.env`, so they can't drift apart.

## Starting

The bot checks all of this before it connects to Discord, and stays offline if any is wrong:

- The database is the expected one (`DATABASE_IDENTITY`) and not in quarantine.
- Exactly the migrations of this version have been applied.
- Its role can't get around row security, and every table has exactly the expected policy.
- A trial row stored as one made-up server can't be seen, changed, deleted or added to by another.
- Every feature loads, and Discord confirms every command.

| Exit status | Meaning | systemd |
|---|---|---|
| 0 | Somebody stopped it | stays stopped |
| 1 | It failed, and trying again may help: no network, no database, Discord refused | starts it again, 5 times in 10 minutes |
| 78 | The database is not right. Someone has to look | stays stopped |

`systemctl status crownle` shows `activating` until the bot works, for example while Discord is away or the
database is in quarantine. That is not an error by itself.

`⛔ Not starting:` in the log is followed by every reason. After `StartLimitBurst`, start it with
`systemctl reset-failed crownle && systemctl start crownle`.

**The sign of life.** `Heartbeat` is logged every five minutes only if the bot is connected, its
background jobs are running and on time, **none of them has been failing for more than an hour**, and a
trial result can be stored. The jobs that count are catching up after a reconnect, closing each server's day, and
deleting the data of servers that left. One server whose day can't be closed is enough. An outage of the
website with the worldwide results is only logged, because everything works without it. Otherwise the log says
`Liveness signal withheld` and why, and the alarm goes off once the signals stop.

**One bot per account.** The lock is on `~/.crownle.lock` of the account the bot runs as. A bot
under another account, on another computer, or from before this version is not noticed.

## Upgrading

    ops/upgrade.sh GIT_REF

1. It builds the version in its own folder while the bot goes on.
2. It stops the bot, opens the database if an earlier attempt left it closed, makes a backup, copies the database, migrates the copy and compares every row.
3. It runs `crownle-check.service`: the new version does everything up to its connection to Discord,
   and ends there.
4. It closes the old database. In one transaction that is locked, compared with what was copied, and told to
   refuse every change from then on. If the old version was started meanwhile and stored anything, even if it
   was stopped again since, the upgrade ends here instead. A write that was waiting is refused, not stored
   late. Until now any failure means going back: the old database is opened again, and the old version started.
5. **The point of no return:** `current` is pointed at the new version, and written to disk. Whatever was
   started in the last moment is stopped. If that can't be stopped, it ends here with status 3. Only then the new
   version is started. The old database stays closed the whole time, and afterwards. No lock has to outlast the
   step before, so nothing depends on a program that might end early. Whatever happens after this, the script
   never starts the old version again, because the new one may have stored results that the old database
   doesn't have. Only if pointing `current` itself failed, so that it is as it was, is that a failure like those
   before it.

The script asks systemd, and never reads a log: `crownle.service` counts as running only once the bot has
reported that it is connected, has caught up, and can store a result. Rotating, emptying or losing the
log changes nothing.

Once the bot is stopped, Ctrl+C is ignored. It normally ends by itself within a few minutes, with one of these:

| It ends with | Meaning | Then |
|---|---|---|
| status 0, `done` | The new version is running and healthy | |
| status 1, `Nothing has changed`, or a reason before `== build` | The bot was never stopped | |
| status 1, `running again` | It failed before the point of no return. The old version is back, on its own database with everything that was in it | Read the reason above it. After `has changed since it was copied`, `somebody is connected` or a `timeout`, find out who started or used it, and run the upgrade again: it takes the new results along |
| status 3, `live but not healthy` | It failed after the point of no return. **Don't start the old version** | See below |
| status 4, `NO BOT IS RUNNING` | It failed before the point of no return, and the old database couldn't be opened again. The old version is not started, because it would look as if it worked and lose every result | Find out why, run `ops/upgrade.sh --reopen`, then start the service |
| status 4, `IT DID NOT COME UP` | It failed before the point of no return, and the old version doesn't start either. **There may be no bot running** | `systemctl status` and the log of the service it names |
| no answer, for example after a power cut | `readlink /opt/crownle/current` tells which version is live. The bot may be stopped | Start that one with `systemctl start crownle`. If there is no `current` yet, the previous service. Never both. The power may have gone in the moment between closing and switching, so run `ops/upgrade.sh --reopen` first: it does nothing if the database is open. Crownle refuses to start with a closed database and says `crownle_closed`. **The previous single-server bot doesn't check that:** it would start, and fail to store every result |

**After status 3.** The new version is the live one, with its own database. Look at both services:

- If the script says that the previous service could not be stopped, the new one was never started. Stop the
  previous one first, for good.
- If the new one was started, systemd tries again up to five times in ten minutes, unless it ended with status 78.

Find the cause, and then either start it again, or upgrade to a repaired
version: that copies the database *with* the new results. Going back to the previous version's database
means deciding to lose every result since the switch. No script does that, and the old database refuses new
results until somebody opens it again.

**Opening a closed database:** `ops/upgrade.sh --reopen`, and before the first upgrade is over the same with
`OLD_SERVICE=…`. It works only if the script's record says that an upgrade was cut off after closing and before
switching. It refuses while an upgrade is running, and starts nothing.

**If it says that `current` and `in-use` don't agree, or that the database is closed:** somebody changed or lost the
link. The bot isn't touched. Don't change `in-use` to make it go on. The version whose database has the latest results
is the right one, normally the one that `in-use` names as `release`: look with `db.recovery status` and in both databases,
and point `current` at it. Only if `in-use` itself is lost does it have to be written again, with the same care:
`release=<folder>` and `next=`.

Closed means: each of Crownle's tables has a trigger `crownle_closed` that refuses changes, for everybody. It can still be read,
nothing else on the server is touched, and opening it leaves no trace. Only these triggers and their
function are removed. It compares the function's text, and each trigger's name, table and events. If there is another
function of that name, or something else uses it, it stops with an error.

**Changes to the data.** If the migration changes anything that was there, it stops before that
version is started, and says how many rows per table and where the list is. The list,
`/var/backups/crownle/crownle-<time>.changes`, has one line for each row as it was and as it would
be, with every value, and for each counter that numbers new rows, what it stood at and whether that
number was used. It holds personal data: only `postgres` can read it, and it is deleted after
14 days. Read every line. If each one is meant, run the upgrade again with the 64-character number
it printed as the third argument. The number belongs to exactly those lines. Another player, value,
column, server, counter or migration gives another number, and the upgrade is refused again. Results that
arrive in between are not changes and don't matter.

After a good week, remove the previous version's folder by hand. Its database holds personal
data, so it has to go within 14 days: see *Deleting a database*.

### The first time

The previous bot is another service, with its own folder, packages and database. Leave all of them
alone.

1. Install the units, create both files in `/etc/crownle`, clone the repository, and create the
   accounts and folders in the table above.
2. Run `sudo -u postgres python -m db.recovery status` from a checkout with its packages. Put the
   name and identity of the database in use into `/opt/crownle/release.env`.
3. Rehearse everything on another server with invented data first.
4. `OLD_SERVICE=<previous>.service ops/upgrade.sh GIT_REF <home server's ID> <approval>`

   At the point of no return it also disables the previous service and enables `crownle.service`, so that
   a reboot can't bring the old bot back. Afterwards `OLD_SERVICE` is refused. Never start the previous
   service again after that, or its program by hand: it would answer in Discord next to the new one. It can't
   store anything, because its database is closed. Removing its unit is the last step of the first upgrade.

   Without an approval it always stops, because every row is given to the home server. Besides
   the `guild_id` columns and the home server's settings, only these lines may be in the list: one
   added co-winner of the Q4 2026 Longest Streak, and a worldwide-results line added to the text of
   saved *solve* and *hardest* awards. Anything else is a reason to stop.
5. Disable the previous backup timer, and enable `crownle-backup.timer`.

If the old database is called `postgres`, it is PostgreSQL's own administrative database. Other
programs may use it. Nothing here deletes, renames or swaps it.

## Backups

Every night at 03:30 UTC, and before every upgrade. Each is two files: the dump, and a manifest
with the database's identity, time, migrations, size and SHA-256 of the dump, the number of
rows and a SHA-256 per table, the sequences, the owners and the complete schema. Dump and manifest
are made from the same snapshot, while the bot goes on.

It names two commits. `revision` is the version that was using the database, from its `release.env`.
`tool_revision` is the version whose tool made the backup: the new one, in the backup before an upgrade.
In the backup before the first upgrade `revision` is `null`, unless somebody who knows it has added
`CROWNLE_REVISION=<commit>` to `/opt/crownle/release.env`. `migrations` is empty then, which says
that it is the single-server schema.

A backup stops with an error if the database is not the one in `release.env`, or is in quarantine.

**Anything that isn't Crownle's never leaves the computer.** If there is a table, view, function,
sequence, type, large object, foreign server or subscription that isn't ours, the backup is made and
kept locally, but not uploaded, and ends with an error that lists what it found. There is no setting to
allow it: remove the object, or move it to a database of its own. The bot refuses to start with such a
database too. What an installed extension brings along doesn't count.

Settings and
permissions given to the database itself (`ALTER DATABASE … SET`, `GRANT … ON DATABASE`) are not in a
dump. The manifest records them, and a copy without them is refused, so they have to be set by hand or
removed first.

Files in `/var/backups/crownle` are deleted after 14 days, by the time in their name. Only files
named exactly like ours are touched.

### To check regularly (each needs access to the account)

- [ ] The bucket's lifecycle rule covers `daily/`, expires after 14 days, and also removes old
      object versions and unfinished uploads.
- [ ] The newest backup is less than 25 hours old, and has both files.
- [ ] An alarm exists for a missing backup, and has been seen to go off.
- [ ] Other copies: dumps in home folders, disk snapshots, old `pre-upgrade-*` files, a developer's computer.
- [ ] A restore of the newest backup, as below, ends with `is verified`.

## Restoring

    sudo -u postgres env $(cat /opt/crownle/current/release.env) \
        /opt/crownle/current/venv/bin/python -m db.recovery restore DUMP

This never touches the database in use. It checks the file against its manifest, loads it into a new
database, and compares every table, sequence and line of the schema. The new database is in
quarantine from before its first row. If anything differs, it is deleted again.

If the whole server was lost, the identity isn't the configured one any more. Then give the identity
from the last known `release.env` as a second argument.

### A backup of an older version, also of the single-server bot

`restore` proves that the copy is what was backed up, and marks it `has to be migrated`. Such a copy
can't take the live database's place. Then:

    … python -m db.recovery migrate COPY [HOME SERVER'S ID] [APPROVAL]

This migrates a copy of the copy, with the same approval of every changed row as an upgrade, and then
makes all the checks the bot makes at its start. The result is verified, and still in quarantine.
The first copy stays as it was. The home server's ID is only needed for a single-server backup.

It is also the way to see what an upgrade will change **without stopping the bot**: back up, `restore`,
`migrate`, read the list, `discard` the copies. The approval is the same one the upgrade will ask for.

Two limits:
- Only backups made by `db.backup` can be restored. The single-server bot's own nightly dumps have no
  manifest, so nothing can prove that they are complete. Make one with `db.backup` before the first upgrade.
- The single-server bot could go on with a restored copy of its own version, and has no command for
  deleting data that would have to be repeated. But it knows nothing of quarantine and checks nothing.
  Pointing it at a copy is a decision for the owner, by hand, and only before the first upgrade is over.

**Quarantine** is a setting that PostgreSQL keeps with the database, through renames and restarts.
Only a superuser can change it, and no setting of a role or a session can hide it from the bot.
The tool's own marks also name the number of the database they were given to. Only that proves that the
tool made it: a name, a mark set by hand, or being closed to connections doesn't. The bot
checks it on every new connection. If it finds one at
start, it goes online without any database, and answers every command with "My data is being
checked". The alarm goes off.

### Going live with a restored database: not possible yet

After a restore, whatever players deleted since the backup is back. It has to be deleted again
before anyone can see it, and there is no record yet to do that from. Until there is:

- No command lifts a quarantine.
- `swap`, which puts a restored copy in the live database's place, refuses to run except on a server
  for rehearsals. On that one, `ALTER SYSTEM SET crownle.rehearsal` has been set to the server's **own**
  number, the first half of `DATABASE_IDENTITY`. Copied settings therefore allow nothing elsewhere.
  Never set it on the real server.
- Both are protections against accidents. Whoever is a PostgreSQL superuser can get around them.

If the live database is lost before then, keep the bot stopped, restore into quarantine, and decide
by hand with the owner. Don't remove the mark to get going again.

| If it is interrupted | Result | Then |
|---|---|---|
| While creating the copy | A database that nobody can connect to, without a mark. Nothing shows who made it | By hand: see *Deleting a database* |
| While loading, migrating or comparing | A copy marked `unfinished` | `discard` it |
| During the swap | Both names as before | Run `swap` again |
| After the swap | The restored database has the live name, and is in quarantine | `undo PREVIOUS` to go back |

`swap` refuses while anything is connected to either database. Stop the bot first.

### What is not detected

- **An older backup loaded by hand into the same database.** Its identity stays the same and nothing
  in it shows that newer results are missing. Always restore with the tool.
- The same is true for a disk snapshot that is put back, and for a copy of PostgreSQL's whole data folder.
- The bot's role owns its tables, so a mistake in the bot's own code could switch row security off.
  The next start would notice.
- Results stored in the minutes between a backup and a loss are gone. A backup is up to 24 hours old.

## Deleting a database

- A quarantined copy: `python -m db.recovery discard NAME`. It refuses everything that the tool can't show
  it made itself (`status` lists those as `not a copy of ours`), and refuses to
  delete anything at all unless `RDS_DBNAME` and `DATABASE_IDENTITY` name a database that is there and
  open. If the live one is lost, or has been swapped, its copies may be all there is.
- A previous version's database: by hand, and only after looking. List what is in it, check that
  nothing else uses it, get the owner's approval, then `DROP DATABASE`. No script does this.

## Packages

`requirements.txt` has every package at one version with its hashes, made from `requirements.in`.
`testing/check_dependencies.sh` installs it twice from nothing and compares. To update, run the
command in `requirements.in`, read the changes, and let the tests pass.
