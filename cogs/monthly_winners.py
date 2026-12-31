import discord
from discord import app_commands
from discord.ext import commands

from utils.admin_helpers import wordle_date_for_number
from utils.awards import name_all
from utils.guild_context import current
from utils.i18n import month_and_year, t
from utils.range_filters import ERA_CHOICES


class MonthlyWinnersCog(commands.Cog):
    """Show the per-month 1st-place winners (auto-recorded each month)."""

    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(
        name="monthly_champions",
        description="Show the 1st-place winner of each past month",
    )
    @app_commands.describe(
        era="current (default), legacy (before this server's current era) or combined",
    )
    @app_commands.choices(era=ERA_CHOICES)
    async def monthly_winners(
        self,
        interaction: discord.Interaction,
        era: app_commands.Choice[str] = None,
    ):
        await interaction.response.defer(thinking=True)
        era_value = era.value if era else "current"
        # The table is keyed on (year, month) and carries no wordle number, so the
        # era boundary is the month the server's current era began.
        began = wordle_date_for_number(current().era_start_wordle)
        boundary = f"({began.year}, {began.month})"
        if era_value == "legacy":
            era_clause = f"WHERE (year, month) < {boundary}"
            empty_msg = t("📅 No legacy monthly winners recorded.")
            title_suffix = " — " + t("Legacy")
        elif era_value == "combined":
            era_clause = ""
            empty_msg = t("📅 No monthly winners recorded.")
            title_suffix = " — " + t("Combined Eras")
        else:
            era_clause = f"WHERE (year, month) >= {boundary}"
            empty_msg = (
                t("📅 No monthly winners recorded yet — the first lands at the start of next month.")
            )
            title_suffix = ""

        async with self.bot.pg_pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT year, month, user_id, username, avg_attempts, games_played
                FROM monthly_winners
                {era_clause}
                ORDER BY year DESC, month DESC, user_id
                """
            )
        if not rows:
            await interaction.followup.send(empty_msg)
            return

        embed = discord.Embed(title=t("🏆 Monthly Winners 🏆") + title_suffix, color=0xf1c40f)
        months = {}
        for r in rows:
            months.setdefault((r["year"], r["month"]), []).append(r)
        for (year, month), winners in list(months.items())[:25]:
            month_name = month_and_year(year, month)
            names = []
            for r in winners:
                member = interaction.guild.get_member(r["user_id"]) if interaction.guild else None
                names.append(member.display_name if member else r["username"])
            embed.add_field(
                name=month_name,
                value=(
                    f"👑 {name_all(names)}\n"
                    + t("Avg: {avg} | Games: {games}", avg=r["avg_attempts"], games=r["games_played"])
                ),
                inline=False,
            )
        await interaction.followup.send(embed=embed)


async def setup(bot):
    await bot.add_cog(MonthlyWinnersCog(bot))
