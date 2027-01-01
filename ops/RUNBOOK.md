# Runbook

How Crownle is installed, upgraded, backed up and recovered on its one server. Names of
servers, buckets, accounts and people are left out on purpose.

## What is where

| Path | What | Readable by |
|---|---|---|
| `/opt/crownle/repo` | A clone, only used to fetch versions | everyone |
| `/opt/crownle/releases/<time>-<commit>/` | One version: code, its own packages in `venv/`, and `release.env` | everyone |
| `/opt/crownle/current` | Link to the version in use | everyone |
| `current/release.env` | `RDS_DBNAME`, `DATABASE_IDENTITY`, `CROWNLE_REVISION` | everyone |
| `/etc/crownle/bot.env` | Discord token, database server, where its password is kept | root |
| `/etc/crownle/backup.env` | `BACKUP_BUCKET`, `AWS_REGION` | root |
| `/var/backups/crownle` | Backups of the last 14 days | postgres |
| `/var/log/wordle-bot/bot.log` | The log. Alarms read it | root |

The units and the log rotation are in this folder. The bot and its nightly backup read the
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

`⛔ Not starting:` in the log is followed by every reason. After `StartLimitBurst`, start it with
`systemctl reset-failed crownle && systemctl start crownle`.

**The sign of life.** `Heartbeat` is logged every five minutes only if the bot is connected, its
background jobs are running and on time, and a trial result can be stored. Otherwise the log says
`Liveness signal withheld` and why, and the alarm goes off once the signals stop.

**One bot per account.** The lock is on `~/.crownle.lock` of the account the bot runs as. A bot
under another account, on another computer, or from before this version is not noticed.

## Upgrading

    ops/upgrade.sh GIT_REF

Once the bot is stopped, Ctrl+C is ignored: the script always ends by itself, within a minute or two,
with one version running. If the connection to the server is lost, it goes back to the old version.

It builds the version in its own folder while the bot goes on, stops the bot, makes a backup,
copies the database, migrates the copy, compares every existing row, and starts the new version.
The old version and its database are never changed.

| It ends with | Then |
|---|---|
| status 0 | The new version is running and healthy |
| status 1, `Nothing has changed` | It couldn't be built. The bot was never stopped |
| status 1, `Going back` | It failed before it connected to Discord. The old version is running again |
| status 3 | It connected, but isn't healthy. **Don't start the old version:** the new database may already hold results. Repair forward |
| no answer, for example after a power cut | `current` still points to one whole version with its own database. Run it again |

**Changes to the data.** If the migration changes anything that was there, it stops before that
version is started, and says how many rows per table and where the list is. The list,
`/var/backups/crownle/crownle-<time>.changes`, has one line for each row as it was and as it would
be, with every value. It holds personal data: only `postgres` can read it, and it is deleted after
14 days. Read every line. If each one is meant, run the upgrade again with the 64-character number
it printed as the third argument. The number belongs to exactly those lines. Another player, value,
column, server or migration gives another number, and the upgrade is refused again. Results that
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

   Without an approval it always stops, because every row is given to the home server. Besides
   the `guild_id` columns and the home server's settings, only these lines may be in the list: one
   added co-winner of the Q4 2026 Longest Streak, and a worldwide-results line added to the text of
   saved *solve* and *hardest* awards. Anything else is a reason to stop.
5. Disable the previous service and its backup timer. Enable `crownle.service` and
   `crownle-backup.timer`.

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
Only a superuser can change it, and no setting of a role or a session can hide it from the bot. The bot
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
| While creating, loading, migrating or comparing | A copy marked `unfinished`. Before it is marked, nobody can connect to it | `discard` it |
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

- A quarantined copy: `python -m db.recovery discard NAME`. It refuses everything else, and refuses to
  delete anything at all unless `RDS_DBNAME` and `DATABASE_IDENTITY` name a database that is there and
  open. If the live one is lost, or has been swapped, its copies may be all there is.
- A previous version's database: by hand, and only after looking. List what is in it, check that
  nothing else uses it, get the owner's approval, then `DROP DATABASE`. No script does this.

## Packages

`requirements.txt` has every package at one version with its hashes, made from `requirements.in`.
`testing/check_dependencies.sh` installs it twice from nothing and compares. To update, run the
command in `requirements.in`, read the changes, and let the tests pass.
