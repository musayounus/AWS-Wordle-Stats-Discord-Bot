import re

import discord
from discord import app_commands
from discord.ext import commands

from utils.i18n import t
from utils.awards import COMPACT_FIELDS, SPACER, award_embed, award_tally, period_label

# Discord limits: 10 embeds and 6000 characters per message.
MAX_EMBEDS = 10
MAX_CHARS = 6000

WORDLE_LABEL = re.compile(r"Wordle #\d+(?: · [A-Z]+)?")


def chunk_embeds(embeds):
    """Group embeds into messages that stay within Discord's per-message caps."""
    batches, current, size = [], [], 0
    for e in embeds:
        n = len(e)
        if current and (len(current) == MAX_EMBEDS or size + n > MAX_CHARS):
            batches.append(current)
            current, size = [], 0
        current.append(e)
        size += n
    if current:
        batches.append(current)
    return batches


def add_capped_field(embed, name, lines):
    """One field from `lines`, trimmed to Discord's 1024-character value cap."""
    value = "\n".join(lines) or "—"
    if len(value) + len(SPACER) > 1024:
        value = value[:1021 - len(SPACER)] + "..."
    embed.add_field(name=name, value=value + SPACER, inline=False)


class PeriodAwardsCog(commands.Cog):
    """Show the award winners of each past quarter and year."""

    def __init__(self, bot):
        self.bot = bot

    async def _all_rows(self):
        async with self.bot.pg_pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT period_type, year, period, category, user_id, username,
                       metric, detail, games_played
                FROM period_awards
                ORDER BY year DESC, period DESC, period_type, games_played DESC, user_id
                """
            )

    def _name(self, guild, user_id, fallback):
        member = guild.get_member(user_id) if guild else None
        return member.display_name if member else (fallback or f"<@{user_id}>")

    async def _render(self, interaction, period_type, empty_msg):
        rows = [r for r in await self._all_rows() if r["period_type"] == period_type]
        if not rows:
            await interaction.followup.send(empty_msg)
            return
        grouped = {}
        for r in rows:
            grouped.setdefault((r["year"], r["period"]), {}).setdefault(
                r["category"], []).append(dict(r))
        # Newest first: the query orders by year and period descending.
        embeds = [award_embed(period_type, y, p, a) for (y, p), a in grouped.items()]
        for batch in chunk_embeds(embeds):
            await interaction.followup.send(embeds=batch)

    @app_commands.command(
        name="quarterly_champions",
        description="Show the award winners of each past quarter",
    )
    async def quarterly_champions(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True)
        await self._render(
            interaction, "quarter",
            t("📅 No quarterly awards recorded yet — the first lands at the "
              "start of next quarter."),
        )

    @app_commands.command(
        name="yearly_champions",
        description="Show the award winners of each past year",
    )
    async def yearly_champions(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True)
        await self._render(
            interaction, "year",
            t("📅 No yearly awards recorded yet — the first lands at the "
              "start of next year."),
        )

    @app_commands.command(
        name="award_history",
        description="Every award with all its past winners and how many times they won it",
    )
    async def award_history(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True)
        rows = await self._all_rows()
        if not rows:
            await interaction.followup.send(t("📅 No awards recorded yet."))
            return
        tally = award_tally(rows)
        names = {r["user_id"]: r["username"] for r in rows if r["user_id"]}
        embed = discord.Embed(
            title=t("🏆 Award History 🏆"),
            description=t("Every quarterly and yearly award, with all its winners."),
            color=0xF1C40F,
        )
        for category, emoji, label in COMPACT_FIELDS:
            if category == "hardest":
                lines = []
                for r in rows:
                    if r["category"] != "hardest":
                        continue
                    m = WORDLE_LABEL.search(r["detail"] or "")
                    day = m.group(0) if m else r["detail"]
                    lines.append(
                        f"{period_label(r['period_type'], r['year'], r['period'])} — {day}"
                    )
            else:
                winners = sorted(tally.get(category, {}).items(),
                                 key=lambda kv: (-len(kv[1]), kv[0]))
                lines = [
                    f"**{self._name(interaction.guild, uid, names.get(uid))}** "
                    f"×{len(periods)} — {', '.join(periods)}"
                    for uid, periods in winners
                ]
            if lines:
                add_capped_field(embed, f"{emoji} {t(label)}", lines)
        await interaction.followup.send(embed=embed)

    @app_commands.command(
        name="award_winners",
        description="Every player ranked by how many quarterly and yearly awards they have won",
    )
    async def award_winners(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True)
        rows = await self._all_rows()
        tally = award_tally(rows)
        if not tally:
            await interaction.followup.send(t("📅 No awards recorded yet."))
            return
        names = {r["user_id"]: r["username"] for r in rows if r["user_id"]}
        per_user = {}
        for category, emoji, _ in COMPACT_FIELDS:
            for uid, periods in tally.get(category, {}).items():
                per_user.setdefault(uid, []).append((emoji, len(periods)))
        ranked = sorted(per_user.items(),
                        key=lambda kv: (-sum(n for _, n in kv[1]), kv[0]))
        lines = []
        for i, (uid, wins) in enumerate(ranked, 1):
            total = sum(n for _, n in wins)
            badges = " ".join(f"{e}×{n}" for e, n in wins)
            name = self._name(interaction.guild, uid, names.get(uid))
            lines.append(f"**#{i} {name}** — "
                         + (t("1 award") if total == 1 else t("{n} awards", n=total))
                         + f"\n{badges}\n​")
        embed = discord.Embed(
            title=t("🏅 Award Winners 🏅"),
            description="\n".join(lines)[:4096],
            color=0xF1C40F,
        )
        embed.set_footer(text=" · ".join(f"{e} {t(l)}" for c, e, l in COMPACT_FIELDS
                                         if c != "hardest"))
        await interaction.followup.send(embed=embed)


async def setup(bot):
    await bot.add_cog(PeriodAwardsCog(bot))
