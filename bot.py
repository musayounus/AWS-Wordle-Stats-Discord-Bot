import os
import sys
import io
import datetime
import pkgutil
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

# prevent duplicate runs
import psutil
def is_bot_already_running():
    current_pid = os.getpid()
    for proc in psutil.process_iter(['pid','name','cmdline']):
        try:
            # On Windows a venv's python.exe is a launcher with our own command line.
            if proc.info['pid'] in (current_pid, os.getppid()):
                continue
            cmd = proc.info['cmdline']
            if proc.info['name'] and 'python' in proc.info['name'].lower() and cmd and 'bot.py' in ' '.join(cmd):
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return False

if is_bot_already_running():
    print("⛔ Another bot instance is already running. Exiting.")
    sys.exit(1)

# Load .env early (for TOKEN, AWS_REGION, RDS_*, etc)
load_dotenv()

# Central config
import config

from db import checks
from utils.guild_context import enter_guild
from utils.i18n import CommandTranslator, t


class GuildTree(app_commands.CommandTree):
    """Points every slash command at the server it was used in."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild_id is None:
            await interaction.response.send_message(
                t("I keep score per server, so use me inside one."), ephemeral=True)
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

# Database pool
from db.pool import create_db_pool

@bot.event
async def setup_hook():
    # 1) Connect to the database. The schema is applied separately: python -m db.migrate
    bot.pg_pool = await create_db_pool()
    print("✅ Database pool initialized.")

    # 2) Load all cogs. Discovered rather than listed, so a new cogs/*.py is
    # picked up without also having to register it here. Cogs are independent,
    # so alphabetical load order is fine.
    #
    # Resolved against this file, not the process CWD: a bare "cogs" would yield
    # nothing if the bot were ever started from another directory, and an empty
    # list loads no cogs while printing no error at all.
    cogs_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cogs")
    COGS_LIST = [f"cogs.{m.name}" for m in pkgutil.iter_modules([cogs_dir])]
    if not COGS_LIST:
        print(f"❌ No cogs discovered in {cogs_dir} — the bot will have no commands.")
    for cog in COGS_LIST:
        try:
            await bot.load_extension(cog)
            print(f"✅ Loaded cog: {cog}")
        except Exception as e:
            print(f"❌ Failed loading {cog}: {e}")

    # 3) Sync slash commands globally & to test guild (if TEST_GUILD_ID is set)
    try:
        await bot.tree.set_translator(CommandTranslator())
        await bot.tree.sync()
        if config.TEST_GUILD_ID:
            await bot.tree.sync(guild=discord.Object(id=config.TEST_GUILD_ID))
        print("✅ Slash commands synced.")
    except Exception as e:
        print(f"⚠️ Error syncing slash commands: {e}")

def standing_still():
    """Whatever has to run and doesn't: the connection to Discord, and the background jobs."""
    found = [] if bot.connected else ["no connection to Discord"]
    for job in bot.get_cog("ServerCog").jobs:
        due = job.next_iteration
        if not job.is_running():
            found.append(f"{job.coro.__name__} has stopped")
        elif due and discord.utils.utcnow() - due > datetime.timedelta(hours=1):
            found.append(f"{job.coro.__name__} is stuck")
    return found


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

if __name__ == "__main__":
    try:
        bot.run(config.TOKEN)
    except Exception as e:
        print(f"❌ Error starting bot: {e}")