"""Is this the right database, and does it really keep servers apart?

Used by the bot before it talks to Discord, and by the backup and recovery tools.
"""
import asyncpg

from db import migrate
from utils.guild_data import GUILD_TABLES

# The only tables without a row policy: no row in them belongs to a player.
SHARED_TABLES = ("guild_settings", "puzzle_results", "schema_migrations")
POLICY = ("guild_isolation", "PERMISSIVE", ["public"], "ALL",
          "(guild_id = (NULLIF(current_setting('app.guild_id'::text, true), ''::text))::bigint)", None)

# Server and database, by numbers that PostgreSQL gives out. A copy always gets another one.
IDENTITY = """
    SELECT system_identifier || '/' || (SELECT oid FROM pg_database WHERE datname = current_database())
    FROM pg_control_system()
"""
# Kept by PostgreSQL with the database itself, through renames. Only a superuser can set it.
# Read from where it is kept: a setting of the role or the session would hide it from SHOW.
QUARANTINE = """
    SELECT option_value FROM pg_db_role_setting, pg_options_to_table(setconfig)
    WHERE setdatabase = (SELECT oid FROM pg_database WHERE datname = current_database())
      AND setrole = 0 AND option_name = 'crownle.quarantine'
"""

# What an extension brought along is not ours to judge.
OWN = ("NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = {0}.oid AND d.deptype = 'e' "
       "AND d.classid = '{1}'::regclass)")
SAMPLES = {"integer": "-1", "bigint": "-1", "text": "'check'", "date": "'2000-01-01'",
           "timestamp with time zone": "NOW()"}


class Unsafe(Exception):
    """This database must not be used. Trying again changes nothing: someone has to look."""


class Quarantined(Unsafe):
    """It was restored, and has not been cleared for use."""


async def guard(conn, identity):
    """Refuse a connection to a quarantined database, or to another one than expected."""
    mark = await conn.fetchval(QUARANTINE)
    if mark is not None:
        raise Quarantined(f"the database is in quarantine ({mark})")
    actual = await conn.fetchval(IDENTITY)
    if actual != identity:
        raise Unsafe(f"DATABASE_IDENTITY is {identity or 'not set'}, but this database is {actual}")


async def unexpected_objects(conn):
    """Whatever Crownle didn't make: others may depend on it, or it may reach around the policies."""
    found = [f"{r['name']} is not one of Crownle's tables" for r in await conn.fetch(f"""
        SELECT format('%s.%s', relnamespace::regnamespace, relname) AS name FROM pg_class c
        WHERE relkind IN ('r', 'p', 'v', 'm', 'f') AND {OWN.format('c', 'pg_class')}
          AND relnamespace::regnamespace::text NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
          AND NOT (relkind = 'r' AND relnamespace = 'public'::regnamespace AND relname = ANY($1))
        ORDER BY 1""", [*GUILD_TABLES, *SHARED_TABLES])]
    return found + [f"function {r['name']} runs with its owner's rights" for r in await conn.fetch(f"""
        SELECT oid::regprocedure::text AS name FROM pg_proc p WHERE prosecdef AND {OWN.format('p', 'pg_proc')}
          AND pronamespace::regnamespace::text NOT IN ('pg_catalog', 'information_schema') ORDER BY 1""")]


def expected_migrations():
    return [p.name for p in sorted(migrate.MIGRATIONS.glob("*.sql"))]


async def problems(conn):
    """Every reason not to open for business on this connection. Changes nothing."""
    found, expected = [], expected_migrations()
    applied = []
    if await conn.fetchval("SELECT to_regclass('public.schema_migrations')"):
        applied = [r[0] for r in await conn.fetch("SELECT name FROM schema_migrations ORDER BY name")]
    found += [f"migration {n} is missing" for n in expected if n not in applied]
    found += [f"migration {n} is unknown to this version" for n in applied if n not in expected]

    powers = await conn.fetchval(
        "SELECT string_agg(rolname, ', ') FROM pg_roles "
        "WHERE (rolsuper OR rolbypassrls) AND pg_has_role(current_user, oid, 'MEMBER')")
    if powers:
        found.append(f"the role {await conn.fetchval('SELECT current_user')} can get around row security ({powers})")

    found += await unexpected_objects(conn)
    flags = {r["relname"]: (r["relrowsecurity"], r["relforcerowsecurity"]) for r in await conn.fetch(
        "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class "
        "WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace")}
    policies = {}
    for r in await conn.fetch("SELECT * FROM pg_policies WHERE schemaname = 'public'"):
        policies.setdefault(r["tablename"], []).append(
            (r["policyname"], r["permissive"], r["roles"], r["cmd"], r["qual"], r["with_check"]))
    found += [f"table {t} is missing" for t in (*GUILD_TABLES, *SHARED_TABLES) if t not in flags]
    present = [t for t in GUILD_TABLES if t in flags]
    found += [f"row security is not forced on {t}" for t in present if flags[t] != (True, True)]
    found += [f"the row policy on {t} is not the expected one" for t in present if policies.get(t) != [POLICY]]
    return found or await canary(conn)


async def canary(conn, tables=GUILD_TABLES):
    """Store a row as one made-up server and look for it as another. Always rolled back.

    Returns what went wrong, so it also tells whether results can be stored at all.
    """
    found = []

    async def server(guild):
        await conn.execute("SELECT set_config('app.guild_id', $1, true)", guild)

    attempt = conn.transaction()
    await attempt.start()
    try:
        for table in tables:
            # Ids are given, so that no sequence moves.
            needed = {r["attname"]: SAMPLES[r["type"]] for r in await conn.fetch(
                "SELECT attname, format_type(atttypid, atttypmod) AS type FROM pg_attribute "
                "WHERE attrelid = $1::text::regclass AND attnum > 0 AND NOT attisdropped AND attnotnull "
                "AND attname <> 'guild_id' AND (NOT atthasdef OR attname = 'id')", table)}
            insert = "INSERT INTO {} ({}) VALUES ({})".format
            try:
                async with conn.transaction():
                    await server("-1")
                    await conn.execute(insert(table, ", ".join(needed), ", ".join(needed.values())))
                    if await conn.fetchval(f"SELECT COUNT(*) FROM {table}") != 1:
                        found.append(f"{table}: a server doesn't see exactly its own row")
                    for other in ("-2", ""):
                        await server(other)
                        if (await conn.fetchval(f"SELECT EXISTS (SELECT 1 FROM {table})")
                                or await conn.execute(f"UPDATE {table} SET guild_id = guild_id") != "UPDATE 0"
                                or await conn.execute(f"DELETE FROM {table}") != "DELETE 0"):
                            found.append(f"{table}: one server can reach another's rows")
                            break
                    await server("-1")
                    await conn.execute(f"DELETE FROM {table}")      # out of the way of the next one
            except asyncpg.PostgresError as e:
                found.append(f"{table}: {e}")
                continue
            try:
                async with conn.transaction():
                    await server("-2")
                    await conn.execute(insert(table, ", ".join(["guild_id", *needed]),
                                              ", ".join(["-1", *needed.values()])))
                found.append(f"{table}: one server can store rows for another")
            except asyncpg.InsufficientPrivilegeError:
                pass
    finally:
        await attempt.rollback()
    return found
