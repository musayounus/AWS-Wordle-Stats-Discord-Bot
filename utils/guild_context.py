"""Which server the code is currently working for, and that server's settings.

The current server lives in a ContextVar, so it follows each command or event through
its awaits without being passed around, and concurrent ones cannot see each other's.
db/pool.py hands it to PostgreSQL, where row-level security does the actual isolation.
"""
import asyncio
import datetime
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class GuildSettings:
    """One row of guild_settings. The defaults are what a new server gets."""
    guild_id: int
    timezone: Optional[str] = None
    post_channel_id: Optional[int] = None
    last_channel_id: Optional[int] = None
    post_mode: str = "balanced"
    allow_paste: bool = True
    era_start_wordle: int = 0
    monthly_min_games: Optional[int] = None
    quarterly_min_games: Optional[int] = None
    language: str = "en"
    joined_at: Optional[datetime.datetime] = None
    left_at: Optional[datetime.datetime] = None

    @property
    def tz_name(self) -> str:
        return self.timezone or "UTC"


_current: ContextVar[Optional[GuildSettings]] = ContextVar("guild", default=None)
_cache: dict = {}
_locks: dict = {}


def current() -> GuildSettings:
    """Settings of the server being served. Raises rather than guess."""
    settings = _current.get()
    if settings is None:
        raise RuntimeError("no server in context: call enter_guild() first")
    return settings


def current_guild_id() -> Optional[int]:
    settings = _current.get()
    return settings.guild_id if settings else None


def current_language() -> str:
    settings = _current.get()
    return settings.language if settings else "en"


def use(settings: Optional[GuildSettings]) -> None:
    """Work for this server for the rest of the current task."""
    _current.set(settings)


@contextmanager
def using(settings: GuildSettings):
    """Work for this server inside the block, then restore. For loops over servers."""
    token = _current.set(settings)
    try:
        yield settings
    finally:
        _current.reset(token)


def guild_lock(guild_id: int) -> asyncio.Lock:
    """Serialises summary processing within one server."""
    return _locks.setdefault(guild_id, asyncio.Lock())


async def get_settings(pool, guild_id: int) -> GuildSettings:
    """Load a server's settings, creating the default row on first sight."""
    if guild_id not in _cache:
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO guild_settings (guild_id) VALUES ($1) ON CONFLICT DO NOTHING",
                guild_id,
            )
            row = await conn.fetchrow(
                "SELECT * FROM guild_settings WHERE guild_id = $1", guild_id)
        _cache[guild_id] = GuildSettings(**dict(row))
    return _cache[guild_id]


async def enter_guild(pool, guild_id: int) -> GuildSettings:
    """Load a server's settings and make it the current one for this task."""
    settings = await get_settings(pool, guild_id)
    use(settings)
    return settings


async def update_settings(pool, guild_id: int, **changes) -> GuildSettings:
    """Save settings. Keys must be guild_settings columns, never user input."""
    await get_settings(pool, guild_id)
    if changes:
        assert set(changes) <= set(GuildSettings.__dataclass_fields__)
        assignments = ", ".join(f"{k} = ${i}" for i, k in enumerate(changes, 2))
        async with pool.acquire() as conn:
            await conn.execute(
                f"UPDATE guild_settings SET {assignments} WHERE guild_id = $1",
                guild_id, *changes.values(),
            )
        _cache.pop(guild_id, None)
    return await get_settings(pool, guild_id)


def forget_settings(guild_id: int) -> None:
    _cache.pop(guild_id, None)
