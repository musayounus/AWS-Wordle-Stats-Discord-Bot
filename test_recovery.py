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
from test_migrations import HOME, OTHER, ROWS, contents, legacy, structure
from testing.database import Databases

DAY = datetime.timedelta(days=1)


class Place(Databases):
    """A server with one live database that has rows in every table, and a folder for backups."""

    async def __aenter__(self):
        await super().__aenter__()
        u = urlsplit(self.admin_dsn)
        os.environ.update(PGHOST=u.hostname, PGUSER=u.username, PGPASSWORD=u.password)
        self.folder = pathlib.Path(tempfile.mkdtemp())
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


async def killed_at(p, target, *command):
    """Run the tool itself and kill it, without a chance to clean up, at one of its steps."""
    env = {**os.environ, "RDS_DBNAME": p.live, "DATABASE_IDENTITY": p.identity}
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
            # Created, and nothing loaded yet: no rows, and no way to go live.
            assert list(marks.values()) == [None] and (await p.everything(left[0]))[0] == {}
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

    async def outside_a_rehearsal(database):
        conn = await backup.connect(database)
        await conn.execute("SET crownle.rehearsal = off")
        return conn

    with swapped(recovery, connect=outside_a_rehearsal):
        assert "can't go live yet" in await refusal(recovery.swap(name, p.live, p.identity))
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
    # An interrupted swap leaves no session behind, but a bot that reconnects must still be stopped.
    with quiet():
        previous = await recovery.swap(name, p.live, p.identity)
    assert await p.usable() == "quarantined" and await p.usable(previous) == "open"
    assert "may have been used" in await refusal(recovery.undo(previous, previous, p.identity))
    assert "only a quarantined copy" in await refusal(recovery.discard(previous, p.live)), "the old data stays"
    assert "only a quarantined copy" in await refusal(recovery.discard("postgres", p.live))
    assert "only a quarantined copy" in await refusal(recovery.discard(p.live, p.live))
    with quiet():
        copy = await recovery.undo(previous, p.live, p.identity)
        await recovery.discard(copy, p.live)
    assert await p.copies() == []
    await p.untouched()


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
    with quiet():
        name, number = await recovery.upgrade(source, identity, str(HOME))
    assert number != identity and await p.everything(source) == was
    new = await asyncpg.connect(p.dsn(name))
    await checks.guard(new, number)
    assert await checks.problems(new) == []
    assert await contents(new, HOME) == before and not any((await contents(new, OTHER)).values())
    await new.close()

    # A migration that touches existing rows needs to have been expected, to the row.
    async def careless(conn, home):
        done = await migrate(conn, home)
        await conn.execute("RESET ROLE")
        await conn.execute("UPDATE scores SET attempts = 1 WHERE user_id = 1")
        return done

    with swapped(recovery, migrate=careless):
        assert "scores -1 +1. Expected: none" in await refusal(recovery.upgrade(source, identity, str(HOME)))
        with quiet():
            assert await recovery.upgrade(source, identity, str(HOME), "scores -1 +1")
    bot = await asyncpg.connect(p.dsn(source))
    assert "being accessed by other users" in await refusal(recovery.upgrade(source, identity, str(HOME)))
    await bot.close()
    with quiet():
        marked = await recovery.restore(await p.back_up(), p.identity)
    number = (await recovery.marks(p.admin))[marked][0]
    assert "in quarantine" in await refusal(recovery.upgrade(marked, number)), "no way around the quarantine"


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
    ):
        (p.folder / name).write_text("x")
        os.utime(p.folder / name, (0, 0))                   # its own date says nothing
        (old if goes else kept).append(name)
    (p.folder / "crownle-20261230T033000Z.dump").mkdir()
    (p.folder / "crownle-20261229T033000Z.dump").symlink_to(p.folder / "notes.json")
    assert sorted(backup.expire(p.folder, now)) == sorted(old)
    assert sorted(f.name for f in p.folder.iterdir()) == sorted(
        [*kept, "crownle-20261230T033000Z.dump", "crownle-20261229T033000Z.dump"])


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
