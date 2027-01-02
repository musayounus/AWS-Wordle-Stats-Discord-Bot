"""Self-check: a backup proves what is in it, and no restore can harm the live database.

Run: testing/run.sh -- python test_recovery.py

Uses the real pg_dump, pg_restore, psql and PostgreSQL 17, and the real tools.
"""
import asyncio
import contextlib
import datetime
import io
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

import asyncpg

from db import backup, checks, recovery
from db.backup import Failed
from db.migrate import migrate
from test_migrations import FILES, HOME, NAMES, OTHER, ROWS, contents, legacy, migrate_from, structure
from testing.database import Databases

DAY = datetime.timedelta(days=1)


class Place(Databases):
    """A server with one live database that has rows in every table, and a folder for backups."""

    async def __aenter__(self):
        await super().__aenter__()
        u = urlsplit(self.admin_dsn)
        os.environ.update(PGHOST=u.hostname, PGUSER=u.username, PGPASSWORD=u.password)
        self.folder = pathlib.Path(tempfile.mkdtemp())
        self.lists = pathlib.Path(tempfile.mkdtemp())       # of what an upgrade would change
        os.environ["CROWNLE_BACKUPS"] = str(self.lists)
        conn = await legacy(self)
        self.live = self.made[0]
        await conn.execute("INSERT INTO scores (user_id, username, wordle_number, date, attempts) "
                           "SELECT 9, md5(n::text), n, DATE '2021-06-19' + n, 4 FROM generate_series(1, 1700) n")
        await migrate(conn, HOME)
        await conn.execute("SELECT set_config('app.guild_id', $1, false)", str(HOME))
        await conn.execute("INSERT INTO opt_outs (user_id) VALUES (4)")
        self.identity = await conn.fetchval(checks.IDENTITY)
        await conn.close()
        self.before = await self.everything(self.live)
        return self

    async def __aexit__(self, *exc):
        shutil.rmtree(self.folder)
        shutil.rmtree(self.lists)
        # The server was empty when this started, so every copy on it was made by the tools here.
        for name in await self.copies():
            await self.admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
        await super().__aexit__(*exc)

    async def copies(self):
        return [n for n in await recovery.marks(self.admin)
                if n not in (*self.made, *recovery.SERVERS_OWN)]

    async def everything(self, name):
        """Each row of each table, the sequences and the schema. Independent of db/backup.py."""
        c = await asyncpg.connect(self.dsn(name, admin=True))
        try:
            tables = [r[0] for r in await c.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")]
            return ({t: sorted(r[0] for r in await c.fetch(f'SELECT t::text FROM "{t}" t')) for t in sorted(tables)},
                    sorted(map(str, await c.fetch("SELECT sequencename::text, last_value FROM pg_sequences"))),
                    await structure(c))
        finally:
            await c.close()

    async def back_up(self, name=None, identity=None):
        # A second apart, because the time is the file's name.
        while True:
            try:
                return await backup.back_up(self.folder, name or self.live, identity or self.identity)
            except FileExistsError:
                await asyncio.sleep(0.2)

    async def usable(self, name=None):
        """What the bot finds when it connects: "open", or why not."""
        conn = await asyncpg.connect(self.dsn(name or self.live))
        try:
            await checks.guard(conn, self.identity)
            return "open"
        except checks.Quarantined:
            return "quarantined"
        except checks.Unsafe:
            return "another database"
        finally:
            await conn.close()

    async def untouched(self):
        assert await self.usable() == "open" and await self.everything(self.live) == self.before


@contextlib.contextmanager
def quiet():
    with contextlib.redirect_stdout(io.StringIO()) as out:
        yield out


@contextlib.contextmanager
def swapped(owner, **names):
    real = {n: getattr(owner, n) for n in names}
    try:
        for n, value in names.items():
            setattr(owner, n, value)
        yield
    finally:
        for n, value in real.items():
            setattr(owner, n, value)


async def refusal(attempt):
    """The message a step stopped with."""
    try:
        with quiet():
            result = await attempt
    except (Failed, checks.Unsafe, asyncpg.PostgresError, OSError) as e:
        return f"{type(e).__name__}: {e}"
    raise AssertionError(f"this went through: {result}")


def claim(dump, **changes):
    """Make the manifest fit a changed file, so that the later checks have to notice."""
    listing = dump.with_suffix(".json")
    manifest = json.loads(listing.read_text(encoding="utf-8"))
    manifest |= {"size": dump.stat().st_size, "sha256": backup.sha256(dump)} | changes
    listing.write_text(json.dumps(manifest), encoding="utf-8")


# ── a good backup ─────────────────────────────────────────────────────────────

async def check_a_complete_backup_brings_back_everything(p):
    dump = await p.back_up()
    manifest = json.loads(dump.with_suffix(".json").read_text(encoding="utf-8"))
    rows, sequences, _ = p.before
    assert {t.removeprefix("public."): v["rows"] for t, v in manifest["tables"].items()} == {
        t: len(r) for t, r in rows.items()} and all(rows[t] for t in (*ROWS, "opt_outs", "guild_settings"))
    assert (manifest["identity"], manifest["role"], len(manifest["migrations"]), manifest["foreign"]) == (
        p.identity, p.role, 7, [])
    with quiet():
        name = await recovery.restore(dump, p.identity)
    assert await p.everything(name) == p.before, "every row, sequence, constraint, index and policy"
    assert await p.usable(name) == "quarantined"
    await p.untouched()
    assert [f.name for f in sorted(p.folder.iterdir())] == [dump.with_suffix(".json").name, dump.name] \
        or len(list(p.folder.iterdir())) == 2, "no unpacked rows are left behind"


async def check_rows_stored_during_a_backup(p):
    """The dump and the manifest have to agree on a moment, while the bot goes on."""
    bot, real, added = await asyncpg.connect(p.dsn(p.live)), backup.run, []
    await bot.execute("SELECT set_config('app.guild_id', $1, false)", str(HOME))
    loop = asyncio.get_running_loop()

    def busy(*command):
        if command[0] == "pg_dump" and "-Fc" in command:
            added.append(1)
            subprocess.run(["psql", "-Xqc", "INSERT INTO scores (guild_id, user_id, username, wordle_number, date, "
                            f"attempts) VALUES ({HOME}, 5, 'Late', 3000, '2027-01-01', 2)", p.live], check=True)
        return real(*command)

    with swapped(backup, run=busy):
        dump = await p.back_up()
    assert added and await bot.fetchval("SELECT COUNT(*) FROM scores") == len(p.before[0]["scores"]) + 1
    await bot.close()
    with quiet():
        name = await recovery.restore(dump, p.identity)
    assert (await p.everything(name))[0] == p.before[0], "the moment the backup began"
    assert loop.is_running()


async def check_a_backup_never_waits_without_a_limit(p):
    """Somebody's ALTER TABLE waits for the backup, and the second pg_dump for that one."""
    real, altering = backup.run, []

    def run(*command):
        if "-Fc" in command:
            altering.append(subprocess.Popen(["psql", "-X", "-q", "-d", p.live, "-c", "SET lock_timeout = '20s'",
                                              "-c", "ALTER TABLE scores ALTER username SET DEFAULT 'x'"]))
            ask = "SELECT COUNT(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
            while real("psql", "-XAtd", "template1", "-c", ask).strip() == "0":
                pass
        return real(*command)

    with swapped(backup, run=run):
        assert "pg_dump failed" in await refusal(p.back_up())
    assert altering[0].wait(30) == 0 and list(p.folder.iterdir()) == []
    # Nor behind somebody who has the table for a long time.
    other = await asyncpg.connect(p.dsn(p.live))
    await other.execute("BEGIN; LOCK TABLE scores IN ACCESS EXCLUSIVE MODE")
    assert "lock timeout" in await refusal(p.back_up()) and list(p.folder.iterdir()) == []
    await other.close()
    assert await p.back_up()


async def check_who_may_be_backed_up(p):
    assert "but this database is" in await refusal(p.back_up(identity="1/2"))
    assert "but this database is" in await refusal(backup.back_up(p.folder, p.live, None))
    await p.create()
    assert "but this database is" in await refusal(p.back_up(p.made[1])), "the bot's own, or none"
    with quiet():
        copy = await recovery.restore(await p.back_up(), p.identity)
    assert "in quarantine" in await refusal(p.back_up(copy))
    files = len(list(p.folder.iterdir()))
    with swapped(os, environ={**os.environ, "PGUSER": p.role, "PGPASSWORD": "selftest"}):
        assert "superuser" in await refusal(p.back_up())
    assert len(list(p.folder.iterdir())) <= files + 1


async def check_others_in_the_same_database_are_reported_and_never_copied(p):
    c = await asyncpg.connect(p.dsn(p.live, admin=True))
    await c.execute("CREATE SCHEMA billing; CREATE TABLE billing.invoices (id INT); "
                    "CREATE VIEW all_scores AS SELECT * FROM scores")
    await c.close()
    dump = await p.back_up()
    foreign = json.loads(dump.with_suffix(".json").read_text(encoding="utf-8"))["foreign"]
    assert foreign == ["billing.invoices is not one of Crownle's tables",
                       "public.all_scores is not one of Crownle's tables"]
    assert "holds more than Crownle" in await refusal(recovery.upgrade(p.live, p.identity))
    assert "all_scores" in await refusal(recovery.restore(dump, p.identity)), "a view can reach around the policies"


# ── damaged, incomplete or wrong backups ──────────────────────────────────────

async def check_a_file_that_is_not_the_backup_is_refused_at_once(p):
    dump = await p.back_up()
    data, listing = dump.read_bytes(), dump.with_suffix(".json")
    text = listing.read_text(encoding="utf-8")
    flipped = bytearray(data)
    flipped[len(data) // 2] ^= 1
    for damage in (b"", *(data[:len(data) * n // 100] for n in (1, 10, 20, 50, 90)), data[:-1], data + b"\0", flipped):
        dump.write_bytes(damage)
        assert "is not the file" in await refusal(recovery.restore(dump, p.identity)), len(damage)
    dump.write_bytes(data)
    assert "a backup of database" in await refusal(recovery.restore(dump, "1/2"))
    assert "a backup of database" in await refusal(recovery.restore(dump, None))
    for now, fine in ((0 * DAY, True), (14 * DAY - DAY / 24, True), (15 * DAY, False), (-DAY, False)):
        try:
            recovery.identify(dump, p.identity, backup.utcnow() + now)
            assert fine, now
        except Failed as e:
            assert not fine and "last 14 days" in str(e), now
    other = json.loads(text) | {"sha256": "0" * 64}
    for wrong, why in (("", "no usable manifest"), ("{}", "no usable manifest"), (json.dumps(other), "is not the file"),
                       (json.dumps(json.loads(text) | {"format": 2}), "another version")):
        listing.write_text(wrong, encoding="utf-8")
        assert why in await refusal(recovery.restore(dump, p.identity)), wrong[:20]
    listing.unlink()
    assert "no usable manifest" in await refusal(recovery.restore(dump, p.identity))
    assert await p.copies() == []
    await p.untouched()


async def check_a_cut_dump_never_passes(p):
    """With a manifest that fits the damaged file, so that only loading and comparing can tell."""
    dump = await p.back_up()
    data = dump.read_bytes()
    for percent in (0, 5, 10, 20, 35, 50, 65, 80, 95):
        dump.write_bytes(data[:len(data) * percent // 100])
        claim(dump)
        why = await refusal(recovery.restore(dump, p.identity))
        assert "pg_restore failed" in why or "the copy is not right" in why, (percent, why)
    dump.write_bytes(data)
    claim(dump)
    # The reader stops between two complete statements and reports success all the same.
    real = recovery.run
    for stop in ("COPY public.scores ", "COPY public.summary_log ", "ALTER TABLE ONLY public.scores\n", "CREATE POLICY"):
        def short(*command):
            out = real(*command)
            if command[0] == "pg_restore":
                sql = pathlib.Path(command[2])
                whole = sql.read_text(encoding="utf-8")
                assert stop in whole, stop
                sql.write_text(whole[:whole.index(stop)], encoding="utf-8")
            return out
        with swapped(recovery, run=short):
            assert "the copy is not right" in await refusal(recovery.restore(dump, p.identity)), stop
    assert await p.copies() == []
    await p.untouched()


async def check_a_dump_that_leaves_something_out(p):
    dump = await p.back_up()
    c = await asyncpg.connect(p.dsn(p.live, admin=True))
    await c.execute("GRANT SELECT ON fails TO pg_read_all_stats")
    await c.close()
    dump = await p.back_up()
    for option, missing in (("--exclude-table-data=fails", "fails: 0 rows, not 1"), ("--exclude-table=fails", "fails: is missing"),
                            ("--no-acl", "schema: -GRANT"), ("--data-only", "psql failed"), ("--schema-only", "scores: 0 rows")):
        backup.run("pg_dump", "-Fc", option, "-f", dump, p.live)
        claim(dump)
        assert missing in await refusal(recovery.restore(dump, p.identity)), option
    # What is set on the database itself is not part of a dump, so it must at least not go unnoticed.
    await p.admin.execute(f"ALTER DATABASE {p.live} SET work_mem = '5MB'")
    assert "database: settings is" in await refusal(recovery.restore(await p.back_up(), p.identity))
    await p.admin.execute(f"ALTER DATABASE {p.live} RESET work_mem")
    # A complete dump, but one value differs from what the manifest saw.
    c = await asyncpg.connect(p.dsn(p.live, admin=True))
    await c.execute("UPDATE scores SET attempts = 1 WHERE wordle_number = 1700")
    backup.run("pg_dump", "-Fc", "-f", dump, p.live)
    claim(dump)
    assert "scores: other contents" in await refusal(recovery.restore(dump, p.identity))
    await c.execute("UPDATE scores SET attempts = 4 WHERE wordle_number = 1700")
    await c.execute("SELECT nextval('scores_id_seq')")
    backup.run("pg_dump", "-Fc", "-f", dump, p.live)
    claim(dump)
    assert "sequences: " in await refusal(recovery.restore(dump, p.identity))
    await c.close()
    assert await p.copies() == []


async def check_a_database_that_was_already_wrong(p):
    """A faithful copy of a database without protection must not pass either."""
    c = await asyncpg.connect(p.dsn(p.live, admin=True))
    await c.execute("ALTER TABLE fails NO FORCE ROW LEVEL SECURITY")
    await c.close()
    dump = await p.back_up()
    assert "row security is not forced on fails" in await refusal(recovery.restore(dump, p.identity))


# ── accidents ─────────────────────────────────────────────────────────────────

async def check_a_lost_connection_or_full_disk(p):
    dump, real = await p.back_up(), recovery.run

    def cut_off(*command):
        if command[0] != "psql":
            return real(*command)
        # Loading goes on until somebody ends the session, as a restarting server would.
        sql = pathlib.Path(command[-1])
        sql.write_text(sql.read_text(encoding="utf-8") + "\nSELECT pg_terminate_backend(pg_backend_pid());\n",
                       encoding="utf-8")
        return real(*command)

    with swapped(recovery, run=cut_off):
        assert "psql failed" in await refusal(recovery.restore(dump, p.identity))
    assert await p.copies() == []

    # No room to write the dump, nor to unpack it. /small holds one megabyte.
    small = pathlib.Path("/small")
    filler, size = small / "filler", 1 << 20
    with contextlib.suppress(OSError), open(filler, "wb", buffering=0) as f:
        for _ in range(size // 4096):
            f.write(b"\0" * 4096)
    with open(filler, "r+b") as f:
        f.truncate(filler.stat().st_size - 8192)
    why = await refusal(backup.back_up(small, p.live, p.identity))
    assert "No space left" in why or "pg_dump failed" in why, why
    assert [f.name for f in small.iterdir()] == ["filler"], "no half a backup"
    with open(filler, "r+b") as f:
        f.truncate(filler.stat().st_size - dump.stat().st_size - 90_000)
    for file in (dump, dump.with_suffix(".json")):
        shutil.copy(file, small)
    why = await refusal(recovery.restore(small / dump.name, p.identity))
    assert "No space left" in why or "pg_restore failed" in why, why
    for f in small.iterdir():
        f.unlink()
    assert await p.copies() == []

    # No room in the server: the copy is moved to a small disk before it is filled.
    await p.admin.execute("CREATE TABLESPACE small LOCATION '/small'")
    filling = await p.create()
    c = await asyncpg.connect(filling.replace(f"{p.role}:selftest", "postgres:" + os.environ["PGPASSWORD"]))
    hub = await recovery.connect(recovery.HUB)

    def full(*command):
        if command[0] == "psql":
            name = command[command.index("-d") + 1]
            subprocess.run(["psql", "-Xqc", f"ALTER DATABASE {name} SET TABLESPACE small", "postgres"], check=True)
            subprocess.run(["psql", "-Xqc", "CREATE TABLE filler (x TEXT) TABLESPACE small", p.made[-1]], check=True)
            while subprocess.run(["psql", "-Xqc", "INSERT INTO filler SELECT repeat(md5(n::text), 30) "
                                  "FROM generate_series(1, 400) n", p.made[-1]], capture_output=True).returncode == 0:
                pass
        return real(*command)

    with swapped(recovery, run=full):
        why = await refusal(recovery.restore(dump, p.identity))
    assert "No space left on device" in why, why
    await c.close()
    await hub.close()
    assert await p.copies() == []
    await p.untouched()
    with quiet():
        assert await recovery.restore(dump, p.identity), "and the same backup still works"
    await p.admin.execute(f"DROP DATABASE {p.made.pop()} WITH (FORCE)")
    await p.admin.execute("DROP TABLESPACE small")


KILLED = """
import asyncio, os, signal, sys
from db import recovery
say, target = recovery.step, sys.argv.pop(1)
def step(name):
    say(name)
    if name == target:
        os.kill(os.getpid(), signal.SIGKILL)
recovery.step = step
if target == "while loading":
    import subprocess
    run = recovery.run
    def half(*command):
        if command[0] == "psql":
            subprocess.Popen(command)
            os.kill(os.getpid(), signal.SIGKILL)
        return run(*command)
    recovery.run = half
asyncio.run(recovery.main(*sys.argv[1:]))
"""


async def killed_at(p, target, *command, live=None, identity=None):
    """Run the tool itself and kill it, without a chance to clean up, at one of its steps."""
    env = {**os.environ, "RDS_DBNAME": live or p.live, "DATABASE_IDENTITY": identity or p.identity, "CROWNLE_UPGRADE": "locked"}
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", KILLED, target, *map(str, command), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out = (await process.communicate())[0].decode()
    assert process.returncode == (-signal.SIGKILL if target else 0), (target, out)
    return out


async def check_being_killed_at_any_step_of_a_restore(p):
    dump = await p.back_up()
    steps = [s.removeprefix("== ") for s in (await killed_at(p, "", "restore", dump)).splitlines() if s.startswith("== ")]
    assert steps == ["identify", "read the dump to its end", "create", "mark", "load", "verify", "record", "done"]
    good = await p.copies()
    for target in (*steps, "while loading"):
        await killed_at(p, target, "restore", dump)
        await p.untouched()
        left = [n for n in await p.copies() if n not in good]
        marks = {n: (await recovery.marks(p.admin))[n][1] for n in left}
        if target in steps[:3]:
            assert not left, target
        elif target == "mark":
            # Created, and not marked yet: nobody can connect to it at all.
            assert list(marks.values()) == ["closed to everyone"]
            for admin in (False, True):
                assert "not currently accepting" in await refusal(asyncpg.connect(p.dsn(left[0], admin)))
            # Nor does anything show who made it, so deleting it is for a person who has looked.
            assert "nothing shows that" in await refusal(recovery.discard(left[0], p.live, p.identity))
        else:
            assert len(left) == 1 and marks[left[0]].startswith("verified" if target == "done" else "unfinished"), target
            assert await p.usable(left[0]) == "quarantined"
        if target != "done":
            for name in left:
                assert "not a verified copy" in await refusal(recovery.swap(name, p.live, p.identity)), target
        good += left
    await killed_at(p, "", "restore", dump)
    assert len(await p.copies()) == len(good) + 1, "and the next attempt works"


async def check_being_killed_at_any_step_of_the_swap(p):
    dump = await p.back_up()
    for target in ("swap", "between the two names", "before the commit", "swapped"):
        with quiet():
            name = await recovery.restore(dump, p.identity)
        await killed_at(p, target, "swap", name)
        if target != "swapped":
            await p.untouched()
            assert (await recovery.marks(p.admin))[name][1].startswith("verified"), target
            with quiet():
                previous = await recovery.swap(name, p.live, p.identity)
        else:
            previous = next(n for n in await p.copies() if "_before_" in n)
            with quiet():
                assert await recovery.swap(name, p.live, p.identity) is None, "again is not another swap"
        # Whatever starts now, by itself or not, finds the mark.
        assert await p.usable() == "quarantined" and await p.everything(p.live) == p.before, target
        # Putting the old one back can be interrupted as well.
        for moment in ("put back", "before the commit"):
            await killed_at(p, moment, "undo", previous)
            assert await p.usable() == "quarantined" and await p.usable(previous) == "open", moment
        with quiet():
            assert await recovery.undo(previous, p.live, p.identity)
        await p.untouched()


# ── backups of an older version ───────────────────────────────────────────────

async def check_the_single_server_backup_outlives_its_database(p):
    """Made before the first upgrade, by the same tool, and needed after the original is gone."""
    from test_startup import start, stop
    conn = await legacy(p)
    lost, identity, rows = p.made[-1], await conn.fetchval(checks.IDENTITY), await contents(conn)
    await conn.close()
    before, dump = await p.everything(lost), await p.back_up(lost, identity)
    await p.admin.execute(f"DROP DATABASE {p.made.pop()} WITH (FORCE)")

    assert "holds what was backed up" in await killed_at(p, "", "restore", dump, identity)
    [old] = await p.copies()
    assert await p.everything(old) == before and await p.usable(old) == "quarantined"
    assert "not a verified copy" in await refusal(recovery.swap(old, lost, identity)), "not as it is"
    # The bot's own checks are as strict as ever: with the mark, and even without it.
    number = (await recovery.marks(p.admin))[old][0]
    error, said = await start(p.dsn(old), number)
    assert error is None and "No database and no features" in said and app().bot.pg_pool is None
    bot = await asyncpg.connect(p.dsn(old))
    assert {f"migration {n} is missing" for n in NAMES} <= set(await checks.problems(bot))
    # The single-server bot itself could go on with it: this is the way it stores a result.
    attempt = bot.transaction()
    await attempt.start()
    await bot.execute("INSERT INTO scores (user_id, username, wordle_number, date, attempts) VALUES (1, 'Sam', 1800, "
                      "'2026-05-24', 2) ON CONFLICT (user_id, wordle_number) DO UPDATE SET attempts = 2")
    await attempt.rollback()
    await bot.close()
    before = await p.everything(old)        # that used up a number of a sequence, which doesn't roll back

    assert "no home guild" in await refusal(recovery.migrate_restored(old))
    lines, approval = await listed(p, recovery.migrate_restored(old, str(HOME)))
    assert all(line.startswith("migration ") or "guild_id=999" in line for line in lines), lines
    assert await p.copies() == [old] and await p.everything(old) == before, "nothing is left of a refusal"
    assert "is up to date and verified" in await killed_at(p, "", "migrate", old, HOME, approval)
    [new] = set(await p.copies()) - {old}
    assert await p.everything(old) == before and await p.usable(new) == "quarantined"
    bot = await asyncpg.connect(p.dsn(new))
    assert await checks.problems(bot) == [] and await contents(bot, HOME) == rows
    assert not any((await contents(bot, OTHER)).values())
    await bot.close()
    for wrong in (new, p.live, "nothing"):
        assert "not a restored copy of an older version" in await refusal(recovery.migrate_restored(wrong, str(HOME)))
    assert "There was no other one" in await killed_at(p, "", "swap", new, live=lost, identity=identity)
    error, said = await start(p.dsn(lost), identity)
    assert error is None and "No database and no features" in said, "and there it waits"
    await stop()
    await p.untouched()


def app():
    import bot
    return bot


async def check_being_killed_while_migrating_a_restored_copy(p):
    conn = await legacy(p)
    source, identity = p.made[-1], await conn.fetchval(checks.IDENTITY)
    await conn.close()
    before, dump = await p.everything(source), await p.back_up(source, identity)
    with quiet():
        old = await recovery.restore(dump, identity)
    _, approval = await listed(p, recovery.migrate_restored(old, str(HOME)))
    for target in ("copy", "mark", "migrate", "compare"):
        known = await p.copies()
        await killed_at(p, target, "migrate", old, HOME, approval)
        for left in set(await p.copies()) - set(known):
            there = (await recovery.marks(p.admin))[left]
            assert there.copy_that("unfinished") or (target, there.mark) == ("mark", "closed to everyone"), (target, there)
            assert "not a verified copy" in await refusal(recovery.swap(left, source, identity)), target
        assert await p.everything(old) == before, target
    with quiet():
        assert await recovery.migrate_restored(old, str(HOME), approval), "and the next attempt works"


async def check_which_older_backups_can_be_brought_up_to_date(p):
    async def backed_up(stop, *damage):
        conn = await legacy(p)
        with tempfile.TemporaryDirectory() as folder:
            for f in FILES[:stop]:
                shutil.copy(f, folder)
            await migrate_from(pathlib.Path(folder), conn, HOME)
        for sql in damage:
            await conn.execute(sql)
        identity = await conn.fetchval(checks.IDENTITY)
        await conn.close()
        return await p.back_up(p.made[-1], identity), identity

    for stop in (1, 3, len(FILES) - 1):
        with quiet():
            old = await recovery.restore(*await backed_up(stop))
        home = str(HOME) if stop == 1 else None
        # Each of them is missing 006, which gives every server a language.
        _, approval = await listed(p, recovery.migrate_restored(old, home))
        with quiet():
            new = await recovery.migrate_restored(old, home, approval)
        conn = await asyncpg.connect(p.dsn(new))
        assert await checks.problems(conn) == [], stop
        await conn.close()
    # Migrating repairs nothing: what was unprotected before is found afterwards.
    with quiet():
        old = await recovery.restore(*await backed_up(5, "ALTER TABLE fails NO FORCE ROW LEVEL SECURITY"))
    _, approval = await listed(p, recovery.migrate_restored(old))
    assert "row security is not forced on fails" in await refusal(recovery.migrate_restored(old, None, approval))
    # Older means that only the last ones are missing. Anything else is not a version of ours.
    for damage, why in (("DELETE FROM schema_migrations WHERE name LIKE '003%'", "migration 003_shared_awards.sql is missing"),
                        ("INSERT INTO schema_migrations (name) VALUES ('009_later.sql')", "009_later.sql is unknown")):
        assert why in await refusal(recovery.restore(*await backed_up(len(FILES), damage))), damage


# ── swapping ──────────────────────────────────────────────────────────────────

async def check_what_a_swap_refuses(p):
    with quiet():
        name = await recovery.restore(await p.back_up(), p.identity)
    for database in (p.live, name):
        bot = await asyncpg.connect(p.dsn(database))
        assert "being accessed by other users" in await refusal(recovery.swap(name, p.live, p.identity)), database
        await p.untouched() if database != p.live else None
        await bot.close()
    await p.create()
    for copy, live, identity, why in (
        (name, "postgres", p.identity, "server's own database"), (p.made[1], p.live, p.identity, "not a verified copy"),
        ("nothing", p.live, p.identity, "not a verified copy"), (name, p.live, "1/2", "not the database that is in use"),
    ):
        assert why in await refusal(recovery.swap(copy, live, identity)), (copy, live)

    # Anywhere but on a server whose own number is set, and however "on" it is said to be.
    here = p.identity.split("/")[0]
    for value in ("", "on", "true", str(int(here) + 1), p.identity):
        async def elsewhere(database):
            conn = await backup.connect(database)
            await conn.execute("SELECT set_config('crownle.rehearsal', $1, false)", value)
            return conn

        with swapped(recovery, connect=elsewhere):
            assert "can't go live yet" in await refusal(recovery.swap(name, p.live, p.identity)), value
    await p.untouched()
    # The bot's role can neither lift the mark nor set another.
    bot = await asyncpg.connect(p.dsn(name))
    for attempt in (f"ALTER DATABASE {name} RESET crownle.quarantine", f"ALTER DATABASE {name} SET crownle.quarantine = ''"):
        try:
            await bot.execute(attempt)
            raise AssertionError(attempt)
        except asyncpg.InsufficientPrivilegeError:
            pass
    await bot.close()
    # Nor does it get past one with a setting of its own, which goes before the database's.
    for where in (f"ROLE {p.role} IN DATABASE {name}", f"ROLE {p.role}", "ROLE ALL"):
        await p.admin.execute(f"ALTER {where} SET crownle.quarantine = ''")
        assert await p.usable(name) == "quarantined", where
        await p.admin.execute(f"ALTER {where} RESET crownle.quarantine")
    bot = await asyncpg.connect(p.dsn(name), server_settings={"crownle.quarantine": ""})
    assert "in quarantine" in await refusal(checks.guard(bot, p.identity))
    await bot.close()
    # An interrupted swap leaves no session behind, but a bot that reconnects must still be stopped.
    with quiet():
        previous = await recovery.swap(name, p.live, p.identity)
    assert await p.usable() == "quarantined" and await p.usable(previous) == "open"
    assert "may have been used" in await refusal(recovery.undo(previous, previous, p.identity))
    with quiet():
        copy = await recovery.undo(previous, p.live, p.identity)
        await recovery.discard(copy, p.live, p.identity)
    assert await p.copies() == []
    await p.untouched()


async def check_nothing_is_deleted_while_it_is_unclear_what_is_live(p):
    with quiet():
        name = await recovery.restore(await p.back_up(), p.identity)
        spare = await recovery.restore(await p.back_up(), p.identity)
        number = (await recovery.marks(p.admin))[name][0]
        previous = await recovery.swap(name, p.live, p.identity)
    # The restored one has the live name now, and a mark: without the settings it looks like any copy.
    there = await p.everything(p.live)
    for live, identity in ((None, None), (None, p.identity), (p.live, None), ("", ""), ("a_name_from_an_old_file", p.identity),
                           (p.live, p.identity), (p.live, number), (previous, "1/2"), (previous, number), (spare, p.identity)):
        for target in (p.live, previous, spare, "postgres"):
            assert "Nothing was deleted" in await refusal(recovery.discard(target, live, identity)), (live, identity, target)
    assert await p.everything(p.live) == there and set(await p.copies()) == {previous, spare}
    with quiet():
        copy = await recovery.undo(previous, p.live, p.identity)
    for target in (p.live, "postgres", "template1", "nothing"):
        assert "only a quarantined copy" in await refusal(recovery.discard(target, p.live, p.identity)), target
    bot = await asyncpg.connect(p.dsn(spare))
    assert "being accessed by other users" in await refusal(recovery.discard(spare, p.live, p.identity))
    await bot.close()
    for target in (copy, spare):
        assert await killed_at(p, "", "discard", target) == ""
    assert await p.copies() == []
    await p.untouched()


async def check_only_what_was_made_here_is_deleted_or_renamed(p):
    """A database of somebody else's can be closed, marked or named like a copy of ours."""
    with quiet():
        copy = await recovery.restore(await p.back_up(), p.identity)
    text = await p.admin.fetchval("SELECT option_value FROM pg_db_role_setting, pg_options_to_table(setconfig) "
                                  "WHERE setdatabase = (SELECT oid FROM pg_database WHERE datname = $1)", copy)
    made = {}
    for kind, *settings in (
        ("closed", "ALLOW_CONNECTIONS false"),
        ("quarantined by hand", "SET crownle.quarantine = 'do not use'"),
        ("marked in our words", "SET crownle.quarantine = 'verified against 0123456789abcdef of 2027-01-01T00:00:00'"),
        ("with the mark of a real copy", f"SET crownle.quarantine = '{text}'"),     # pg_dumpall takes it along
        ("all of it", f"SET crownle.quarantine = '{text}'", "ALLOW_CONNECTIONS false"),
    ):
        dsn = await p.create()
        c = await asyncpg.connect(dsn)
        await c.execute("CREATE TABLE invoices (n INT); INSERT INTO invoices VALUES (1)")
        await c.close()
        name = p.made[-1] = f"crownle_restored_20270101_000000_{len(made):04}"
        await p.admin.execute(f"ALTER DATABASE {dsn.rsplit('/', 1)[1]} RENAME TO {name}")
        for setting in settings:
            await p.admin.execute(f"ALTER DATABASE {name} {setting}")
        made[name] = kind

    async def server():
        return [str(r) for r in await p.admin.fetch(
            "SELECT d.*, s.setconfig FROM pg_database d LEFT JOIN pg_db_role_setting s ON s.setdatabase = d.oid ORDER BY d.oid")]

    before = await server()
    for name, kind in made.items():
        for attempt, why in ((recovery.discard(name, p.live, p.identity), "nothing shows that"),
                             (recovery.swap(name, p.live, p.identity), "not a verified copy"),
                             (recovery.swap("nothing", name, p.identity), "not a verified copy"),
                             (recovery.swap(copy, name, p.identity), "not the database that is in use"),
                             (recovery.undo(p.live, name, p.identity), "not a restored copy"),
                             (recovery.undo(name, p.live, p.identity), "not the database that was in use"),
                             (recovery.migrate_restored(name), "not a restored copy")):
            assert why in await refusal(attempt), (kind, why)
            assert await server() == before, kind
    for name in made:
        await p.admin.execute(f"ALTER DATABASE {name} ALLOW_CONNECTIONS true")
        c = await asyncpg.connect(p.dsn(name, admin=True))
        assert await c.fetchval("SELECT n FROM invoices") == 1
        await c.close()
    await recovery.discard(copy, p.live, p.identity)        # which is really one
    assert await p.copies() == []
    # An upgrade's copy stops being one when it is opened: from then on it has results of its own.
    with quiet():
        name, _ = await recovery.upgrade(p.live, p.identity)
    await p.admin.execute(f"ALTER DATABASE {name} SET crownle.quarantine = 'suspected exposure'")
    assert "nothing shows that" in await refusal(recovery.discard(name, p.live, p.identity))


async def check_corrections_after_a_restore(p):
    """Repeating a deletion changes the copy. That must neither undo its proof nor the backup's."""
    dump = await p.back_up()
    with quiet():
        name = await recovery.restore(dump, p.identity)
    proof = (await recovery.marks(p.admin))[name][1]
    c = await asyncpg.connect(p.dsn(name, admin=True))
    await c.execute("DELETE FROM scores WHERE user_id = 1")
    await c.close()
    assert (await recovery.marks(p.admin))[name][1] == proof and backup.sha256(dump)[:16] in proof
    with quiet():
        again = await recovery.restore(dump, p.identity)
        assert await p.everything(again) == p.before, "the backup itself is as good as before"
        await recovery.swap(name, p.live, p.identity)
    assert await p.usable() == "quarantined"
    # But a correction that breaks the protection stops the swap.
    c = await asyncpg.connect(p.dsn(again, admin=True))
    await c.execute("DROP POLICY guild_isolation ON crowns")
    await c.close()
    assert "the row policy on crowns" in await refusal(recovery.swap(again, "another", p.identity))


async def check_an_older_backup_of_the_same_run(p):
    """Ordinary results arrive after a backup, and then that backup is put back.

    With the tool the copy is marked. Loaded by hand into the live database it is not, and
    nothing in it shows that results are missing: that limit is written in ops/RUNBOOK.md.
    """
    dump = await p.back_up()
    bot = await asyncpg.connect(p.dsn(p.live))
    await bot.execute("SELECT set_config('app.guild_id', $1, false)", str(HOME))
    await bot.execute("INSERT INTO scores (user_id, username, wordle_number, date, attempts) "
                      "VALUES (1, 'Sam', 1801, '2026-05-25', 3)")
    await bot.close()
    with quiet():
        name = await recovery.restore(dump, p.identity)
        previous = await recovery.swap(name, p.live, p.identity)
    assert await p.usable() == "quarantined"
    with quiet():
        await recovery.undo(previous, p.live, p.identity)
    c = await asyncpg.connect(p.dsn(p.live, admin=True))
    await c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public AUTHORIZATION pg_database_owner")
    await c.close()
    backup.run("pg_restore", "-d", p.live, dump)
    assert await p.everything(p.live) == p.before, "the newer result is gone"
    assert await p.usable() == "open", "and this is the limit"


# ── upgrading ─────────────────────────────────────────────────────────────────

async def check_an_upgrade_leaves_the_live_database_alone(p):
    old = await legacy(p)
    source, identity = p.made[-1], await old.fetchval(checks.IDENTITY)
    before = await contents(old)
    await old.close()
    was = await p.everything(source)
    assert "no home guild" in await refusal(recovery.upgrade(source, identity))
    assert "but this database is" in await refusal(recovery.upgrade(source, p.identity, str(HOME)))
    _, approved = await listed(p, recovery.upgrade(source, identity, str(HOME)))
    with quiet():
        name, number = await recovery.upgrade(source, identity, str(HOME), approved)
    assert number != identity and await p.everything(source) == was
    new = await asyncpg.connect(p.dsn(name))
    await checks.guard(new, number)
    assert await checks.problems(new) == []
    assert await contents(new, HOME) == before and not any((await contents(new, OTHER)).values())
    await new.close()

    bot = await asyncpg.connect(p.dsn(source))
    assert "being accessed by other users" in await refusal(recovery.upgrade(source, identity, str(HOME)))
    await bot.close()
    with quiet():
        marked = await recovery.restore(await p.back_up(), p.identity)
    number = (await recovery.marks(p.admin))[marked][0]
    assert "in quarantine" in await refusal(recovery.upgrade(marked, number)), "no way around the quarantine"


def also(sql):
    """The real migrations, and then something more."""
    async def run(conn, home):
        done = await migrate(conn, home)
        await conn.execute("RESET ROLE")
        await conn.execute(sql)
        return done
    return run


async def listed(p, attempt):
    """(what the refused upgrade would have changed, line by line, the number that approves it)"""
    why = await refusal(attempt)
    assert "not approved" in why, why
    file, number = re.search(r"(\S+\.changes)", why)[1], re.search(r"\b[0-9a-f]{64}\b", why)[0]
    assert os.stat(file).st_mode & 0o77 == 0, "it holds personal data"
    return pathlib.Path(file).read_text(encoding="utf-8").splitlines(), number


SAM = ("INSERT INTO scores (guild_id, user_id, username, wordle_number, date, attempts) "
       "VALUES (999, 1, 'Sam', 1801, '2026-05-25', 3)")


async def copied_now(p):
    """An upgrade's copy of the live database, as ops/upgrade.sh is told about it."""
    with quiet() as out:
        await recovery.main("upgrade")
    return re.search("COPIED=([0-9a-f]{64})", out.getvalue())[1]


async def whole(name):
    """Everything there is to compare, with triggers and functions."""
    conn = await backup.connect(name)
    try:
        return await recovery.state(conn)
    finally:
        await conn.close()


async def check_closing_the_old_database(p):
    """Only if it is what was copied. Then nothing is stored in it again, by whoever and whenever."""
    with swapped(os, environ={**os.environ, "RDS_DBNAME": p.live, "DATABASE_IDENTITY": p.identity}):
        copied, before = await copied_now(p), await whole(p.live)
        close = lambda: recovery.close(p.live, p.identity, copied)          # noqa: E731
        bot = await asyncpg.connect(p.dsn(p.live))
        await bot.execute("SELECT set_config('app.guild_id', $1, false)", str(HOME))
        assert "somebody is connected" in await refusal(close())
        await bot.execute("BEGIN")
        await bot.execute(SAM)
        assert "lock timeout" in await refusal(close()), "it doesn't wait for ever"
        await bot.execute("ROLLBACK")
        await bot.close()
        # That used up a number, so it isn't as it was. Harmless, but it costs only another attempt.
        assert "has changed since it was copied" in await refusal(close())
        for sql in (SAM, "UPDATE scores SET attempts = 5 WHERE wordle_number = 1700", "DELETE FROM crowns WHERE user_id = 1",
                    "INSERT INTO opt_outs (user_id) VALUES (5)", "UPDATE guild_settings SET language = 'fr'",
                    "ALTER TABLE fails ADD note TEXT"):
            copied = await copied_now(p)
            bot = await asyncpg.connect(p.dsn(p.live))
            await bot.execute("SELECT set_config('app.guild_id', $1, false)", str(HOME))
            assert (await bot.execute(sql)).split()[-1] != "0", sql
            await bot.close()
            before = await whole(p.live)
            assert "has changed since it was copied" in await refusal(close()), sql
            assert await whole(p.live) == before, "and then it stays open"
        conn = await backup.connect(p.live)
        await conn.execute("ALTER TABLE fails DROP note")
        await conn.close()
        assert "but this database is" in await refusal(recovery.close(p.live, "1/2", copied))

        # Somebody's ALTER TABLE waits for us, and our own pg_dump for that one. PostgreSQL can't see
        # that we wait for pg_dump, so nothing but a time limit ends it.
        copied, before, real, altering = await copied_now(p), await whole(p.live), recovery.describe, []

        async def describe(conn, *snapshot):
            altering.append(subprocess.Popen(["psql", "-X", "-q", "-d", p.live, "-c", "SET lock_timeout = '20s'",
                                              "-c", "ALTER TABLE scores ALTER username SET DEFAULT 'x'"]))
            while not await p.admin.fetchval("SELECT COUNT(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'"):
                await asyncio.sleep(0.05)
            return await real(conn, *snapshot)

        with swapped(recovery, describe=describe):
            assert "pg_dump failed" in await refusal(close())
        assert altering[0].wait(30) == 0, "theirs went through, into the database that stays in use"
        conn = await backup.connect(p.live)
        await conn.execute("ALTER TABLE scores ALTER username DROP DEFAULT")
        await conn.close()
        assert await whole(p.live) == before

        # Being killed leaves it open or closed, never in between. `reopen` is right after both.
        copied, before = await copied_now(p), await whole(p.live)
        for target in ("lock", "close", "before the commit", "closed", ""):
            await killed_at(p, target, "close", copied)
            assert (await whole(p.live) == before) == (target not in ("closed", "")), target
            await killed_at(p, "", "reopen")
            assert await whole(p.live) == before, target
        assert "no upgrade is running" in await refusal(recovery.main("reopen")), "by hand it could be in the middle of one"
        # Somebody else's function of that name, and somebody else who uses ours, stay as they are.
        conn = await backup.connect(p.live)
        await conn.execute("CREATE FUNCTION crownle_closed() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN RETURN NEW; END'; "
                           "CREATE TRIGGER crownle_closed BEFORE INSERT ON scores EXECUTE FUNCTION crownle_closed()")
        theirs = await whole(p.live)
        assert "isn't ours to remove" in await refusal(recovery.reopen(p.live, p.identity))
        assert await whole(p.live) == theirs
        await conn.execute("DROP FUNCTION crownle_closed() CASCADE")
        await conn.close()
        with quiet():
            await close()
        conn = await backup.connect(p.live)
        ours = "CREATE TRIGGER crownle_closed BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON {} EXECUTE FUNCTION crownle_closed()"
        for made, removed in (
            ("CREATE TRIGGER audit BEFORE INSERT ON fails EXECUTE FUNCTION crownle_closed()", "DROP TRIGGER audit ON fails"),
            ("CREATE TABLE theirs (n INT); " + ours.format("theirs"), "DROP TABLE theirs"),
            ("CREATE SCHEMA theirs; CREATE TABLE theirs.scores (n INT); " + ours.format("theirs.scores"), "DROP SCHEMA theirs CASCADE"),
            ("DROP TRIGGER crownle_closed ON fails; CREATE TRIGGER crownle_closed AFTER INSERT ON fails "
             "EXECUTE FUNCTION crownle_closed()", "DROP TRIGGER crownle_closed ON fails; " + ours.format("fails")),
        ):
            await conn.execute(made)
            theirs = await whole(p.live)
            assert "isn't ours alone" in await refusal(recovery.reopen(p.live, p.identity)), made
            assert await whole(p.live) == theirs, made
            await conn.execute(removed)
        # A table that an extension brought along is allowed, and is not ours to close.
        await recovery.reopen(p.live, p.identity)
        await conn.execute("CREATE TABLE brought (n INT); INSERT INTO pg_depend VALUES ('pg_class'::regclass, 'brought'::regclass, 0, "
                           "'pg_extension'::regclass, (SELECT oid FROM pg_extension WHERE extname = 'plpgsql'), 0, 'e')")
        await conn.close()
        copied = await copied_now(p)
        await close()
        conn = await backup.connect(p.live)
        await conn.execute("INSERT INTO brought VALUES (1)")
        await recovery.reopen(p.live, p.identity)
        await conn.execute("DELETE FROM pg_depend WHERE objid = 'brought'::regclass AND deptype = 'e'; DROP TABLE brought")
        await conn.close()
        copied = await copied_now(p)
        with quiet():
            await close()
        conn = await backup.connect(p.live)
        await conn.close()
        bot = await asyncpg.connect(p.dsn(p.live))
        admin = await asyncpg.connect(p.dsn(p.live, admin=True))
        assert await admin.fetchval("SELECT COUNT(*) FROM scores") > 1700, "it can still be read"
        for who in (bot, admin):
            for (table,) in await admin.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"):
                for sql in (f"INSERT INTO {table} DEFAULT VALUES", f"DELETE FROM {table}", f"TRUNCATE {table}",
                            f"UPDATE {table} SET " + ("name = name" if table == "schema_migrations" else
                                                      "answer = answer" if table == "puzzle_results" else "guild_id = guild_id")):
                    assert "stores nothing any more" in await refusal(who.execute(sql)), sql
        assert "function crownle_closed()" in " ".join(await checks.problems(bot)), "the bot doesn't even start with it"
        await bot.close()
        await admin.close()
        with quiet():
            await recovery.reopen(p.live, p.identity)
        assert await whole(p.live) == before, "exactly as it was"


async def check_writes_that_wait_while_it_is_closed(p):
    """Without any time limit of their own. One whose client has died still waits, and nobody would hear of it."""
    writes = (SAM, "UPDATE scores SET attempts = 1", "DELETE FROM scores", "TRUNCATE scores",
              "DELETE FROM opt_outs", "PREPARE x AS " + SAM + "; EXECUTE x")
    with swapped(os, environ={**os.environ, "RDS_DBNAME": p.live, "DATABASE_IDENTITY": p.identity}):
        for target in ("", "before the commit"):
            copied, before, waiting = await copied_now(p), await whole(p.live), []

            def during(name):
                if name == "close":                         # locked, compared, and not closed yet
                    for sql in (*writes, SAM):
                        waiting.append(subprocess.Popen(["psql", "-X", "-v", "ON_ERROR_STOP=1", "-d", p.live, "-c", sql],
                                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True))
                    ask = f"SELECT COUNT(*) FROM pg_stat_activity WHERE datname = '{p.live}' AND wait_event_type = 'Lock'"
                    while backup.run("psql", "-XAtd", "template1", "-c", ask).strip() != str(len(waiting)):
                        pass
                    waiting[-1].kill()
                    waiting[-1].wait()
                elif name and name == target:
                    raise Failed("the connection was lost")

            with swapped(recovery, step=during):
                if target:
                    assert "was lost" in await refusal(recovery.close(p.live, p.identity, copied))
                else:
                    await recovery.close(p.live, p.identity, copied)
            said = [w.communicate()[0] for w in waiting[:-1]]
            while int(await p.admin.fetchval("SELECT COUNT(*) FROM pg_stat_activity WHERE datname = $1", p.live)):
                await asyncio.sleep(0.05)
            if target:
                # It was never closed, so they went through, into the database that stays in use.
                assert not any("stores nothing" in s for s in said) and await whole(p.live) != before, said
            else:
                assert all("stores nothing any more" in s for s in said), said
                with quiet():
                    await recovery.reopen(p.live, p.identity)
                assert await whole(p.live) == before


async def check_only_the_approved_change_passes(p):
    """Every one of these gives "scores -1 +1", and only one of them was looked at."""
    sam = "UPDATE scores SET attempts = 1 WHERE user_id = 1"
    with swapped(recovery, migrate=also(sam)):
        lines, approved = await listed(p, recovery.upgrade(p.live, p.identity))
        assert lines == [
            'scores - attempts=3, date="2026-05-24", guild_id=999, id=1, user_id=1, username="Sam", wordle_number=1800',
            'scores + attempts=1, date="2026-05-24", guild_id=999, id=1, user_id=1, username="Sam", wordle_number=1800']
        why = await refusal(recovery.upgrade(p.live, p.identity))
        assert "scores -1 +1" in why and "Sam" not in why and "user_id" not in why, "the log names nobody"
    for other in ("UPDATE scores SET attempts = 1 WHERE user_id = 2",       # another player
                  "UPDATE scores SET attempts = 2 WHERE user_id = 1",       # another value
                  "UPDATE scores SET username = 'Kim' WHERE user_id = 1",   # another column
                  "UPDATE scores SET guild_id = 111 WHERE user_id = 1",     # another server
                  "UPDATE scores SET attempts = 1 WHERE wordle_number = 1700",
                  sam + "; UPDATE fails SET username = 'Kim'",              # the approved one, and one more
                  sam + "; ALTER SEQUENCE scores_id_seq RESTART WITH 5",    # no row, but the next one would fail
                  "SELECT 1"):                                              # nothing at all
        with swapped(recovery, migrate=also(other)):
            assert "not approved" in await refusal(recovery.upgrade(p.live, p.identity, None, approved)), other
    for wrong in ("scores -1 +1", approved[:-1], approved.upper(), "yes"):
        with swapped(recovery, migrate=also(sam)):
            assert "not approved" in await refusal(recovery.upgrade(p.live, p.identity, None, wrong)), wrong
    # A counter at 5 gives out 6 next, or 5 if that one wasn't used yet.
    numbers = []
    for used in ("true", "false"):
        with swapped(recovery, migrate=also(f"SELECT setval('scores_id_seq', 5, {used})")):
            numbers.append((await listed(p, recovery.upgrade(p.live, p.identity)))[1])
    with swapped(recovery, migrate=also("SELECT setval('scores_id_seq', 5, false)")):
        assert "not approved" in await refusal(recovery.upgrade(p.live, p.identity, None, numbers[0]))
    assert numbers[0] != numbers[1]
    assert await p.copies() == []
    await p.untouched()
    # Results that arrive between looking and upgrading don't matter: they are not changed.
    bot = await asyncpg.connect(p.dsn(p.live))
    await bot.execute("SELECT set_config('app.guild_id', $1, false)", str(HOME))
    await bot.execute("INSERT INTO scores (user_id, username, wordle_number, date, attempts) "
                      "VALUES (1, 'Sam', 1801, '2026-05-25', 3)")
    await bot.close()
    with swapped(recovery, migrate=also(sam.replace("1 WHERE", "1 WHERE wordle_number = 1800 AND"))), quiet():
        assert await recovery.upgrade(p.live, p.identity, None, approved)


async def check_added_columns_and_tables_are_part_of_the_approval(p):
    ids, last = "public.scores_id_seq", "last_value=1702, is_called=true"
    for sql, lines in (
        ("ALTER TABLE fails ADD note TEXT", []),                            # empty, so nothing was changed
        ("ALTER TABLE fails ADD note TEXT DEFAULT 'x'", ['fails column + note="x" in every row']),
        ("ALTER TABLE scores ADD half INT; UPDATE scores SET half = attempts / 2 WHERE user_id < 3", None),
        ("ALTER TABLE guild_settings DROP language", ['guild_settings column - language="en" in every row']),
        ("UPDATE puzzle_results SET solved = 1", []),
        ("INSERT INTO puzzle_results VALUES (1, 'CIGAR', '{1,2,3,4,5,6}', 90, 5, 4.50)",
         ['puzzle_results + answer="CIGAR", average=4.50, guesses=[1, 2, 3, 4, 5, 6], players=5, solved=90, wordle_number=1']),
        ("UPDATE opt_outs SET opted_out_at = NOW()", None),
        ("ALTER SEQUENCE scores_id_seq RESTART WITH 5", [f"sequence {ids} from {last} to last_value=5, is_called=false"]),
        # The next number is 6 after the first of these, and 5 after the second.
        ("SELECT setval('scores_id_seq', 5)", [f"sequence {ids} from {last} to last_value=5, is_called=true"]),
        ("SELECT setval('scores_id_seq', 5, false)", [f"sequence {ids} from {last} to last_value=5, is_called=false"]),
        ("SELECT setval('scores_id_seq', 1702, false)", [f"sequence {ids} from {last} to last_value=1702, is_called=false"]),
        ("ALTER TABLE scores ALTER id DROP DEFAULT; DROP SEQUENCE scores_id_seq", [f"sequence {ids} removed, was {last}"]),
        ("ALTER SEQUENCE scores_id_seq RENAME TO other",
         [f"sequence public.other added with {last}", f"sequence {ids} removed, was {last}"]),
        ("CREATE TABLE notes (id SERIAL)", []),                             # as empty as its table
        ("CREATE SEQUENCE other; SELECT nextval('other')", ["sequence public.other added with last_value=1, is_called=true"]),
        ("CREATE SEQUENCE other START 7", ["sequence public.other added with last_value=7, is_called=false"]),
    ):
        # The copy is thrown away again: these only ask what would be listed.
        conn = await backup.connect(p.live)
        attempt = conn.transaction()
        await attempt.start()
        before, counters = await recovery.rows(conn), await backup.sequences(conn)
        await conn.execute(sql)
        found = recovery.changes(before, await recovery.rows(conn), await conn.fetchval("SELECT to_jsonb(NOW())::text"))
        found += recovery.moved(counters, await backup.sequences(conn))
        await attempt.rollback()
        await conn.execute("SELECT setval('scores_id_seq', 1702)")          # a rollback doesn't undo setval
        await conn.close()
        if "half" in sql:
            assert len(found) == len(p.before[0]["scores"]) and sum("+ half=1 where" in f for f in found) == 1, found[:3]
        elif "opt_outs" in sql:
            assert found[1] == "opt_outs + guild_id=999, opted_out_at=the time of the migration, user_id=4", found
        else:
            assert found == lines, (sql, found)


async def check_the_first_upgrade_changes_exactly_the_agreed_awards(p):
    """What the owner agreed to for the single-server database, and not a row more."""
    async def source(*more):
        conn = await legacy(p)
        await conn.execute("DELETE FROM period_awards")
        await conn.execute(
            "INSERT INTO scores (user_id, username, wordle_number, date, attempts) SELECT u, 'P' || u, 1930 + n, "
            "DATE '2026-10-01' + n, 4 FROM generate_series(0, 91) n, generate_series(10, 12) u WHERE u < 12 OR n > 0")
        for award in ("'streak', 10, 'P10', 92, '**92** days in a row', 92", "'champion', 11, 'P11', 90.1, 'x', 92",
                      "'solve', 11, 'P11', 2, '2/6 on Wordle #1964 (x)', 92", "'hardest', NULL, NULL, 6.2, 'Wordle #1973 (x)', 5"):
            await conn.execute("INSERT INTO period_awards (period_type, year, period, category, user_id, username, metric, "
                               f"detail, games_played) VALUES ('quarter', 2026, 4, {award})")
        await conn.execute("UPDATE period_awards SET recorded_at = '2027-01-01 00:01+03'")
        for sql in more:
            await conn.execute(sql)
        identity = await conn.fetchval(checks.IDENTITY)
        await conn.close()
        return p.made[-1], identity

    lines, approved = await listed(p, recovery.upgrade(*await source(), str(HOME)))
    awards = [line for line in lines if line.startswith("period_awards") and "column" not in line]
    assert [line.split()[1] for line in awards] == ["-", "-", "+", "+", "+"], awards
    assert sum("P10" in line for line in awards) == 0, "the winner who was there isn't touched"
    assert [line for line in awards if '"streak"' in line] == [
        'period_awards + category="streak", detail="**92** days in a row", games_played=92, metric=92, period=4, '
        'period_type="quarter", recorded_at=the time of the migration, user_id=11, username="P11", year=2026']
    worded = [line for line in awards if '"streak"' not in line]
    for category in ("solve", "hardest"):
        was, now = (next(w for w in worded if f'"{category}"' in w and w.split()[1] == sign) for sign in "-+")
        assert "Worldwide" in now and re.sub(r"\\n🌍[^\"]*", "", now).replace(" + ", " - ", 1) == was, "only a line is added"
    rest = [line for line in lines if line not in awards]
    assert rest[:len(NAMES)] == [f"migration {n}" for n in NAMES], rest
    others = [line for line in rest[len(NAMES):] if " column + guild_id=999 in every row" not in line]
    assert [line.split(" ")[0] for line in others] == ["guild_settings"] and "joined_at=the time of the migration" in others[0], others

    # The same database again, later: the same number. Any other outcome: another one.
    await asyncio.sleep(1.1)
    assert (await listed(p, recovery.upgrade(*await source(), str(HOME))))[1] == approved
    for more in ("UPDATE scores SET user_id = 13 WHERE user_id = 11",       # someone else shares the streak
                 "INSERT INTO banned_users (user_id, username) VALUES (11, 'P11')",         # nobody does
                 "INSERT INTO scores (user_id, username, wordle_number, date, attempts) "   # a third one does
                 "VALUES (12, 'P12', 1930, '2026-10-01', 4)"):
        assert "not approved" in await refusal(recovery.upgrade(*await source(more), str(HOME), approved)), more
    assert "not approved" in await refusal(recovery.upgrade(*await source(), str(OTHER), approved)), "another home"
    name, identity = await source()
    with quiet():
        assert await recovery.upgrade(name, identity, str(HOME), approved)


async def check_errors_from_the_database_show_no_rows(p):
    with swapped(recovery, migrate=also("INSERT INTO banned_users (guild_id, user_id, username) VALUES (999, 3, 'Kim')")):
        why = await refusal(recovery.upgrade(p.live, p.identity))
        assert "duplicate key" in why, why
        try:
            with quiet():
                await recovery.upgrade(p.live, p.identity)
        except asyncpg.PostgresError as e:
            assert "(999, 3)" in str(e) and "3" not in backup.in_short(e), backup.in_short(e)
    # Nor does psql, which would quote the line it stumbled over: here one that is cut off.
    dump, real = await p.back_up(), recovery.run

    def spoiled(*command):
        out = real(*command)
        if command[0] == "pg_restore":
            sql = pathlib.Path(command[2])
            sql.write_text(sql.read_text(encoding="utf-8").replace("\tSam\t1800\t", "\tSam\n", 1), encoding="utf-8")
        return out

    with swapped(recovery, run=spoiled):
        why = await refusal(recovery.restore(dump, p.identity))
    assert "psql failed" in why and "Sam" not in why, why


# ── keeping and sending backups ───────────────────────────────────────────────

async def check_an_interrupted_backup_is_not_a_backup(p):
    real = backup.run

    def fails_at_the_end(*command):
        out = real(*command)
        if "-Fc" in command:
            raise Failed("pg_dump failed: connection to server was lost")
        return out

    with swapped(backup, run=fails_at_the_end):
        assert "was lost" in await refusal(p.back_up())
    assert list(p.folder.iterdir()) == []
    killed = subprocess.run([sys.executable, "-c", "import os, pathlib, signal, sys; from db import backup; import asyncio; "
                             "pathlib.Path.rename = lambda *_: os.kill(os.getpid(), signal.SIGKILL); "
                             "asyncio.run(backup.main(sys.argv[1]))", str(p.folder)],
                            env={**os.environ, "RDS_DBNAME": p.live, "DATABASE_IDENTITY": p.identity})
    assert killed.returncode == -signal.SIGKILL
    left = sorted(f.name for f in p.folder.iterdir())
    assert len(left) == 2 and left[0].endswith(".dump.partial") and left[1].endswith(".json"), left
    for name in (left[0], left[0].removesuffix(".partial")):
        assert await refusal(recovery.restore(p.folder / name, p.identity)), name
    assert await p.copies() == []


async def check_old_files_go_even_while_backups_fail(p):
    def full(*_):
        raise OSError("the bucket can't be reached")

    for env, swap in (({"DATABASE_IDENTITY": "1/2"}, {}),
                      ({"DATABASE_IDENTITY": p.identity, "BACKUP_BUCKET": "synthetic"}, {"upload": full})):
        old = p.folder / "crownle-20200101T033000Z.dump"
        old.write_text("x")
        with swapped(os, environ={**os.environ, "RDS_DBNAME": p.live, **env}), swapped(backup, **swap):
            with swapped(__import__("boto3"), client=lambda *_, **__: None):
                assert await refusal(backup.main(p.folder))
        assert not old.exists(), env

async def check_only_our_own_old_files_are_deleted(p):
    now = datetime.datetime(2027, 1, 20, 3, 30, tzinfo=datetime.timezone.utc)
    old, kept = [], []
    for name, goes in (
        ("crownle-20270106T032959Z.dump", True), ("crownle-20270106T032959Z.json", True),
        ("crownle-20261231T033000Z.dump.partial", True), ("crownle-20270106T033000Z.dump", False),
        ("crownle-20270119T033000Z.dump", False), ("crownle-20280101T033000Z.dump", False),
        ("pre-upgrade-20261001T000000.dump", False), ("crownle-20261231T033000Z.dump.txt", False),
        ("xcrownle-20261231T033000Z.dump", False), ("notes.json", False),
        ("crownle-20261231T033000Z.changes", True), ("crownle-20270119T033000Z.changes", False),
    ):
        (p.folder / name).write_text("x")
        os.utime(p.folder / name, (0, 0))                   # its own date says nothing
        (old if goes else kept).append(name)
    (p.folder / "crownle-20261230T033000Z.dump").mkdir()
    (p.folder / "crownle-20261229T033000Z.dump").symlink_to(p.folder / "notes.json")
    assert sorted(backup.expire(p.folder, now)) == sorted(old)
    assert sorted(f.name for f in p.folder.iterdir()) == sorted(
        [*kept, "crownle-20261230T033000Z.dump", "crownle-20261229T033000Z.dump"])


async def check_nothing_of_others_is_ever_uploaded(p):
    sent = []

    async def nightly():
        settings = {"RDS_DBNAME": p.live, "DATABASE_IDENTITY": p.identity, "BACKUP_BUCKET": "synthetic"}
        with swapped(os, environ={**os.environ, **settings}), swapped(__import__("boto3"), client=lambda *_, **__: None), \
                swapped(backup, upload=lambda _client, _bucket, dump: sent.append(dump.name)), quiet() as out:
            while True:
                try:
                    await backup.main(p.folder)
                    return out.getvalue()
                except FileExistsError:             # the same second
                    await asyncio.sleep(0.2)

    assert "Backup complete" in await nightly() and len(sent) == 1
    c = await asyncpg.connect(p.dsn(p.live, admin=True))
    for made, removed, named in (
        ("CREATE SCHEMA billing; CREATE TABLE billing.invoices (id SERIAL)", "DROP SCHEMA billing CASCADE", "billing.invoices is not"),
        ("CREATE VIEW all_scores AS SELECT 1", "DROP VIEW all_scores", "public.all_scores is not"),
        ("CREATE SEQUENCE theirs", "DROP SEQUENCE theirs", "sequence public.theirs is not"),
        ("CREATE FUNCTION theirs() RETURNS INT LANGUAGE sql AS 'SELECT 1'", "DROP FUNCTION theirs", "function theirs() is not"),
        ("CREATE TYPE theirs AS (secret TEXT)", "DROP TYPE theirs", "type theirs is not"),
        ("CREATE TYPE theirs AS ENUM ('a')", "DROP TYPE theirs", "type theirs is not"),
        ("SELECT lo_from_bytea(4711, 'secret')", "SELECT lo_unlink(4711)", "1 large object(s)"),
        ("CREATE EXTENSION postgres_fdw; CREATE SERVER theirs FOREIGN DATA WRAPPER postgres_fdw",
         "DROP EXTENSION postgres_fdw CASCADE", "foreign server theirs"),
        ("CREATE SUBSCRIPTION theirs CONNECTION 'password=secret' PUBLICATION x WITH (connect = false)",
         "ALTER SUBSCRIPTION theirs SET (slot_name = NONE); DROP SUBSCRIPTION theirs", "subscription theirs"),
    ):
        for part in made.split("; "):
            await c.execute(part)
        before = len(list(p.folder.glob("*.dump")))
        why = await refusal(nightly())
        assert "NOT uploaded" in why and len(sent) == 1, made
        assert len(list(p.folder.glob("*.dump"))) == before + 1, "kept here, where it isn't anyone else's business"
        # The bot sees it too, with its own rights.
        bot = await asyncpg.connect(p.dsn(p.live))
        found = await checks.unexpected_objects(bot)
        assert len(found) == 1 and named in found[0], (made, found)
        await bot.close()
        for part in removed.split("; "):
            await c.execute(part)
    assert "Backup complete" in await nightly() and len(sent) == 2, "and as soon as it is gone, they go out again"
    # Dropped while the backup is being made: it is still in the dump, so it still counts.
    # (A table can't be: the backup holds a lock on each of them.)
    await c.execute("CREATE FUNCTION theirs() RETURNS INT LANGUAGE sql AS 'SELECT 1'")
    await asyncio.sleep(1.1)                                # so that one attempt is enough
    real = backup.run

    def dropped_meanwhile(*command):
        out = real(*command)
        if "-Fc" in command:
            subprocess.run(["psql", "-Xqc", "DROP FUNCTION theirs", p.live], check=True)
        return out

    with swapped(backup, run=dropped_meanwhile):
        assert "NOT uploaded" in await refusal(nightly()) and len(sent) == 2
    await c.close()


async def check_both_files_are_sent_with_their_checksum(p):
    dump, sent = await p.back_up(), []

    class Store:
        def put_object(self, Body, **rest):
            sent.append((rest, Body.read()))

    backup.upload(Store(), "synthetic-bucket", dump)
    assert [s[0]["Key"] for s in sent] == [f"daily/{dump.name}", f"daily/{dump.stem}.json"], "the manifest last"
    for rest, body in sent:
        digest = __import__("hashlib").sha256(body).digest()
        assert rest["ChecksumSHA256"] == __import__("base64").b64encode(digest).decode()
        assert rest["IfNoneMatch"] == "*" and rest["Bucket"] == "synthetic-bucket"


async def main(*only):
    for name, check in list(globals().items()):
        if name.startswith("check_") and (not only or name in only):
            async with Place() as p:
                await check(p)
            print("ok ", name, flush=True)


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
