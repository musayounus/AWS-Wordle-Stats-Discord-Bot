"""Self-check: starting up, joining and leaving servers, and which messages count.

Run: testing/run.sh -- python test_lifecycle.py

Describes how the bot works today. Where that is known to be wrong, the right behaviour is
in known_defects.py instead.
"""
import asyncio
import contextlib
import datetime
import io
import logging
import os
import socket
import tempfile
import types

import asyncpg
import discord
from discord.ext import tasks

import bot as app
import config
from cogs import server as server_module
from cogs.server import ServerCog, purge_departed_guilds
from test_admin import Click, Server
from test_guild_isolation import (
    ALEX, SAM, TODAY, WORDLE_APP, Channel, Guild, Message, World, kind, summary, user,
)
from testing import doubles
from utils import guild_context as gc, worldwide
from utils.parsing import safe_send

sam = user(SAM, "Sam")
DAY = datetime.timedelta(days=1)


@contextlib.contextmanager
def printed():
    """What the code prints, as the log and its alarms would see it."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        yield out


def refused(error=discord.Forbidden, status=403):
    return error(types.SimpleNamespace(status=status, reason="no"), "no")


def joined(gid, locale="en-US", channels=(), system=None):
    g = Guild(gid)
    g.preferred_locale, g.text_channels, g.system_channel = locale, list(channels), system
    g.me = None
    for c in channels:
        c.guild = g
    return g


def channel(cid, **missing):
    c = Channel(cid)
    c.permissions_for = lambda _me: types.SimpleNamespace(**{
        p: p not in missing for p in ("view_channel", "send_messages", "embed_links", "attach_files")})
    return c


# ── starting up ───────────────────────────────────────────────────────────────

async def check_the_bot_starts_with_every_command(w):
    """The real setup_hook, with only the database and Discord's servers replaced."""
    synced = []

    async def pool():
        return w.pool

    async def sync(guild=None):
        synced.append(guild)
        return app.bot.tree.get_commands()

    real = app.create_db_pool, app.bot.tree.sync
    app.create_db_pool, app.bot.tree.sync = pool, sync
    try:
        with printed() as out:
            await app.setup_hook()
        names = {c.name for c in app.bot.tree.get_commands()}
        assert len(names) == 37 and {"leaderboard", "setup", "delete_my_data"} <= names, names
        assert synced == [None] and app.bot.pg_pool is w.pool
        assert "Slash commands synced" in out.getvalue() and "Startup checks passed" in out.getvalue()
        assert not any(j.is_running() for j in app.bot.get_cog("ServerCog").jobs), "nothing runs before Discord is there"
    finally:
        for name in list(app.bot.extensions):
            await app.bot.unload_extension(name)
        app.create_db_pool, app.bot.tree.sync = real


async def check_the_heartbeat_follows_the_database(w):
    """CloudWatch's alarm counts log lines with the word Heartbeat in them."""
    class Down:
        def acquire(self):
            raise OSError("connection refused")

    class ReadOnly:
        @contextlib.asynccontextmanager
        async def acquire(self):
            async with w.pool.acquire() as conn:
                await conn.execute("SET default_transaction_read_only = on")
                yield conn

    with healthy(w) as jobs:
        for pool, why in ((w.pool, None), (Down(), "Database check failed"), (ReadOnly(), "read-only transaction"),
                          (w.pool, None)):
            app.bot.pg_pool = pool
            assert_signal(await beat(), why)
        # Discord gone, and back: resumed, or with a new session.
        for back in (app.on_resumed, app.on_ready):
            await app.on_disconnect()
            assert_signal(await beat(), "no connection to Discord")
            with printed():
                await back()
            assert_signal(await beat(), None)
        # A job that ended, and one that never gets any further.
        for change, why in (({"running": False}, "close_days has stopped"),
                            ({"next_iteration": REAL_NOW() - 2 * HOUR}, "close_days is stuck"),
                            ({"next_iteration": REAL_NOW() - HOUR / 2}, None), ({"next_iteration": None}, None)):
            before = dict(vars(jobs[0]))
            vars(jobs[0]).update(change)
            assert_signal(await beat(), why)
            vars(jobs[0]).update(before)


@contextlib.contextmanager
def at(moment):
    """The bot's own clock, for what has been going on for a while."""
    real = discord.utils.utcnow
    discord.utils.utcnow = lambda: moment
    try:
        yield
    finally:
        discord.utils.utcnow = real


async def check_a_job_that_keeps_failing_withholds_the_signal(w):
    """The jobs report their errors and go on, so being scheduled says nothing about their work."""
    bot = types.SimpleNamespace(pg_pool=w.pool, guilds=[Guild(5020), Guild(5021)], dispatch=lambda *_: None)
    cog, minute, start, fails = ServerCog(bot), datetime.timedelta(minutes=1), REAL_NOW(), set()
    cog.jobs = ()       # started here, one run at a time

    async def close(_bot):
        if gc.current_guild_id() in fails:
            raise RuntimeError("broken")

    async def purge(_pool):
        if "purge" in fails:
            raise asyncpg.CannotConnectNowError("starting up")
        return 0

    async def catch_up():
        if "catch up" in fails:
            raise RuntimeError("broken")

    cog.catch_up = catch_up
    real = server_module.close_day, server_module.purge_departed_guilds
    server_module.close_day, server_module.purge_departed_guilds = close, purge
    runs = {"close_days": lambda: ServerCog.close_days.coro(cog), "purge_departed": lambda: ServerCog.purge_departed.coro(cog),
            "settle_in": lambda: ServerCog.settle_in.coro(cog)}

    async def run(name, after):
        with at(start + after), printed() as out:
            await runs[name]()
        return out.getvalue()

    async def signal(after):
        with healthy(w) as jobs, at(start + after):
            app.bot.get_cog("ServerCog").failing = cog.failing
            for job in jobs:
                job.next_iteration = start + after + HOUR
            return await beat()

    try:
        # One server of two is enough: nobody else would notice that its days are never finished.
        for name, broken in (("close_days", 5021), ("purge_departed", "purge"), ("settle_in", "catch up")):
            fails.add(broken)
            for minutes in (0, 30, 60):
                assert "failed" in await run(name, minutes * minute)
                assert_signal(await signal(minutes * minute), None)     # it may still pass by itself
            await run(name, 90 * minute)
            assert_signal(await signal(90 * minute), f"{name} has been failing since {start:%H:%M} UTC")
            fails.clear()
            assert "failed" not in await run(name, 95 * minute)
            assert_signal(await signal(95 * minute), None)
            # A new failure starts a new count: what was over doesn't add up.
            fails.add(broken)
            await run(name, 100 * minute)
            assert_signal(await signal(155 * minute), None)
            assert_signal(await signal(161 * minute), "has been failing since")
            fails.clear()
            await run(name, 165 * minute)
        # No servers, or nothing to do, is not a failure.
        bot.guilds = []
        await run("close_days", 170 * minute)
        assert_signal(await signal(300 * minute), None)
    finally:
        server_module.close_day, server_module.purge_departed_guilds = real


async def check_an_outage_of_the_worldwide_results_raises_no_alarm(w):
    """Somebody else's website. Everything works without it."""
    async def unreachable():
        raise OSError("the site is down")

    cog, real = ServerCog(w.bot), worldwide.download
    worldwide.download = unreachable
    try:
        for hours in range(0, 72, 24):
            with at(REAL_NOW() + hours * HOUR), printed() as out:
                await ServerCog.update_worldwide.coro(cog)
            assert "No worldwide results today" in out.getvalue()
    finally:
        worldwide.download = real
    assert not cog.failing
    with healthy(w):
        app.bot.get_cog("ServerCog").failing = cog.failing
        assert_signal(await beat(), None)


async def check_systemd_is_told_only_when_the_bot_works(w):
    """What ops/upgrade.sh takes as its success: see Type=notify in ops/crownle.service."""
    address = os.path.join(tempfile.mkdtemp(), "notify")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as systemd, healthy(w) as jobs:
        systemd.bind(address)
        systemd.setblocking(False)

        def told():
            try:
                return systemd.recv(100)
            except BlockingIOError:
                return None

        await beat()
        assert told() is None, "only if systemd has asked"
        os.environ["NOTIFY_SOCKET"] = address
        try:
            jobs[0].running = False
            assert_signal(await beat(), "has stopped")
            assert told() is None
            jobs[0].running = True
            await app.on_disconnect()
            with printed():
                await app.on_ready()
            assert told() is None, "logging in is not yet working"
            assert_signal(await beat(), None)
            assert told() == b"READY=1" and told() is None
        finally:
            del os.environ["NOTIFY_SOCKET"]


REAL_NOW, HOUR = discord.utils.utcnow, datetime.timedelta(hours=1)


class Job:
    def __init__(self, name):
        self.coro, self.running = types.SimpleNamespace(__name__=name), True
        self.next_iteration = REAL_NOW() + HOUR

    def is_running(self):
        return self.running


@contextlib.contextmanager
def healthy(w):
    """The bot as it is while everything works, except that its jobs are stand-ins."""
    jobs = [Job(n) for n in ("close_days", "purge_departed", "update_worldwide")]
    real = app.bot.get_cog
    app.bot.get_cog = {"ServerCog": types.SimpleNamespace(jobs=jobs, failing={})}.get
    app.bot.pg_pool, app.bot.connected = w.pool, True
    app.bot._connection.user = types.SimpleNamespace(id=1)
    try:
        yield jobs
    finally:
        app.bot.get_cog, app.bot.pg_pool, app.bot.connected = real, w.pool, False


async def beat():
    with printed() as out:
        await app.heartbeat.coro()
    return out.getvalue()


def assert_signal(said, why):
    assert ("Heartbeat" in said) == (why is None) and (why or "") in said, (why, said)


async def check_jobs_wait_until_the_bot_has_caught_up(w):
    """And catching up is tried again until it works, with no sign of life until then."""
    told, tries = [], []
    bot = types.SimpleNamespace(pg_pool=w.pool, guilds=[], dispatch=told.append)
    cog = ServerCog(bot)

    async def catch_up():
        tries.append([j.is_running() for j in cog.jobs])
        if len(tries) < 3:
            raise asyncpg.CannotConnectNowError("the database system is starting up")

    cog.catch_up = catch_up
    cog.settle_in.change_interval(seconds=0)
    with printed() as out:
        await cog.on_ready()
        task = cog.settle_in.get_task()
        await cog.on_ready()
        assert cog.settle_in.get_task() is task, "one at a time"
        assert not any(j.is_running() for j in cog.jobs)
        await asyncio.wait_for(task, 5)
    assert tries == [[False] * 3] * 3 and told == ["settled_in"], (tries, told)
    assert out.getvalue().count("Catching up failed") == 2
    assert all(j.is_running() for j in cog.jobs)
    # A new session later catches up again and leaves the running jobs alone.
    running = [j.get_task() for j in cog.jobs]
    await cog.on_ready()
    await asyncio.wait_for(cog.settle_in.get_task(), 5)
    assert len(tries) == 4 and [j.get_task() for j in cog.jobs] == running
    await cog.cog_unload()
    await asyncio.gather(*running, return_exceptions=True)
    assert not any(j.is_running() for j in cog.jobs)


async def check_database_errors_do_not_end_the_worldwide_updates(w):
    """The real scheduled loop, with its waiting times shortened. Each error hits three times."""
    class AtOnce:
        def delay(self):
            waits.append(1)
            return 0

    async def after(error):
        tries, updated = [], asyncio.Event()

        class FailsAtFirst:
            def acquire(self):
                tries.append(1)
                if len(tries) <= 3:
                    raise error
                return w.pool.acquire()

        async def refresh(_conn):
            updated.set()

        loop = ServerCog(types.SimpleNamespace(pg_pool=FailsAtFirst())).update_worldwide
        loop.change_interval(seconds=0)
        real = server_module.refresh, tasks.ExponentialBackoff
        server_module.refresh, tasks.ExponentialBackoff = refresh, AtOnce
        try:
            with printed() as out:
                running, done = loop.start(), asyncio.create_task(updated.wait())
                await asyncio.wait({running, done}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
                assert updated.is_set() and not running.done(), f"{error!r} ended it"
                loop.cancel()
                done.cancel()
                await asyncio.gather(running, done, return_exceptions=True)
        finally:
            server_module.refresh, tasks.ExponentialBackoff = real
        return out.getvalue()

    logging.disable(logging.CRITICAL)
    try:
        for error, retried in (
            (OSError("refused"), True), (asyncio.TimeoutError(), True),
            (asyncpg.ConnectionDoesNotExistError("connection lost"), True), (asyncpg.InterfaceError("pool is closing"), True),
            (asyncpg.TooManyConnectionsError("too many clients"), True), (asyncpg.CannotConnectNowError("starting up"), True),
            (asyncpg.AdminShutdownError("terminating connection"), True), (asyncpg.DiskFullError("no space"), True),
            (asyncpg.DeadlockDetectedError("deadlock"), True),
            # A mistake in the code is shown each time, and waits for the next regular run.
            (asyncpg.UndefinedColumnError("no such column"), False), (KeyError("mistake"), False),
        ):
            waits = []
            said = await after(error)
            assert (len(waits), said.count("Updating the worldwide results failed")) == ((3, 0) if retried else (0, 3)), error
            assert retried or type(error).__name__ in said
    finally:
        logging.disable(logging.NOTSET)


# ── joining and leaving ───────────────────────────────────────────────────────

async def check_joining_for_the_first_time(w):
    cog, (shut, open_) = ServerCog(w.bot), (channel(1, send_messages=1), channel(2))
    w.bot.guilds = []
    await cog.on_guild_join(joined(5001, "es-ES", [shut, open_], system=shut))
    s = await gc.get_settings(w.pool, 5001)
    assert (s.language, s.left_at, s.post_mode, s.allow_paste) == ("es", None, "balanced", True)
    assert not shut.sent and len(open_.sent) == 1, "the first channel it may post in"
    await cog.on_guild_join(joined(5002, "ja", [shut]))
    assert (await gc.get_settings(w.pool, 5002)).language == "en" and not shut.sent


async def check_leaving_and_coming_back(w):
    cog, ch = ServerCog(w.bot), channel(3)
    w.bot.guilds = []
    await gc.update_settings(w.pool, 5003, language="fr", timezone="Europe/Paris")
    await cog.on_guild_remove(joined(5003))
    assert (await gc.get_settings(w.pool, 5003)).left_at == doubles.NOW
    await cog.on_guild_join(joined(5003, "de", [ch]))
    s = await gc.get_settings(w.pool, 5003)
    assert (s.left_at, s.language, s.timezone) == (None, "fr", "Europe/Paris"), "their choices stay"


async def check_changes_while_offline_are_noticed(w):
    for gid, left in ((5004, doubles.NOW - 5 * DAY), (5005, None)):
        await gc.update_settings(w.pool, gid, left_at=left)
    async with w.pool.acquire() as c:
        known = {r[0] for r in await c.fetch("SELECT guild_id FROM guild_settings WHERE left_at IS NULL")}
    w.bot.guilds = [Guild(g) for g in known - {5005} | {5004, 5006}]
    await ServerCog(w.bot).catch_up()
    for gid, left in ((5004, None), (5005, doubles.NOW), (5006, None)):
        assert (await gc.get_settings(w.pool, gid)).left_at == left, gid


async def check_a_server_is_purged_after_thirty_days(w):
    second = datetime.timedelta(seconds=1)
    for gid, left in ((5007, 30 * DAY + second), (5008, 30 * DAY), (5009, 29 * DAY)):
        s = Server(w, gid)
        await s.sql("INSERT INTO opt_outs (user_id) VALUES (1)")
        await gc.update_settings(w.pool, gid, left_at=doubles.NOW - left)
    assert await purge_departed_guilds(w.pool) == 1
    async with w.pool.acquire() as c:
        kept = {r[0] for r in await c.fetch("SELECT guild_id FROM guild_settings")}
    assert 5007 not in kept and {5008, 5009} <= kept
    # Look with the purged server in context, without creating its settings again.
    with gc.using(gc.GuildSettings(guild_id=5007)):
        async with w.pool.acquire() as c:
            assert await c.fetchval("SELECT COUNT(*) FROM opt_outs") == 0
    for gid in (5008, 5009):
        await gc.update_settings(w.pool, gid, left_at=None)


async def check_one_servers_failure_stops_no_other(w):
    seen, real = [], server_module.close_day

    async def close(_bot):
        seen.append(gc.current_guild_id())
        if gc.current_guild_id() == 5010:
            raise RuntimeError("broken")

    w.bot.guilds = [Guild(5010), Guild(5011)]
    server_module.close_day = close
    try:
        with printed() as out:
            await ServerCog.close_days.coro(ServerCog(w.bot))
    finally:
        server_module.close_day = real
    assert seen == [5010, 5011] and "Closing the day failed for 5010" in out.getvalue()

    async def purge(_pool):
        raise RuntimeError("broken")

    real, server_module.purge_departed_guilds = server_module.purge_departed_guilds, purge
    try:
        with printed() as out:
            await ServerCog.purge_departed.coro(ServerCog(w.bot))
        assert "Purge failed" in out.getvalue()
    finally:
        server_module.purge_departed_guilds = real


async def check_setup(w):
    s, cog = Server(w, 5012), ServerCog(w.bot)

    async def setup(**options):
        i = Click(s.gid)
        await gc.enter_guild(w.pool, s.gid)
        await ServerCog.setup_command.callback(cog, i, **options)
        return i, await gc.get_settings(w.pool, s.gid)

    i, before = await setup()
    assert i.private == [True] and before == await gc.get_settings(w.pool, s.gid), "just looking"
    i, after = await setup(timezone="Mars/Olympus")
    assert "don't know the timezone" in i.replies[0] and after == before
    shut, open_ = channel(7, embed_links=1), channel(8)
    for c in (shut, open_):
        c.guild, c.mention = types.SimpleNamespace(me=None), "#here"
    i, after = await setup(channel=shut, language=types.SimpleNamespace(value="fr"))
    assert "Embed Links" in i.replies[0] and after == before, "all or nothing"
    _, after = await setup(channel=open_, timezone="Asia/Tokyo", pasted_results=False,
                           posts=types.SimpleNamespace(value="quiet"))
    assert (after.post_channel_id, after.timezone, after.allow_paste, after.post_mode) == (
        8, "Asia/Tokyo", False, "quiet")
    gc.forget_settings(s.gid)
    assert await gc.get_settings(w.pool, s.gid) == after, "saved, not only remembered"


# ── which messages count ──────────────────────────────────────────────────────

def shared(g, ch, who, text):
    """A result posted with the Wordle app's share button: no text, only components."""
    m = Message(g, ch, WORDLE_APP, "", doubles.NOW)
    m.components = [types.SimpleNamespace(children=[types.SimpleNamespace(content=text)])]
    m.interaction_metadata = types.SimpleNamespace(user=who, created_at=doubles.NOW)
    return m


async def check_shares_from_the_app(w):
    s, ch = Server(w, 5013), Channel(5013)
    g = Guild(s.gid, [sam])
    m = shared(g, ch, sam, f"Wordle {TODAY} 4/6")
    await w.events.on_message(m)
    assert await s.score(sam, TODAY) == 4 and m.reactions == ["✅"] and not ch.sent
    await w.events.on_message(shared(g, ch, None, f"Wordle {TODAY} 1/6"))
    assert await s.score(sam, TODAY) == 4, "nobody to credit"
    await gc.update_settings(w.pool, s.gid, post_mode="lively")
    await w.events.on_message(shared(g, ch, user(ALEX, "Alex"), f"Wordle {TODAY} 5/6"))
    assert "daily board" not in map(kind, ch.sent) and "Leaderboard" in ch.sent[-1].title


async def check_messages_that_must_be_ignored(w):
    s, ch = Server(w, 5014), Channel(5014)
    g, result = Guild(s.gid, [sam]), f"Wordle {TODAY} 3/6"
    header = summary(g, ch, [f"👑 1/6: <@{SAM}>"]).content
    for m in (Message(None, ch, sam, result, doubles.NOW),
              Message(g, ch, w.bot.user, result, doubles.NOW),
              Message(g, ch, user(6, "Other bot", bot=True), result, doubles.NOW),
              Message(g, ch, sam, header, doubles.NOW),
              Message(g, ch, sam, "I love Wordle", doubles.NOW)):
        await w.events.on_message(m)
        assert not m.reactions and not ch.sent, m.content
    assert await s.sql("SELECT * FROM scores") == [] == await s.sql("SELECT * FROM summary_log")


async def check_edits(w):
    s, ch = Server(w, 5015), Channel(5015)
    g = Guild(s.gid, [sam])
    before = Message(g, ch, sam, "Wordle soon", doubles.NOW)
    after = Message(g, ch, sam, f"Wordle {TODAY} 4/6", doubles.NOW)
    await w.events.on_message_edit(after, after)
    assert await s.score(sam, TODAY) == "none", "an embed appearing is not an edit"
    await w.events.on_message_edit(before, after)
    assert await s.score(sam, TODAY) == 4
    better = Message(g, ch, sam, f"Wordle {TODAY} 2/6", doubles.NOW)
    await w.events.on_message_edit(after, better)
    assert await s.score(sam, TODAY) == 4, "the first paste counts"


async def check_testing_mode_only_lets_admins_in(w):
    app.bot.pg_pool = w.pool
    i = Click(5016)
    real = config.TESTING_MODE
    config.TESTING_MODE = True

    async def refuse(_interaction):
        return False

    app._testing_mode_check = refuse      # bot.py only defines it when it starts in that mode
    try:
        assert not await app.bot.tree.interaction_check(i)
    finally:
        config.TESTING_MODE = real
        del app._testing_mode_check
    assert await app.bot.tree.interaction_check(i)


async def check_a_channel_it_cannot_post_in_loses_no_scores(w):
    s, ch = Server(w, 5017), Channel(5017)

    async def send(*_, **__):
        raise refused()

    ch.send = send
    with printed() as out:
        await w.events.on_message(summary(Guild(s.gid, [sam]), ch, [f"👑 3/6: <@{SAM}>"]))
    assert await s.score(sam, TODAY - 1) == 3 and "Could not post" in out.getvalue()
    with printed():
        await safe_send(ch, "x")


async def main():
    async with World() as w:
        for name, check in list(globals().items()):
            if name.startswith("check_"):
                await asyncio.create_task(check(w))
                print("ok ", name)


if __name__ == "__main__":
    asyncio.run(main())
