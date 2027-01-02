"""Discord for testing/systemd/inside.sh: logging in works, and "connected" is what THEN says."""
import asyncio
import os
import sys

if "THEN" in os.environ:
    import discord

    async def static_login(self, token):
        self.token = token
        return {"id": "1", "username": "Crownle", "discriminator": "0", "avatar": None}

    async def application_info(self):
        return {"id": "1", "name": "", "description": "", "icon": None, "flags": 0, "bot_public": False,
                "bot_require_code_grant": False, "verify_key": "", "summary": "",
                "owner": {"id": "1", "username": "x", "discriminator": "0", "avatar": None}}

    async def sync(self, guild=None):
        return self.get_commands()

    async def connect(self, *, reconnect=True):
        print("CONNECTED", flush=True)
        if os.environ["THEN"] == "store-and-crash":
            async with self.pg_pool.acquire() as conn:
                await conn.execute("SELECT set_config('app.guild_id', '999', false)")
                await conn.execute("INSERT INTO scores (user_id, username, wordle_number, date, attempts) "
                                   "VALUES (1, 'Sam', 1900, '2026-09-01', 2) ON CONFLICT DO NOTHING")
            raise RuntimeError("crash")
        sys.modules["__main__"].ready()
        await asyncio.Event().wait()

    discord.http.HTTPClient.static_login = static_login
    discord.http.HTTPClient.application_info = application_info
    discord.app_commands.CommandTree.sync = sync
    discord.Client.connect = connect
