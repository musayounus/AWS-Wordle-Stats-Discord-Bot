"""Self-check: what keeps the bot offline, and what a quarantined one still does.

Run: testing/run.sh -- python test_startup.py

Runs the real setup_hook against real databases. Only Discord's side is replaced.
"""
import asyncio
import contextlib
import io
import os
import pathlib
import sys
import tempfile
import types
from urllib.parse import urlsplit

import asyncpg
import discord

import bot as app
import config
from db import checks, pool as pool_module
from db.migrate import migrate
from test_admin import Click
from test_migrations import HOME, legacy, structure
from testing.database import Databases
from utils.guild_data import GUILD_TABLES

OTHERS = 888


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


async def sync(guild=None):
    return app.bot.tree.get_commands()


async def start(url, identity, name=None, **discord_side):
    """Run setup_hook as the bot would. Returns (error or None, what it printed)."""
    out, error = io.StringIO(), None
    with swapped(config, DATABASE_URL=url, DATABASE_IDENTITY=identity), swapped(pool_module, RDS_DBNAME=name), \
            swapped(app.bot.tree, sync=discord_side.get("sync", sync)), \
            swapped(app, COGS=discord_side.get("cogs", app.COGS)), \
            contextlib.redirect_stdout(out):
        try:
            await app.setup_hook()
        except Exception as e:
            error = e
    return error, out.getvalue()


async def stop():
    for name in list(app.bot.extensions):
        await app.bot.unload_extension(name)
    if app.bot.pg_pool:
        await app.bot.pg_pool.close()
    app.bot.pg_pool = None


async def ready_database(dbs):
    """(address, identity, a superuser's connection) of a migrated database with rows."""
    conn = await legacy(dbs)
    await migrate(conn, HOME)
    identity = await conn.fetchval(checks.IDENTITY)
    await conn.close()
    name = dbs.made[-1]
    return dbs.dsn(name), identity, await asyncpg.connect(dbs.dsn(name, admin=True))


async def check_a_healthy_bot_starts(dbs):
    url, identity, admin = await ready_database(dbs)
    error, said = await start(url, identity)
    assert error is None and "Startup checks passed" in said, (error, said)
    assert set(app.bot.extensions) == {f"cogs.{c}" for c in app.COGS}
    assert set(app.COGS) == {p.stem for p in pathlib.Path("cogs").glob("*.py") if p.stem != "__init__"}, \
        "a new feature has to be added to COGS"
    await stop()
    await admin.close()


async def check_each_wrong_database_keeps_it_offline(dbs):
    url, identity, admin = await ready_database(dbs)
    other = await dbs.create()
    c = await asyncpg.connect(other)
    empty = await c.fetchval(checks.IDENTITY)
    await c.close()
    asked = []

    async def asking(guild=None):
        asked.append(1)
        return await sync()

    for address, number, name, why in (
        (url, None, None, "DATABASE_IDENTITY is not set"), (url, "1/2", None, "but this database is"),
        (url, identity, dbs.made[-1], "but this database is"), (other, empty, None, "migration 000_baseline.sql is missing"),
        (url.replace(f"{dbs.role}:selftest", "postgres:" + urlsplit(dbs.admin_dsn).password), identity, None,
         "can get around row security"),
    ):
        error, said = await start(address, number, name, sync=asking)
        assert isinstance(error, checks.Unsafe) and why in str(error), (why, error)
        assert "passed" not in said and not app.bot.extensions, why
        await stop()
    with swapped(config, DATABASE_URL=None), swapped(pool_module, RDS_DBNAME=None,
                                                    get_rds_credentials=lambda: ("nobody", "x")):
        try:
            await pool_module.create_db_pool()
            raise AssertionError("no database was named")
        except checks.Unsafe as e:
            assert "RDS_DBNAME" in str(e)
    assert not asked, "nothing is said to Discord before the database is right"
    await admin.close()


async def check_every_hole_in_the_row_policies_is_found(dbs):
    """Each way to weaken the isolation of each table, made by a superuser and undone again."""
    url, _, admin = await ready_database(dbs)
    bot = await asyncpg.connect(url)
    assert await checks.problems(bot) == [] and await checks.canary(bot) == []
    policy = "CREATE POLICY guild_isolation ON {t} USING (guild_id = NULLIF(current_setting('app.guild_id', true), '')::bigint)"
    for t in GUILD_TABLES:
        for hole, seen_by_writing in (
            (f"ALTER TABLE {t} DISABLE ROW LEVEL SECURITY", True), (f"ALTER TABLE {t} NO FORCE ROW LEVEL SECURITY", True),
            (f"DROP POLICY guild_isolation ON {t}", True),
            (f"DROP POLICY guild_isolation ON {t}; CREATE POLICY guild_isolation ON {t} USING (true)", True),
            (f"DROP POLICY guild_isolation ON {t}; {policy.format(t=t)} WITH CHECK (true)", True),
            (f"CREATE POLICY helper ON {t} USING (true)", True),
            (f"CREATE POLICY helper ON {t} FOR SELECT USING (guild_id > 0)", False),
            (f"ALTER TABLE {t} ALTER guild_id DROP DEFAULT", True), (f"REVOKE INSERT ON {t} FROM {dbs.role}", True),
        ):
            change = admin.transaction()
            await change.start()
            await admin.execute(hole)
            # On the same connection, because nobody else can see it yet.
            await admin.execute(f"SET LOCAL ROLE {dbs.role}")
            assert any(t in p for p in await checks.problems(admin)), hole
            if seen_by_writing:
                assert any(t in p for p in await checks.canary(admin)), f"the trial rows didn't notice: {hole}"
            if "WITH CHECK" in hole:
                assert await checks.canary(admin) == [f"{t}: one server can store rows for another"]
            await change.rollback()
    for hole, why in (
        ("ALTER TABLE scores RENAME TO results", "table scores is missing"),
        ("CREATE VIEW everyone AS SELECT * FROM scores", "public.everyone is not one of"),
        ("CREATE TABLE notes (user_id BIGINT)", "public.notes is not one of"),
        ("CREATE FUNCTION peek() RETURNS BIGINT SECURITY DEFINER LANGUAGE sql AS 'SELECT COUNT(*) FROM scores'",
         "peek() runs with its owner's rights"),
        ("DELETE FROM schema_migrations WHERE name = '003_shared_awards.sql'", "migration 003_shared_awards.sql is missing"),
        ("INSERT INTO schema_migrations (name) VALUES ('009_later.sql')", "migration 009_later.sql is unknown"),
        ("DROP TABLE schema_migrations", "migration 000_baseline.sql is missing"),
        (f"ALTER ROLE {dbs.role} BYPASSRLS", "can get around row security"),
        (f"GRANT postgres TO {dbs.role}", "can get around row security"),
    ):
        change = admin.transaction()
        await change.start()
        await admin.execute(hole)
        await admin.execute(f"SET LOCAL ROLE {dbs.role}")
        assert any(why in p for p in await checks.problems(admin)), hole
        await change.rollback()
    assert await checks.problems(bot) == []
    await bot.close()
    await admin.close()


async def check_the_checks_change_nothing(dbs):
    url, _, admin = await ready_database(dbs)

    async def everything():
        return [await admin.fetch(f"SELECT * FROM {t}") for t in GUILD_TABLES], await structure(admin), \
            await admin.fetch("SELECT sequencename, last_value FROM pg_sequences ORDER BY 1")

    bot, before = await asyncpg.connect(url), await everything()
    for _ in range(3):
        assert await checks.problems(bot) == []
    assert await everything() == before
    # Read-only, for example while its disk is full, is not healthy.
    await bot.execute("SET default_transaction_read_only = on")
    assert len(await checks.canary(bot)) == len(GUILD_TABLES)
    await bot.close()
    await admin.close()


async def check_a_missing_feature_or_command_keeps_it_offline(dbs):
    url, identity, admin = await ready_database(dbs)
    broken = pathlib.Path("cogs/broken_for_a_test.py")
    broken.write_text("raise RuntimeError('feature is broken')\n")
    try:
        for cogs, why in ((("crowns", "not_there"), "not_there"), (("crowns", broken.stem), "feature is broken")):
            error, said = await start(url, identity, cogs=cogs)
            assert why in str(error) and "passed" not in said, error
            await stop()
    finally:
        broken.unlink()

    async def refused(guild=None):
        raise RuntimeError("Discord refused the commands")

    async def one_short(guild=None):
        return [c for c in await sync() if c.name != "leaderboard"]

    for answer, why in ((refused, "refused"), (one_short, "did not register ['leaderboard']")):
        error, said = await start(url, identity, sync=answer)
        assert why in str(error) and "passed" not in said, error
        await stop()
    await admin.close()


async def check_a_quarantined_bot_answers_without_data(dbs):
    url, identity, admin = await ready_database(dbs)
    await admin.execute(f"ALTER DATABASE {dbs.made[-1]} SET crownle.quarantine = 'verified today'")
    asked = []

    async def asking(guild=None):
        asked.append(1)

    for number in (identity, "1/2", None):                  # the mark comes first, whatever else is wrong
        error, said = await start(url, number, sync=asking)
        assert error is None and "No database and no features" in said, (error, said)
        assert app.bot.pg_pool is None and not app.bot.extensions and not asked
    sessions = await admin.fetchval("SELECT COUNT(*) FROM pg_stat_activity WHERE datname = current_database()")
    assert sessions == 1, "only this test is connected"

    for locale, start_of_text in (("en-US", "🔧 My data"), ("fr", "🔧 Mes données"), ("ja", "🔧 My data")):
        i = Click(HOME)
        i.type, i.guild_locale = discord.InteractionType.application_command, locale
        assert await app.bot.tree.interaction_check(i) is False
        assert i.replies[0].startswith(start_of_text) and i.private == [True], i.replies
    i = Click(HOME)
    i.type, i.guild_locale = discord.InteractionType.autocomplete, "en-US"
    assert await app.bot.tree.interaction_check(i) is False and not i.replies
    app.bot._connection.user = types.SimpleNamespace(id=1)
    with contextlib.redirect_stdout(io.StringIO()) as out:
        await app.on_ready()
    assert "Logged in" in out.getvalue() and not app.heartbeat.is_running(), "no sign of life, so the alarm goes off"
    await admin.close()


async def check_a_swap_under_a_running_bot_is_noticed(dbs):
    """A database that comes back under the same name, after all old connections were lost."""
    url, identity, admin = await ready_database(dbs)
    error, _ = await start(url, identity)
    assert error is None
    live, pool = dbs.made[-1], app.bot.pg_pool
    hub = await asyncpg.connect(dbs.dsn("template1", admin=True))
    await admin.close()
    await hub.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = $1", live)
    await hub.execute(f"ALTER DATABASE {live} RENAME TO {live}_old")
    dbs.made[-1] = f"{live}_old"
    await hub.execute(f"CREATE DATABASE {live} OWNER {dbs.role} TEMPLATE {live}_old")
    dbs.made.append(live)
    for marked, expected in ((False, checks.Unsafe), (True, checks.Quarantined)):
        if marked:
            await hub.execute(f"ALTER DATABASE {live} SET crownle.quarantine = 'verified'")
        for _ in range(3):
            try:
                async with pool.acquire() as conn:
                    got = await conn.fetchval("SELECT COUNT(*) FROM scores")
                raise AssertionError(f"read {got}")
            except expected:
                break
            except (asyncpg.PostgresConnectionError, asyncpg.InterfaceError, OSError):
                pass                                        # the old connection, now gone
        else:
            raise AssertionError("never got as far as a new connection")
    await hub.close()
    await stop()


RUN = """
import os, runpy, sys
import discord
async def static_login(self, token):
    self.token = token
    return {"id": "1", "username": "Crownle", "discriminator": "0", "avatar": None}
discord.http.HTTPClient.static_login = static_login
async def application_info(self):
    return {"id": "1", "name": "", "description": "", "icon": None, "flags": 0, "bot_public": False,
            "bot_require_code_grant": False, "verify_key": "", "summary": "",
            "owner": {"id": "1", "username": "x", "discriminator": "0", "avatar": None}}
discord.http.HTTPClient.application_info = application_info
async def sync(self, guild=None):
    return self.get_commands()
discord.app_commands.CommandTree.sync = sync
async def connect(self, *, reconnect=True):
    print("CONNECTED", flush=True)
    exec(os.environ["THEN"])
discord.Client.connect = connect
runpy.run_path("bot.py", run_name="__main__")
"""


async def run_bot(url, identity, then="", token="synthetic", home=None, args=()):
    """The whole program in a process of its own, as systemd starts it. (status, output)"""
    env = {k: os.environ[k] for k in ("PATH", "PYTHONPATH", "TEST_ADMIN_DSN")}
    env |= {"DATABASE_URL": url, "DATABASE_IDENTITY": identity, "THEN": then or "pass"}
    if token:
        env["DISCORD_BOT_TOKEN"] = token
    env["HOME"] = home or tempfile.mkdtemp()    # where the lock is
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", RUN, *args, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out = (await asyncio.wait_for(process.communicate(), 60))[0].decode()
    return process.returncode, out


async def check_the_exit_status_tells_systemd_what_to_do(dbs):
    url, identity, admin = await ready_database(dbs)
    nowhere = url.replace("@db:", "@db:1")      # a port nobody listens on
    cases = {
        "asked to stop": (0, "CONNECTED", run_bot(url, identity, "raise KeyboardInterrupt")),
        "wrong database": (78, "Not starting", run_bot(url, "1/2")),
        "no token": (1, "has stopped", run_bot(url, identity, token=None)),
        "no database server": (1, "has stopped", run_bot(nowhere, identity)),
        "Discord refuses": (1, "has stopped", run_bot(url, identity, "raise discord.PrivilegedIntentsRequired(None)")),
        "a crash later": (1, "has stopped", run_bot(url, identity, "raise RuntimeError('crash')")),
    }
    for (name, (status, words, _)), (got, out) in zip(cases.items(), await asyncio.gather(*(c[2] for c in cases.values()))):
        assert got == status and words in out, (name, got, out[-900:])
        assert ("CONNECTED" in out) == (name in ("asked to stop", "Discord refuses", "a crash later")), name
    # Two at the same moment for one account: one runs, the other leaves before it touches anything.
    home = tempfile.mkdtemp()
    both = sorted(await asyncio.gather(*(run_bot(url, identity, "__import__('time').sleep(4)", home=home) for _ in "ab")))
    assert [b[0] for b in both] == [0, 1] and "CONNECTED" in both[0][1], both
    assert both[1][1].strip() == "⛔ Another bot is already running on this account.", both[1][1]
    await admin.close()


async def check_the_check_goes_as_far_as_discord_and_no_further(dbs):
    """`bot.py --check`, which ops/upgrade.sh relies on: 0 only if the bot would have connected."""
    url, identity, admin = await ready_database(dbs)
    before = await structure(admin), [await admin.fetch(f"SELECT * FROM {t}") for t in GUILD_TABLES]

    async def check(url=url, identity=identity, **more):
        return await run_bot(url, identity, args=["--check"], **more)

    status, out = await check()
    assert status == 0 and "Startup checks passed" in out and "CONNECTED" not in out, out[-900:]
    assert (await structure(admin), [await admin.fetch(f"SELECT * FROM {t}") for t in GUILD_TABLES]) == before
    for (got, out), (wanted, words) in zip(await asyncio.gather(
            check(identity="1/2"), check(url=url.replace("@db:", "@db:1")), check(token=None)),
            ((78, "Not starting"), (1, "has stopped"), (1, "has stopped"))):
        assert got == wanted and words in out and "CONNECTED" not in out, out[-900:]
    # A bot that is still running holds the lock, so the check can't pass next to it.
    home = tempfile.mkdtemp()
    running = asyncio.create_task(run_bot(url, identity, "__import__('time').sleep(6)", home=home))
    await asyncio.sleep(3)
    status, out = await check(home=home)
    assert status == 1 and "Another bot is already running" in out, out
    await running
    # A quarantined bot goes online to say so. For an upgrade that is a failure.
    await admin.execute(f"ALTER DATABASE {dbs.made[-1]} SET crownle.quarantine = 'verified today'")
    status, out = await check()
    assert status == 78 and "in quarantine" in out and "CONNECTED" not in out, out[-900:]
    await admin.close()


async def main(*only):
    u = urlsplit(os.environ["TEST_ADMIN_DSN"])
    os.environ.update(PGHOST=u.hostname, PGUSER=u.username, PGPASSWORD=u.password)
    for name, check in list(globals().items()):
        if name.startswith("check_") and (not only or name in only):
            async with Databases() as dbs:
                await check(dbs)
            print("ok ", name, flush=True)


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
