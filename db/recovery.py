"""Copies of the database: restoring a backup, and preparing an upgrade.

    python -m db.recovery status
    python -m db.recovery restore DUMP [IDENTITY]     into a new, quarantined database
    python -m db.recovery migrate COPY [HOME_GUILD] [APPROVED]    a restored one of an older version
    python -m db.recovery swap COPY                   put it in the live one's place
    python -m db.recovery undo PREVIOUS               and back again
    python -m db.recovery discard COPY                delete a quarantined copy
    python -m db.recovery upgrade [HOME_GUILD] [APPROVED]    see ops/upgrade.sh
    python -m db.recovery close COPIED                nothing is stored any more in what it copied
    python -m db.recovery is-open                     or stop with an error
    python -m db.recovery reopen                      only through ops/upgrade.sh, which has the lock

Nothing here changes what is in the live database. `close` makes it refuse changes, just before
an upgrade gives it up, and `reopen` undoes that. A restore fills a new one, which carries a
quarantine mark from before its first row, and the bot refuses a marked database. There is
deliberately no command that lifts a quarantine: first the deletions made after the backup
have to be repeated, and the record they would be read from does not exist yet. Until then
`swap` only works on a server that was set up for rehearsals: see `rehearsing`.
"""
import asyncio
import collections
import contextlib
import datetime
import difflib
import hashlib
import json
import os
import pathlib
import secrets
import sys
import tempfile
import typing

import asyncpg

from db import checks
from db.backup import FOLDER, KEEP, STAMP, Failed, connect, describe, in_short, run, sequences, sha256, utcnow
from db.migrate import migrate
from utils.guild_data import GUILD_TABLES

HUB = "template1"       # where to stand while databases are created and renamed
SERVERS_OWN = ("postgres", "template0", "template1")
# What a mark begins with. Only a verified copy can take the live one's place.
VERIFIED, OLDER = "verified against ", "has to be migrated, matches "


def step(name):
    print(f"== {name}", flush=True)


def quoted(name):
    return '"' + name.replace('"', '""') + '"'


@contextlib.asynccontextmanager
async def hub():
    """One recovery at a time."""
    conn = await connect(HUB)
    try:
        if not await conn.fetchval("SELECT pg_try_advisory_lock(hashtext('crownle.recovery'))"):
            raise Failed("another recovery is running")
        yield conn
    finally:
        await conn.close()


class Database(typing.NamedTuple):
    identity: str | None = None
    mark: str | None = None     # why it is not to be used, or None
    made_here: bool = False     # by `copy` below. Only these may be deleted or moved out of the way

    def copy_that(self, begins):
        return self.made_here and self.mark.startswith(begins)


NOTHING = Database()


async def marks(conn):
    """{name: Database} for the whole server.

    Our own mark names the database it was given to, so that no name, no closed door, no mark
    set by hand and none that was taken along from another database passes for it.
    """
    found = {}
    for name, identity, is_open, mark in await conn.fetch("""
            SELECT datname, (SELECT system_identifier FROM pg_control_system()) || '/' || d.oid, datallowconn,
                   (SELECT option_value FROM pg_options_to_table(s.setconfig) WHERE option_name = 'crownle.quarantine')
            FROM pg_database d LEFT JOIN pg_db_role_setting s ON s.setdatabase = d.oid AND s.setrole = 0
            ORDER BY datname"""):
        text = (mark or "").removeprefix(f"copy {identity}: ")
        found[name] = Database(identity, text, True) if text != (mark or "") else \
            Database(identity, mark if mark is not None or is_open else "closed to everyone")
    return found


async def rehearsing(conn):
    """Is this a server for rehearsals? Its setting crownle.rehearsal then names the server itself.

    So a configuration, a command or a role that is taken over from there allows nothing here.
    """
    return await conn.fetchval("SELECT current_setting('crownle.rehearsal', true) = system_identifier::text "
                               "FROM pg_control_system()")


async def mark(conn, name, text):
    """Only for a database that this tool has just created, or that `marks` says it made."""
    identity = (await marks(conn))[name].identity
    await conn.execute(f"ALTER DATABASE {quoted(name)} SET crownle.quarantine = 'copy {identity}: {text}'")


def new_name(kind):
    return f"crownle_{kind}_{utcnow():%Y%m%d_%H%M%S}_{secrets.token_hex(2)}"


def identify(dump, identity, now=None):
    """The manifest of a backup that is complete, recent and of the expected database."""
    dump = pathlib.Path(dump)
    try:
        manifest = json.loads(dump.with_suffix(".json").read_text(encoding="utf-8"))
        size, digest, made = manifest["size"], manifest["sha256"], datetime.datetime.fromisoformat(manifest["created"])
    except (OSError, ValueError, KeyError) as e:
        raise Failed(f"{dump.name} has no usable manifest: {e!r}") from None
    if manifest.get("format") != 1:
        raise Failed("this manifest is from another version of the backup tool")
    if dump.stat().st_size != size or sha256(dump) != digest:
        raise Failed(f"{dump.name} is not the file its manifest describes")
    if not identity or manifest["identity"] != identity:
        raise Failed(f"this is a backup of database {manifest['identity']}, not of {identity}")
    if not datetime.timedelta(0) <= (now or utcnow()) - made <= KEEP:
        raise Failed(f"this backup is from {made:%Y-%m-%d}: only the last {KEEP.days} days may be restored")
    return manifest


async def differences(conn, manifest):
    """Where the connected database is not what the manifest describes."""
    found, here = [], await describe(conn)
    for part in ("database", "roles"):
        was, now = ({k: v for k, v in x[part].items() if k != "name"} for x in (manifest, here))
        found += [f"{part}: {k} is {now.get(k)}, not {was.get(k)}" for k in was | now if was.get(k) != now.get(k)]
    for table in sorted(manifest["tables"] | here["tables"]):
        was, now = manifest["tables"].get(table), here["tables"].get(table)
        if was != now:
            found.append(f"{table}: " + (
                "is not in the backup" if was is None else "is missing" if now is None else
                f"{now['rows']} rows, not {was['rows']}" if was["rows"] != now["rows"] else "other contents"))
    actual, low, high = await sequences(conn), manifest["sequences"]["from"], manifest["sequences"]["to"]
    if set(actual) != set(high) or not all(low.get(n, [0, False]) <= actual[n] <= high[n] for n in high):
        found.append(f"sequences: {actual}, not between {low} and {high}")
    found += [f"schema: {line}" for line in difflib.unified_diff(manifest["schema"], here["schema"], n=0, lineterm="")
              if line[0] in "+-" and line[:3] not in ("+++", "---")]
    return found


async def as_the_bot(conn, role):
    """What the bot would object to, seen with the bot's own rights."""
    async with conn.transaction():
        await conn.execute(f"SET LOCAL ROLE {quoted(role)}")
        return await checks.problems(conn)


def stop_on(found):
    if found:
        more = f"\n  and {len(found) - 20} more" if len(found) > 20 else ""
        raise Failed("the copy is not right:\n  " + "\n  ".join(found[:20]) + more)


@contextlib.asynccontextmanager
async def copy(admin, kind, source, like):
    """A new marked database that is removed again unless the block succeeds.

    That it is ours to remove is certain here, because creating it under a new name worked.
    """
    name = new_name(kind)
    await admin.execute(
        f"CREATE DATABASE {quoted(name)} OWNER {quoted(like['owner'])} TEMPLATE {quoted(source)} "
        f"ENCODING '{like['encoding']}' LC_COLLATE '{like['collate']}' LC_CTYPE '{like['ctype']}' "
        "ALLOW_CONNECTIONS false")      # until it is marked
    try:
        step("mark")
        await mark(admin, name, "unfinished")
        await admin.execute(f"ALTER DATABASE {quoted(name)} ALLOW_CONNECTIONS true")
        yield name
    except BaseException:
        try:
            await admin.execute(f"DROP DATABASE {quoted(name)} WITH (FORCE)")
        except Exception:
            print(f"⚠️ Could not delete the unfinished copy {name}. Nobody can use it.", flush=True)
        raise


async def restore(dump, identity):
    """Load a backup into a database of its own and prove it. Returns the new name.

    One of an older version is proved to be what was backed up, and no more than that: its
    protection is judged after `migrate`, without which it can't take the live one's place.
    """
    step("identify")
    manifest = identify(dump, identity)
    ours, theirs = checks.expected_migrations(), manifest["migrations"]
    older = theirs != ours and theirs == ours[:len(theirs)]
    with tempfile.TemporaryDirectory(dir=pathlib.Path(dump).parent, prefix=".restore-") as work:
        step("read the dump to its end")
        sql = pathlib.Path(work) / "restore.sql"
        run("pg_restore", "-f", sql, dump)
        async with hub() as admin:
            step("create")
            async with copy(admin, "restored", "template0", manifest["database"]) as name:
                step("load")
                # Terse, because the details of an error can quote a player's row.
                run("psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=terse", "--single-transaction",
                    "-d", name, "-f", sql)
                step("verify")
                conn = await connect(name)
                try:
                    stop_on(await differences(conn, manifest))
                    if not older:
                        stop_on(await as_the_bot(conn, manifest["role"]))
                finally:
                    await conn.close()
                step("record")
                # About the backup. What is corrected in the copy later doesn't change it.
                await mark(admin, name, (OLDER if older else VERIFIED)
                           + f"{manifest['sha256'][:16]} of {manifest['created'][:19]}")
    step("done")
    return name


async def migrate_restored(name, home=None, approved=""):
    """Bring a restored copy of an older version up to date, in yet another copy.

    It stays in quarantine. Returns the new name.
    """
    async with hub() as admin:
        old = (await marks(admin)).get(name, NOTHING)
        if not old.copy_that(OLDER):
            raise Failed(f"{name} is not a restored copy of an older version")
        async with migrated(admin, "restored", name, home, approved) as (new, _):
            await mark(admin, new, f"{VERIFIED}{old.mark.removeprefix(OLDER)}, then migrated")
        return new


async def swap(name, live, identity):
    """Give a verified copy the live database's name. The old one keeps its data under another."""
    async with hub() as admin:
        if not await rehearsing(admin):
            raise Failed("a restored database can't go live yet: nothing repeats the deletions made since the backup")
        if live in SERVERS_OWN:
            raise Failed(f"{live} is the server's own database, and may hold more than Crownle")
        known = await marks(admin)
        if name not in known and known.get(live, NOTHING).copy_that(VERIFIED):
            return None                                     # an earlier attempt got through
        if not known.get(name, NOTHING).copy_that(VERIFIED):
            raise Failed(f"{name} is not a verified copy")
        if live in known and known[live] != Database(identity):
            raise Failed(f"{live} is not the database that is in use ({known[live].identity}, {known[live].mark})")
        # Judged as it is now, which corrections may have made different from its backup.
        conn = await connect(name)
        try:
            stop_on(await as_the_bot(conn, await conn.fetchval(
                "SELECT tableowner FROM pg_tables WHERE tablename = 'scores'")))
        finally:
            await conn.close()
        previous = new_name("before") if live in known else None
        step("swap")
        async with admin.transaction():
            if previous:
                await admin.execute(f"ALTER DATABASE {quoted(live)} RENAME TO {quoted(previous)}")
                step("between the two names")
            await admin.execute(f"ALTER DATABASE {quoted(name)} RENAME TO {quoted(live)}")
            step("before the commit")
        step("swapped")
        return previous


async def undo(previous, live, identity):
    """Put the old database back, as long as the restored one was never used."""
    async with hub() as admin:
        known = await marks(admin)
        if known.get(previous) != Database(identity):
            raise Failed(f"{previous} is not the database that was in use")
        if not known.get(live, NOTHING).made_here:
            raise Failed(f"{live} is not a restored copy in quarantine, so it may have been used")
        name = new_name("restored")
        step("put back")
        async with admin.transaction():
            await admin.execute(f"ALTER DATABASE {quoted(live)} RENAME TO {quoted(name)}")
            await admin.execute(f"ALTER DATABASE {quoted(previous)} RENAME TO {quoted(live)}")
            step("before the commit")
        return name


async def discard(name, live, identity):
    """Delete a quarantined copy that was made here, as long as it is certain which database is the live one."""
    async with hub() as admin:
        known = await marks(admin)
        if not live or not identity or known.get(live) != Database(identity):
            raise Failed(f"RDS_DBNAME and DATABASE_IDENTITY have to name the database in use, and {live or 'nothing'} "
                         f"({identity or 'no identity'}) is not one that is there and open. Nothing was deleted")
        if name == live or name in SERVERS_OWN or not known.get(name, NOTHING).made_here:
            raise Failed(f"only a quarantined copy can be deleted here, and nothing shows that {name} is one")
        await admin.execute(f"DROP DATABASE {quoted(name)}")


async def rows(conn):
    """{table: (its columns, [{column: value, as JSON text}])}, without the list of migrations."""
    found = {}
    for (table,) in await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                                     "AND tablename <> 'schema_migrations' ORDER BY 1"):
        columns = [r[0] for r in await conn.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = $1 "
            "ORDER BY column_name COLLATE \"C\"", table)]
        values = ", ".join(f"COALESCE(to_jsonb({quoted(c)})::text, 'null')" for c in columns)
        found[table] = columns, [dict(zip(columns, r[0])) for r in await conn.fetch(
            f"SELECT ARRAY[{values}]::text[] FROM {quoted(table)}")]
    return found


def changes(before, after, moment):
    """Everything a migration did to the data, one line each, in an order that is always the same.

    A row that was changed is there twice, as it was (-) and as it is (+). `moment` is the
    time of the migration, which differs each time and so is written in words. New columns
    and tables without anything in them are left out: nothing was changed by them.
    """
    def text(row, columns):
        return ", ".join(f"{c}={'the time of the migration' if row[c] == moment else row[c]}" for c in columns)

    found = []
    for table in sorted(before | after):
        (had, was), (has, now) = before.get(table, ([], [])), after.get(table, ([], []))
        both = [c for c in had if c in has] or had or has
        gone, new = (collections.Counter(text(r, both) for r in side) for side in (was, now))
        found += [f"{table} - {row}" for row in sorted((gone - new).elements())]
        found += [f"{table} + {row}" for row in sorted((new - gone).elements())]
        if not (had and has):
            continue                                        # the whole table came or went
        for sign, columns, side in (("-", had, was), ("+", has, now)):
            for column in (c for c in columns if c not in both):
                values = {text(r, [column]) for r in side}
                if len(values) > 1:
                    found += sorted(f"{table} column {sign} {text(r, [column])} where {text(r, both)}" for r in side)
                elif values - {f"{column}=null"}:
                    found.append(f"{table} column {sign} {values.pop()} in every row")
    return found


def moved(before, after):
    """The same for the counters that number new rows. One that is set back breaks the next result.

    What comes next depends on both values: 6 after a 5 that is_called, otherwise 5 itself. A
    new counter that is still at its beginning is left out, like a new table without rows.
    """
    def text(state):
        return f"last_value={state[0]}, is_called={str(state[1]).lower()}"

    found = []
    for name in sorted(before | after):
        was, now = before.get(name), after.get(name)
        if now is None:
            found.append(f"sequence {name} removed, was {text(was)}")
        elif was is None and now != [1, False]:
            found.append(f"sequence {name} added with {text(now)}")
        elif was is not None and was != now:
            found.append(f"sequence {name} from {text(was)} to {text(now)}")
    return found


def in_numbers(found):
    """The same for the log, which others can read: no names, numbers of players or values."""
    count = collections.Counter(tuple(line.split(" ", 2)[:2]) for line in found)
    return "; ".join(f"{table} -{count[table, '-']} +{count[table, '+']}" if sign in "+-" else f"{table} {sign}"
                     for table, sign in sorted(count) if sign != "+" or not count[table, "-"])


async def migrate_as_approved(conn, role, home, approved):
    """Migrate the connected copy, and accept no change to its data but exactly the approved one."""
    before, counters = await rows(conn), await sequences(conn)
    step("migrate")
    await conn.execute(f"SET ROLE {quoted(role)}")
    applied = await migrate(conn, home)
    await conn.execute("RESET ROLE")
    step("compare")
    found = changes(before, await rows(conn), await conn.fetchval(
        "SELECT to_jsonb(MAX(applied_at))::text FROM schema_migrations WHERE name = ANY($1)", applied))
    found += moved(counters, await sequences(conn))
    summary = in_numbers(found) or "nothing"
    found = [f"migration {name}" for name in applied] + found if found else []
    number = hashlib.sha256("\n".join(found).encode()).hexdigest() if found else ""
    if number != (approved or ""):
        if not found:
            raise Failed("a change of the data was expected that is not approved for this: it changes nothing")
        path = pathlib.Path(os.environ.get("CROWNLE_BACKUPS", FOLDER)) / f"crownle-{utcnow():{STAMP}}.changes"
        with open(os.open(path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), "w", encoding="utf-8") as f:
            f.write("\n".join(found) + "\n")
        raise Failed(f"this changes data that was there, and that is not approved: {summary}. Every line of it is in "
                     f"{path}, which holds personal data. Only if each one is meant, approve it with {number}")
    stop_on(await as_the_bot(conn, role))


async def state(conn):
    """The same as a manifest, for a database that nobody is changing."""
    return {**await describe(conn), "sequences": dict.fromkeys(("from", "to"), await sequences(conn))}


def fingerprint(was):
    return hashlib.sha256(json.dumps(was, sort_keys=True).encode()).hexdigest()


@contextlib.asynccontextmanager
async def migrated(admin, kind, source, home, approved):
    """A marked and migrated copy of a database that nobody is connected to. That one is only read."""
    conn = await connect(source)
    try:
        if foreign := await checks.unexpected_objects(conn):
            raise Failed(f"{source} holds more than Crownle: " + "; ".join(foreign))
        was = await state(conn)
    finally:
        await conn.close()
    step("copy")
    async with copy(admin, kind, source, was["database"]) as name:
        conn = await connect(name)
        try:
            stop_on(await differences(conn, was))
            await migrate_as_approved(conn, was["role"], home, approved)
        finally:
            await conn.close()
        yield name, fingerprint(was)


async def upgrade(live, identity, home=None, approved=""):
    """Migrate a copy of the live database. Returns its name and identity; the live one is only read."""
    async with hub() as admin:
        conn = await connect(live)
        try:
            await checks.guard(conn, identity)              # a quarantined one can't get out this way
        finally:
            await conn.close()
        async with migrated(admin, "live", live, home, approved) as (name, copied):
            step("open")
            print(f"COPIED={copied}", flush=True)
            await admin.execute(f"ALTER DATABASE {quoted(name)} RESET crownle.quarantine")
            return name, (await marks(admin))[name].identity


TABLES = [*GUILD_TABLES, *checks.SHARED_TABLES]
REFUSES = " BEGIN RAISE EXCEPTION 'an upgrade has replaced this database: it stores nothing any more'; END "


async def close(live, identity, copied):
    """Let nothing be stored in the live database any more, if it is still what was copied.

    Whether the bot was started again meanwhile doesn't matter: what it stored would be here. It
    is compared and closed in one transaction, so a write is either before it, and noticed, or
    after it, and refused. That includes one that waits for the lock, and it holds whatever
    becomes of this program. Reading goes on: other programs may use the same database.
    """
    conn = await connect(live)
    try:
        await checks.guard(conn, identity)
        async with conn.transaction():
            await conn.execute("SET LOCAL lock_timeout = '5s'")
            await conn.execute("SET LOCAL synchronous_commit = on")         # closed also after a power cut
            tables = [r[0] for r in await conn.fetch(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename = ANY($1)", TABLES)]
            step("lock")
            await conn.execute(f"LOCK TABLE {', '.join(tables)} IN SHARE ROW EXCLUSIVE MODE")
            if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database() "
                                   "AND backend_type = 'client backend' AND pid <> pg_backend_pid())"):
                raise Failed(f"somebody is connected to {live}")
            if fingerprint(await state(conn)) != copied:
                raise Failed(f"{live} has changed since it was copied")
            step("close")
            await conn.execute(f"CREATE FUNCTION public.crownle_closed() RETURNS trigger LANGUAGE plpgsql AS $${REFUSES}$$")
            for table in tables:
                await conn.execute(f"CREATE TRIGGER crownle_closed BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE "
                                   f"ON public.{table} EXECUTE FUNCTION public.crownle_closed()")
            step("before the commit")
        step("closed")
    finally:
        await conn.close()


async def is_open(live, identity):
    """Stop if the database was closed."""
    conn = await connect(live)
    try:
        await checks.guard(conn, identity)
        if await conn.fetchval("SELECT to_regprocedure('public.crownle_closed()') IS NOT NULL"):
            raise Failed(f"{live} is closed: another database has taken its place")
    finally:
        await conn.close()


async def reopen(live, identity):
    """Undo `close`, and nothing else. Does nothing to a database that is open."""
    conn = await connect(live)
    try:
        await checks.guard(conn, identity)
        async with conn.transaction():
            await conn.execute("SET LOCAL lock_timeout = '10s'")
            ours = await conn.fetchrow("SELECT oid, prosrc FROM pg_proc WHERE oid = to_regprocedure('public.crownle_closed()')")
            if not ours:
                return
            if ours["prosrc"] != REFUSES:
                raise Failed(f"crownle_closed() in {live} is not what `close` makes, so it isn't ours to remove")
            used = await conn.fetch("SELECT relname, relnamespace = 'public'::regnamespace AND relname = ANY($2) "
                                    "AND tgname = 'crownle_closed' AND tgtype = 62 AS ours "       # as `close` makes them
                                    "FROM pg_trigger JOIN pg_class c ON c.oid = tgrelid WHERE tgfoid = $1", ours["oid"], TABLES)
            if not all(r["ours"] for r in used):
                raise Failed(f"something else in {live} uses crownle_closed(), so it isn't ours alone to remove")
            for r in used:
                await conn.execute(f"DROP TRIGGER crownle_closed ON public.{r['relname']}")
            await conn.execute("DROP FUNCTION public.crownle_closed()")     # fails if anything but a trigger uses it
    finally:
        await conn.close()


async def main(command="status", *args):
    live, identity = os.environ.get("RDS_DBNAME"), os.environ.get("DATABASE_IDENTITY")
    if command == "status":
        async with hub() as admin:
            for name, (number, text, ours) in (await marks(admin)).items():
                print(f"{name:45} {number:30} {'quarantined: ' if ours else 'not a copy of ours: ' if text else ''}{text or ''}"
                      + ("  <- in use" if (name, number) == (live, identity) else ""))
    elif command == "restore":
        name = await restore(args[0], args[1] if len(args) > 1 else identity)
        print(f"{name} holds what was backed up, and is in quarantine.")
    elif command == "migrate":
        print(f"{await migrate_restored(*args)} is up to date and verified, and in quarantine.")
    elif command == "swap":
        previous = await swap(args[0], live, identity)
        print(f"Swapped. {f'The previous database is {previous}.' if previous else 'There was no other one to keep.'}")
    elif command == "undo":
        print(f"{live} is back. The restored copy is {await undo(args[0], live, identity)}.")
    elif command == "discard":
        await discard(args[0], live, identity)
    elif command == "upgrade":
        name, number = await upgrade(live, identity, *args)
        print(f"RDS_DBNAME={name}\nDATABASE_IDENTITY={number}")
    elif command == "close":
        await close(live, identity, *args)
    elif command == "is-open":
        await is_open(live, identity)
    elif command == "reopen":
        if os.environ.get("CROWNLE_UPGRADE") != "locked":
            raise Failed("use `ops/upgrade.sh --reopen`: it makes sure that no upgrade is running")
        await reopen(live, identity)
    else:
        raise Failed(f"there is no command {command}")


if __name__ == "__main__":
    try:
        asyncio.run(main(*sys.argv[1:]))
    except (Failed, checks.Unsafe, asyncpg.PostgresError, OSError, IndexError) as e:
        sys.exit(f"❌ Stopped: {type(e).__name__}: {in_short(e)}")
