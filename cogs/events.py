import discord
from discord.ext import commands

import config
from utils.guild_context import current, enter_guild
from utils.leaderboard import generate_leaderboard_embed
from utils.parsing import (
    SUMMARY_HEADER,
    extract_message_text,
    find_result,
    is_timely,
    parse_summary_message,
    parse_wordle_message,
    safe_send,
)


class EventsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None or message.author == self.bot.user:
            return

        content = message.content or ""
        official = message.author.id == config.OFFICIAL_WORDLE_BOT_ID

        # Decide from the text alone first: most messages in a server have nothing to
        # do with Wordle and must not cost a database call.
        is_summary = official and SUMMARY_HEADER in content
        result = None if is_summary else find_result(
            extract_message_text(message) if official else content)
        if not is_summary and result is None:
            return
        if message.author.bot and not official:
            return

        settings = await enter_guild(self.bot.pg_pool, message.guild.id)

        # --- 1) Official Wordle daily summary ---
        if is_summary:
            await parse_summary_message(self.bot, message)
            return

        # --- 2) Wordle app /share (bot-authored slash-command result) ---
        if official:
            meta = getattr(message, "interaction_metadata", None) or getattr(message, "interaction", None)
            if getattr(meta, "user", None) is None:
                return
            if await parse_wordle_message(self.bot, message):
                await self._acknowledge(message, board=True)
            return

        # --- 3) Pasted results ---
        # Where the server allows it, anyone can paste, but only a puzzle that is live
        # now, and only once: a second paste must not improve on the first. Where it
        # does not, only admins can, with any result.
        if message.author.guild_permissions.administrator and not settings.allow_paste:
            await parse_wordle_message(self.bot, message)
        elif settings.allow_paste and is_timely(result[0], message.created_at):
            if await parse_wordle_message(self.bot, message, overwrite=False):
                await self._acknowledge(message)

    async def _acknowledge(self, message, board=False):
        if current().post_mode == "lively":
            if board:
                await safe_send(message.channel, embed=await generate_leaderboard_embed(self.bot))
            return
        try:
            await message.add_reaction("✅")
        except (discord.Forbidden, discord.NotFound):
            pass

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        # Re-process edited messages that might contain Wordle results
        if before.content != after.content:
            await self.on_message(after)


async def setup(bot):
    await bot.add_cog(EventsCog(bot))
