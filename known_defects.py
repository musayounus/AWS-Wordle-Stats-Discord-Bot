"""Known defects, each reproduced. Not a test suite: nothing here counts as a pass.

Run: testing/run.sh -- python known_defects.py

Every entry states what should happen, and exactly what happens instead. The run fails when
one no longer goes wrong, so its fix has to turn it into an ordinary test, and when one goes
wrong in a new way. The numbers are the rows of the acceptance register. A number that comes
back is another case of the same finding, not another finding.
"""
import asyncio
import contextlib
import datetime
import importlib.metadata
import io
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback
import types
from urllib.parse import urlsplit

import asyncpg
import discord
from discord.ext import tasks

import bot as app
from cogs import server as server_module
from cogs.admin import AdminCog, import_history
from cogs.banned_users import BannedUsersCog
from cogs.monthly_winners import MonthlyWinnersCog
from cogs.privacy import PrivacyCog
from cogs.server import ServerCog, purge_departed_guilds
from db.migrate import migrate
from test_admin import Server, choice
from test_distribution import SAMPLE, drawn
from test_guild_isolation import (
    ALEX, KIM, NOW, SAM, TODAY, UTC, Channel, Guild, Message, World, deliver, kind, summary, user,
)
from test_migrations import HOME, legacy, structure
from testing import doubles
from testing.database import temporary
from utils import awards, parsing, worldwide
from utils import guild_context as gc
from utils.admin_helpers import wordle_date_for_number
from utils.leaderboard import generate_leaderboard_embed

Y = TODAY - 1                               # the puzzle a summary at NOW reports
MARCH_31 = Y + (datetime.date(2027, 3, 31) - wordle_date_for_number(Y)).days
sam, alex, kim = user(SAM, "Sam"), user(ALEX, "Alex"), user(KIM, "Kim")
DEFECTS = []


def defect(number, title, should, today):
    """`today` is what the reproduction returns now, `should` what it returns once fixed."""
    def register(reproduce):
        DEFECTS.append((number, title, should, today, reproduce))
        return reproduce
    return register


# ── helpers ───────────────────────────────────────────────────────────────────

_servers = iter(range(7001, 8000))


def place(w, members=(sam, alex, kim)):
    """A new server with one channel: (Server, Guild, Channel)."""
    s = Server(w, next(_servers))
    g, ch = Guild(s.gid, members), Channel(s.gid)
    w.channels[ch.id] = ch
    return s, g, ch


async def give(s, who, n, attempts, name=None):
    await s.sql("INSERT INTO scores (user_id, username, wordle_number, date, attempts) "
                "VALUES ($1, $2, $3, $4, $5)",
                who.id, name or who.name, n, wordle_date_for_number(n), attempts)


class Hooked:
    """The real pool, with `hook(sql)` awaited before or after each statement."""

    def __init__(self, pool, before=None, after=None):
        self.pool, self.before, self.after = pool, before, after

    @contextlib.asynccontextmanager
    async def acquire(self):
        async with self.pool.acquire() as conn:
            yield _HookedConnection(conn, self)


class _HookedConnection:
    def __init__(self, conn, hooks):
        self._conn, self._hooks = conn, hooks

    def __getattr__(self, name):
        real = getattr(self._conn, name)
        if name not in ("execute", "executemany", "fetch", "fetchrow", "fetchval"):
            return real

        async def call(sql, *args, **kwargs):
            if self._hooks.before:
                await self._hooks.before(sql)
            result = await real(sql, *args, **kwargs)
            if self._hooks.after:
                await self._hooks.after(sql)
            return result
        return call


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


async def a_quarter_of_play(s, g, ch, days):
    """`days` days on record at the end of Q1, and the last summary once it is over everywhere."""
    await gc.update_settings(s.w.pool, s.gid, timezone="America/New_York")
    for back in range(1, days):
        for who, attempts in ((sam, 3), (alex, 4)):
            await give(s, who, MARCH_31 - back, attempts)
    at = datetime.datetime(2027, 4, 1, 12, 30, tzinfo=UTC)      # it closed at 12:00
    await deliver(s.w, summary(
        g, ch, [f"👑 3/6: <@{SAM}>", f"4/6: <@{ALEX}>"], at=at, started=at - datetime.timedelta(hours=10)))
    assert await s.score(sam, MARCH_31) == 3


async def start(pool, broken=None, sync_error=None):
    """Run the real setup_hook, without Discord. True if the bot would go on to connect."""
    async def load(name):
        if name == broken:
            raise RuntimeError("feature is broken")

    async def create():
        return pool

    async def sync(guild=None):
        if sync_error:
            raise sync_error

    with swapped(app, create_db_pool=create), swapped(app.bot, load_extension=load), \
            swapped(app.bot.tree, sync=sync):
        try:
            await app.setup_hook()
            return True
        except Exception:
            return False


# ── data that is lost, comes back or is half written ──────────────────────────

@defect("01", "A server that rejoins while the purge runs loses everything",
        should="1 score left", today="0 scores left")
async def _(w):
    s, _, _ = place(w)
    await give(s, sam, Y, 3)
    await gc.update_settings(w.pool, s.gid, left_at=doubles.NOW - datetime.timedelta(days=31))
    real = server_module.delete_guild

    async def rejoined_first(conn):
        await gc.update_settings(w.pool, s.gid, left_at=None)
        return await real(conn)

    with swapped(server_module, delete_guild=rejoined_first):
        await purge_departed_guilds(w.pool)
    left = len(await s.sql("SELECT * FROM scores"))
    return f"{left} score{'' if left == 1 else 's'} left"


@defect("02", "Deleted results come back with the next /import",
        should="none", today=3)
async def _(w):
    s, g, ch = place(w)
    ch.past = [Message(g, ch, sam, f"Wordle {Y} 3/6", NOW - datetime.timedelta(hours=6))]

    async def run_import():
        with gc.using(await gc.get_settings(w.pool, s.gid)):
            await import_history(w.bot, ch)

    await run_import()
    i = await s.run(PrivacyCog(w.bot), PrivacyCog.delete_my_data)
    await i.view.confirm.callback(i)
    assert await s.score(sam, Y) == "none"
    await run_import()
    return await s.score(sam, Y)


@defect("03", "A restore that fails can leave the database empty or half full",
        should={"empty file": "unchanged", "cut at 10%": "unchanged", "cut at 20%": "unchanged",
                "cut at 50%": "unchanged", "reading stops between two tables": "unchanged"},
        today={"empty file": "0 rows left", "cut at 10%": "0 rows left", "cut at 20%": "0 rows left",
               "cut at 50%": "unchanged", "reading stops between two tables": "1716 rows left"})
async def _(w):
    """The restore() of ops/upgrade.sh itself, with `sudo` reduced to running the command.

    Everything goes through one transaction, and that ends with COMMIT when the input ends.
    Only a cut that leaves a broken row behind, as in the middle of the file, is noticed.
    """
    script = open("ops/upgrade.sh", encoding="utf-8").read()
    body = script[script.index("restore() {"):script.index("\nrollback() {")]
    admin = os.environ["TEST_ADMIN_DSN"]
    u = urlsplit(admin)
    env = {"PATH": os.environ["PATH"], "PGHOST": u.hostname, "PGUSER": u.username,
           "PGPASSWORD": u.password}

    def shell(text):
        return subprocess.run(
            ["bash", "-c", "set -euo pipefail\nsudo() { shift 2; \"$@\"; }\n" + text],
            env=env, capture_output=True, timeout=30)

    async def everything(name):
        """Each row of each table, the sequences, and the schema with its row policies."""
        c = await asyncpg.connect(w.dbs.dsn(name, admin=True))
        try:
            tables = [r[0] for r in await c.fetch(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1")]
            return {
                "rows": {t: sorted(r[0] for r in await c.fetch(f'SELECT t::text FROM "{t}" t')) for t in tables},
                "sequences": sorted(map(str, await c.fetch(
                    "SELECT sequencename::text, last_value FROM pg_sequences WHERE schemaname = 'public'"))),
                **dict(zip(("columns", "constraints", "indexes", "policies", "row security"), await structure(c))),
            }
        finally:
            await c.close()

    # A migrated database with a row in every table, and enough scores to cut through.
    conn = await legacy(w.dbs)
    await conn.execute("INSERT INTO scores (user_id, username, wordle_number, date, attempts) "
                       "SELECT 9, md5(n::text), n, DATE '2021-06-19' + n, 4 FROM generate_series(1, 1700) n")
    await migrate(conn, HOME)
    await conn.close()
    name, found = w.dbs.made[-1], {}
    before = await everything(name)
    async with asyncpg.create_pool(admin, min_size=1, max_size=1) as owner, \
            temporary(owner, "ROLE", "wordleadmin"):      # the name that script expects
        try:
            with tempfile.TemporaryDirectory() as folder:
                whole = f"{folder}/whole"
                made = shell(f"pg_dump -Fc --no-acl {name} > {whole}")
                assert made.returncode == 0, made.stderr
                # The function works with a good backup, so a difference below is the damage.
                done = shell(f"DB={name}\n{body}\nrestore {whole}")
                assert done.returncode == 0 and await everything(name) == before, done.stderr
                data = open(whole, "rb").read()
                stops = ("sudo() { shift 2; if [ $1 = pg_restore ]; then "
                         "\"$@\" | sed '/^COPY public.summary_log /,$d'; return 1; else \"$@\"; fi; }\n")
                for label, size, setup in (
                    ("empty file", 0, ""), ("cut at 10%", 0.1, ""), ("cut at 20%", 0.2, ""),
                    ("cut at 50%", 0.5, ""), ("reading stops between two tables", 1, stops),
                ):
                    with open(f"{folder}/part", "wb") as f:
                        f.write(data[:int(len(data) * size)])
                    failed = shell(f"{setup}DB={name}\n{body}\nrestore {folder}/part")
                    assert failed.returncode != 0, label
                    after = await everything(name)
                    parts = [part for part in before if after[part] != before[part]]
                    found[label] = f"{sum(map(len, after['rows'].values()))} rows left" if parts else "unchanged"
                    print(f"    {label}: " + (", ".join(parts) + " differ" if parts else "identical"))
                    if parts:
                        assert shell(f"DB={name}\n{body}\nrestore {whole}").returncode == 0
                        assert await everything(name) == before
        finally:
            c = await asyncpg.connect(w.dbs.dsn(name, admin=True))
            await c.execute("DROP OWNED BY wordleadmin")        # in the database made above
            await c.close()
    return found


@defect("08", "A crash between recording a summary and posting it loses that day's board for good",
        should=["daily board"], today=[])
async def _(w):
    _, g, ch = place(w)
    m = summary(g, ch, [f"👑 3/6: <@{SAM}>"])

    async def crash(*_):
        raise RuntimeError("killed here")

    with swapped(parsing, post_day_results=crash), contextlib.suppress(RuntimeError):
        await w.events.on_message(m)
    await w.events.on_message(m)        # read again after the restart
    return [kind(p) for p in ch.sent]


@defect("10", "/add_scores can stop half way and leave a fail out of the fails table",
        should="nothing stored", today="a score without its fail")
async def _(w):
    s, _, _ = place(w)

    async def lose_connection(sql):
        if "INSERT INTO fails" in sql:
            raise asyncpg.ConnectionDoesNotExistError("connection lost")

    bot = types.SimpleNamespace(pg_pool=Hooked(w.pool, before=lose_connection))
    with contextlib.suppress(asyncpg.ConnectionDoesNotExistError):
        await s.run(AdminCog(bot), AdminCog.add_scores, sam, Y, choice("X"))
    return {("none", 0): "nothing stored", (None, 0): "a score without its fail"}[
        await s.score(sam, Y), len(await s.holders("fails", Y))]


@defect("CC-01", "A summary posted while the bot was down is never read",
        should=3, today="none")
async def _(w):
    s, g, ch = place(w)
    await gc.update_settings(w.pool, s.gid, last_channel_id=ch.id)
    ch.past, g.text_channels = [summary(g, ch, [f"👑 3/6: <@{SAM}>"])], [ch]
    w.bot.guilds = [g]
    await ServerCog(w.bot).on_ready()
    return await s.score(sam, Y)


@defect("CC-11", "A slow first read of the settings replaces a newer choice",
        should="fr", today="en")
async def _(w):
    s, _, _ = place(w)
    read, go_on = asyncio.Event(), asyncio.Event()

    async def pause(sql):
        if sql.startswith("SELECT * FROM guild_settings"):
            read.set()
            await go_on.wait()

    slow = asyncio.create_task(gc.get_settings(Hooked(w.pool, after=pause), s.gid))
    await read.wait()
    await gc.update_settings(w.pool, s.gid, language="fr")
    go_on.set()
    await slow
    return (await gc.get_settings(w.pool, s.gid)).language


# ── scores ────────────────────────────────────────────────────────────────────

@defect("05", "Everyone below 15th place is told they are #1",
        should="⬇️ Your Rank: #16 P16", today="⬇️ Your Rank: #1 P16")
async def _(w):
    s, _, _ = place(w)
    for n in range(1, 17):
        for day in range(16):       # each player a little worse than the one before
            await give(s, user(100 + n, f"P{n:02}"), Y - day, 4 if day < n else 3)
    with gc.using(await gc.get_settings(w.pool, s.gid)):
        board = await generate_leaderboard_embed(w.bot, user_id=116, season="all")
    return board.fields[-1].name


@defect("06", "The same messages give another score when imported than when read live",
        should=(3, 3), today=(3, 4))
async def _(w):
    found = []
    for live in (True, False):
        s, g, ch = place(w)
        ch.past = [Message(g, ch, alex, f"Wordle {Y} 4/6", NOW - datetime.timedelta(hours=6)),
                   summary(g, ch, [f"👑 3/6: <@{ALEX}>"])]
        if live:
            for m in ch.past:
                await w.events.on_message(m)
        else:
            with gc.using(await gc.get_settings(w.pool, s.gid)):
                await import_history(w.bot, ch)
        found.append(await s.score(alex, Y))
    return tuple(found)


@defect("07", "3/60 is read as 3/6", should=None, today=(2000, 3))
async def _(_w):
    return parsing.find_result("Wordle 2,000 3/60")


@defect("07", "Quoting someone's result records it as one's own", should=None, today=(2000, 1))
async def _(_w):
    return parsing.find_result("> Wordle 2,000 1/6\nhow?!")


@defect("07", "Pastes count for twelve hours after the puzzle closed everywhere",
        should=(True, False, False), today=(True, True, True))
async def _(_w):
    close = datetime.datetime.combine(
        wordle_date_for_number(Y + 1), datetime.time(12), UTC)
    second = datetime.timedelta(seconds=1)
    return tuple(parsing.is_timely(Y, at) for at in (
        close - second, close, close + datetime.timedelta(hours=12) - second))


@defect("11", "Voiding the winner leaves the day without a visible crown",
        should={ALEX, KIM}, today={SAM})
async def _(w):
    s, _, _ = place(w)
    cog = AdminCog(w.bot)
    await s.run(cog, AdminCog.add_scores, sam, Y, choice(2), crown=True)
    for who in (alex, kim):
        await s.run(cog, AdminCog.add_scores, who, Y, choice(3))
    await s.run(cog, AdminCog.void_user_wordle, sam, Y)
    return await s.holders("crowns", Y)


@defect("12", "When a co-winner deletes their data, an empty import makes the other a solo winner",
        should=set(), today={SAM})
async def _(w):
    s, g, ch = place(w)
    await w.events.on_message(summary(g, ch, [f"👑 3/6: <@{SAM}> <@{ALEX}>"]))
    i = await s.run(PrivacyCog(w.bot), PrivacyCog.delete_my_data, True)
    i.user = alex
    await i.view.confirm.callback(i)
    with gc.using(await gc.get_settings(w.pool, s.gid)):
        await import_history(w.bot, ch)
    return await s.holders("uncontended_crowns", Y)


@defect("15a", "Impossible results in a summary are stored",
        should=[(KIM, 4)], today=[(SAM, 7), (KIM, 4), (ALEX, 0)])
async def _(w):
    s, g, ch = place(w)
    await w.events.on_message(summary(g, ch, [f"7/6: <@{SAM}>", f"4/6: <@{KIM}>", f"0/6: <@{ALEX}>"]))
    return await s.sql("SELECT user_id, attempts FROM scores ORDER BY attempts DESC")


@defect("16a", "Two players called Alex in one summary: one result is lost, or both if neither played before",
        should=([3, 5], [3, 5]), today=([5], []))
async def _(w):
    found = []
    for known in (True, False):
        one, two = user(71, "Alex"), user(72, "Alex")
        s, g, ch = place(w, [one, two])
        if known:
            await give(s, one, Y - 9, 4)
        await w.events.on_message(summary(g, ch, ["👑 3/6: @Alex", "5/6: @Alex"]))
        found.append([r[0] for r in await s.sql(
            "SELECT attempts FROM scores WHERE wordle_number = $1 ORDER BY attempts", Y)])
    return tuple(found)


@defect("CC-12", "With pasting off, an administrator's paste counts for any old puzzle",
        should="none", today=1)
async def _(w):
    s, g, ch = place(w)
    await gc.update_settings(w.pool, s.gid, allow_paste=False)
    admin = user(SAM, "Sam", admin=True)
    await w.events.on_message(Message(g, ch, admin, "Wordle 1900 1/6", NOW))
    return await s.score(sam, 1900)


# ── boards and awards ─────────────────────────────────────────────────────────

@defect("09a", "A day's ranking already contains the next puzzle",
        should=1, today=2)
async def _(w):
    s, g, ch = place(w)
    await w.events.on_message(Message(g, ch, alex, f"Wordle {TODAY} 1/6", NOW))
    await w.events.on_message(summary(g, ch, [f"👑 3/6: <@{SAM}>", f"4/6: <@{ALEX}>"]))
    return (await s.sql("SELECT games_played FROM leaderboard_snapshots "
                        "WHERE wordle_number = $1 AND user_id = $2", Y, ALEX))[0][0]


@defect("09b", "A quarter's awards are announced while its last puzzle is still open",
        should=False, today=True)
async def _(w):
    s, g, ch = place(w)
    for back in range(1, 20):                                   # so only the time is wrong
        await give(s, sam, MARCH_31 - back, 3)
    at = datetime.datetime(2027, 3, 31, 21, 5, tzinfo=UTC)      # five past midnight in Riyadh
    await deliver(w, summary(g, ch, [f"👑 3/6: <@{SAM}>"], at=at))      # open until 1 April, 12:00 UTC
    assert await s.score(sam, MARCH_31) == 3
    return "quarter awards" in [kind(p) for p in ch.sent]


@defect("CC-05", "Six days of play are enough for a quarter's awards",
        should=False, today=True)
async def _(w):
    s, g, ch = place(w)
    await a_quarter_of_play(s, g, ch, days=6)                   # the rule is seven
    return "quarter awards" in [kind(p) for p in ch.sent]


@defect("13", "Best Solve goes to a failed game that beat nobody",
        should=[], today=[("X", 0.0)] * 4)
async def _(w):
    s, _, _ = place(w)
    for n in range(4):
        await give(s, user(81 + n, "P"), Y, None)
    day = wordle_date_for_number(Y)
    with gc.using(await gc.get_settings(w.pool, s.gid)):
        async with w.pool.acquire() as c:
            return [(r["attempts"] or "X", float(r["metric"]))
                    for r in await awards.best_solve(c, day, day + datetime.timedelta(days=1))]


@defect("14", "A group that did slightly better than the world is told it lost",
        should="Dead level with the world.", today="The world won by 0.02.")
async def _(w):
    s, _, _ = place(w)
    with gc.using(await gc.get_settings(w.pool, s.gid)):
        return worldwide.group_line(Y, 4.02, {"average": 4.04}).split("**. ")[1]


@defect("22", "`month:January` just after midnight on 1 January shows last year's",
        should=["#1 New"], today=["#1 Old"])
async def _(w):
    """The server is in Riyadh, where the year has changed. The database's year has not.

    The year comes from the database, so this is the same boundary whenever it runs.
    """
    s, _, _ = place(w)
    await gc.update_settings(w.pool, s.gid, timezone="Asia/Riyadh")
    year = int((await s.sql("SELECT EXTRACT(YEAR FROM CURRENT_DATE)"))[0][0])
    for name, who, first in (("Old", sam, year), ("New", alex, year + 1)):
        await give(s, who, Y + (datetime.date(first, 1, 1) - wordle_date_for_number(Y)).days, 3, name=name)
    with doubles.clock_at(datetime.datetime(year, 12, 31, 21, 30, tzinfo=UTC)), \
            gc.using(await gc.get_settings(w.pool, s.gid)):
        board = await generate_leaderboard_embed(w.bot, month=1)
    return [f.name for f in board.fields]


@defect("CC-04", "After a rename, boards keep the name that is last in the alphabet",
        should="#1 Ann", today="#1 Zed")
async def _(w):
    s, _, _ = place(w)
    await give(s, sam, Y - 1, 3, name="Zed")
    await give(s, sam, Y, 3, name="Ann")
    with gc.using(await gc.get_settings(w.pool, s.gid)):
        return (await generate_leaderboard_embed(w.bot, season="all")).fields[0].name


# ── posting ───────────────────────────────────────────────────────────────────

@defect("CC-02", "A summary that arrives after the noon fallback posts the same day again",
        should=1, today=2)
async def _(w):
    s, g, ch = place(w)
    await gc.update_settings(w.pool, s.gid, timezone="UTC", last_channel_id=ch.id)
    await give(s, alex, Y, 4)
    midnight = NOW.replace(hour=0, minute=0)
    with gc.using(await gc.get_settings(w.pool, s.gid)):
        assert await parsing.close_day(w.bot, now=midnight + datetime.timedelta(hours=13))
    await w.events.on_message(summary(
        g, ch, [f"👑 3/6: <@{SAM}>"], at=midnight + datetime.timedelta(hours=14),
        started=midnight - datetime.timedelta(hours=1)))
    assert await s.score(sam, Y) == 3
    return [kind(p) for p in ch.sent].count("daily board")


@defect("19", "While Discord is slow, no other result in that server can be stored",
        should="stored", today="waiting")
async def _(w):
    s, g, ch = place(w)
    posting, go_on = asyncio.Event(), asyncio.Event()

    async def slow(*_, **__):
        posting.set()
        await go_on.wait()

    ch.send = slow
    first = asyncio.create_task(w.events.on_message(summary(g, ch, [f"👑 3/6: <@{SAM}>"])))
    await posting.wait()
    second = asyncio.create_task(w.events.on_message(
        Message(g, Channel(1), kim, f"Wordle {TODAY} 4/6", NOW)))
    await asyncio.wait([second], timeout=1)
    result = "stored" if await s.score(kim, TODAY) == 4 else "waiting"
    go_on.set()
    await asyncio.gather(first, second)
    return result


@defect("23", "If the chosen channel is gone, results are posted somewhere nobody chose",
        should=0, today=1)
async def _(w):
    s, g, ch = place(w)
    await gc.update_settings(w.pool, s.gid, post_channel_id=424242)
    await w.events.on_message(summary(g, ch, [f"👑 3/6: <@{SAM}>"]))
    return len(ch.sent)


@defect("CC-07", "One post that Discord rejects takes the awards after it down too",
        should="all the others arrive", today="none of the others arrive")
async def _(w):
    """A quarter that is over everywhere, with enough play: every post in it is due."""
    posted = []
    for fails in (False, True):
        s, g, ch = place(w)
        if fails:
            async def send(*args, _real=ch.send, _tries=[], **kwargs):
                _tries.append(1)
                if len(_tries) == 1:
                    raise discord.HTTPException(types.SimpleNamespace(status=500, reason="no"), "no")
                await _real(*args, **kwargs)
            ch.send = send
        with contextlib.suppress(discord.HTTPException):
            await a_quarter_of_play(s, g, ch, days=20)
        posted.append([kind(p) for p in ch.sent])
    due, arrived = posted
    assert due[0] == "daily board" and "quarter awards" in due, due
    print(f"    due after the first: {due[1:]}")
    return ("all the others arrive" if arrived == due[1:] else
            "none of the others arrive" if not arrived else arrived)


@defect("20b", "/monthly_champions silently drops every month after the 25th",
        should=26, today=25)
async def _(w):
    s, _, _ = place(w)
    await s.sql("INSERT INTO monthly_winners (year, month, user_id, username, avg_attempts, games_played) "
                "SELECT 2024 + n / 12, n % 12 + 1, 1, 'x', 3, 20 FROM generate_series(0, 25) n")
    i = await s.run(MonthlyWinnersCog(w.bot), MonthlyWinnersCog.monthly_winners)
    return sum(len(e.fields) for e in i.replies)


@defect("21", "The number on the chart's highlighted bar is too faint to read comfortably",
        should="at least 4.5:1", today="2.2:1")
async def _(_w):
    from cogs.distribution import render_distribution
    from matplotlib.colors import to_rgb

    def light(colour):
        r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in to_rgb(colour))
        return 0.2126 * r + 0.7152 * g + 0.0722 * b + 0.05

    with drawn() as figures:
        render_distribution(SAMPLE, "Title")
    ax, = figures[0].axes
    worst = min(max(a, b) / min(a, b) for a, b in (
        (light(t.get_color()), light(p.get_facecolor()[:3])) for t, p in zip(ax.texts, ax.patches)))
    return "at least 4.5:1" if worst >= 4.5 else f"{worst:.1f}:1"


@defect("CC-16", "The reason for voiding a player's result is posted for everyone to see",
        should="private", today="public")
async def _(w):
    s, _, _ = place(w)
    i = await s.run(AdminCog(w.bot), AdminCog.void_user_wordle, sam, Y, "looked it up")
    return "public" if "looked it up" in i.replies[0] and i.private == [False] else "private"


@defect("CC-17", "A banned player who deletes their data stays in the database by name",
        should=[(SAM, None)], today=[(SAM, "Sam")])
async def _(w):
    s, _, _ = place(w)
    await s.run(AdminCog(w.bot), AdminCog.banuser, sam)
    i = await s.run(PrivacyCog(w.bot), PrivacyCog.delete_my_data)
    await i.view.confirm.callback(i)
    return await s.sql("SELECT user_id, username FROM banned_users")


@defect("CC-18", "A name the bot can't match is written to the server's log",
        should=False, today=True)
async def _(w):
    _, g, ch = place(w)
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        await w.events.on_message(summary(g, ch, [f"👑 3/6: <@{SAM}>", "4/6: @Somebody Private"]))
    return "Somebody Private" in log.getvalue()


@defect("CC-19", "Banning a player is announced to everyone",
        should="private", today="public")
async def _(w):
    s, _, _ = place(w)
    i = await s.run(AdminCog(w.bot), AdminCog.banuser, sam)
    return "private" if i.private == [True] else "public"


@defect("20a", "Any member can list the banned players, with their IDs, in public",
        should="private", today="public")
async def _(w):
    s, _, _ = place(w)
    await s.run(AdminCog(w.bot), AdminCog.banuser, sam)
    i = await s.run(BannedUsersCog(w.bot), BannedUsersCog.banned_users)
    assert str(SAM) in str(i.replies[0].to_dict())
    return "private" if i.private == [True] else "public"


# ── starting and staying up ───────────────────────────────────────────────────

@defect("17", "The bot goes online even when one of its features failed to load",
        should=False, today=True)
async def _(w):
    assert await start(w.pool)
    return await start(w.pool, broken="cogs.privacy")


@defect("17", "The bot goes online even when its commands could not be registered",
        should=False, today=True)
async def _(w):
    return await start(w.pool, sync_error=RuntimeError("Discord refused the commands"))


@defect("18", "The bot starts as a database superuser, for whom servers are not kept apart",
        should=False, today=True)
async def _(w):
    async with asyncpg.create_pool(w.dbs.dsn(w.dbs.made[0], admin=True), min_size=1, max_size=1) as admin:
        assert await admin.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        return await start(admin)


@defect("24", "Any Python program with bot.py in its name stops the bot from starting",
        should=False, today=True)
async def _(_w):
    assert not app.is_bot_already_running()
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "robot.py"])
    try:
        time.sleep(0.5)
        return app.is_bot_already_running()
    finally:
        other.kill()
        other.wait()


@defect("24", "No direct dependency has a fixed version",
        should=[], today=["discord.py", "asyncpg", "matplotlib", "boto3", "python-dotenv", "psutil", "tzdata"])
async def _(_w):
    return [line for line in open("requirements.txt", encoding="utf-8").read().split() if "==" not in line]


@defect("24", "The packages those depend on are recorded nowhere, so fixing the direct ones is not enough",
        should="every installed package is recorded", today="some are recorded nowhere")
async def _(_w):
    def plain(name):
        return re.sub(r"[-_.]+", "-", name).lower()

    recorded = {plain(re.split(r"[=<>~\[ ;]", line)[0])
                for line in open("requirements.txt", encoding="utf-8").read().splitlines()}
    installed = {plain(d.metadata["Name"]) for d in importlib.metadata.distributions()} - {"pip", "setuptools", "wheel"}
    print(f"    {len(installed - recorded)} of {len(installed)} installed packages")
    return "some are recorded nowhere" if installed - recorded else "every installed package is recorded"


@defect("CC-08", "A bot that cannot start reports success to the system that should restart it",
        should="an error status", today=0)
async def _(_w):
    env = {k: os.environ[k] for k in ("PATH", "PYTHONPATH")}        # no token: nothing to log in with
    done = subprocess.run([sys.executable, "bot.py"], env=env, capture_output=True, text=True, timeout=30)
    assert "Error starting bot" in done.stdout, done
    return done.returncode or 0


@defect("CC-09", "A database error ends the worldwide updates until the next restart",
        should={"OSError": "goes on", "TimeoutError": "goes on",
                "ConnectionDoesNotExistError": "goes on", "InterfaceError": "goes on"},
        today={"OSError": "goes on", "TimeoutError": "goes on",
               "ConnectionDoesNotExistError": "stops", "InterfaceError": "stops"})
async def _(w):
    """The real scheduled loop, with its waiting times shortened. One update fails, the next can work.

    discord.py retries network errors by itself. PostgreSQL's own errors are not among them.
    """
    class AtOnce:
        def delay(self):
            return 0

    async def after(error):
        tries, updated = [], asyncio.Event()

        class FailsOnce:
            def acquire(self):
                tries.append(1)
                if len(tries) == 1:
                    raise error
                return w.pool.acquire()

        async def refresh(_conn):
            updated.set()

        loop = ServerCog(types.SimpleNamespace(pg_pool=FailsOnce())).update_worldwide
        loop.change_interval(seconds=0)
        with swapped(server_module, refresh=refresh), swapped(tasks, ExponentialBackoff=AtOnce):
            running, done = loop.start(), asyncio.create_task(updated.wait())
            await asyncio.wait({running, done}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
            assert updated.is_set() or running.done(), "neither updated nor stopped"
            loop.cancel()
            done.cancel()
            await asyncio.gather(running, done, return_exceptions=True)
        return "goes on" if updated.is_set() else "stops"

    logging.disable(logging.CRITICAL)
    try:
        found = {type(e).__name__: await after(e) for e in (
            OSError("refused"), asyncio.TimeoutError(),
            asyncpg.ConnectionDoesNotExistError("connection lost"), asyncpg.InterfaceError("pool is closing"))}
    finally:
        logging.disable(logging.NOTSET)
    s, g, ch = place(w)
    await w.events.on_message(summary(g, ch, [f"👑 3/6: <@{SAM}>"]))
    assert await s.score(sam, Y) == 3
    print("    scores are still recorded afterwards")
    return found


async def main():
    surprises = 0
    async with World() as w:
        for number, title, should, today, reproduce in DEFECTS:
            log = io.StringIO()
            try:
                with contextlib.redirect_stdout(log):
                    got = await asyncio.create_task(reproduce(w))
            except Exception:
                got = "ERROR\n" + traceback.format_exc()
            verdict = ("reproduced" if got == today else
                       "FIXED? make it a test" if got == should else "CHANGED")
            surprises += verdict != "reproduced"
            print(f"{number:6}{verdict}: {title}\n"
                  f"      should be {should!r}\n      but is    {got if str(got).startswith('ERROR') else repr(got)}")
            for line in log.getvalue().splitlines():
                if line.startswith("    "):
                    print("  " + line)
    print(f"\n{len({d[0] for d in DEFECTS})} findings in {len(DEFECTS)} reproductions, {surprises} surprises. "
          "None of these are passes.")
    return surprises


if __name__ == "__main__":
    sys.exit(bool(asyncio.run(main())))
