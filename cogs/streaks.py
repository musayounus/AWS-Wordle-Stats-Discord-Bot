import discord
from discord import app_commands
from discord.ext import commands
from utils.parsing import calculate_streak
from utils.admin_helpers import NOT_VOIDED_SQL, load_voided_set, load_voided_sets
from utils.i18n import t
from utils.range_filters import build_era_filter

class StreaksCog(commands.Cog):
    """Commands for viewing individual and top streaks. Current era only."""

    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(
        name="streak",
        description="Show your current Wordle streak (current era only)",
    )
    async def streak(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True)
        era_filter, _ = build_era_filter("current", column="s.wordle_number")
        async with self.bot.pg_pool.acquire() as conn:
            rows = await conn.fetch(f"""
                SELECT wordle_number
                FROM scores s
                WHERE s.user_id = $1
                  AND s.user_id NOT IN (SELECT user_id FROM banned_users)
                  AND {NOT_VOIDED_SQL.format(alias='s')}
                  {era_filter}
                ORDER BY wordle_number
            """, interaction.user.id)
            voided = await load_voided_set(conn, interaction.user.id)
        wordles = [r["wordle_number"] for r in rows]
        streak_count = calculate_streak(wordles, voided=voided)
        await interaction.followup.send(
            t("🔥 Your current streak is **{n}** Wordles in a row.", n=streak_count))

    @app_commands.command(
        name="streaks",
        description="Top 15 Wordle streaks (current era only)",
    )
    async def streaks(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True)
        era_filter, _ = build_era_filter("current", column="s.wordle_number")
        async with self.bot.pg_pool.acquire() as conn:
            users = await conn.fetch(f"""
                SELECT s.user_id, MAX(s.username) AS username,
                       array_agg(s.wordle_number) AS wordles
                FROM scores s
                WHERE s.user_id NOT IN (SELECT user_id FROM banned_users)
                  AND {NOT_VOIDED_SQL.format(alias='s')}
                  {era_filter}
                GROUP BY s.user_id
                ORDER BY s.user_id
            """)
            voided_for = await load_voided_sets(conn)
        results = []
        for user in users:
            streak_count = calculate_streak(user["wordles"], voided=voided_for(user["user_id"]))
            if streak_count > 0:
                results.append((user["username"], streak_count))
        if not results:
            await interaction.followup.send(
                t("🔥 No streaks yet.")
            )
            return
        results.sort(key=lambda x: x[1], reverse=True)
        embed = discord.Embed(title=t("🔥 Top Streaks 🔥"), color=0xff9900)
        for idx, (user, streak_count) in enumerate(results[:15], start=1):
            embed.add_field(name=f"#{idx} {user}", value=t("{n} in a row", n=streak_count), inline=False)
        await interaction.followup.send(embed=embed)

async def setup(bot):
    await bot.add_cog(StreaksCog(bot))
