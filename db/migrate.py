"""Apply db/migrations/*.sql in order, each once, all in one transaction.

    python -m db.migrate [home_guild_id]

`home_guild_id` is only needed the first time, on a database that already holds one
server's scores: those rows are assigned to it.
"""
import asyncio
import pathlib
import sys

MIGRATIONS = pathlib.Path(__file__).parent / "migrations"


async def migrate(conn, home_guild_id=None):
    """Bring the database up to date. Returns the names applied."""
    applied = []
    async with conn.transaction():
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name TEXT PRIMARY KEY, applied_at TIMESTAMPTZ DEFAULT NOW())"
        )
        await conn.execute("SELECT set_config('app.home_guild_id', $1, true)",
                           str(home_guild_id or ""))
        done = {r["name"] for r in await conn.fetch("SELECT name FROM schema_migrations")}
        for path in sorted(MIGRATIONS.glob("*.sql")):
            if path.name in done:
                continue
            await conn.execute(path.read_text(encoding="utf-8"))
            await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", path.name)
            applied.append(path.name)
    return applied


async def main():
    from db.pool import create_db_pool
    pool = await create_db_pool()
    async with pool.acquire() as conn:
        applied = await migrate(conn, sys.argv[1] if len(sys.argv) > 1 else None)
    await pool.close()
    print("Applied: " + ", ".join(applied) if applied else "Already up to date.")


if __name__ == "__main__":
    asyncio.run(main())
