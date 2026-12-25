"""Self-check: every slash command loads, fits Discord's limits, and is gated correctly.

Run: python test_commands.py

One command over a limit makes Discord reject the whole sync, and with it every other
change. Needs no token or database.
"""
import asyncio
import pkgutil

import discord
from discord import app_commands
from discord.ext import commands

ADMIN = {
    "reset_leaderboard", "ban_user", "unban_user", "add_scores", "remove_scores", "import",
    "add_crowns", "remove_crowns", "add_fails", "remove_fails", "void_wordle",
    "unvoid_wordle", "void_user_wordle", "unvoid_user_wordle", "setup",
}


async def load():
    bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
    for m in pkgutil.iter_modules(["cogs"]):
        cog = __import__(f"cogs.{m.name}", fromlist=["setup"])
        if m.name == "server":      # its background jobs need a live connection
            cog.ServerCog.cog_load = cog.ServerCog.cog_unload = lambda self: asyncio.sleep(0)
        await cog.setup(bot)
    return bot, bot.tree.get_commands()


def main():
    bot, cmds = asyncio.run(load())
    assert len(cmds) <= 100
    for c in cmds:
        d = c.to_dict(bot.tree)
        assert 1 <= len(d["description"]) <= 100, (c.name, len(d["description"]))
        for o in d["options"]:
            assert 1 <= len(o["description"]) <= 100, (c.name, o["name"], len(o["description"]))
            for ch in o.get("choices", []):
                assert 1 <= len(ch["name"]) <= 100, (c.name, ch["name"])
        gated = bool(c.default_permissions and c.default_permissions.manage_guild and c.checks)
        assert gated == (c.name in ADMIN), f"/{c.name}: admin gate is {gated}"
        assert not (c.default_permissions and c.default_permissions.administrator), c.name
    assert ADMIN <= {c.name for c in cmds}
    print(f"ok  {len(cmds)} commands, {len(ADMIN)} admin-only")

    import cogs.help as h
    embed = discord.Embed(title="x")
    h.add_lines_field(embed, "Commands", h._command_lines(bot.tree, admin=False))
    h.add_lines_field(embed, "Admin", h._command_lines(bot.tree, admin=True))
    print(f"ok  /help lists are {len(embed)} characters")
    assert len(embed) < 5000, "too close to Discord's 6000-character limit"


if __name__ == "__main__":
    main()
