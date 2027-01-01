import asyncpg
import config
from aws.secrets import get_rds_credentials
from config import RDS_HOST, RDS_DBNAME, RDS_PORT
from db.checks import Unsafe, guard
from utils.guild_context import current_guild_id

# What PostgreSQL's errors are when it is away or busy for a while, and not that something is
# wrong. discord.py's loops know about network errors, and nothing about these.
AWAY = (asyncpg.PostgresConnectionError, asyncpg.InterfaceError, asyncpg.InsufficientResourcesError,
        asyncpg.OperatorInterventionError, asyncpg.TransactionRollbackError)


def _current_password():
    """Re-read the secret. asyncpg calls this for every new connection it opens.

    The RDS-managed secret rotates every 7 days. Reading the password once at startup
    meant that after the first rotation no new connection could authenticate: the bot
    stayed up, kept logging its heartbeat and answered Discord, but every database call
    failed. That went unnoticed for nine days in September 2026.
    """
    return get_rds_credentials()[1]


async def bind_guild(conn):
    """Point a connection at the current server, every time the pool hands one out.

    Row-level security reads app.guild_id, so this is what keeps servers apart. It is
    always written, even when empty, so a connection can never carry over the server
    of whoever used it last.
    """
    await conn.execute("SELECT set_config('app.guild_id', $1, false)",
                       str(current_guild_id() or ""))


async def check_connection(conn):
    """Once for every new connection, so a database that is swapped later is noticed too."""
    await guard(conn, config.DATABASE_IDENTITY)


async def create_db_pool():
    """Create and return the asyncpg connection pool."""
    if getattr(config, "DATABASE_URL", None):
        return await asyncpg.create_pool(
            config.DATABASE_URL, database=RDS_DBNAME, min_size=1, max_size=10,
            setup=bind_guild, init=check_connection)
    if not RDS_DBNAME:
        raise Unsafe("RDS_DBNAME is not set")
    username, _ = get_rds_credentials()
    pool = await asyncpg.create_pool(
        user=username,
        password=_current_password,
        database=RDS_DBNAME,
        host=RDS_HOST,
        port=RDS_PORT,
        ssl="require",
        min_size=1,
        max_size=10,
        setup=bind_guild,
        init=check_connection,
        timeout=10,
        # Keep the idle connection open instead of reaping it after 5 minutes.
        # The bot is quiet for long stretches, so the reaper left the pool empty
        # and RDS DatabaseConnections reading 0 — indistinguishable from an
        # outage, which made that alarm flap. The heartbeat exercises this
        # connection every 5 minutes, so it does not go stale.
        max_inactive_connection_lifetime=0,
    )
    # verify connectivity
    async with pool.acquire() as conn:
        await conn.execute("SELECT 1")
    return pool
