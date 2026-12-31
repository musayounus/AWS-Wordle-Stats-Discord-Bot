import discord
from discord import app_commands
from discord.ext import commands

from utils.admin_helpers import open_puzzles, reject_bad_wordle, wordle_date_for_number
from utils.awards import name_all, wordle_label
from utils.i18n import full_date, t
from utils.worldwide import results, worldwide_line


class PuzzleCog(commands.Cog):
    """One puzzle: its answer, how the world did and how this server did."""

    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="puzzle", description="One Wordle: its answer, how the world did and how your group did")
    @app_commands.describe(number="Wordle number, e.g. 1790")
    async def puzzle(self, interaction: discord.Interaction, number: int):
        if await reject_bad_wordle(interaction, number):
            return
        await interaction.response.defer(thinking=True)
        async with self.bot.pg_pool.acquire() as conn:
            world = await results(conn, number)
            rows = await conn.fetch(
                """
                SELECT username, attempts FROM scores
                WHERE wordle_number = $1 AND user_id NOT IN (SELECT user_id FROM banned_users)
                ORDER BY attempts NULLS LAST, username
                """, number)
            voided = await conn.fetchval(
                "SELECT 1 FROM voided_wordles WHERE wordle_number = $1", number)

        over = number < open_puzzles()[0]
        label = wordle_label(number, world["answer"] if world and over else None)
        embed = discord.Embed(
            title=f"🧩 {label}", description=full_date(wordle_date_for_number(number)),
            color=0xE0A526)
        if not over:
            embed.description += "\n" + t("Still open somewhere in the world, so no answer yet.")
        if voided:
            embed.description += "\n" + t("This puzzle doesn't count in this server.")
        if world:
            shares = [*world["guesses"], max(0, 100 - sum(world["guesses"]))]
            embed.add_field(name=t("The world"), inline=False, value=(
                worldwide_line(world) + "\n"
                + " · ".join(f"**{n}** {p}%" for n, p in zip("123456X", shares))))
        by_result = {}
        for r in rows:
            by_result.setdefault(r["attempts"], []).append(
                discord.utils.escape_markdown(r["username"]))
        embed.add_field(name=t("Your group"), inline=False, value="\n".join(
            f"**{n or 'X'}/6** {name_all(names)}" for n, names in by_result.items())[:1024]
            or t("Nobody here has a result for this one."))
        await interaction.followup.send(embed=embed)


async def setup(bot):
    await bot.add_cog(PuzzleCog(bot))
