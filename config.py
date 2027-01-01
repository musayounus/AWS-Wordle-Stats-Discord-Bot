import os
from dotenv import load_dotenv
import discord

# Load from .env
load_dotenv()

# ── Discord / Bot settings ────────────────────────────────────────────────────
TOKEN                = os.getenv("DISCORD_BOT_TOKEN")
_test_guild_env      = os.getenv("TEST_GUILD_ID")
TEST_GUILD_ID        = int(_test_guild_env) if _test_guild_env else None

# When True: only server admins can invoke slash commands, all command
# responses default to ephemeral (only the invoker sees them), and passive
# bot-initiated channel messages (personal-best praise, summary leaderboard
# auto-post) are suppressed. Flip off for production.
TESTING_MODE         = os.getenv("TESTING_MODE", "false").lower() in ("true", "1", "yes")

# Discord user ID of the official Wordle app. Only summary messages from
# this account are accepted by parse_summary_message; anyone else typing
# "Here are yesterday's results:" is ignored.
OFFICIAL_WORDLE_BOT_ID = int(os.getenv("OFFICIAL_WORDLE_BOT_ID", "1211781489931452447"))

# Timezone, era start, posting style and minimum games are per server: see
# utils/guild_context.py and the guild_settings table.

# ── Seasons ───────────────────────────────────────────────────────────────────
# The default leaderboard, crown, uncontended and fail boards show only the
# quarter currently in progress, so standings start fresh each quarter like a
# game season. Nothing is ever deleted: the window is purely a query filter, and
# season=all restores the full-era view.
#
# Seasons begin at Q4 2026 (1 October 2026). Before that point no season filter
# is applied at all, so behaviour is unchanged until the cutover date.
SEASON_FIRST_YEAR = int(os.getenv("SEASON_FIRST_YEAR", 2026))
SEASON_FIRST_QUARTER = int(os.getenv("SEASON_FIRST_QUARTER", 4))

# ── Awards ────────────────────────────────────────────────────────────────────
# Games needed to qualify for a period award, as a fraction of the days actually
# played in that window. Windows vary by length and by when a server joined, so a
# fixed count cannot serve them all. guild_settings can pin a fixed count instead.
ATTENDANCE_FRACTION = float(os.getenv("ATTENDANCE_FRACTION", 0.75))
MIN_AWARD_GAMES = int(os.getenv("MIN_AWARD_GAMES", 7))

# First quarter ever scored. Q3 2026 (Jul-Sep) is fully covered by era data, so
# it is the first, announced on 1 October 2026. Q2 2026 and earlier are skipped
# because the era began partway through Q2. Every quarter runs from then on.
QUARTERLY_FIRST_YEAR = int(os.getenv("QUARTERLY_FIRST_YEAR", 2026))
QUARTERLY_FIRST_QUARTER = int(os.getenv("QUARTERLY_FIRST_QUARTER", 3))

# The same four awards over a calendar year, announced on 1 January. 2026 is
# first, covering the era window (1 May - 31 Dec) rather than the full year.
YEARLY_FIRST_YEAR = int(os.getenv("YEARLY_FIRST_YEAR", 2026))

# "Solve of the quarter" compares a score against everyone else who played that
# day. Days with fewer than this many *other* players are ignored, so a thin day
# can't produce a huge delta from noise.
SOLVE_MIN_OTHERS = int(os.getenv("SOLVE_MIN_OTHERS", 3))

# Champion of the quarter: each component is min-max normalised to 0-100 across
# the qualifying field, then weighted by these. Must sum to 100.
CHAMPION_WEIGHTS = {
    "avg": int(os.getenv("CHAMPION_WEIGHT_AVG", 40)),
    "crowns": int(os.getenv("CHAMPION_WEIGHT_CROWNS", 25)),
    "uncons": int(os.getenv("CHAMPION_WEIGHT_UNCONS", 15)),
    "solve": int(os.getenv("CHAMPION_WEIGHT_SOLVE", 10)),
    "games": int(os.getenv("CHAMPION_WEIGHT_GAMES", 10)),
}

# ── AWS / RDS settings ────────────────────────────────────────────────────────
AWS_REGION       = os.getenv("AWS_REGION", "eu-central-1")
RDS_SECRET_ARN   = os.getenv("RDS_SECRET_ARN")
RDS_HOST         = os.getenv("RDS_HOST")
RDS_DBNAME       = os.getenv("RDS_DBNAME")
# Which database that has to be, as `python -m db.recovery status` shows it. A name alone
# can end up on another database, for example after a restore.
DATABASE_IDENTITY = os.getenv("DATABASE_IDENTITY")
RDS_PORT         = int(os.getenv("RDS_PORT", 5432))
# Set to connect straight to a database without AWS, e.g. for local development.
DATABASE_URL     = os.getenv("DATABASE_URL")

# ── Bot Intents ───────────────────────────────────────────────────────────────
INTENTS = discord.Intents.default()
INTENTS.messages        = True
INTENTS.message_content = True
INTENTS.guilds          = True
INTENTS.members         = True