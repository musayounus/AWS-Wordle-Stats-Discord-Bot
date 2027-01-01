"""Self-check: the database can be created, upgraded and interrupted without losing a row.

Run: testing/run.sh -- python test_migrations.py
"""
import asyncio
import pathlib
import tempfile

import asyncpg

from db import migrate as migrations
from db.migrate import migrate
from testing.database import Databases

FILES = sorted(migrations.MIGRATIONS.glob("*.sql"))
NAMES = [f.name for f in FILES]
HOME, OTHER = 999, 111

# One row for every table of the single-server schema, as the live bot would hold it.
ROWS = {
    "scores": "(user_id, username, wordle_number, date, attempts) VALUES "
              "(1, 'Sam', 1800, '2026-05-24', 3), (2, 'Alex', 1800, '2026-05-24', NULL)",
    "fails": "(user_id, username, wordle_number, date) VALUES (2, 'Alex', 1800, '2026-05-24')",
    "crowns": "(user_id, username, wordle_number, date) VALUES (1, 'Sam', 1800, '2026-05-24')",
    "uncontended_crowns": "(user_id, username, wordle_number, date) VALUES (1, 'Sam', 1800, '2026-05-24')",
    "banned_users": "(user_id, username) VALUES (3, 'Kim')",
    "voided_wordles": "(wordle_number, reason) VALUES (1799, 'wrong day')",
    "voided_user_wordles": "(user_id, wordle_number, reason) VALUES (2, 1798, 'typo')",
    "summary_log": "(message_id, posted_at, wordle_number, group_streak) VALUES (77, '2026-05-25 00:05+03', 1800, 5)",
    "monthly_winners": "(year, month, user_id, username, avg_attempts, games_played) VALUES (2026, 5, 1, 'Sam', 3.5, 25)",
    "period_awards": "(period_type, year, period, category, user_id, username, metric, detail, games_played) "
                     "VALUES ('quarter', 2026, 3, 'champion', 1, 'Sam', 91.5, 'detail', 80)",
    "leaderboard_snapshots": "(wordle_number, user_id, rank, avg_attempts, games_played) VALUES (1800, 1, 1, 3, 1)",
}
SCOPED = [*ROWS, "opt_outs"]


async def structure(conn):
    """Everything that defines the schema: columns, constraints, indexes and policies."""
    found = []
    for query in (
        "SELECT table_name, column_name, data_type, is_nullable, column_default "
        "FROM information_schema.columns WHERE table_schema = 'public'",
        "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE connamespace = 'public'::regnamespace",
        "SELECT tablename, indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'",
        "SELECT tablename, policyname, cmd, qual, with_check FROM pg_policies WHERE schemaname = 'public'",
        "SELECT relname::text, relrowsecurity, relforcerowsecurity FROM pg_class "
        "WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'",
    ):
        found.append(sorted(tuple(map(str, r)) for r in await conn.fetch(query)))
    return found


async def contents(conn, guild=None, leave_out=()):
    """Every row of every table, without the columns an upgrade adds."""
    await conn.execute("SELECT set_config('app.guild_id', $1, false)", str(guild or ""))
    return {t: sorted(str({k: v for k, v in r.items() if k not in ("guild_id", "channel_id", *leave_out)})
                      for r in await conn.fetch(f"SELECT * FROM {t}")) for t in ROWS}


async def legacy(dbs):
    """A connection to a database as the single-server bot left it."""
    conn = await asyncpg.connect(await dbs.create())
    await conn.execute(FILES[0].read_text(encoding="utf-8"))
    for table, rows in ROWS.items():
        await conn.execute(f"INSERT INTO {table} {rows}")
    return conn


async def migrate_from(folder, conn, home=None):
    real, migrations.MIGRATIONS = migrations.MIGRATIONS, folder
    try:
        return await migrate(conn, home)
    finally:
        migrations.MIGRATIONS = real


async def check_a_fresh_install(dbs):
    conn = await asyncpg.connect(await dbs.create())
    assert await migrate(conn) == NAMES
    before = await structure(conn)
    assert await migrate(conn) == [] and await structure(conn) == before, "again must do nothing"
    assert await conn.fetchval("SELECT COUNT(*) FROM guild_settings") == 0, "nobody's settings are made up"
    await conn.close()


async def check_an_upgrade_keeps_every_row(dbs):
    fresh = await asyncpg.connect(await dbs.create())
    await migrate(fresh)
    conn = await legacy(dbs)
    before = await contents(conn)
    assert all(before.values()), "every table must have something to lose"
    assert await migrate(conn, HOME) == NAMES
    assert await contents(conn, HOME) == before
    assert not any((await contents(conn, OTHER)).values()), "they belong to one server only"
    assert await structure(conn) == await structure(fresh), "both ways must end in the same schema"
    # Neither a repeat nor a repeat naming another server moves anything.
    assert await migrate(conn, HOME) == [] and await migrate(conn, OTHER) == []
    assert await contents(conn, HOME) == before
    for c in (fresh, conn):
        await c.close()


async def check_rows_without_a_home_stop_it(dbs):
    conn = await legacy(dbs)
    before = await structure(conn), await contents(conn)
    try:
        await migrate(conn)
        raise AssertionError("existing rows must not be given to nobody")
    except asyncpg.RaiseError as e:
        assert "no home guild" in str(e)
    assert (await structure(conn), await contents(conn)) == before
    await conn.close()


async def check_an_interruption_changes_nothing(dbs):
    """A failing statement, or a lost connection, at the end of each file in turn."""
    for broken in range(len(FILES)):
        for accident, expected in (("SELECT 1 / 0;", asyncpg.DivisionByZeroError),
                                   ("SELECT pg_terminate_backend(pg_backend_pid());", Exception)):
            conn = await legacy(dbs)
            dsn = dbs.dsn(dbs.made[-1])
            before = await structure(conn), await contents(conn)
            with tempfile.TemporaryDirectory() as folder:
                folder = pathlib.Path(folder)
                for i, f in enumerate(FILES):
                    text = f.read_text(encoding="utf-8") + (f"\n{accident}\n" if i == broken else "")
                    (folder / f.name).write_text(text, encoding="utf-8")
                try:
                    await migrate_from(folder, conn, HOME)
                except expected:
                    pass
                else:
                    raise AssertionError(f"{NAMES[broken]} did not stop")
            await conn.close() if not conn.is_closed() else None
            conn = await asyncpg.connect(dsn)
            assert (await structure(conn), await contents(conn)) == before, (NAMES[broken], accident)
            # And the next attempt simply works.
            assert await migrate(conn, HOME) == NAMES
            assert await contents(conn, HOME) == before[1], NAMES[broken]
            await conn.close()


async def check_upgrading_in_steps_ends_the_same(dbs):
    inserted = ("recorded_at", "voided_at", "captured_at")      # when each test row was made
    whole = await legacy(dbs)
    await migrate(whole, HOME)
    end = await structure(whole), await contents(whole, HOME, inserted)
    for stop in range(1, len(FILES)):
        conn = await legacy(dbs)
        with tempfile.TemporaryDirectory() as folder:
            folder = pathlib.Path(folder)
            for f in FILES[:stop]:
                (folder / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
            assert await migrate_from(folder, conn, HOME) == NAMES[:stop]
        assert await migrate(conn, HOME) == NAMES[stop:]
        assert (await structure(conn), await contents(conn, HOME, inserted)) == end, NAMES[stop]
        await conn.close()
    await whole.close()


async def check_the_single_server_bot_cannot_write_to_the_new_schema(dbs):
    """Why going back to it means restoring its database too (d196f2c, utils/parsing.py)."""
    conn = await legacy(dbs)
    old_write = ("INSERT INTO scores (user_id, username, wordle_number, date, attempts) "
                 "VALUES (1, 'Sam', 1801, '2026-05-25', 3) "
                 "ON CONFLICT (user_id, wordle_number) DO UPDATE SET attempts = 3")
    await conn.execute(old_write)
    await migrate(conn, HOME)
    try:
        await conn.execute(old_write)
        raise AssertionError("the old upsert still works")
    except asyncpg.InvalidColumnReferenceError:
        pass
    assert await conn.fetchval("SELECT COUNT(*) FROM scores") == 0, "and it sees no scores"
    await conn.close()


async def leaks(conn):
    """Every way one server can touch another's rows, tried on every table."""
    async def server(guild):
        await conn.execute("SELECT set_config('app.guild_id', $1, false)", str(guild or ""))

    found = []
    for table in SCOPED:
        for guild in (OTHER, None):
            await server(guild)
            if await conn.fetchval(f"SELECT COUNT(*) FROM {table}"):
                found.append((table, guild, "read"))
            for action, sql in (("update", f"UPDATE {table} SET guild_id = guild_id"),
                                ("delete", f"DELETE FROM {table}")):
                change = conn.transaction()
                await change.start()
                if not (await conn.execute(sql)).endswith(" 0"):
                    found.append((table, guild, action))
                await change.rollback()
        # Handing over a row of one's own, which is also how an insert would be checked.
        await server(HOME)
        try:
            async with conn.transaction():
                await conn.execute(f"UPDATE {table} SET guild_id = {OTHER}")
            found.append((table, HOME, "give away"))
        except asyncpg.InsufficientPrivilegeError:
            pass
    await server(None)
    return found


async def inserting(conn, table, server, row):
    """Try it, undo it, and say "stored" or why not."""
    await conn.execute("SELECT set_config('app.guild_id', $1, false)", str(server or ""))
    attempt = conn.transaction()
    await attempt.start()
    try:
        await conn.execute(
            f"INSERT INTO {table} ({', '.join(row)}) "
            f"VALUES ({', '.join(f'${i}' for i in range(1, len(row) + 1))})", *row.values())
        return "stored"
    except asyncpg.InsufficientPrivilegeError as e:
        assert "row-level security policy" in str(e), e
        return "refused by the policy"
    except asyncpg.NotNullViolationError as e:
        assert e.column_name == "guild_id", e
        return "belongs to nobody"
    finally:
        await attempt.rollback()


async def check_no_table_accepts_a_row_for_another_server(dbs):
    conn = await legacy(dbs)
    await migrate(conn, HOME)
    for table in SCOPED:
        await conn.execute("SELECT set_config('app.guild_id', $1, false)", str(HOME))
        if table == "opt_outs":
            await conn.execute("INSERT INTO opt_outs (user_id) VALUES (4)")
        row = {k: v for k, v in (await conn.fetch(f"SELECT * FROM {table}"))[0].items() if k != "id"}
        anonymous = {k: v for k, v in row.items() if k != "guild_id"}
        # A third server, where the row can't collide with the real one.
        elsewhere, third = {**row, "guild_id": OTHER}, 222
        for server, values, expected in (
            (OTHER, elsewhere, "stored"),               # the row is fine, so what follows is the policy
            (OTHER, anonymous, "stored"),               # and a server's own id is filled in
            (HOME, elsewhere, "refused by the policy"),
            (third, elsewhere, "refused by the policy"),
            (None, elsewhere, "refused by the policy"),
        ):
            got = await inserting(conn, table, server, values)
            assert got == expected, (table, server, values.get("guild_id"), got)
        # With no server set and none named, the row has no owner to be filled in.
        assert await inserting(conn, table, None, anonymous) in (
            "refused by the policy", "belongs to nobody"), table
    await conn.close()


async def check_no_table_can_be_reached_from_another_server(dbs):
    conn = await legacy(dbs)
    await migrate(conn, HOME)
    await conn.execute("SELECT set_config('app.guild_id', $1, false)", str(HOME))
    await conn.execute("INSERT INTO opt_outs (user_id) VALUES (4)")
    for table in SCOPED:
        assert await conn.fetchval(f"SELECT COUNT(*) FROM {table}"), f"{table}: its own server must see it"
    listed = {r[0] for r in await conn.fetch(
        "SELECT table_name FROM information_schema.columns WHERE table_schema = 'public' "
        "AND column_name = 'guild_id' AND table_name <> 'guild_settings'")}
    assert listed == set(SCOPED), "a table was added without a check"
    assert await leaks(conn) == []
    # The check itself has to notice a hole: flags alone would still look right here.
    await conn.execute("DROP POLICY guild_isolation ON fails")
    await conn.execute("CREATE POLICY guild_isolation ON fails USING (true)")
    assert {(t, a) for t, _, a in await leaks(conn)} == {
        ("fails", a) for a in ("read", "update", "delete", "give away")}
    await conn.close()


async def main():
    for name, check in list(globals().items()):
        if name.startswith("check_"):
            async with Databases() as dbs:
                await check(dbs)
            print("ok ", name)


if __name__ == "__main__":
    asyncio.run(main())
