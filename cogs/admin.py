import discord
from discord import app_commands
from discord.ext import commands
import traceback

import config
from utils.admin_helpers import (
    current_wordle_number,
    reject_bad_wordle,
    sync_uncontended_for_wordle,
    validate_wordle_number,
    wordle_date_for_number,
)
from utils.guild_context import current, enter_guild, guild_lock
from utils.i18n import t
from utils.parsing import (
    SUMMARY_HEADER,
    award_missing_crowns,
    crown_best,
    find_result,
    is_timely,
    record_summary,
    safe_send,
    store_score,
    untracked_users,
)
from typing import Optional

MAX_IMPORTS = 3          # at once, across all servers
PROGRESS_EVERY = 2000    # messages


async def import_history(bot, channel, progress=None):
    """Record every Wordle result in a channel's history. Returns the closing message.

    Safe to repeat: summaries already processed are skipped and recorded scores are
    never replaced. Uses the same code as live summaries, so both number days alike.
    """
    seen = added = rejected = 0
    undated, pasted_days = [], set()
    async with bot.pg_pool.acquire() as conn:
        banned, opted_out = await untracked_users(conn)

    async def add_summary(message):
        """How many new scores it held, or None if its day is unclear."""
        async with guild_lock(current().guild_id), bot.pg_pool.acquire() as conn:
            number, _, stored = await record_summary(
                conn, message, overwrite=False, crown_fallback=True) or (0, [], 0)
        return None if number is None else stored

    async for message in channel.history(limit=None, oldest_first=True):
        seen += 1
        if progress is not None and seen % PROGRESS_EVERY == 0:
            try:
                await progress.edit(content=t(
                    "📥 Importing… messages read: {read} · new scores: {new}", read=f"{seen:,}", new=f"{added:,}"))
            except discord.HTTPException:
                pass

        if message.author.id == config.OFFICIAL_WORDLE_BOT_ID:
            if SUMMARY_HEADER in (message.content or ""):
                stored = await add_summary(message)
                if stored is None:
                    undated.append(message)
                else:
                    added += stored
            continue

        found = None if message.author.bot else find_result(message.content)
        if not found or message.author.id in banned or message.author.id in opted_out:
            continue
        wordle_number, attempts = found
        if validate_wordle_number(wordle_number) or (
            current().allow_paste and not is_timely(wordle_number, message.created_at)
        ):
            rejected += 1
            continue
        async with bot.pg_pool.acquire() as conn:
            if await store_score(
                    conn, message.author.id, message.author.display_name, wordle_number,
                    wordle_date_for_number(wordle_number), attempts, overwrite=False):
                added += 1
                pasted_days.add(wordle_number)

    # Newest first, so each one can be counted back from a later day of the same run.
    retried = [await add_summary(message) for message in reversed(undated)]
    added += sum(stored or 0 for stored in retried)

    async with bot.pg_pool.acquire() as conn, conn.transaction():
        if current().allow_paste:
            yesterday = current_wordle_number() - 1
            await crown_best(conn, [n for n in pasted_days if n <= yesterday])
            await award_missing_crowns(conn, yesterday)
        # Rebuild uncontended_crowns from crowns (wordles with exactly one crown)
        await conn.execute("DELETE FROM uncontended_crowns")
        await conn.execute("""
            INSERT INTO uncontended_crowns (user_id, username, wordle_number, date)
            SELECT user_id, username, wordle_number, date FROM crowns
            WHERE wordle_number IN (
                SELECT wordle_number FROM crowns
                GROUP BY wordle_number HAVING COUNT(*) = 1
            )
        """)
        totals = [await conn.fetchval(f"SELECT COUNT(*) FROM {t}")
                  for t in ("scores", "fails", "crowns", "uncontended_crowns")]

    scores, fails, crowns, solo = (f"{n:,}" for n in totals)
    text = t(
        "✅ Import complete. Messages read: {read} · new scores: {new}\n"
        "Totals here: scores {scores} · fails {fails} · crowns {crowns} · uncontended crowns {solo}\n"
        "See `/leaderboard season:all`.", read=f"{seen:,}", new=f"{added:,}",
        scores=scores, fails=fails, crowns=crowns, solo=solo)
    if rejected:
        text += "\n" + t("Skipped {n} pasted result(s) that didn't match the day they were posted.",
                         n=f"{rejected:,}")
    if None in retried:
        text += "\n" + t("Left out {n} daily summaries that could belong to two different "
                         "days. Set your timezone with `/setup`, then run `/import` again to add them.",
                         n=f"{retried.count(None):,}")
    return text

class _ResetConfirmView(discord.ui.View):
    """Confirm/cancel buttons for /reset_leaderboard. Only the invoker can press."""

    def __init__(self, bot, invoker_id: int):
        super().__init__(timeout=30.0)
        self.bot = bot
        self.invoker_id = invoker_id
        self.message: discord.Message | None = None

    async def _reject_non_invoker(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.invoker_id:
            await interaction.response.send_message(
                "Only the admin who ran /reset_leaderboard can use these buttons.",
                ephemeral=True,
            )
            return True
        return False

    def _disable_all(self):
        for item in self.children:
            item.disabled = True

    @discord.ui.button(label="Confirm Reset", style=discord.ButtonStyle.danger, emoji="⚠️")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await self._reject_non_invoker(interaction):
            return
        self._disable_all()
        # Buttons skip the command tree's check, so name the server here.
        await enter_guild(self.bot.pg_pool, interaction.guild_id)
        await interaction.response.edit_message(content="⏳ Resetting…", view=self)
        try:
            async with self.bot.pg_pool.acquire() as conn:
                await conn.execute("DELETE FROM scores")
                await conn.execute("DELETE FROM crowns")
                await conn.execute("DELETE FROM uncontended_crowns")
                await conn.execute("DELETE FROM fails")
                await conn.execute("DELETE FROM summary_log")
                await conn.execute("DELETE FROM leaderboard_snapshots")
            await interaction.edit_original_response(content="✅ Leaderboard reset.", view=self)
        except Exception as e:
            await interaction.edit_original_response(content=f"❌ Reset failed: {e}", view=self)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await self._reject_non_invoker(interaction):
            return
        self._disable_all()
        await interaction.response.edit_message(content="❌ Reset cancelled.", view=self)
        self.stop()

    async def on_timeout(self):
        self._disable_all()
        if self.message is not None:
            try:
                await self.message.edit(content="⌛ Reset prompt timed out.", view=self)
            except discord.HTTPException:
                pass


class AdminCog(commands.Cog):
    """Admin-only commands for managing scores, bans, crowns, and imports."""

    def __init__(self, bot):
        self.bot = bot
        self._importing = set()   # guild ids with an import in progress

    @app_commands.command(name="reset_leaderboard", description="(Admin-Only) Reset the Wordle leaderboard")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def resetleaderboard(self, interaction: discord.Interaction):
        view = _ResetConfirmView(self.bot, interaction.user.id)
        await interaction.response.send_message(
            "⚠️ Reset this server's leaderboard? This permanently deletes every score, fail, crown "
            "and rank in this server. Past award winners are kept.",
            view=view,
        )
        view.message = await interaction.original_response()

    @app_commands.command(name="ban_user", description="(Admin-Only) Ban a user from leaderboard and stats")
    @app_commands.describe(user="User to ban")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def banuser(self, interaction: discord.Interaction, user: discord.User):
        async with self.bot.pg_pool.acquire() as conn:
            try:
                await conn.execute("""
                    INSERT INTO banned_users (user_id, username)
                    VALUES ($1, $2)
                    ON CONFLICT (guild_id, user_id) DO NOTHING
                """, user.id, user.display_name)
                await interaction.response.send_message(f"🚫 {user.mention} has been banned.")
            except Exception as e:
                await interaction.response.send_message(f"❌ Failed to ban user: {e}", ephemeral=True)

    @app_commands.command(name="unban_user", description="(Admin-Only) Unban a previously banned user")
    @app_commands.describe(user="User to unban")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def unbanuser(self, interaction: discord.Interaction, user: discord.User):
        async with self.bot.pg_pool.acquire() as conn:
            try:
                await conn.execute("DELETE FROM banned_users WHERE user_id = $1", user.id)
                await interaction.response.send_message(f"✅ {user.mention} has been unbanned.")
            except Exception as e:
                await interaction.response.send_message(f"❌ Failed to unban user: {e}", ephemeral=True)

    @app_commands.command(name="add_scores", description="(Admin-Only) Add a Wordle score for a user")
    @app_commands.describe(
        user="User to adjust",
        wordle_number="Wordle number",
        attempts="Attempts (1-6 or X for fail)",
        crown="Also award the crown for this Wordle",
    )
    @app_commands.choices(
        attempts=[
            app_commands.Choice(name="1", value="1"),
            app_commands.Choice(name="2", value="2"),
            app_commands.Choice(name="3", value="3"),
            app_commands.Choice(name="4", value="4"),
            app_commands.Choice(name="5", value="5"),
            app_commands.Choice(name="6", value="6"),
            app_commands.Choice(name="X (fail)", value="X"),
        ],
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def add_scores(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        wordle_number: int,
        attempts: app_commands.Choice[str],
        crown: bool = False,
    ):
        if await reject_bad_wordle(interaction, wordle_number):
            return

        date = wordle_date_for_number(wordle_number)
        attempts_val = None if attempts.value == "X" else int(attempts.value)
        label = "X/6" if attempts_val is None else f"{attempts_val}/6"

        async with self.bot.pg_pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO scores (user_id, username, wordle_number, date, attempts)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (guild_id, user_id, wordle_number) DO UPDATE
                SET attempts = $5, username = $2
                """,
                user.id, user.display_name, wordle_number, date, attempts_val,
            )
            if attempts_val is None:
                await conn.execute(
                    """
                    INSERT INTO fails (user_id, username, wordle_number, date)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (guild_id, user_id, wordle_number) DO NOTHING
                    """,
                    user.id, user.display_name, wordle_number, date,
                )
            else:
                await conn.execute(
                    "DELETE FROM fails WHERE user_id = $1 AND wordle_number = $2",
                    user.id, wordle_number,
                )

            if not crown:
                await interaction.response.send_message(
                    f"✅ Set {user.mention}'s Wordle #{wordle_number} score to **{label}**.",
                    ephemeral=True,
                )
                return

            already = await conn.fetchval(
                "SELECT 1 FROM crowns WHERE user_id = $1 AND wordle_number = $2",
                user.id, wordle_number,
            )
            if already:
                await interaction.response.send_message(
                    f"✅ Set {user.mention}'s Wordle #{wordle_number} score to **{label}**. "
                    f"ℹ️ Already holds a crown for #{wordle_number} — crown unchanged.",
                    ephemeral=True,
                )
                return
            await conn.execute(
                """
                INSERT INTO crowns (user_id, username, wordle_number, date)
                VALUES ($1, $2, $3, $4)
                """,
                user.id, user.display_name, wordle_number, date,
            )
            await sync_uncontended_for_wordle(conn, wordle_number)

        await interaction.response.send_message(
            f"✅ Set {user.mention}'s Wordle #{wordle_number} score to **{label}** and awarded 👑.",
            ephemeral=True,
        )

    @app_commands.command(name="remove_scores", description="(Admin-Only) Remove a Wordle score for a user")
    @app_commands.describe(user="User to adjust", wordle_number="Wordle number")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def remove_scores(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        wordle_number: int,
    ):
        if await reject_bad_wordle(interaction, wordle_number):
            return

        async with self.bot.pg_pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM scores WHERE user_id = $1 AND wordle_number = $2",
                user.id, wordle_number,
            )
            await conn.execute(
                "DELETE FROM fails WHERE user_id = $1 AND wordle_number = $2",
                user.id, wordle_number,
            )
            await conn.execute(
                "DELETE FROM crowns WHERE user_id = $1 AND wordle_number = $2",
                user.id, wordle_number,
            )
            await sync_uncontended_for_wordle(conn, wordle_number)
        await interaction.response.send_message(
            f"🗑️ Removed {user.mention}'s score, fail, and crown for Wordle #{wordle_number}.",
            ephemeral=True,
        )

    @app_commands.command(name="import", description="(Admin-Only) Import Wordle scores from past messages in this channel")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def import_scores(self, interaction: discord.Interaction):
        channel = interaction.channel
        perms = channel.permissions_for(interaction.guild.me)
        if not (perms.view_channel and perms.read_message_history and perms.send_messages):
            await interaction.response.send_message(
                t("❌ I need View Channel, Read Message History and Send Messages here to import."),
                ephemeral=True)
            return
        if interaction.guild_id in self._importing:
            await interaction.response.send_message(
                t("⏳ An import is already running in this server."), ephemeral=True)
            return
        if len(self._importing) >= MAX_IMPORTS:
            await interaction.response.send_message(
                t("⏳ I'm busy importing for other servers. Please try again in a few minutes."),
                ephemeral=True)
            return

        self._importing.add(interaction.guild_id)
        try:
            await interaction.response.send_message(
                t("⏳ Reading this channel's history. I'll post the result here."), ephemeral=True)
            # An ordinary message, because the reply to a command can only be edited
            # for 15 minutes and a long history takes longer than that.
            progress = await channel.send(t("📥 Importing past Wordle results…"))
            try:
                summary = await import_history(self.bot, channel, progress)
            except Exception:
                print(f"❌ Import failed:\n{traceback.format_exc()}", flush=True)
                summary = t("❌ The import stopped early. Everything read so far is saved, "
                            "and running `/import` again picks up the rest.")
            await safe_send(channel, summary)
        finally:
            self._importing.discard(interaction.guild_id)

    @app_commands.command(name="add_crowns", description="(Admin-Only) Award a crown to a user for a specific Wordle")
    @app_commands.describe(
        user="User to adjust",
        wordle_number="Wordle number the crown is for",
        attempts="If provided, also set the user's score for this Wordle",
    )
    @app_commands.choices(
        attempts=[
            app_commands.Choice(name="1", value="1"),
            app_commands.Choice(name="2", value="2"),
            app_commands.Choice(name="3", value="3"),
            app_commands.Choice(name="4", value="4"),
            app_commands.Choice(name="5", value="5"),
            app_commands.Choice(name="6", value="6"),
            app_commands.Choice(name="X (fail)", value="X"),
        ],
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def add_crowns(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        wordle_number: int,
        attempts: Optional[app_commands.Choice[str]] = None,
    ):
        if await reject_bad_wordle(interaction, wordle_number):
            return

        date = wordle_date_for_number(wordle_number)

        async with self.bot.pg_pool.acquire() as conn:
            already = await conn.fetchval(
                "SELECT 1 FROM crowns WHERE user_id = $1 AND wordle_number = $2",
                user.id, wordle_number,
            )
            if already:
                await interaction.response.send_message(
                    f"ℹ️ {user.mention} already holds a crown for Wordle #{wordle_number} — no change.",
                    ephemeral=True,
                )
                return

            if attempts is not None:
                attempts_val = None if attempts.value == "X" else int(attempts.value)
                await conn.execute(
                    """
                    INSERT INTO scores (user_id, username, wordle_number, date, attempts)
                    VALUES ($1, $2, $3, $4, $5)
                    ON CONFLICT (guild_id, user_id, wordle_number) DO UPDATE
                    SET attempts = $5, username = $2
                    """,
                    user.id, user.display_name, wordle_number, date, attempts_val,
                )
                if attempts_val is None:
                    await conn.execute(
                        """
                        INSERT INTO fails (user_id, username, wordle_number, date)
                        VALUES ($1, $2, $3, $4)
                        ON CONFLICT (guild_id, user_id, wordle_number) DO NOTHING
                        """,
                        user.id, user.display_name, wordle_number, date,
                    )
                else:
                    await conn.execute(
                        "DELETE FROM fails WHERE user_id = $1 AND wordle_number = $2",
                        user.id, wordle_number,
                    )

            await conn.execute(
                """
                INSERT INTO crowns (user_id, username, wordle_number, date)
                VALUES ($1, $2, $3, $4)
                """,
                user.id, user.display_name, wordle_number, date,
            )
            await sync_uncontended_for_wordle(conn, wordle_number)

        if attempts is not None:
            label = "X/6" if attempts.value == "X" else f"{attempts.value}/6"
            await interaction.response.send_message(
                f"👑 Awarded crown to {user.mention} for Wordle #{wordle_number} (score: **{label}**).",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                f"👑 Awarded crown to {user.mention} for Wordle #{wordle_number}.",
                ephemeral=True,
            )

    @app_commands.command(name="remove_crowns", description="(Admin-Only) Remove a user's crown for a specific Wordle")
    @app_commands.describe(user="User to adjust", wordle_number="Wordle number")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def remove_crowns(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        wordle_number: int,
    ):
        if await reject_bad_wordle(interaction, wordle_number):
            return

        async with self.bot.pg_pool.acquire() as conn:
            existing = await conn.fetchval(
                "SELECT 1 FROM crowns WHERE user_id = $1 AND wordle_number = $2",
                user.id, wordle_number,
            )
            if not existing:
                await interaction.response.send_message(
                    f"ℹ️ {user.mention} didn't hold a crown for Wordle #{wordle_number} — no change.",
                    ephemeral=True,
                )
                return
            await conn.execute(
                "DELETE FROM crowns WHERE user_id = $1 AND wordle_number = $2",
                user.id, wordle_number,
            )
            await sync_uncontended_for_wordle(conn, wordle_number)

        await interaction.response.send_message(
            f"🗑️ Removed {user.mention}'s crown for Wordle #{wordle_number}.",
            ephemeral=True,
        )

    @app_commands.command(name="void_wordle", description="(Admin-Only) Void a Wordle day — results won't count for anyone")
    @app_commands.describe(wordle_number="Wordle number to void", reason="Why this day is being voided (optional)")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def void_wordle(
        self,
        interaction: discord.Interaction,
        wordle_number: int,
        reason: Optional[str] = None,
    ):
        if await reject_bad_wordle(interaction, wordle_number):
            return
        async with self.bot.pg_pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO voided_wordles (wordle_number, reason)
                VALUES ($1, $2)
                ON CONFLICT (guild_id, wordle_number) DO UPDATE SET reason = EXCLUDED.reason
                """,
                wordle_number, reason,
            )
        reason_str = reason or "not specified"
        await interaction.response.send_message(
            f"🚫 **Wordle {wordle_number} voided.** Results for this day will not count toward anyone's stats. "
            f"Reason: {reason_str}."
        )

    @app_commands.command(name="unvoid_wordle", description="(Admin-Only) Un-void a Wordle day — results count again")
    @app_commands.describe(wordle_number="Wordle number to un-void")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def unvoid_wordle(self, interaction: discord.Interaction, wordle_number: int):
        async with self.bot.pg_pool.acquire() as conn:
            existed = await conn.fetchval(
                "DELETE FROM voided_wordles WHERE wordle_number = $1 RETURNING wordle_number",
                wordle_number,
            )
            if existed is None:
                await interaction.response.send_message(
                    f"ℹ️ Wordle {wordle_number} was not voided — no change.", ephemeral=True
                )
                return
            await sync_uncontended_for_wordle(conn, wordle_number)
        await interaction.response.send_message(
            f"✅ **Wordle {wordle_number} unvoided.** Results for this day now count again."
        )

    @app_commands.command(name="voided_wordles", description="List all voided Wordle days")
    async def voided_wordles_list(self, interaction: discord.Interaction):
        async with self.bot.pg_pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT wordle_number, voided_at, reason FROM voided_wordles ORDER BY wordle_number DESC"
            )
        if not rows:
            await interaction.response.send_message("No wordles are currently voided.", ephemeral=True)
            return
        embed = discord.Embed(title="🚫 Voided Wordles", color=0xff0000)
        for r in rows[:25]:
            reason = r["reason"] or "not specified"
            voided_at = r["voided_at"].strftime("%Y-%m-%d") if r["voided_at"] else "—"
            embed.add_field(
                name=f"Wordle #{r['wordle_number']}",
                value=f"Reason: {reason}\nVoided: {voided_at}",
                inline=False,
            )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="void_user_wordle", description="(Admin-Only) Void one user's result on a specific Wordle (e.g. cheating)")
    @app_commands.describe(
        user="User whose result is being voided",
        wordle_number="Wordle number",
        reason="Why this result is being voided (optional)",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def void_user_wordle(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        wordle_number: int,
        reason: Optional[str] = None,
    ):
        if await reject_bad_wordle(interaction, wordle_number):
            return
        async with self.bot.pg_pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO voided_user_wordles (user_id, wordle_number, reason)
                VALUES ($1, $2, $3)
                ON CONFLICT (guild_id, user_id, wordle_number) DO UPDATE SET reason = EXCLUDED.reason
                """,
                user.id, wordle_number, reason,
            )
            await sync_uncontended_for_wordle(conn, wordle_number)
        reason_str = reason or "not specified"
        await interaction.response.send_message(
            f"🚫 **{user.mention}'s result for Wordle {wordle_number} has been voided.** "
            f"Reason: {reason_str}."
        )

    @app_commands.command(name="unvoid_user_wordle", description="(Admin-Only) Restore one user's voided Wordle result")
    @app_commands.describe(user="User to restore", wordle_number="Wordle number")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def unvoid_user_wordle(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        wordle_number: int,
    ):
        async with self.bot.pg_pool.acquire() as conn:
            existed = await conn.fetchval(
                "DELETE FROM voided_user_wordles WHERE user_id = $1 AND wordle_number = $2 RETURNING wordle_number",
                user.id, wordle_number,
            )
            if existed is None:
                await interaction.response.send_message(
                    f"ℹ️ {user.mention}'s result for Wordle {wordle_number} was not voided — no change.",
                    ephemeral=True,
                )
                return
            await sync_uncontended_for_wordle(conn, wordle_number)
        await interaction.response.send_message(
            f"✅ **{user.mention}'s result for Wordle {wordle_number} has been restored.**"
        )

    @app_commands.command(name="voided_user_wordles", description="List per-user voided Wordle results")
    @app_commands.describe(user="Filter to a specific user (optional)")
    async def voided_user_wordles_list(
        self,
        interaction: discord.Interaction,
        user: Optional[discord.User] = None,
    ):
        async with self.bot.pg_pool.acquire() as conn:
            if user is not None:
                rows = await conn.fetch(
                    "SELECT user_id, wordle_number, voided_at, reason "
                    "FROM voided_user_wordles WHERE user_id = $1 "
                    "ORDER BY wordle_number DESC",
                    user.id,
                )
            else:
                rows = await conn.fetch(
                    "SELECT user_id, wordle_number, voided_at, reason "
                    "FROM voided_user_wordles ORDER BY wordle_number DESC"
                )
        if not rows:
            await interaction.response.send_message(
                "No per-user voids to show.", ephemeral=True
            )
            return
        embed = discord.Embed(title="🚫 Per-User Voided Wordles", color=0xff0000)
        for r in rows[:25]:
            reason = r["reason"] or "not specified"
            voided_at = r["voided_at"].strftime("%Y-%m-%d") if r["voided_at"] else "—"
            embed.add_field(
                name=f"<@{r['user_id']}> — Wordle #{r['wordle_number']}",
                value=f"Reason: {reason}\nVoided: {voided_at}",
                inline=False,
            )
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot):
    await bot.add_cog(AdminCog(bot))