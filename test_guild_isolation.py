"""Two servers, one database: nothing may cross between them.

Run: testing/run.sh -- python test_guild_isolation.py

Needs the disposable PostgreSQL 17 that script starts, and refuses to run anywhere else.
CROWNLE_TEST_NOW sets the moment it pretends to be, e.g. 2027-04-01T16:00 (UTC).
"""
import asyncio
import contextlib
import datetime
import re
import sys
import types
from zoneinfo import ZoneInfo

import asyncpg

import config
from cogs.achievements import AchievementsCog
from cogs.admin import import_history
from cogs import distribution
from cogs.distribution import DistributionCog
from cogs.events import EventsCog
from cogs.help import HelpCog
from cogs.leaderboard import LeaderboardCog
from cogs.period_awards import PeriodAwardsCog
from cogs.puzzle import PuzzleCog
from cogs.server import ServerCog, purge_departed_guilds
from cogs.streaks import StreaksCog
from cogs.versus import VersusCog
from db.migrate import MIGRATIONS, migrate
from db.pool import bind_guild
from testing import doubles
from testing.database import Databases
from utils import achievements, awards, guild_context as gc, worldwide
from utils.admin_helpers import open_puzzles, wordle_date_for_number
from utils.guild_data import GUILD_TABLES, delete_guild, delete_player
from utils.leaderboard import generate_count_board_embed, generate_leaderboard_embed
from utils.parsing import close_day, find_result, is_timely

UTC = datetime.timezone.utc
A, B, HOME = 111, 222, 999
SAM, ALEX, KIM = (100000000000000001, 100000000000000002, 100000000000000003)
NOW = doubles.NOW.replace(hour=0, minute=5)
TODAY = (NOW.date() - datetime.date(2021, 6, 19)).days
YEAR_END = (datetime.date(2026, 12, 31) - datetime.date(2021, 6, 19)).days     # some fixtures end here
_ids = iter(range(10_000, 99_999))


# ── just enough Discord ───────────────────────────────────────────────────────

class Channel:
    def __init__(self, cid, guild=None):
        self.id, self.guild, self.sent, self.past = cid, guild, [], []

    async def send(self, content=None, embed=None, **_):
        self.sent.append(content if embed is None else embed)

    async def history(self, limit=None, oldest_first=True, after=None):
        for m in self.past:
            if after is None or m.created_at > after:
                yield m


class Guild:
    def __init__(self, gid, members=()):
        self.id, self.members = gid, list(members)

    def get_member(self, uid):
        return next((m for m in self.members if m.id == uid), None)


def user(uid, name, admin=False, bot=False):
    return types.SimpleNamespace(
        id=uid, name=name, display_name=name, global_name=name, bot=bot, mention=f"<@{uid}>",
        guild_permissions=types.SimpleNamespace(administrator=admin))


class Message:
    def __init__(self, guild, channel, author, content, at=NOW):
        self.id, self.guild, self.channel, self.author = next(_ids), guild, channel, author
        self.content, self.created_at = content, at
        self.mentions, self.embeds, self.components, self.reactions = [], [], [], []
        self.interaction_metadata = None

    async def add_reaction(self, emoji):
        self.reactions.append(emoji)


WORDLE_APP = user(config.OFFICIAL_WORDLE_BOT_ID, "Wordle", bot=True)


def summary(guild, channel, lines, streak=1, at=NOW, started=None):
    """`started` is the click that began the last game it reports, as on the real ones."""
    text = f"**Your group is on a {streak} day streak!** 🔥 Here are yesterday's results:\n" + "\n".join(lines)
    m = Message(guild, channel, WORDLE_APP, text, at)
    m.interaction_metadata = types.SimpleNamespace(
        user=None, created_at=started or at - datetime.timedelta(hours=3))
    return m


def wall(place, wordle_number, hour, minute=0):
    """That time of day in `place`, on the date of puzzle `wordle_number`."""
    return datetime.datetime.combine(
        wordle_date_for_number(wordle_number), datetime.time(hour, minute),
        ZoneInfo(place)).astimezone(UTC)


class Interaction:
    """Enough of one to run a slash command, collecting its replies."""

    def __init__(self, gid):
        self.guild_id, self.replies = gid, []
        self.response = self.followup = self

    async def send_message(self, content=None, embed=None, **_):
        self.replies.append(content or embed)

    send = send_message

    async def defer(self, **_):
        pass


# ── fixtures ──────────────────────────────────────────────────────────────────

class World:
    """A migrated database and a bot, with two fresh servers."""

    async def __aenter__(self):
        self.stack = contextlib.AsyncExitStack()
        try:
            self.dbs = await self.stack.enter_async_context(Databases())
            self.stack.enter_context(doubles.clock_at(doubles.NOW))
            self.internet = self.stack.enter_context(doubles.no_internet(max(TODAY, YEAR_END)))
            await self.open()
        except BaseException:
            await self.stack.aclose()
            raise
        return self

    async def open(self):
        self.dsn = await self.dbs.create()
        # Start from the single-server schema with a row in it, as production did.
        conn = await asyncpg.connect(self.dsn)
        await conn.execute(open("db/migrations/000_baseline.sql", encoding="utf-8").read())
        await conn.execute("INSERT INTO scores (user_id, username, wordle_number, date, attempts) "
                           "VALUES ($1, 'Sam', 1800, '2026-05-24', 3)", SAM)
        try:
            await migrate(conn)
            raise AssertionError("migrating existing rows without a home server must fail")
        except asyncpg.RaiseError:
            pass
        assert await migrate(conn, HOME) == [
            "000_baseline.sql", "001_multi_guild.sql", "002_summary_channel.sql",
            "003_shared_awards.sql", "004_worldwide_results.sql",
            "005_puzzle_results.sql", "006_language.sql"]
        assert await migrate(conn) == [], "running it again must do nothing"
        await conn.close()

        self.pool = await asyncpg.create_pool(self.dsn, min_size=1, max_size=3, setup=bind_guild)
        gc._cache.clear()
        gc.use(None)
        self.channels = {}
        self.bot = types.SimpleNamespace(
            pg_pool=self.pool, user=user(1, "Crownle", bot=True), get_channel=self.channels.get)
        self.events = EventsCog(self.bot)
        self.a = Guild(A, [user(SAM, "Sam"), user(ALEX, "Alex")])
        self.b = Guild(B, [user(SAM, "Sam in B"), user(KIM, "Kim")])
        self.ca, self.cb = Channel(1), Channel(2)
        self.channels.update({1: self.ca, 2: self.cb})

    async def __aexit__(self, *exc):
        gc.use(None)
        await self.pool.close()
        await self.stack.aclose()
        assert exc[0] or not self.internet, f"tried to use the internet: {self.internet}"

    async def scores(self, gid):
        with gc.using(await gc.get_settings(self.pool, gid)):
            async with self.pool.acquire() as c:
                return {(r["user_id"], r["wordle_number"]): r["attempts"]
                        for r in await c.fetch("SELECT * FROM scores")}

    async def count(self, gid, table):
        with gc.using(await gc.get_settings(self.pool, gid)):
            async with self.pool.acquire() as c:
                return await c.fetchval(f"SELECT COUNT(*) FROM {table}")


def kind(post):
    """What an automatic post is, so a test can say exactly which ones it expects."""
    if isinstance(post, str):
        return "congratulations" if "Congratulations" in post else "note"
    if "Leaderboard" in post.title:
        return "daily board" if post.footer.text else "monthly recap"   # only one has the tip
    for name, pattern in (("quarter awards", r"Q\d \d{4} Awards"), ("year awards", r"🏆 \d{4} Awards"),
                          ("month awards", r"Awards")):
        if re.search(pattern, post.title):
            return name
    return post.title


def first_day_posts():
    """What a balanced server gets for yesterday's puzzle when it is the only one on record.

    One daily board on any date. Where yesterday ended a quarter or a year, awards follow
    even for a single day of play: that is how it works today, not how it should (CC-05).
    """
    posts = ["daily board"]
    if NOW.day == 1 and NOW.month in (1, 4, 7, 10):
        posts.append("quarter awards")
        if NOW.month == 1:
            posts.append("year awards")
    return posts


async def deliver(w, message):
    """A message from a fixed day, handled on that day, whatever day the rest pretends it is."""
    with doubles.clock_at(message.created_at):
        await w.events.on_message(message)


# ── tests ─────────────────────────────────────────────────────────────────────

async def check_no_server_means_no_access(w):
    gc.use(None)
    async with w.pool.acquire() as c:
        for t in GUILD_TABLES:
            assert await c.fetchval(f"SELECT COUNT(*) FROM {t}") == 0, t
        try:
            await c.execute("INSERT INTO opt_outs (user_id) VALUES (1)")
            raise AssertionError("a write with no server set must fail")
        except asyncpg.PostgresError:
            pass
    # And every table that has a guild_id really is protected.
    async with w.pool.acquire() as c:
        unprotected = await c.fetch(
            "SELECT c.relname FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid "
            "WHERE a.attname = 'guild_id' AND c.relkind = 'r' AND c.relname <> 'guild_settings' "
            "AND NOT (c.relrowsecurity AND c.relforcerowsecurity)")
    assert not unprotected, unprotected


async def check_cannot_write_into_another_server(w):
    with gc.using(await gc.get_settings(w.pool, A)):
        async with w.pool.acquire() as c:
            try:
                await c.execute("INSERT INTO opt_outs (user_id, guild_id) VALUES (1, $1)", B)
                raise AssertionError("wrote into another server")
            except asyncpg.InsufficientPrivilegeError:
                pass


async def check_home_server_keeps_its_rows_and_settings(w):
    assert await w.scores(HOME) == {(SAM, 1800): 3}
    s = await gc.get_settings(w.pool, HOME)
    assert (s.timezone, s.post_mode, s.allow_paste, s.era_start_wordle,
            s.monthly_min_games, s.quarterly_min_games) == (
        "Asia/Riyadh", "lively", False, 1777, 23, 69)
    fresh = await gc.get_settings(w.pool, A)
    assert (fresh.timezone, fresh.post_mode, fresh.allow_paste, fresh.era_start_wordle) == (
        None, "balanced", True, 0)


async def check_same_player_same_puzzle_two_servers(w):
    y = TODAY - 1
    await w.events.on_message(summary(w.a, w.ca, [f"👑 3/6: <@{SAM}>", "5/6: @Alex"]))
    await w.events.on_message(summary(w.b, w.cb, ["👑 2/6: @Kim", f"X/6: <@{SAM}>"]))
    assert await w.scores(A) == {(SAM, y): 3, (ALEX, y): 5}
    assert await w.scores(B) == {(KIM, y): 2, (SAM, y): None}
    assert [await w.count(g, "fails") for g in (A, B)] == [0, 1]
    assert [await w.count(g, "crowns") for g in (A, B)] == [1, 1]

    with gc.using(await gc.get_settings(w.pool, A)):
        board = await generate_leaderboard_embed(w.bot, season="all")
        crowns, _ = await generate_count_board_embed(
            w.bot, "crowns", "t", ("{n} c", "{n} c"), 0, "none", dict(season="all"), guild=w.a)
    text = str(board.to_dict()) + str(crowns.to_dict())
    assert "Sam" in text and "Alex" in text and "Kim" not in text and "Sam in B" not in text
    # Balanced: exactly one board, and no "personal best" for a first ever game.
    assert [kind(m) for m in w.ca.sent] == first_day_posts(), [kind(m) for m in w.ca.sent]

    # The same summary twice changes nothing.
    again = summary(w.a, w.ca, [f"👑 1/6: <@{ALEX}>"])
    await w.events.on_message(again)
    n = len(w.ca.sent)
    await w.events.on_message(again)
    assert len(w.ca.sent) == n


async def check_simultaneous_servers_do_not_mix(w):
    async def one(guild, channel, uid, day):
        at = NOW - datetime.timedelta(days=day)
        await w.events.on_message(summary(guild, channel, [f"4/6: <@{uid}>"], streak=99 - day, at=at))
    # More at once than the pool has connections, each its own task as in discord.py.
    await asyncio.gather(*(
        asyncio.create_task(one(g, c, u, d))
        for d in range(3, 13) for g, c, u in ((w.a, w.ca, ALEX), (w.b, w.cb, KIM))))
    assert {u for u, n in await w.scores(A) if n < TODAY - 2} == {ALEX}
    assert {u for u, n in await w.scores(B) if n < TODAY - 2} == {KIM}


async def check_pasting(w):
    sam, stranger = user(SAM, "Sam"), user(KIM, "Kim")
    noon = NOW.replace(hour=11)

    async def paste(guild, who, text):
        m = Message(guild, w.ca if guild is w.a else w.cb, who, text, noon)
        await w.events.on_message(m)
        return m.reactions

    comma = f"Wordle {TODAY // 1000},{TODAY % 1000:03d}"
    assert await paste(w.a, sam, f"{comma} 4/6*\n\n⬛🟨") == ["✅"]
    assert (await w.scores(A))[(SAM, TODAY)] == 4
    assert (SAM, TODAY) not in await w.scores(B)
    assert await paste(w.a, sam, f"{comma} 1/6") == [], "a second paste must not improve the first"
    assert (await w.scores(A))[(SAM, TODAY)] == 4
    assert await paste(w.a, stranger, "Wordle 100 1/6") == [], "old puzzles cannot be farmed"
    assert await paste(w.a, user(5, "OtherBot", bot=True), f"{comma} 1/6") == []

    # The home server stays admin-only, and says nothing.
    home = Guild(HOME, [sam])
    assert await paste(home, sam, f"{comma} 2/6") == []
    assert (SAM, TODAY) not in await w.scores(HOME)
    await paste(home, user(ALEX, "Alex", admin=True), f"{comma} 2/6")
    assert (await w.scores(HOME))[(ALEX, TODAY)] == 2


async def check_paste_only_server_gets_crowns_and_a_board(w):
    gid, ch = 333, Channel(3)
    w.channels[3] = ch
    g = Guild(gid, [])
    y = TODAY - 1
    at = NOW - datetime.timedelta(hours=6)
    for uid, n in ((SAM, 3), (ALEX, 4)):
        await w.events.on_message(Message(g, ch, user(uid, f"P{uid % 10}"), f"Wordle {y} {n}/6", at))
    with gc.using(await gc.get_settings(w.pool, gid)):
        assert not await close_day(w.bot, NOW.replace(hour=9)), "too early"
        assert await close_day(w.bot, NOW.replace(hour=12))
        assert not await close_day(w.bot, NOW.replace(hour=13)), "only once"
    assert await w.count(gid, "crowns") == 1 and await w.count(gid, "uncontended_crowns") == 1
    assert [kind(m) for m in ch.sent] == first_day_posts(), [kind(m) for m in ch.sent]


async def check_players_are_told_late_results_count(w):
    async def told(gid, **settings):
        """The note under the daily board, and everything /help says."""
        g, ch = Guild(gid, [user(SAM, "Sam")]), Channel(gid)
        s = await gc.update_settings(w.pool, gid, post_mode="balanced", **settings)
        await w.events.on_message(summary(g, ch, [f"👑 3/6: <@{SAM}>"]))
        i = Interaction(gid)
        w.bot.tree = types.SimpleNamespace(walk_commands=lambda: [])
        with gc.using(s):
            await HelpCog.help_command.callback(HelpCog(w.bot), i)
        assert [kind(m) for m in ch.sent] == first_day_posts(), [kind(m) for m in ch.sent]
        return ch.sent[0].footer.text or "", " ".join(f.value for f in i.replies[0].fields)

    for text in await told(2121):
        assert "finished late" in text.lower() and "paste" in text, text
    # Pasting would do nothing here, so it must not be suggested.
    for text in await told(2222, allow_paste=False):
        assert "finished late" in text.lower() and "share" in text.lower() and "paste" not in text, text


async def check_import(w):
    gid = 444
    g = Guild(gid, [user(SAM, "Sam"), user(ALEX, "Alex")])
    ch = Channel(4)
    old = NOW - datetime.timedelta(days=400)
    n = TODAY - 401
    day = datetime.timedelta(days=1)
    ch.past = [
        summary(g, ch, [f"3/6: <@{SAM}> @Alex"], 1, old),
        # The Wordle app sometimes posts the next day early, the same evening.
        summary(g, ch, [f"👑 2/6: <@{SAM}>"], 2, old + datetime.timedelta(hours=11)),
        summary(g, ch, [f"👑 5/6: <@{ALEX}>"], 3, old + 2 * day),
        Message(g, ch, user(ALEX, "Alex"), f"Wordle {n + 6} 3/6", old + 6 * day),
        Message(g, ch, user(ALEX, "Alex"), "Wordle 50 1/6", old + 6 * day),
        Message(g, ch, user(ALEX, "Alex"), "good morning", old + 7 * day),
    ]
    before_b = await w.scores(B)
    with gc.using(await gc.get_settings(w.pool, gid)):
        text = await import_history(w.bot, ch)
        assert "new scores: 5" in text and "Skipped 1" in text, text
        text = await import_history(w.bot, ch)
        assert "new scores: 0" in text, text
    assert await w.scores(gid) == {(SAM, n): 3, (ALEX, n): 3, (SAM, n + 1): 2,
                                   (ALEX, n + 2): 5, (ALEX, n + 6): 3}
    # Both tied on day one, then one winner on each of the other three days.
    assert await w.count(gid, "crowns") == 5 and await w.count(gid, "uncontended_crowns") == 3
    assert ch.sent == [], "importing must not post old results"
    assert await w.scores(B) == before_b


async def check_summaries_started_in_another_time_zone(w):
    """A New York server where a Londoner always starts the next puzzle first."""
    g, ch, first = Guild(555), Channel(5), TODAY - 9
    await gc.update_settings(w.pool, g.id, timezone="America/New_York")
    for i in range(5):
        await w.events.on_message(summary(
            g, ch, [f"👑 3/6: <@{SAM}>"], 7 + i, wall("Europe/London", first + i + 1, 0, 5),
            wall("America/New_York", first + i, 17)))
    assert sorted(n for _, n in await w.scores(g.id)) == [first + i for i in range(5)]


async def check_a_summary_that_fits_two_days_waits_for_a_timezone(w):
    """Friends in New York who play at 8 pm: could just as well be a late night in London."""
    g, n = Guild(666), TODAY - 3
    ch = w.channels[6] = Channel(6, g)
    ch.past = [summary(g, ch, [f"👑 4/6: <@{SAM}>"], 1, wall("America/New_York", n + 1, 20),
                       wall("America/New_York", n, 20, 30))]
    await w.events.on_message(ch.past[0])
    assert await w.scores(g.id) == {}, "a guess could be a day off for good"
    assert len(ch.sent) == 1 and "/setup" in ch.sent[0]

    # Setting the clock adds what was waiting, without anyone running /import.
    cog, it = ServerCog(w.bot), Interaction(g.id)
    await gc.enter_guild(w.pool, g.id)
    await cog.setup_command.callback(cog, it, timezone="America/New_York")
    assert await w.scores(g.id) == {(SAM, n): 4}
    assert "Added 1 result" in it.replies[-1]


async def check_import_counts_back_to_unclear_days(w):
    """No timezone: one certain day settles every other day of the same run."""
    g, ch, n = Guild(777), Channel(7), TODAY - 300
    late = [summary(g, ch, [f"👑 4/6: <@{SAM}>"], 5 + i, wall("America/New_York", n + i + 1, 20),
                    wall("America/New_York", n + i, 20, 30)) for i in range(2)]
    ch.past = [*late, summary(g, ch, [f"👑 2/6: <@{SAM}>"], 7, wall("America/New_York", n + 3, 0, 20),
                              wall("America/New_York", n + 2, 21))]
    with gc.using(await gc.get_settings(w.pool, g.id)):
        text = await import_history(w.bot, ch)
        assert "new scores: 3" in text and "Left out" not in text, text
        assert await w.scores(g.id) == {(SAM, n): 4, (SAM, n + 1): 4, (SAM, n + 2): 2}
        # A run with no certain day at all is reported, not guessed.
        ch.past = [summary(g, ch, [f"👑 4/6: <@{SAM}>"], 1, wall("America/New_York", n + 31, 20),
                           wall("America/New_York", n + 30, 20, 30))]
        text = await import_history(w.bot, ch)
        assert "new scores: 0" in text and "Left out 1" in text and "/setup" in text, text


async def check_two_channels_keep_their_own_streaks(w):
    """The app counts a streak per channel. Following the other one would be a day off."""
    g, a, b, n = Guild(888), Channel(8), Channel(9), TODAY - 6
    await gc.update_settings(w.pool, g.id, timezone="America/New_York")
    for i in range(3):      # the second channel started a day later, so it is one behind
        for ch, uid, streak in ((b, ALEX, 4), (a, SAM, 5)):
            await w.events.on_message(summary(
                g, ch, [f"👑 3/6: <@{uid}>"], streak + i, wall("America/New_York", n + i + 1, 9),
                wall("America/New_York", n + i, 21)))
    assert sorted(await w.scores(g.id)) == [(u, n + i) for u in (SAM, ALEX) for i in range(3)]


async def check_the_best_result_takes_the_crown(w):
    async def crowned(gid, n):
        with gc.using(await gc.get_settings(w.pool, gid)):
            async with w.pool.acquire() as c:
                return [{r["user_id"] for r in await c.fetch(
                    f"SELECT user_id FROM {t} WHERE wordle_number = $1", n)}
                    for t in ("crowns", "uncontended_crowns")]

    # No official app, clock on Tokyo. Yesterday closes at noon, when New York still has
    # hours left to play it.
    g, ch, n = Guild(1111), Channel(10), TODAY - 2
    w.channels[10] = ch
    settings = await gc.update_settings(w.pool, g.id, timezone="Asia/Tokyo")

    async def paste(uid, result, at):
        await w.events.on_message(Message(g, ch, user(uid, f"P{uid % 10}"), f"Wordle {n} {result}/6", at))

    await paste(SAM, 4, wall("Asia/Tokyo", n, 9))
    with gc.using(settings):
        assert await close_day(w.bot, wall("Asia/Tokyo", n + 1, 12))
    assert await crowned(g.id, n) == [{SAM}, {SAM}]
    await paste(ALEX, 5, wall("America/New_York", n, 22))
    assert await crowned(g.id, n) == [{SAM}, {SAM}], "a worse result changes nothing"
    await paste(KIM, 3, wall("America/New_York", n, 23))
    assert await crowned(g.id, n) == [{KIM}, {KIM}]

    # Official app plus pasted results: the app only knows its own players.
    g, ch, n = Guild(1212), Channel(11), TODAY - 1
    await paste(KIM, 2, NOW - datetime.timedelta(hours=5))
    await w.events.on_message(summary(g, ch, [f"👑 3/6: <@{SAM}>"]))
    assert await crowned(g.id, n) == [{KIM}, {KIM}]
    await paste(ALEX, 2, NOW + datetime.timedelta(hours=1))
    assert await crowned(g.id, n) == [{KIM, ALEX}, set()], "a tie is shared, however late"

    # Where only the app's results count, its winner stands.
    g = Guild(HOME, [user(SAM, "Sam")])
    await w.events.on_message(Message(g, ch, user(ALEX, "Alex", admin=True), f"Wordle {n} 2/6"))
    await w.events.on_message(summary(g, ch, [f"👑 3/6: <@{SAM}>"], at=NOW - datetime.timedelta(hours=2)))
    assert await crowned(HOME, n) == [{SAM}, {SAM}]


async def check_awards_follow_the_puzzle_not_the_clock(w):
    """The month's last puzzle is reported while it is still the 30th in Riyadh."""
    g, ch = Guild(1313), Channel(12)
    last = (datetime.date(2026, 11, 30) - datetime.date(2021, 6, 19)).days
    with gc.using(await gc.update_settings(w.pool, g.id, timezone="Asia/Riyadh")):
        async with w.pool.acquire() as c:
            await c.executemany(
                "INSERT INTO scores (user_id, username, wordle_number, date, attempts) VALUES ($1, 'Sam', $2, $3, 4)",
                [(SAM, k, wordle_date_for_number(k)) for k in range(last - 29, last)])
        await deliver(w, summary(
            g, ch, [f"👑 3/6: <@{SAM}>"], 30, wall("Asia/Karachi", last + 1, 0, 5), wall("Asia/Riyadh", last, 15)))
        async with w.pool.acquire() as c:
            won = await c.fetch("SELECT year, month, games_played FROM monthly_winners")
    assert [tuple(r) for r in won] == [(2026, 11, 30)], won


async def check_ties_share_every_award(w):
    """Two players with the same results win the same awards, and both are congratulated."""
    g, ch = Guild(2323), Channel(23)
    first, last = ((datetime.date(2026, m, d) - datetime.date(2021, 6, 19)).days
                   for m, d in ((10, 1), (12, 31)))
    s = await gc.update_settings(w.pool, g.id, timezone="Asia/Riyadh", post_mode="quiet")
    with gc.using(s):
        async with w.pool.acquire() as c:
            await c.executemany(
                "INSERT INTO scores (user_id, username, wordle_number, date, attempts) VALUES ($1, $2, $3, $4, $5)",
                [(uid, name, k, wordle_date_for_number(k), 6 if uid > ALEX else (4 if k < first + 50 else 3))
                 for uid, name in ((SAM, "Sam"), (ALEX, "Alex"), (KIM, "Kim"), (KIM + 1, "Lee"))
                 for k in range(first, last + (uid != KIM))])
            await c.executemany(
                "INSERT INTO uncontended_crowns (user_id, username, wordle_number, date) VALUES ($1, 'x', $2, $3)",
                [(uid, k, wordle_date_for_number(k)) for uid, k in ((SAM, first), (ALEX, first + 1))])
        await deliver(w, summary(
            g, ch, [f"👑 3/6: <@{SAM}> <@{ALEX}>"], 92, wall("Asia/Riyadh", last + 1, 0, 5),
            wall("Asia/Riyadh", last, 15)))
        async with w.pool.acquire() as c:
            rows = await c.fetch("SELECT * FROM period_awards WHERE user_id IS NOT NULL")
            months = await c.fetch("SELECT user_id FROM monthly_winners")
            again = {"streak": [dict(rows[0], user_id=5)]}
            await awards.record_awards(c, "quarter", 2026, 4, again)
            assert not await c.fetchval("SELECT 1 FROM period_awards WHERE user_id = 5"), "never re-awarded"
    won = {}
    for r in rows:
        if r["period_type"] == "quarter":
            won.setdefault(r["category"], []).append(r["user_id"])
    everyone = {SAM, ALEX, KIM + 1}
    assert {k: set(v) for k, v in won.items()} == {
        "champion": {SAM, ALEX}, "average": {SAM, ALEX}, "uncontended": {SAM, ALEX},
        "solve": {SAM, ALEX}, "metronome": {KIM, KIM + 1}, "improved": {SAM, ALEX},
        "streak": everyone, "world": {SAM, ALEX}, "best_month": {SAM, ALEX}}, won
    assert all(len(v) == len(set(v)) for v in won.values()), "named once each, however many days tied"
    assert {r["user_id"] for r in months} == {SAM, ALEX}
    said = [m for m in ch.sent if isinstance(m, str) and "Congratulations" in m]
    both = f"<@{SAM}> and <@{ALEX}>"
    assert len(said) == 3 and all(both in m for m in said), said
    titles = [m.title for m in ch.sent if not isinstance(m, str)]
    assert titles[1:] == ["🏆 December 2026 Awards 🏆", "🏆 Q4 2026 Awards 🏆", "🏆 2026 Awards 🏆"], titles
    month = next(m for m in ch.sent if not isinstance(m, str) and "December 2026 Awards" in m.title)
    assert [f.name for f in month.fields] == ["🧠 Solve of the Month", "💀 Hardest Wordle of the Month"]
    assert "December 2026" in said[0] and "Q4 2026" in said[1] and "Champions of 2026" in said[2]


async def check_the_world_comparison(w):
    g, ch, n = Guild(2424, [user(SAM, "Sam")]), Channel(24), TODAY - 3
    s = await gc.update_settings(w.pool, g.id, timezone="Asia/Riyadh")
    at = wall("Asia/Riyadh", n + 1, 0, 5)
    await w.events.on_message(summary(g, ch, [f"👑 3/6: <@{SAM}>", f"X/6: <@{ALEX}>"], 9, at))
    board = next(m for m in ch.sent if not isinstance(m, str) and "Leaderboard" in m.title)
    # 3 and a fail (7) against 0*1 + 5*2 + 15*3 + 30*4 + 25*5 + 15*6 + 10*7, over 100
    assert "averaged **5.00**, the world **4.6**. The world won by 0.40" in board.fields[-1].value

    async def ask(cog, command, *args, **kwargs):
        i = Interaction(g.id)
        i.user, i.guild = user(SAM, "Sam"), g
        with gc.using(s):
            await command.callback(cog, i, *args, **kwargs)
        return i.replies[-1]

    every = types.SimpleNamespace(value="all")     # whatever quarter it is today
    stats = LeaderboardCog(w.bot)
    text = (await ask(stats, LeaderboardCog.stats)).fields[-1]
    assert text.name == "🌍 You vs the World" and "**1.60** better" in text.value, text.value
    puzzle = PuzzleCog(w.bot)
    e = await ask(puzzle, PuzzleCog.puzzle, n)
    assert "CRANE" in e.title and "**X** 10%" in e.fields[0].value
    assert e.fields[1].value.splitlines()[0].startswith("**3/6** ") and "**X/6** " in e.fields[1].value
    e = await ask(puzzle, PuzzleCog.puzzle, TODAY - 1 if TODAY - 1 >= open_puzzles()[0] else TODAY)
    assert "CRANE" not in e.title + e.description, "an open puzzle's answer stays secret"
    chart = await ask(DistributionCog(w.bot), DistributionCog.distribution, season=every)
    assert "🌍 1: 0% · 2: 5%" in chart.description, chart.description

    # The site is down and our copy is empty: everything still works, just without it.
    async def down():
        raise OSError("no route")
    real, worldwide.download, worldwide._last_try = worldwide.download, down, None
    try:
        async with w.pool.acquire() as c:
            await c.execute("DELETE FROM puzzle_results")
        ch.sent.clear()
        await w.events.on_message(summary(g, ch, [f"👑 4/6: <@{SAM}> <@{ALEX}>"], 10,
                                          at + datetime.timedelta(days=1)))
        assert any("Leaderboard" in m.title for m in ch.sent if not isinstance(m, str))
        assert not any("🌍" in f.value for m in ch.sent if not isinstance(m, str) for f in m.fields)
        for reply in (await ask(stats, LeaderboardCog.stats), await ask(puzzle, PuzzleCog.puzzle, n),
                      await ask(DistributionCog(w.bot), DistributionCog.distribution, season=every)):
            assert "🌍" not in str(reply.to_dict()), reply.to_dict()
    finally:
        worldwide.download, worldwide._last_try = real, None


async def check_the_chart_gets_the_right_numbers(w):
    """What /distribution hands to the renderer, against results counted by hand."""
    g, n = Guild(2450), TODAY - 20
    banned, voided = 901, 902
    s = await gc.get_settings(w.pool, g.id)
    with gc.using(s):
        async with w.pool.acquire() as c:
            await worldwide.refresh(c)      # an earlier check emptied our copy
            await c.executemany(
                "INSERT INTO scores (user_id, username, wordle_number, date, attempts) VALUES ($1, 'p', $2, $3, $4)",
                [(uid, n + k, wordle_date_for_number(n + k), result) for uid, results in {
                    SAM: [3, 4, 4, None], ALEX: [4, 2, 6], banned: [1], voided: [1, 5]}.items()
                 for k, result in enumerate(results)])
            await c.execute("INSERT INTO banned_users (user_id, username) VALUES ($1, 'p')", banned)
            await c.execute("INSERT INTO voided_user_wordles (user_id, wordle_number) VALUES ($1, $2)", voided, n)
    given, real = [], distribution.render_distribution

    def render(counts, title, subtitle=None, world=None, *_):
        given.append((counts, subtitle, world))
        return b"png"

    async def chart(**options):
        i = Interaction(g.id)
        with gc.using(s):
            await DistributionCog.distribution.callback(
                DistributionCog(w.bot), i, season=types.SimpleNamespace(value="all"), **options)
        return given.pop(), i.replies[0].description

    distribution.render_distribution = render
    try:
        (counts, label, world), text = await chart()
        assert counts == {2: 1, 3: 1, 4: 3, 5: 1, 6: 1, None: 1}, counts
        # 2 + 3 + 3*4 + 5 + 6 + 7 for the fail, over eight games
        assert label == "8 games · avg 4.38 · 3 players" and label in text, label
        assert "1: 0 · 2: 1 · 3: 1 · 4: 3 · 5: 1 · 6: 1 · X: 1" in text, text
        assert {k: round(v, 2) for k, v in world.items()} == {
            1: 0, 2: 0.05, 3: 0.15, 4: 0.3, 5: 0.25, 6: 0.15, None: 0.1}, world
        (counts, label, _), _ = await chart(user=user(SAM, "Sam"))
        assert counts == {3: 1, 4: 2, None: 1} and label == "4 games · avg 4.50", (counts, label)
    finally:
        distribution.render_distribution = real


async def check_rivals_and_achievements_stay_in_their_server(w):
    """Sam always beats Alex here, and always loses to them next door."""
    here, there = Guild(2525, [user(SAM, "Sam"), user(ALEX, "Alex")]), Guild(2626)
    async with w.pool.acquire() as c:
        await worldwide.results(c, TODAY - 1)       # an earlier check emptied our copy
    day = TODAY - 40
    for gid, sams in ((here.id, 3), (there.id, 5)):
        with gc.using(await gc.get_settings(w.pool, gid)):
            async with w.pool.acquire() as c:
                await c.executemany(
                    "INSERT INTO scores (user_id, username, wordle_number, date, attempts) VALUES ($1, $2, $3, $4, $5)",
                    [(uid, name, day + k, wordle_date_for_number(day + k), n)
                     for uid, name, n in ((SAM, "Sam", sams), (ALEX, "Alex", 4), (KIM, "Kim", 3))
                     for k in range(12 if uid != KIM else 9)])

    async def ask(guild, cog, command, *args):
        i = Interaction(guild.id)
        i.user, i.guild = user(SAM, "Sam"), guild
        with gc.using(await gc.get_settings(w.pool, guild.id)):
            await command.callback(cog(w.bot), i, *args)
        return i.replies[-1]

    # Kim is level with Sam here, but nine puzzles are too few for a rival nobody picked.
    e = await ask(here, VersusCog, VersusCog.versus)
    assert "Sam vs Alex" in e.title and "**Sam** leads **12–0**" in e.description, e.to_dict()
    e = await ask(here, VersusCog, VersusCog.versus, user(KIM, "Kim"))
    assert "All square at **0–0**" in e.description and "Draws: 9" in e.description, e.to_dict()
    e = await ask(there, VersusCog, VersusCog.versus, user(ALEX, "Alex"))
    assert "**Alex** leads **12–0**" in e.description, e.to_dict()
    assert "same puzzle yet" in await ask(here, VersusCog, VersusCog.versus, user(77, "New"))
    assert "yourself" not in await ask(here, VersusCog, VersusCog.versus, user(SAM, "Sam"))

    # The world averages 4.6 in these tests: beaten five times running here, never there.
    e = await ask(here, AchievementsCog, AchievementsCog.achievements)
    assert "🌍 **World Class**" in e.description and "🌱 **Regular**" in e.description, e.description
    e = await ask(there, AchievementsCog, AchievementsCog.achievements)
    assert "🔒 **World Class**" in e.description and "(0/5)" in e.description, e.description

    async with w.pool.acquire() as c:
        assert not (await achievements.for_players(c, [SAM]))[SAM][0], "no server, no results"
    with gc.using(await gc.get_settings(w.pool, here.id)):
        async with w.pool.acquire() as c:
            await c.execute("INSERT INTO banned_users (user_id, username) VALUES ($1, 'Alex')", ALEX)
    assert "same puzzle yet" in await ask(here, VersusCog, VersusCog.versus, user(ALEX, "Alex"))


async def check_the_daily_post_tells_what_happened(w):
    """Ten days of Sam winning alone, then Alex ends it."""
    # A Tuesday in mid-season, so no new week's board or award lands on the days checked.
    first = (datetime.date(2026, 11, 3) - datetime.date(2021, 6, 19)).days

    async def play(gid, mode):
        g, ch = Guild(gid, [user(SAM, "Sam"), user(ALEX, "Alex")]), Channel(gid)
        await gc.update_settings(w.pool, gid, timezone="Asia/Riyadh", post_mode=mode)
        said = []
        for i in range(11):
            best, other = (ALEX, SAM) if i == 10 else (SAM, ALEX)
            ch.sent.clear()
            await deliver(w, summary(g, ch, [f"👑 4/6: <@{best}>", f"5/6: <@{other}>"], i + 1,
                                     wall("Asia/Riyadh", first + i + 1, 0, 5)))
            said.append("\n".join(m if isinstance(m, str) else str(m.title) + "\n".join(f.value for f in m.fields)
                                  for m in ch.sent))
        return said

    days = await play(2727, "balanced")
    assert "**Sam** unlocked 👑 **First Crown**" in days[0], days[0]
    assert "**Sam** unlocked 🎩 **Hat-Trick**" in days[2] and "First Crown" not in days[2], days[2]
    assert "👑 **Sam**: 4 crowns in a row." in days[3], days[3]
    assert "Hat-Trick" not in days[3], "announced on its own day only"
    assert "**Sam**'s crown run is over after 10 days, ended by **Alex**." in days[10], days[10]
    assert all("🌍" in d for d in days), "the world comparison is still there"
    # Lively servers get it on days without a board too, and quiet ones never.
    lively = await play(2828, "lively")
    assert "Leaderboard" not in lively[3] and "4 crowns in a row" in lively[3], lively[3]
    assert not any(await play(2929, "quiet"))


async def check_each_server_speaks_its_own_language(w):
    g, ch = Guild(3030, [user(SAM, "Sam"), user(ALEX, "Alex")]), Channel(30)
    first, last = ((datetime.date(2026, m, d) - datetime.date(2021, 6, 19)).days
                   for m, d in ((10, 1), (12, 31)))
    english = Guild(3131, g.members), Channel(31)
    for guild, channel, code in ((g, ch, "ar"), (*english, "en")):
        await gc.update_settings(w.pool, guild.id, timezone="Asia/Riyadh")
        await gc.enter_guild(w.pool, guild.id)
        it = Interaction(guild.id)
        await ServerCog.setup_command.callback(
            ServerCog(w.bot), it, language=types.SimpleNamespace(value=code))
        assert ("حُفظ" in str(it.replies)) == (code == "ar"), it.replies
        with gc.using(await gc.get_settings(w.pool, guild.id)):
            async with w.pool.acquire() as c:
                await c.executemany(
                    "INSERT INTO scores (user_id, username, wordle_number, date, attempts) VALUES ($1, $2, $3, $4, $5)",
                    [(uid, name, k, wordle_date_for_number(k), n)
                     for uid, name, n in ((SAM, "Sam", 3), (ALEX, "Alex", 4)) for k in range(first, last)])

    # Both at once, as when midnight reaches them.
    midnight = wall("Asia/Riyadh", last + 1, 0, 5)
    with doubles.clock_at(midnight):
        await asyncio.gather(*(asyncio.create_task(w.events.on_message(summary(
            guild, channel, [f"👑 3/6: <@{SAM}>", f"4/6: <@{ALEX}>"], 92, midnight,
            wall("Asia/Riyadh", last, 15)))) for guild, channel in ((g, ch), english)))

    def words(channel):
        return "\n".join(m if isinstance(m, str) else "\n".join(
            [m.title or "", m.description or "", *(f.name + "\n" + f.value for f in m.fields),
             m.footer.text or ""]) for m in channel.sent)

    arabic = words(ch)
    left = {x for x in re.findall(r"[A-Za-z]{2,}", re.sub(r"`[^`]*`", "", arabic))}
    assert left <= {"Wordle", "Sam", "Alex", "CRANE"}, f"still in English: {left}"
    assert "🏆 جوائز" in arabic and "ديسمبر 2026" in arabic, arabic
    assert "🏆 Q4 2026 Awards 🏆" in words(english[1]) and not re.search("[ء-ي]", words(english[1]))

    # Saved awards are read back in it too, details included.
    for guild, name in ((g, "البطل"), (english[0], "🏆 Champion")):
        i = Interaction(guild.id)
        i.guild = guild
        with gc.using(await gc.get_settings(w.pool, guild.id)):
            await PeriodAwardsCog.award_history.callback(PeriodAwardsCog(w.bot), i)
        assert any(name in f.name for f in i.replies[-1].fields), i.replies[-1].to_dict()


async def check_past_streak_ties_are_credited(w):
    """The upgrade credits everyone who also played every day, on awards already saved."""
    c = await asyncpg.connect(await w.dbs.create())
    try:
        await c.execute((MIGRATIONS / "000_baseline.sql").read_text(encoding="utf-8"))
        days = [datetime.date(2026, 10, 1) + datetime.timedelta(days=k) for k in range(92)]
        await c.executemany(
            "INSERT INTO scores (user_id, username, wordle_number, date, attempts) VALUES ($1, 'p', $2, $3, 4)",
            [(u, (d - datetime.date(2021, 6, 19)).days, d) for u in (1, 2, 3) for d in days[u == 3:]])
        await c.execute(
            "INSERT INTO period_awards (period_type, year, period, category, user_id, username, metric, detail, games_played) "
            "VALUES ('quarter', 2026, 4, 'streak', 1, 'p', 92, '92 days in a row', 92), "
            "       ('quarter', 2026, 4, 'average', 1, 'p', 4, 'x', 92), ('year', 2026, 0, 'streak', 1, 'p', 92, 'y', 92)")
        await migrate(c, HOME)
        await c.execute("SELECT set_config('app.guild_id', $1, false)", str(HOME))
        rows = await c.fetch("SELECT category, period, user_id FROM period_awards ORDER BY 1, 2, 3")
        assert [tuple(r) for r in rows] == [
            ("average", 4, 1), ("streak", 0, 1), ("streak", 4, 1), ("streak", 4, 2)], rows
    finally:
        await c.close()


async def check_an_open_puzzles_answer_stays_secret(w):
    with gc.using(await gc.get_settings(w.pool, 1414)):
        async with w.pool.acquire() as c:
            for n, word in ((TODAY - 5, True), (TODAY, False)):
                d = wordle_date_for_number(n)
                await c.executemany(
                    "INSERT INTO scores (user_id, username, wordle_number, date, attempts) "
                    "VALUES ($1, 'P', $2, $3, NULL)", [(u, n, d) for u in range(1, 9)])
                won = await awards.compute_awards(c, d, d + datetime.timedelta(days=1), 1)
                for award in ("hardest", "solve"):
                    for shown in ("CRANE", "🌍 Worldwide"):
                        assert (shown in won[award][0]["detail"]) == word, won[award]


async def check_big_servers_need_no_query_per_player(w):
    real, calls = asyncpg.Connection.fetch, []

    async def counted(self, sql, *args, **kwargs):
        calls.append(sql)
        return await real(self, sql, *args, **kwargs)

    with gc.using(await gc.get_settings(w.pool, 1515)):
        async with w.pool.acquire() as c:
            await c.executemany(
                "INSERT INTO scores (user_id, username, wordle_number, date, attempts) VALUES ($1, $2, $3, $4, 4)",
                [(u, f"player{u}", TODAY - k, wordle_date_for_number(TODAY - k))
                 for u in range(1, 41) for k in range(1, {7: 9, 9: 11}.get(u, 6)) if (u, k) != (9, 3)])
            await c.execute("INSERT INTO voided_user_wordles (user_id, wordle_number) VALUES (9, $1)", TODAY - 3)
        asyncpg.Connection.fetch = counted
        try:
            cog, it = StreaksCog(w.bot), Interaction(1515)
            await cog.streaks.callback(cog, it)
            board, streak_calls = it.replies[0], len(calls)
            async with w.pool.acquire() as c:
                best = await awards.longest_streak(
                    c, wordle_date_for_number(TODAY - 10), wordle_date_for_number(TODAY))
        finally:
            asyncpg.Connection.fetch = real
    assert [(f.name, f.value) for f in board.fields[:2]] == [
        ("#1 player9", "9 in a row"), ("#2 player7", "8 in a row")], "a voided day is bridged"
    assert len(board.fields) == 15 and [(b["user_id"], b["metric"]) for b in best] == [(9, 9)]
    assert streak_calls <= 4 and len(calls) - streak_calls <= 4, (streak_calls, len(calls))


async def check_deleting_a_player(w):
    a_before, b_before = await w.scores(A), await w.scores(B)
    with gc.using(await gc.get_settings(w.pool, A)):
        async with w.pool.acquire() as c:
            await c.executemany(
                "INSERT INTO period_awards (period_type, year, period, category, detail, metric) "
                "VALUES ('quarter', 2026, $1, 'aces', $2, $3)",
                [(1, f"<@{SAM}> ×2, <@{ALEX}>", 3), (2, f"<@{SAM}>", 1)])
            await c.execute("INSERT INTO opt_outs (user_id) VALUES ($1)", SAM)
            await delete_player(c, SAM)
            aces = await c.fetch("SELECT detail, metric FROM period_awards WHERE category = 'aces'")
        assert [tuple(r) for r in aces] == [(f"<@{ALEX}>", 1)]
    assert await w.scores(A) == {k: v for k, v in a_before.items() if k[0] != SAM}
    assert await w.scores(B) == b_before, "the same player's other server is untouched"

    # Opted out: later summaries leave them out here, and only here.
    at = NOW + datetime.timedelta(days=1)
    await w.events.on_message(summary(w.a, w.ca, [f"👑 2/6: <@{SAM}> <@{ALEX}>"], 50, at))
    assert not any(u == SAM for u, _ in await w.scores(A))
    assert (ALEX, TODAY) in await w.scores(A)
    with gc.using(await gc.get_settings(w.pool, A)):
        async with w.pool.acquire() as c:
            assert await c.fetchval("SELECT COUNT(*) FROM uncontended_crowns WHERE wordle_number = $1",
                                    TODAY) == 0, "a shared crown is still shared"


async def check_deleting_and_purging_servers(w):
    b_before = await w.scores(B)
    with gc.using(await gc.get_settings(w.pool, A)):
        async with w.pool.acquire() as c:
            await delete_guild(c)
    assert await w.scores(A) == {} and await w.scores(B) == b_before

    now = doubles.NOW
    await gc.update_settings(w.pool, B, left_at=now - datetime.timedelta(days=31))
    await gc.update_settings(w.pool, HOME, left_at=now - datetime.timedelta(days=29))
    assert await purge_departed_guilds(w.pool) == 1
    owner = await asyncpg.connect(w.dbs.dsn(w.dbs.made[0], admin=True))
    left = {r[0] for r in await owner.fetch("SELECT DISTINCT guild_id FROM scores")}
    assert B not in left and HOME in left, left
    await owner.close()


async def check_formats_and_days(_w):
    assert find_result("Wordle 1,418 3/6*") == (1418, 3)
    assert find_result("Wordle 1418 X/6") == (1418, None)
    assert find_result("wordle 1.418 x/6") == (1418, None)
    assert find_result("Wordle 987 6/6") == (987, 6)
    assert find_result("Wordle 1,418 7/6") is None and find_result("I love Wordle") is None
    noon = datetime.datetime(2026, 11, 20, 12, tzinfo=UTC)
    n = (noon.date() - datetime.date(2021, 6, 19)).days
    assert [is_timely(n + k, noon) for k in (-2, -1, 0, 1, 2)] == [False, True, True, True, False]


async def main():
    async with World() as w:
        # In file order: later checks build on the scores earlier ones recorded.
        for name, fn in list(globals().items()):
            if name.startswith("check_"):
                # Its own task, like a real event, so the server in context can't leak.
                await asyncio.create_task(fn(w))
                print("ok ", name)
    print("\nAll server isolation checks passed.")


if __name__ == "__main__":
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())
