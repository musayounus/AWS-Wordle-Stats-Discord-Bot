import sys
import io
import os
import socket
import asyncio
import datetime
import functools
import traceback
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

# Fix Windows console encoding for emoji output
if sys.platform == 'win32':
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')

# Load .env early (for TOKEN, AWS_REGION, RDS_*, etc)
load_dotenv()

# Central config
import config

from db import checks
from db.pool import create_db_pool
from utils import single_instance
from utils.guild_context import GuildSettings, enter_guild, use
from utils.i18n import DISCORD_LOCALES, CommandTranslator, t

# Every feature. One that is missing or broken keeps the bot offline.
COGS = (
    "achievements", "admin", "banned_users", "crowns", "distribution", "events", "fails", "help",
    "leaderboard", "monthly_winners", "period_awards", "privacy", "puzzle", "server", "streaks",
    "uncontended_crowns", "versus",
)


class GuildTree(app_commands.CommandTree):
    """Points every slash command at the server it was used in."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild_id is None:
            await interaction.response.send_message(
                t("I keep score per server, so use me inside one."), ephemeral=True)
            return False
        if bot.pg_pool is None:     # in quarantine: see setup_hook
            if interaction.type is discord.InteractionType.application_command:
                use(GuildSettings(interaction.guild_id, language=DISCORD_LOCALES.get(
                    str(interaction.guild_locale), "en")))
                await interaction.response.send_message(
                    t("🔧 My data is being checked, so I can't do anything right now. "
                      "Nothing was saved or deleted. Please try again later."), ephemeral=True)
            return False
        settings = await enter_guild(bot.pg_pool, interaction.guild_id)
        if (getattr(interaction.namespace, "era", None) == "legacy"
                and not settings.era_start_wordle
                and interaction.type is discord.InteractionType.application_command):
            await interaction.response.send_message(
                t("ℹ️ This server has only one era, so there's no legacy board to show."),
                ephemeral=True)
            return False
        return not config.TESTING_MODE or await _testing_mode_check(interaction)

    async def on_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        if isinstance(error, app_commands.MissingPermissions):
            text = t("⛔ You need the Manage Server permission to use this command.")
        elif isinstance(error, app_commands.CheckFailure):
            return  # interaction_check has already replied
        else:
            text = t("⚠️ Something went wrong. Please try again in a moment.")
            name = interaction.command.name if interaction.command else "?"
            print(f"❌ /{name} failed:\n"
                  + "".join(traceback.format_exception(error)), flush=True)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=True)
            else:
                await interaction.response.send_message(text, ephemeral=True)
        except discord.HTTPException:
            pass


# Bot instance. Server-only: every command reads or writes one server's scores.
# Mentions in leaderboards and awards may ping players, never roles or everyone.
bot = commands.Bot(
    command_prefix=commands.when_mentioned,
    help_command=None,
    intents=config.INTENTS,
    tree_cls=GuildTree,
    allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=False, private_channel=False),
    allowed_installs=app_commands.AppInstallationType(guild=True, user=False),
    allowed_mentions=discord.AllowedMentions(everyone=False, roles=False),
)
bot.pg_pool = None      # until the database has passed its checks
bot.connected = False   # to Discord's gateway

# Testing-mode hardening: admin-only slash invocations, every response
# ephemeral by default. Gets stripped entirely once TESTING_MODE is off.
if config.TESTING_MODE:
    print("🔧 TESTING_MODE active: admin-only invocations, ephemeral responses.", flush=True)

    def _force_ephemeral(orig):
        @functools.wraps(orig)
        async def wrapper(self, *args, **kwargs):
            kwargs.setdefault("ephemeral", True)
            return await orig(self, *args, **kwargs)
        return wrapper

    discord.InteractionResponse.send_message = _force_ephemeral(
        discord.InteractionResponse.send_message)
    discord.InteractionResponse.defer = _force_ephemeral(
        discord.InteractionResponse.defer)
    discord.Webhook.send = _force_ephemeral(discord.Webhook.send)

    async def _testing_mode_check(interaction: discord.Interaction) -> bool:
        perms = getattr(interaction.user, "guild_permissions", None)
        if perms is not None and perms.administrator:
            return True
        try:
            await interaction.response.send_message(
                "🔧 Bot is in testing mode — admin only. Ask the server admin to disable testing mode when ready.",
                ephemeral=True,
            )
        except discord.InteractionResponded:
            pass
        return False

@bot.event
async def setup_hook():
    """Runs before the bot can receive anything. Whatever fails here keeps it offline."""
    try:
        bot.pg_pool = await create_db_pool()
    except checks.Quarantined as e:
        # Online, to say so. Without a pool and without features there is nothing to leak.
        print(f"⛔ No database and no features: {e}", flush=True)
        return
    # The schema is applied separately: python -m db.migrate
    async with bot.pg_pool.acquire() as conn:
        if found := await checks.problems(conn):
            raise checks.Unsafe("; ".join(found))
    print("✅ Database checked.", flush=True)

    for cog in COGS:
        await bot.load_extension(f"cogs.{cog}")
    await bot.tree.set_translator(CommandTranslator())
    synced = {c.name for c in await bot.tree.sync()}
    if config.TEST_GUILD_ID:
        await bot.tree.sync(guild=discord.Object(id=config.TEST_GUILD_ID))
    if missing := {c.name for c in bot.tree.get_commands()} - synced:
        raise RuntimeError(f"Discord did not register {sorted(missing)}")
    print("✅ Slash commands synced.")
    print("✅ Startup checks passed.", flush=True)

def standing_still():
    """Whatever has to work and doesn't: the connection to Discord, and the background jobs."""
    found = [] if bot.connected else ["no connection to Discord"]
    cog, an_hour_ago = bot.get_cog("ServerCog"), discord.utils.utcnow() - datetime.timedelta(hours=1)
    found += [f"{name} has been failing since {since:%H:%M} UTC" for name, since in cog.failing.items()
              if since < an_hour_ago]
    for job in cog.jobs:
        due = job.next_iteration
        if not job.is_running():
            found.append(f"{job.coro.__name__} has stopped")
        elif due and due < an_hour_ago:
            found.append(f"{job.coro.__name__} is stuck")
    return found


def ready():
    """Tell systemd that the bot works. It waits for this: see Type=notify in ops/crownle.service."""
    if address := os.environ.get("NOTIFY_SOCKET"):
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.sendto(b"READY=1", address)


@tasks.loop(minutes=5)
async def heartbeat():
    """Liveness signal — only emitted when results can be received and stored.

    CloudWatch turns any log line containing "Heartbeat" into the BotHeartbeat
    metric, and the wordle-bot-no-logs alarm fires when that metric stops. So the
    word must never be printed on a run where something is wrong: a bot that keeps
    logging while every query fails is precisely what hid the September 2026 outage
    for nine days. The failure lines below deliberately avoid the word.
    """
    try:
        async with bot.pg_pool.acquire() as conn:
            # Stores a result like a real one, and takes it back.
            found = standing_still() + await checks.canary(conn, ("scores", "summary_log"))
    except Exception as e:
        print(f"❌ Database check failed, liveness signal withheld: {e!r}", flush=True)
        return
    if found:
        print(f"❌ Liveness signal withheld: {'; '.join(found)}", flush=True)
        return
    print("💓 Heartbeat: bot is alive", flush=True)
    ready()

@bot.event
async def on_ready():
    bot.connected = True
    print(f"✅ Logged in as {bot.user} (ID: {bot.user.id})")

@bot.event
async def on_resumed():
    bot.connected = True

@bot.event
async def on_disconnect():
    bot.connected = False

@bot.event
async def on_settled_in():
    """Sent by cogs/server.py once it has caught up. Never in quarantine, so the alarm goes off."""
    if not heartbeat.is_running():
        heartbeat.start()

@bot.event
async def on_error(event_method, *args, **kwargs):
    print(f"❌ Unhandled error in {event_method}:\n{traceback.format_exc()}")

# For systemd: starting again won't help, someone has to look. See ops/crownle.service.
NEEDS_ATTENTION = 78


async def check():
    """Everything up to the connection to Discord's gateway. Without that, no result can come in."""
    async with bot:
        await bot.login(config.TOKEN)       # runs setup_hook
        if bot.pg_pool is None:
            raise checks.Unsafe("the database is in quarantine")
        await bot.pg_pool.close()


def main(only_check=False):
    """Run until stopped. Returns the exit status, 0 only when somebody asked it to stop."""
    lock = single_instance.take()       # held until this returns
    if lock is None:
        print("⛔ Another bot is already running on this account.", flush=True)
        return 1
    try:
        asyncio.run(check()) if only_check else bot.run(config.TOKEN)
    except checks.Unsafe as e:
        print(f"⛔ Not starting: {e}", flush=True)
        return NEEDS_ATTENTION
    except Exception as e:
        print(f"❌ The bot has stopped: {e}\n{traceback.format_exc()}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(only_check="--check" in sys.argv[1:]))
