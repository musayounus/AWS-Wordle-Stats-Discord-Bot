import discord
from discord import app_commands
from discord.ext import commands
from utils.leaderboard import FAIL_PENALTY, generate_leaderboard_embed
from utils.admin_helpers import NOT_VOIDED_SQL, load_voided_set
from utils.i18n import t
from utils.parsing import calculate_streak
from utils.range_filters import (
    MONTH_CHOICES, ERA_CHOICES, QUARTER_CHOICES, SEASON_CHOICES,
    build_era_filter, window_kwargs,
)

class LeaderboardCog(commands.Cog):
    """Leaderboard display and personal stats commands."""

    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="leaderboard", description="Show Wordle leaderboard")
    @app_commands.describe(
        year="Specific year to filter by (e.g. 2024)",
        month="Specific month to filter by (1–12); combined with year or current year",
        exclude_fails="If true, X/6 fails don't penalize avg (ranking uses successful games only)",
        min_games="Only include users with at least this many games in the window",
        era="current (default), legacy (before this server's current era) or combined",
        season="current season (default) or all for the full era",
        quarter="Specific quarter to show (uses current year if year is omitted; overrides month)",
    )
    @app_commands.choices(
        month=MONTH_CHOICES, era=ERA_CHOICES,
        season=SEASON_CHOICES, quarter=QUARTER_CHOICES,
    )
    async def leaderboard(
        self,
        interaction: discord.Interaction,
        year: app_commands.Range[int, 2021, 2100] = None,
        month: app_commands.Choice[int] = None,
        quarter: app_commands.Choice[int] = None,
        season: app_commands.Choice[str] = None,
        exclude_fails: bool = False,
        min_games: app_commands.Range[int, 1, 10000] = None,
        era: app_commands.Choice[str] = None,
    ):
        await interaction.response.defer(thinking=True)
        embed = await generate_leaderboard_embed(
            self.bot,
            user_id=interaction.user.id,
            exclude_fails=exclude_fails,
            **window_kwargs(season=season, year=year, month=month, quarter=quarter),
            min_games=min_games,
            era=era.value if era else "current",
        )
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="stats", description="View your Wordle stats")
    @app_commands.describe(
        user="Optional user to check (defaults to yourself)",
        exclude_fails="If true, X/6 fails don't penalize avg score",
        era="current (default), legacy (before this server's current era) or combined",
    )
    @app_commands.choices(era=ERA_CHOICES)
    async def stats(
        self,
        interaction: discord.Interaction,
        user: discord.User = None,
        exclude_fails: bool = False,
        era: app_commands.Choice[str] = None,
    ):
        await interaction.response.defer(thinking=True)
        target_user = user or interaction.user
        era_value = era.value if era else "current"
        era_filter, era_suffix = build_era_filter(era_value, column="s.wordle_number")

        avg_expr = (
            "ROUND(AVG(attempts) FILTER (WHERE attempts IS NOT NULL)::numeric, 2)"
            if exclude_fails
            else f"ROUND(AVG(COALESCE(attempts, {FAIL_PENALTY}))::numeric, 2)"
        )

        async with self.bot.pg_pool.acquire() as conn:
            is_banned = await conn.fetchval("SELECT 1 FROM banned_users WHERE user_id = $1", target_user.id)
            if is_banned:
                await interaction.followup.send(t("⛔ This user is banned from leaderboards."))
                return

            stats = await conn.fetchrow(f"""
                SELECT
                    COUNT(*) AS games_played,
                    COUNT(*) FILTER (WHERE attempts IS NULL) AS fails,
                    MIN(attempts) FILTER (WHERE attempts IS NOT NULL) AS best_score,
                    {avg_expr} AS avg_score,
                    MAX(date) AS last_game
                FROM scores s
                WHERE s.user_id = $1
                AND s.user_id NOT IN (SELECT user_id FROM banned_users)
                AND {NOT_VOIDED_SQL.format(alias='s')}
                {era_filter}
            """, target_user.id)

            # Only on the puzzles this player played, so easy and hard days even out.
            world = None if exclude_fails else await conn.fetchrow(f"""
                SELECT COUNT(*) AS games, ROUND(AVG(w.average), 2) AS world,
                       ROUND(AVG(COALESCE(s.attempts, {FAIL_PENALTY}))::numeric, 2) AS own
                FROM scores s JOIN puzzle_results w USING (wordle_number)
                WHERE s.user_id = $1 AND {NOT_VOIDED_SQL.format(alias='s')} {era_filter}
            """, target_user.id)

            # Wordle numbers run continuously across eras, so a combined streak
            # is real. A legacy-only streak would be cut off at the boundary.
            streak_count = 0
            if era_value != "legacy":
                streak_rows = await conn.fetch(f"""
                    SELECT wordle_number
                    FROM scores s
                    WHERE s.user_id = $1
                      AND s.user_id NOT IN (SELECT user_id FROM banned_users)
                      AND {NOT_VOIDED_SQL.format(alias='s')}
                      {era_filter}
                    ORDER BY wordle_number
                """, target_user.id)
                voided = await load_voided_set(conn, target_user.id)
                streak_count = calculate_streak(
                    [r["wordle_number"] for r in streak_rows],
                    voided=voided,
                )

        if not stats or stats['games_played'] == 0:
            await interaction.followup.send(
                t("ℹ️ No Wordle scores found for {name}.", name=target_user.display_name)
            )
            return

        title = t("📊 Wordle Stats for {name}", name=target_user.display_name)
        if era_suffix:
            title += f" — {era_suffix}"
        if exclude_fails:
            title += " — " + t("no-fail avg")
        embed = discord.Embed(title=title, color=0x3498db)
        
        avg_score = f"{stats['avg_score']:.2f}" if stats['avg_score'] is not None else "—"
        best_score = stats['best_score'] or "—"
        
        embed.add_field(name=t("Best Score"), value=best_score, inline=True)
        embed.add_field(name=t("Avg Score"), value=avg_score, inline=True)
        embed.add_field(name=t("Fails (X/6)"), value=stats['fails'], inline=True)
        embed.add_field(name=t("Games Played"), value=stats['games_played'], inline=True)
        embed.add_field(name=t("Last Played"), value=stats['last_game'] or "—", inline=True)
        if streak_count > 0:
            embed.add_field(name=t("Current Streak 🔥"), value=t("{n} in a row", n=streak_count), inline=True)

        if world and world["games"]:
            gap = world["world"] - world["own"]
            verdict = (t("**{gap}** better than the world", gap=gap) + " 🎉" if gap > 0
                       else t("**{gap}** behind the world", gap=-gap) if gap < 0
                       else t("Level with the world"))
            same = (t("{own} against {world}, on the same puzzle", own=world["own"], world=world["world"])
                    if world["games"] == 1 else
                    t("{own} against {world}, on the same {n} puzzles", own=world["own"],
                      world=world["world"], n=world["games"]))
            embed.add_field(
                name=t("🌍 You vs the World") if target_user == interaction.user
                else t("🌍 {name} vs the World", name=target_user.display_name),
                value=f"{verdict}\n{same}",
                inline=False)

        await interaction.followup.send(embed=embed)

async def setup(bot):
    await bot.add_cog(LeaderboardCog(bot))