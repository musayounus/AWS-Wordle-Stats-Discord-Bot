import discord
from discord import app_commands
from discord.ext import commands

from utils.achievements import ACHIEVEMENTS, for_players
from utils.admin_helpers import wordle_date_for_number
from utils.i18n import full_date, t


class AchievementsCog(commands.Cog):
    """What a player has unlocked, and how close the rest is."""

    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="achievements", description="What you have unlocked, and what's left to get")
    @app_commands.describe(user="Optional user to check (defaults to yourself)")
    async def achievements(self, interaction: discord.Interaction, user: discord.User = None):
        await interaction.response.defer(thinking=True)
        player = user or interaction.user
        async with self.bot.pg_pool.acquire() as conn:
            earned, now = (await for_players(conn, [player.id]))[player.id]
        await interaction.followup.send(embed=achievements_embed(player.display_name, earned, now))


def achievements_embed(name, earned, now):
    done, left = [], []
    for key, emoji, title, how, counter, goal in ACHIEVEMENTS:
        if key in earned:
            when = full_date(wordle_date_for_number(earned[key]))
            done.append((earned[key], f"{emoji} **{t(title)}**: {t(how)} ({when})"))
        else:
            left.append((now[counter] / goal, f"🔒 **{t(title)}**: {t(how)}"
                         + (f" ({now[counter]}/{goal})" if goal > 1 else "")))
    embed = discord.Embed(
        title=t("🏅 {name}'s achievements", name=discord.utils.escape_markdown(name)),
        description="\n".join(line for _, line in sorted(done, key=lambda d: -d[0])),
        color=0xF1C40F)
    if left:
        # Nearest first.
        lines = "\n".join(line for _, line in sorted(left, key=lambda d: -d[0]))
        embed.description = f"{embed.description}\n\n{lines}".strip()
    embed.set_footer(text=t("{n} of {total} unlocked", n=len(done), total=len(ACHIEVEMENTS)))
    return embed


async def setup(bot):
    await bot.add_cog(AchievementsCog(bot))
