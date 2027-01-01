"""Self-check: what each admin and privacy command does to the database, and who may use it.

Run: testing/run.sh -- python test_admin.py

Describes how the commands work today. Where that is known to be wrong, the right behaviour
is in known_defects.py instead.
"""
import asyncio
import types

import discord
from discord import app_commands

import bot as app
import cogs.admin as admin_module
from cogs.admin import AdminCog
from cogs.banned_users import BannedUsersCog
from cogs.fails import FailsCog
from cogs.privacy import PrivacyCog
from test_commands import ADMIN, load
from test_guild_isolation import (
    A, ALEX, B, HOME, KIM, SAM, TODAY, Channel, Guild, Interaction, World, summary, user,
)
from utils import guild_context as gc
from utils.admin_helpers import wordle_date_for_number
from utils.leaderboard import generate_leaderboard_embed

N = TODAY - 5
sam, alex, kim = user(SAM, "Sam"), user(ALEX, "Alex"), user(KIM, "Kim")
TABLES = ("scores", "fails", "crowns", "uncontended_crowns", "summary_log", "leaderboard_snapshots",
          "banned_users", "voided_wordles", "voided_user_wordles", "opt_outs", "monthly_winners",
          "period_awards")


class Click(Interaction):
    """An interaction that can also have its message edited, as buttons do."""

    def __init__(self, gid, who=sam, manage_guild=True, channel=None):
        super().__init__(gid)
        self.user, self.channel, self.edits, self.private = who, channel, [], []
        self.permissions = discord.Permissions(manage_guild=manage_guild)
        self.guild, self.command, self.namespace = None, None, types.SimpleNamespace()
        self.type = discord.InteractionType.application_command

    async def send_message(self, content=None, embed=None, view=None, ephemeral=False, **_):
        self.view = view
        self.private.append(ephemeral)
        self.replies.append(content or embed)

    send = send_message

    async def edit_message(self, content=None, view=None):
        self.edits.append(content)

    edit_original_response = edit_message

    async def original_response(self):
        return types.SimpleNamespace(edit=self.edit_message)

    def is_done(self):
        return bool(self.replies)


def choice(value):
    return app_commands.Choice(name=str(value), value=str(value))


class Server:
    """Shorthand for one server: run commands in it and look at its tables."""

    def __init__(self, w, gid):
        self.w, self.gid = w, gid

    async def run(self, cog, command, *args, **kwargs):
        i = Click(self.gid, channel=kwargs.pop("channel", None))
        i.guild = kwargs.pop("guild", None)
        with gc.using(await gc.get_settings(self.w.pool, self.gid)):
            await command.callback(cog, i, *args, **kwargs)
        return i

    async def sql(self, query, *args):
        with gc.using(await gc.get_settings(self.w.pool, self.gid)):
            async with self.w.pool.acquire() as c:
                return [tuple(r) for r in await c.fetch(query, *args)]

    async def holders(self, table, n=N):
        return {r[0] for r in await self.sql(f"SELECT user_id FROM {table} WHERE wordle_number = $1", n)}

    async def score(self, who, n=N):
        rows = await self.sql("SELECT attempts FROM scores WHERE user_id = $1 AND wordle_number = $2", who.id, n)
        return rows[0][0] if rows else "none"

    async def everything(self):
        return {t: sorted(map(str, await self.sql(f"SELECT * FROM {t}"))) for t in TABLES}

    async def board(self):
        with gc.using(await gc.get_settings(self.w.pool, self.gid)):
            return str((await generate_leaderboard_embed(self.w.bot, season="all")).to_dict())


# ── who may use what ──────────────────────────────────────────────────────────

async def check_admin_commands_need_manage_server(_w):
    _, commands = await load()
    for c in commands:
        if c.name in ADMIN:
            try:
                await c._check_can_run(Click(A, manage_guild=False))
                raise AssertionError(f"/{c.name} ran without Manage Server")
            except app_commands.MissingPermissions:
                pass
        assert await c._check_can_run(Click(A)), c.name


async def check_every_command_passes_the_gate_first(w):
    tree, app.bot.pg_pool = app.bot.tree, w.pool
    gc.use(None)
    i = Click(None)
    assert not await tree.interaction_check(i) and i.private == [True], "not in direct messages"
    i = Click(A)
    assert await tree.interaction_check(i) and gc.current_guild_id() == A
    for gid, allowed in ((A, False), (HOME, True)):     # only the original server has two eras
        i = Click(gid)
        i.namespace.era = "legacy"
        assert await tree.interaction_check(i) == allowed and bool(i.replies) != allowed


async def check_errors_are_explained_without_details(w):
    tree, app.bot.pg_pool = app.bot.tree, w.pool
    i = Click(A)
    await tree.on_error(i, app_commands.MissingPermissions(["manage_guild"]))
    assert "Manage Server" in i.replies[0] and i.private == [True]
    i = Click(A)
    await tree.on_error(i, app_commands.AppCommandError("relation secret_table does not exist"))
    assert "Something went wrong" in i.replies[0] and "secret" not in i.replies[0]


# ── scores, fails and crowns ──────────────────────────────────────────────────

async def check_setting_and_removing_a_score(w):
    here, there, cog = Server(w, 4001), Server(w, 4002), AdminCog(w.bot)
    await here.run(cog, AdminCog.add_scores, sam, N, choice(4))
    assert await here.score(sam) == 4 and await here.holders("fails") == set()
    await here.run(cog, AdminCog.add_scores, sam, N, choice("X"))
    assert await here.score(sam) is None and await here.holders("fails") == {SAM}
    await here.run(cog, AdminCog.add_scores, sam, N, choice(3))
    assert await here.score(sam) == 3 and await here.holders("fails") == set()
    assert await here.holders("crowns") == set(), "a score alone is no crown"

    await here.run(cog, AdminCog.add_scores, sam, N, choice(3), crown=True)
    assert await here.holders("crowns") == await here.holders("uncontended_crowns") == {SAM}
    await here.run(cog, AdminCog.add_scores, alex, N, choice(3), crown=True)
    assert await here.holders("crowns") == {SAM, ALEX} and await here.holders("uncontended_crowns") == set()
    i = await here.run(cog, AdminCog.add_scores, alex, N, choice(2), crown=True)
    assert "Already holds a crown" in i.replies[0] and await here.score(alex) == 2

    await here.run(cog, AdminCog.remove_scores, alex, N)
    assert await here.score(alex) == "none"
    assert await here.holders("crowns") == await here.holders("uncontended_crowns") == {SAM}
    assert await there.score(sam) == "none", "another server sees none of it"


async def check_numbers_that_cannot_be_right_are_refused(w):
    s, cog, fails = Server(w, 4003), AdminCog(w.bot), FailsCog(w.bot)
    before = await s.everything()
    for bad in (-1, TODAY + 2):
        for c, command, more in (
            (cog, AdminCog.add_scores, (choice(3),)), (cog, AdminCog.remove_scores, ()),
            (cog, AdminCog.add_crowns, ()), (cog, AdminCog.remove_crowns, ()),
            (fails, FailsCog.add_fails, ()), (fails, FailsCog.remove_fails, ()),
            (cog, AdminCog.void_user_wordle, ()),
        ):
            i = await s.run(c, command, sam, bad, *more)
            assert i.replies[0].startswith("❌") and i.private == [True], (command.name, bad)
        assert (await s.run(cog, AdminCog.void_wordle, bad)).replies[0].startswith("❌")
    assert await s.everything() == before


async def check_fails(w):
    s, cog = Server(w, 4004), FailsCog(w.bot)
    await s.run(cog, FailsCog.add_fails, sam, N)
    await s.run(cog, FailsCog.add_fails, sam, N)
    assert await s.score(sam) is None and await s.holders("fails") == {SAM}
    await s.run(cog, FailsCog.remove_fails, sam, N)
    assert await s.score(sam) == "none" and await s.holders("fails") == set()
    await s.run(AdminCog(w.bot), AdminCog.add_scores, sam, N, choice(5))
    await s.run(cog, FailsCog.remove_fails, sam, N)
    assert await s.score(sam) == 5, "a solved game is not a fail to remove"


async def check_crowns(w):
    s, cog = Server(w, 4005), AdminCog(w.bot)
    await s.run(cog, AdminCog.add_crowns, sam, N)
    assert await s.score(sam) == "none" and await s.holders("uncontended_crowns") == {SAM}
    await s.run(cog, AdminCog.add_crowns, alex, N, choice(2))
    assert await s.score(alex) == 2
    assert await s.holders("crowns") == {SAM, ALEX} and await s.holders("uncontended_crowns") == set()
    assert "no change" in (await s.run(cog, AdminCog.add_crowns, alex, N, choice(4))).replies[0]
    assert await s.score(alex) == 2, "no change means the score too"
    await s.run(cog, AdminCog.add_crowns, kim, N, choice("X"))
    assert await s.holders("fails") == {KIM}
    for who in (alex, kim):
        await s.run(cog, AdminCog.remove_crowns, who, N)
    assert await s.holders("crowns") == await s.holders("uncontended_crowns") == {SAM}
    assert "didn't hold" in (await s.run(cog, AdminCog.remove_crowns, alex, N)).replies[0]


# ── bans and voids ────────────────────────────────────────────────────────────

async def check_a_ban_hides_and_an_unban_restores(w):
    s, cog = Server(w, 4006), AdminCog(w.bot)
    for who, n in ((sam, 3), (alex, 4)):
        await s.run(cog, AdminCog.add_scores, who, N, choice(n))
    before = await s.everything()
    nobody = (await s.run(BannedUsersCog(w.bot), BannedUsersCog.banned_users)).replies[0]
    assert "No users are currently banned" in nobody
    await s.run(cog, AdminCog.banuser, alex)
    await s.run(cog, AdminCog.banuser, alex)
    assert "Alex" not in await s.board() and "Sam" in await s.board()
    assert await s.score(alex) == 4, "hidden, not deleted"
    listed = (await s.run(BannedUsersCog(w.bot), BannedUsersCog.banned_users)).replies[0]
    assert "Alex" in listed.description and "Sam" not in listed.description
    await s.run(cog, AdminCog.unbanuser, alex)
    assert await s.everything() == before and "Alex" in await s.board()


async def check_voids_can_be_undone(w):
    s, cog = Server(w, 4007), AdminCog(w.bot)
    for who, n in ((sam, 3), (alex, 4)):
        await s.run(cog, AdminCog.add_scores, who, N, choice(n))
    before, board = await s.everything(), await s.board()

    await s.run(cog, AdminCog.void_wordle, N, "wrong puzzle")
    assert "No scores yet" in await s.board()
    listed = (await s.run(cog, AdminCog.voided_wordles_list)).replies[0]
    assert "wrong puzzle" in listed.fields[0].value
    await s.run(cog, AdminCog.unvoid_wordle, N)
    assert await s.everything() == before and await s.board() == board

    await s.run(cog, AdminCog.void_user_wordle, sam, N)
    assert "Sam" not in await s.board() and "Alex" in await s.board()
    for filter_by, shown in ((None, 1), (sam, 1), (alex, 0)):
        reply = (await s.run(cog, AdminCog.voided_user_wordles_list, filter_by)).replies[0]
        assert len(getattr(reply, "fields", ())) == shown, filter_by
    await s.run(cog, AdminCog.unvoid_user_wordle, sam, N)
    assert await s.everything() == before and await s.board() == board
    assert "was not voided" in (await s.run(cog, AdminCog.unvoid_user_wordle, sam, N)).replies[0]


# ── reset ─────────────────────────────────────────────────────────────────────

async def fill(s):
    """A row in every table of a server."""
    d = wordle_date_for_number(N)
    for sql in (
        "INSERT INTO scores (user_id, username, wordle_number, date, attempts) VALUES (1, 'x', $1, $2, 3)",
        "INSERT INTO fails (user_id, username, wordle_number, date) VALUES (2, 'y', $1, $2)",
        "INSERT INTO crowns (user_id, username, wordle_number, date) VALUES (1, 'x', $1, $2)",
        "INSERT INTO uncontended_crowns (user_id, username, wordle_number, date) VALUES (1, 'x', $1, $2)",
        "INSERT INTO summary_log (message_id, wordle_number, posted_at) VALUES (1, $1, $2::date)",
        "INSERT INTO leaderboard_snapshots (wordle_number, user_id, rank) SELECT $1, 1, 1 WHERE $2::date IS NOT NULL",
        "INSERT INTO banned_users (user_id, username) SELECT 3, 'z' WHERE $1::int > 0 AND $2::date IS NOT NULL",
        "INSERT INTO voided_wordles (wordle_number) SELECT $1 WHERE $2::date IS NOT NULL",
        "INSERT INTO voided_user_wordles (user_id, wordle_number) SELECT 1, $1 WHERE $2::date IS NOT NULL",
        "INSERT INTO opt_outs (user_id) SELECT 4 WHERE $1::int > 0 AND $2::date IS NOT NULL",
        "INSERT INTO monthly_winners (year, month, user_id, username) SELECT 2026, 5, $1, 'x' WHERE $2::date IS NOT NULL",
        "INSERT INTO period_awards (period_type, year, period, category, user_id, username, metric) "
        "SELECT 'quarter', 2026, 3, 'champion', 1, 'x', $1::int WHERE $2::date IS NOT NULL",
    ):
        await s.sql(sql, N, d)


async def check_a_reset_needs_the_same_admin_and_spares_the_rest(w):
    here, there, cog = Server(w, 4008), Server(w, 4009), AdminCog(w.bot)
    for s in (here, there):
        await fill(s)
    before, next_door = await here.everything(), await there.everything()
    assert all(before.values()), before
    i = await here.run(cog, AdminCog.resetleaderboard)
    assert await here.everything() == before, "asking is not doing"

    stranger = Click(here.gid, alex)
    for button in (i.view.confirm, i.view.cancel):
        await button.callback(stranger)
    assert stranger.private == [True, True] and await here.everything() == before

    other = await here.run(cog, AdminCog.resetleaderboard)
    await other.view.cancel.callback(other)
    assert "cancelled" in other.edits[-1] and await here.everything() == before
    late = await here.run(cog, AdminCog.resetleaderboard)
    await late.view.on_timeout()
    assert "timed out" in late.edits[-1] and all(b.disabled for b in late.view.children)

    await i.view.confirm.callback(i)
    after = await here.everything()
    gone = {"scores", "fails", "crowns", "uncontended_crowns", "summary_log", "leaderboard_snapshots"}
    assert {t for t, rows in after.items() if not rows} == gone
    assert all(after[t] == before[t] for t in set(TABLES) - gone)
    assert "Leaderboard reset" in i.edits[-1] and await there.everything() == next_door


# ── import ────────────────────────────────────────────────────────────────────

async def check_the_import_command(w):
    s, cog = Server(w, 4010), AdminCog(w.bot)
    ch = Channel(4010)
    allowed = dict(view_channel=True, read_message_history=True, send_messages=True)
    ch.permissions_for = lambda _me: types.SimpleNamespace(**allowed)
    g = Guild(s.gid, [sam])
    g.me = None
    ch.past = [summary(g, ch, [f"👑 3/6: <@{SAM}>"])]

    async def run():
        return await s.run(cog, AdminCog.import_scores, channel=ch, guild=g)

    allowed["read_message_history"] = False
    assert "Read Message History" in (await run()).replies[0] and not ch.sent
    allowed["read_message_history"] = True
    cog._importing = {s.gid}
    assert "already running" in (await run()).replies[0] and not ch.sent
    cog._importing = {1, 2, 3}
    assert "busy" in (await run()).replies[0] and not ch.sent
    cog._importing = set()
    assert await s.score(sam, TODAY - 1) == "none"

    await run()
    assert "Import complete" in ch.sent[-1] and await s.score(sam, TODAY - 1) == 3
    assert not cog._importing, "ready for the next one"

    async def broken(*_):
        raise RuntimeError("history unavailable")

    real, admin_module.import_history = admin_module.import_history, broken
    try:
        await run()
    finally:
        admin_module.import_history = real
    assert "stopped early" in ch.sent[-1] and "history unavailable" not in ch.sent[-1]
    assert not cog._importing, "a failed import must not block the next"


# ── a player's own data ───────────────────────────────────────────────────────

async def check_players_control_their_own_data(w):
    here, there, cog = Server(w, 4011), Server(w, 4012), PrivacyCog(w.bot)
    admin = AdminCog(w.bot)
    for s in (here, there):
        for who in (sam, alex):
            await s.run(admin, AdminCog.add_scores, who, N, choice(3), crown=True)
    before, next_door = await here.everything(), await there.everything()

    i = await here.run(cog, PrivacyCog.delete_my_data)
    assert i.private == [True] and await here.everything() == before, "asking is not doing"
    await i.view.cancel.callback(i)
    assert await here.everything() == before

    i = await here.run(cog, PrivacyCog.delete_my_data)
    await i.view.confirm.callback(i)
    assert await here.score(sam) == "none" and await here.score(alex) == 3
    assert await here.sql("SELECT * FROM opt_outs") == [], "still tracked unless asked otherwise"
    assert await there.everything() == next_door

    i = await here.run(cog, PrivacyCog.delete_my_data, True)
    await i.view.confirm.callback(i)
    assert await here.sql("SELECT user_id FROM opt_outs") == [(SAM,)]
    assert "from now on" in (await here.run(cog, PrivacyCog.track_me)).replies[0]
    assert await here.sql("SELECT * FROM opt_outs") == []
    assert "already" in (await here.run(cog, PrivacyCog.track_me)).replies[0]


async def main():
    async with World() as w:
        for name, check in list(globals().items()):
            if name.startswith("check_"):
                await asyncio.create_task(check(w))
                print("ok ", name)


if __name__ == "__main__":
    asyncio.run(main())
