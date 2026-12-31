"""Players' control over their own data."""
import discord
from discord import app_commands
from discord.ext import commands

from utils.guild_context import enter_guild
from utils.guild_data import delete_player
from utils.i18n import t


class _DeleteView(discord.ui.View):
    """Shown only to the player, so nobody else can press it."""

    def __init__(self, bot, stop_tracking):
        super().__init__(timeout=60)
        self.bot = bot
        self.stop_tracking = stop_tracking
        self.confirm.label, self.cancel.label = t("Delete my data"), t("Cancel")

    @discord.ui.button(label="Delete my data", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _button: discord.ui.Button):
        # Buttons skip the command tree's check, so name the server here.
        await enter_guild(self.bot.pg_pool, interaction.guild_id)
        await interaction.response.edit_message(content=t("⏳ Deleting…"), view=None)
        async with self.bot.pg_pool.acquire() as conn:
            if self.stop_tracking:
                await conn.execute(
                    "INSERT INTO opt_outs (user_id) VALUES ($1) ON CONFLICT DO NOTHING",
                    interaction.user.id)
            removed = await delete_player(conn, interaction.user.id)
        after = (t("I won't record you here again unless you run `/track_me`.")
                 if self.stop_tracking else t("New results will still be recorded."))
        await interaction.edit_original_response(
            content=t("🗑️ Deleted {n} record(s) of yours from this server.", n=removed) + f" {after}")
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await interaction.response.edit_message(content=t("Nothing was deleted."), view=None)
        self.stop()


class PrivacyCog(commands.Cog):
    """Delete your own data, and choose whether you are tracked."""

    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="delete_my_data", description="Permanently delete your scores and awards in this server")
    @app_commands.describe(stop_tracking="Also stop recording your future results here")
    async def delete_my_data(self, interaction: discord.Interaction, stop_tracking: bool = False):
        await interaction.response.send_message(
            t("⚠️ This permanently deletes your scores, streaks, crowns and awards in this "
              "server. It can't be undone."),
            view=_DeleteView(self.bot, stop_tracking), ephemeral=True)

    @app_commands.command(name="track_me", description="Start recording your results again after opting out")
    async def track_me(self, interaction: discord.Interaction):
        async with self.bot.pg_pool.acquire() as conn:
            status = await conn.execute(
                "DELETE FROM opt_outs WHERE user_id = $1", interaction.user.id)
        await interaction.response.send_message(
            t("✅ I'll record your results here from now on.") if status != "DELETE 0"
            else t("ℹ️ Your results are already being recorded here."), ephemeral=True)


async def setup(bot):
    await bot.add_cog(PrivacyCog(bot))
