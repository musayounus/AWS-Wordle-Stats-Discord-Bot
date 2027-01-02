"""Joining, configuring and leaving a server."""
import asyncio
import datetime
import traceback
from typing import Optional
from zoneinfo import available_timezones

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
from db.pool import AWAY
from utils.admin_helpers import utcnow
from utils.guild_context import (
    GuildSettings, forget_settings, get_settings, guild_lock, update_settings, use, using,
)
from utils.guild_data import delete_guild
from utils.i18n import DISCORD_LOCALES, LANGUAGES, mark, t
from utils.parsing import SUMMARY_HEADER, close_day, record_summary, safe_send
from utils.worldwide import refresh

PURGE_AFTER = datetime.timedelta(days=30)
WAITING_FOR = datetime.timedelta(days=7)    # how far back to look once a timezone is set

POST_MODES = {
    "lively": mark("Lively: the leaderboard after every share, plus personal bests and awards"),
    "balanced": mark("Balanced: one leaderboard a day, plus personal bests and awards"),
    "quiet": mark("Quiet: only monthly, quarterly and yearly results"),
}

TIMEZONES = sorted(available_timezones())


def welcome_embed():
    embed = discord.Embed(
        title=t("👑 Crownle is ready"),
        description=t(
            "I keep score for your daily Wordle: leaderboards, streaks, crowns, and "
            "awards every quarter and year. There's nothing you need to set up."
        ),
        color=0xF1C40F,
    )
    embed.add_field(
        name=t("How scores get in"), inline=False,
        value=t(
            "• The official Wordle app's daily summary is read automatically\n"
            "• Or paste your result from the New York Times: `Wordle 1,418 3/6`\n"
            "• Finished after the summary was posted, or in another time zone? "
            "Share or paste your result and it still counts"
        ),
    )
    embed.add_field(
        name=t("For admins"), inline=False,
        value=t(
            "`/import` — run it in your Wordle channel to load past results\n"
            "`/setup` — set your language and timezone, choose the channel and how much I post"
        ),
    )
    embed.add_field(
        name=t("Everyone"), inline=False,
        value="`/leaderboard` · `/stats` · `/streaks` · `/help`",
    )
    embed.set_footer(text=t("Not affiliated with The New York Times."))
    return embed


def settings_embed(settings: GuildSettings):
    embed = discord.Embed(title=t("⚙️ Crownle settings"), color=0xF1C40F)
    channel = (f"<#{settings.post_channel_id}>" if settings.post_channel_id
               else t("Wherever results are posted"))
    embed.add_field(name=t("Language"), value=LANGUAGES[settings.language], inline=False)
    embed.add_field(name=t("Post channel"), value=channel, inline=False)
    embed.add_field(
        name=t("Timezone"), inline=False,
        value=settings.timezone or t("Not set. I'll ask if a daily summary needs it"),
    )
    embed.add_field(name=t("Automatic posts"), value=t(POST_MODES[settings.post_mode]), inline=False)
    embed.add_field(
        name=t("Pasted results"), inline=False,
        value=t("Anyone can paste their own") if settings.allow_paste else t("Admins only"),
    )
    embed.set_footer(text=t("Change any of these by running /setup with options."))
    return embed


def missing_permissions(channel):
    """Names of the permissions the bot lacks to post its results in `channel`."""
    perms = channel.permissions_for(channel.guild.me)
    return [label for attr, label in (
        ("view_channel", "View Channel"), ("send_messages", "Send Messages"),
        ("embed_links", "Embed Links"), ("attach_files", "Attach Files"),
    ) if not getattr(perms, attr)]


class ServerCog(commands.Cog):
    """Server setup, plus the background jobs that look after every server."""

    def __init__(self, bot):
        self.bot = bot
        # Started by settle_in, and watched by the heartbeat in bot.py.
        self.jobs = (self.close_days, self.purge_departed, self.update_worldwide)
        # {name: since when it hasn't managed its work}. The worldwide results are not in here:
        # they come from somebody else's website, and everything works without them.
        self.failing = {}
        # On the instance: what is added to the loop in the class body is not copied to it.
        self.update_worldwide.add_exception_type(*AWAY)

    async def cog_unload(self):
        for job in (self.settle_in, *self.jobs):
            job.cancel()

    def outcome(self, job, well):
        """A job reports its errors and goes on, so that it runs says nothing about its work."""
        if well:
            self.failing.pop(job, None)
        else:
            self.failing.setdefault(job, discord.utils.utcnow())

    # ── /setup ────────────────────────────────────────────────────────────────

    @app_commands.command(name="setup", description="(Admin-Only) View or change how Crownle works in this server")
    @app_commands.describe(
        channel="Where to post daily results and awards",
        timezone="Your server's timezone, e.g. Europe/London",
        posts="How much to post automatically",
        pasted_results="Let anyone paste their own Wordle result",
        language="The language I post in",
    )
    @app_commands.choices(posts=[
        app_commands.Choice(name=label, value=mode) for mode, label in POST_MODES.items()
    ], language=[
        app_commands.Choice(name=name, value=code) for code, name in LANGUAGES.items()
    ])
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def setup_command(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
        timezone: Optional[str] = None,
        posts: Optional[app_commands.Choice[str]] = None,
        pasted_results: Optional[bool] = None,
        language: Optional[app_commands.Choice[str]] = None,
    ):
        if timezone is not None and timezone not in TIMEZONES:
            await interaction.response.send_message(
                t("❌ I don't know the timezone `{name}`. Start typing a city and pick "
                  "one from the list, e.g. `Europe/London`.", name=timezone[:60]), ephemeral=True)
            return
        if channel is not None and (missing := missing_permissions(channel)):
            await interaction.response.send_message(
                t("❌ I can't post in {channel} yet. I need: {permissions}.",
                  channel=channel.mention, permissions=", ".join(missing)),
                ephemeral=True)
            return

        changes = {}
        if channel is not None:
            changes["post_channel_id"] = channel.id
        if timezone is not None:
            changes["timezone"] = timezone
        if posts is not None:
            changes["post_mode"] = posts.value
        if pasted_results is not None:
            changes["allow_paste"] = pasted_results
        if language is not None:
            changes["language"] = language.value
        before = await get_settings(self.bot.pg_pool, interaction.guild_id)
        settings = await update_settings(self.bot.pg_pool, interaction.guild_id, **changes)
        use(settings)      # answer in the language just chosen
        await interaction.response.send_message(
            t("✅ Saved.") if changes else None, embed=settings_embed(settings), ephemeral=True)

        results = self.bot.get_channel(settings.last_channel_id or 0)
        if before.timezone is None and settings.timezone is not None and results is not None:
            added = await add_waiting_summaries(self.bot.pg_pool, results)
            if added:
                await interaction.followup.send(
                    t("📥 Added {n} result(s) from daily summaries that were waiting for "
                      "your timezone.", n=added), ephemeral=True)

    @setup_command.autocomplete("timezone")
    async def timezone_autocomplete(self, interaction: discord.Interaction, typed: str):
        needle = typed.lower().replace(" ", "_")
        return [app_commands.Choice(name=z, value=z)
                for z in TIMEZONES if needle in z.lower()][:25]

    # ── joining and leaving ───────────────────────────────────────────────────

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild):
        async with self.bot.pg_pool.acquire() as conn:
            known = await conn.fetchval("SELECT 1 FROM guild_settings WHERE guild_id = $1", guild.id)
        # A first guess. Whatever an admin chose before the bot was removed stays.
        guess = DISCORD_LOCALES.get(str(guild.preferred_locale))
        use(await update_settings(self.bot.pg_pool, guild.id, left_at=None,
                                  **({"language": guess} if guess and not known else {})))
        print(f"➕ Joined a server ({len(self.bot.guilds)} total)", flush=True)
        channel = next(
            (c for c in [guild.system_channel, *guild.text_channels]
             if c is not None and not missing_permissions(c)), None)
        if channel is not None:
            await safe_send(channel, embed=welcome_embed())

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild):
        await update_settings(
            self.bot.pg_pool, guild.id, left_at=utcnow())
        print(f"➖ Left a server ({len(self.bot.guilds)} total)", flush=True)

    @commands.Cog.listener()
    async def on_ready(self):
        if not self.settle_in.is_running():
            self.settle_in.start()

    async def catch_up(self):
        """Notice joins and removals that happened while the bot was offline."""
        present = {g.id for g in self.bot.guilds}
        for guild_id in present:
            if (await get_settings(self.bot.pg_pool, guild_id)).left_at is not None:
                await update_settings(self.bot.pg_pool, guild_id, left_at=None)
        async with self.bot.pg_pool.acquire() as conn:
            known = await conn.fetch("SELECT guild_id FROM guild_settings WHERE left_at IS NULL")
        for row in known:
            if row["guild_id"] not in present:
                await update_settings(
                    self.bot.pg_pool, row["guild_id"],
                    left_at=utcnow())

    # ── background jobs ───────────────────────────────────────────────────────

    @tasks.loop(minutes=1)
    async def settle_in(self):
        """First catch up, then start the jobs. Tried every minute until it has worked once."""
        try:
            await self.catch_up()
        except Exception:
            print(f"❌ Catching up failed, no background jobs yet:\n{traceback.format_exc()}", flush=True)
            self.outcome("settle_in", False)
            return
        self.outcome("settle_in", True)
        for job in self.jobs:
            if not job.is_running():
                job.start()
        self.bot.dispatch("settled_in")
        self.settle_in.stop()

    @tasks.loop(minutes=30)
    async def close_days(self):
        """Finish yesterday for servers without the official daily summary."""
        well = True
        for guild in list(self.bot.guilds):
            try:
                with using(await get_settings(self.bot.pg_pool, guild.id)):
                    await close_day(self.bot)
            except Exception:
                # One server's failure must not stop the rest.
                well = False
                print(f"❌ Closing the day failed for {guild.id}:\n{traceback.format_exc()}", flush=True)
        # ponytail: one broken server withholds the whole signal. With many, give it an alarm of its own.
        self.outcome("close_days", well)

    @tasks.loop(hours=24)
    async def update_worldwide(self):
        """Our copy of how players everywhere did."""
        try:
            async with self.bot.pg_pool.acquire() as conn:
                await refresh(conn)
        except (OSError, asyncio.TimeoutError, *AWAY):
            raise       # the loop logs it and tries again, waiting longer each time
        except Exception:
            print(f"❌ Updating the worldwide results failed:\n{traceback.format_exc()}", flush=True)

    @tasks.loop(hours=1)        # often, so that one failure doesn't keep data for another day
    async def purge_departed(self):
        try:
            purged = await purge_departed_guilds(self.bot.pg_pool)
            if purged:
                print(f"🧹 Purged {purged} server(s) that removed the bot over 30 days ago", flush=True)
            self.outcome("purge_departed", True)
        except Exception:
            print(f"❌ Purge failed:\n{traceback.format_exc()}", flush=True)
            self.outcome("purge_departed", False)


async def add_waiting_summaries(pool, channel):
    """Record recent summaries that couldn't be dated before. Returns the new scores."""
    since, added = utcnow() - WAITING_FOR, 0
    try:
        async for message in channel.history(limit=None, after=since, oldest_first=True):
            if (message.author.id == config.OFFICIAL_WORDLE_BOT_ID
                    and SUMMARY_HEADER in (message.content or "")):
                async with guild_lock(channel.guild.id), pool.acquire() as conn:
                    recorded = await record_summary(conn, message, overwrite=False)
                added += recorded[2] if recorded else 0
    except discord.Forbidden:
        print(f"⚠️ Can't read the history of channel {channel.id}", flush=True)
    return added


async def purge_departed_guilds(pool, now=None):
    """Erase servers that removed the bot more than PURGE_AFTER ago."""
    cutoff = (now or utcnow()) - PURGE_AFTER
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM guild_settings WHERE left_at < $1", cutoff)
    for row in rows:
        settings = GuildSettings(**dict(row))
        with using(settings):
            async with pool.acquire() as conn:
                await delete_guild(conn)
                await conn.execute(
                    "DELETE FROM guild_settings WHERE guild_id = $1", settings.guild_id)
        forget_settings(settings.guild_id)
    return len(rows)


async def setup(bot):
    await bot.add_cog(ServerCog(bot))
