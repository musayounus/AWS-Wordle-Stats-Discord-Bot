import discord
from discord import app_commands
from discord.ext import commands

from utils.admin_helpers import NOT_VOIDED_SQL
from utils.i18n import t
from utils.leaderboard import FAIL_PENALTY

MIN_SHARED = 10     # puzzles in common before two players count as rivals
FORM = 10

# Every puzzle both players have a result for. A fail counts as 7, as in the averages.
_SHARED = f"""
    SELECT s.wordle_number, o.user_id AS other_id, o.username AS other_name,
           s.attempts AS mine, o.attempts AS theirs,
           COALESCE(o.attempts, {FAIL_PENALTY}) - COALESCE(s.attempts, {FAIL_PENALTY}) AS margin
    FROM scores s JOIN scores o ON o.wordle_number = s.wordle_number AND o.user_id <> s.user_id
    WHERE s.user_id = $1
      AND s.user_id NOT IN (SELECT user_id FROM banned_users)
      AND o.user_id NOT IN (SELECT user_id FROM banned_users)
      AND {NOT_VOIDED_SQL.format(alias='s')} AND {NOT_VOIDED_SQL.format(alias='o')}
"""


class VersusCog(commands.Cog):
    """Two players head to head, on the puzzles both of them played."""

    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="versus", description="You against another player, on the puzzles you both played")
    @app_commands.describe(user="Who to face (leave empty for your closest rival)")
    async def versus(self, interaction: discord.Interaction, user: discord.User = None):
        me = interaction.user
        if user is not None and user.id == me.id:
            await interaction.response.send_message(
                t("🪞 You'd draw every time. Pick someone else."), ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        async with self.bot.pg_pool.acquire() as conn:
            rival = user.id if user else await conn.fetchval(
                f"""
                SELECT other_id FROM ({_SHARED}) shared
                GROUP BY other_id HAVING COUNT(*) >= {MIN_SHARED}
                ORDER BY abs(SUM(sign(margin))) / COUNT(*)::numeric, COUNT(*) DESC, other_id
                LIMIT 1
                """, me.id)
            shared = await conn.fetch(
                f"SELECT * FROM ({_SHARED}) shared WHERE other_id = $2 ORDER BY wordle_number",
                me.id, rival) if rival else []
        if not shared:
            await interaction.followup.send(
                t("⚔️ You and {name} haven't played the same puzzle yet.", name=user.display_name)
                if user else
                t("⚔️ No rival yet. You need {n} puzzles in common with someone here.", n=MIN_SHARED))
            return
        member = interaction.guild.get_member(rival)
        them = (member or user).display_name if member or user else shared[-1]["other_name"]
        await interaction.followup.send(embed=versus_embed(me.display_name, them, shared))


def versus_embed(me, them, shared):
    """`shared` holds mine, theirs, margin (above 0 when I won) and wordle_number."""
    me, them = (discord.utils.escape_markdown(n) for n in (me, them))
    won = sum(r["margin"] > 0 for r in shared)
    lost = sum(r["margin"] < 0 for r in shared)
    if won == lost:
        score = t("All square at **{wins}–{losses}**", wins=won, losses=lost)
    else:
        score = t("**{name}** leads **{wins}–{losses}**", name=me if won > lost else them,
                  wins=max(won, lost), losses=min(won, lost))
    embed = discord.Embed(
        title=t("⚔️ {me} vs {them}", me=me, them=them),
        description=score + "\n" + t("Draws: {n}", n=len(shared) - won - lost), color=0xE0A526)

    def average(key):
        return f"{sum(r[key] or FAIL_PENALTY for r in shared) / len(shared):.2f}"

    embed.add_field(
        name=t("Average on the same puzzles ({n})", n=len(shared)), inline=False,
        value=f"{me}: **{average('mine')}**\n{them}: **{average('theirs')}**")

    best = []
    for name, sign, own, other in ((me, 1, "mine", "theirs"), (them, -1, "theirs", "mine")):
        r = max(shared, key=lambda r: (r["margin"] * sign, r["wordle_number"]))
        if r["margin"] * sign > 0:
            best.append(t("{name}: {own}/6 against {other}/6 on Wordle #{number}", name=name,
                          own=r[own] or "X", other=r[other] or "X", number=r["wordle_number"]))
    if best:
        embed.add_field(name=t("Biggest win"), value="\n".join(best), inline=False)

    form = "".join("✅" if r["margin"] > 0 else "❌" if r["margin"] < 0 else "➖"
                   for r in shared[-FORM:])
    embed.add_field(name=t("Last {n}, newest at the end", n=min(FORM, len(shared))),
                    value=form, inline=False)
    embed.set_footer(text=t("✅ {name} won · ➖ draw · ❌ {name} lost", name=me))
    return embed


async def setup(bot):
    await bot.add_cog(VersusCog(bot))
