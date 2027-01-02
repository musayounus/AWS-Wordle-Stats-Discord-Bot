"""A dump of the bot's database, and a manifest that says exactly what is in it.

    python -m db.backup [FOLDER]      as a PostgreSQL superuser, every night

Reads the same RDS_DBNAME and DATABASE_IDENTITY as the bot, so it can't back up another
database unnoticed. With BACKUP_BUCKET set, both files go to S3 as well, unless there is
anything in the database that isn't Crownle's: that never leaves this computer. Connects the
way psql does: over the local socket, or wherever PGHOST and PGUSER point.
"""
import asyncio
import base64
import datetime
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys

import asyncpg

from db import checks

FOLDER = "/var/backups/crownle"
KEEP = datetime.timedelta(days=14)          # as the privacy policy promises
STAMP = "%Y%m%dT%H%M%SZ"
NAME = re.compile(r"crownle-(\d{8}T\d{6}Z)\.(dump|json|changes)(\.partial)?")
USER_SCHEMAS = "NOT IN ('pg_catalog', 'information_schema', 'pg_toast')"


# pg_dump could wait behind somebody who waits for a lock of the program that runs it. Nobody would notice.
LIMIT = "--lock-wait-timeout=5s"


class Failed(Exception):
    """It stopped. The message says why."""


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def in_short(error):
    """An error without PostgreSQL's details, which can quote a row."""
    return error.args[0] if isinstance(error, asyncpg.PostgresError) and error.args else str(error)


def run(*command):
    """Run a PostgreSQL program and return its output. Any error status is an error here."""
    done = subprocess.run(list(map(str, command)), capture_output=True, text=True, encoding="utf-8")
    if done.returncode:
        raise Failed(f"{command[0]} failed: {done.stderr.strip()[-600:]}")
    return done.stdout


async def connect(database):
    """A superuser's connection: with any other role, row security would hide rows."""
    conn = await asyncpg.connect(database=database, server_settings={
        "TimeZone": "UTC", "DateStyle": "ISO", "IntervalStyle": "postgres", "extra_float_digits": "1"})
    if not await conn.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"):
        await conn.close()
        raise Failed("this has to run as a PostgreSQL superuser")
    return conn


async def sequences(conn):
    names = [r[0] for r in await conn.fetch(
        f"SELECT format('%I.%I', schemaname, sequencename) FROM pg_sequences WHERE schemaname {USER_SCHEMAS}")]
    return {n: list(await conn.fetchrow(f"SELECT last_value, is_called FROM {n}")) for n in sorted(names)}


async def describe(conn, *snapshot):
    """Everything a copy of this database has to match."""
    database = dict(await conn.fetchrow(
        "SELECT datname AS name, datdba::regrole::text AS owner, pg_encoding_to_char(encoding) AS encoding, "
        "datcollate AS collate, datctype AS ctype, datlocprovider::text AS provider, datacl::text AS permissions, "
        # Neither these nor the permissions are in a dump. Compared, so that losing them is noticed.
        "(SELECT string_agg(format('%s %s', setrole::regrole, option), '; ' ORDER BY 1) "
        " FROM pg_db_role_setting, unnest(setconfig) option "
        " WHERE setdatabase = d.oid AND option NOT LIKE 'crownle.%') AS settings "
        "FROM pg_database d WHERE datname = current_database()"))
    tables = {}
    for (name,) in await conn.fetch(
            f"SELECT format('%I.%I', schemaname, tablename) FROM pg_tables WHERE schemaname {USER_SCHEMAS} ORDER BY 1"):
        rows, digest = await conn.fetchrow(
            "SELECT COUNT(*), encode(sha256(convert_to(COALESCE(string_agg(h, '' ORDER BY h), ''), 'UTF8')), 'hex') "
            f"FROM (SELECT encode(sha256(convert_to(t::text, 'UTF8')), 'hex') COLLATE \"C\" AS h FROM {name} t) hashed")
        tables[name] = {"rows": rows, "sha256": digest}
    migrations = [r[0] for r in await conn.fetch("SELECT name FROM schema_migrations ORDER BY name")] \
        if "public.schema_migrations" in tables else []
    # Columns, constraints, indexes, policies, owners and permissions, in PostgreSQL's own words.
    schema = [line for line in run("pg_dump", "-s", LIMIT, *snapshot, database["name"]).splitlines()
              if line and not line.startswith(("--", "\\"))]
    return {"database": database, "migrations": migrations, "tables": tables, "schema": schema,
            # The bot's role is the one that owns the scores.
            "role": await conn.fetchval("SELECT tableowner FROM pg_tables WHERE tablename = 'scores'"),
            "roles": {r["rolname"]: list(r.values())[1:] for r in await conn.fetch(
                "SELECT rolname, rolsuper, rolbypassrls, rolcanlogin FROM pg_roles WHERE oid IN "
                "(SELECT relowner FROM pg_class WHERE relnamespace = 'public'::regnamespace) ORDER BY 1")}}


def sha256(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def sync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


async def back_up(folder, name, identity):
    """Dump the database `name` into `folder`. Returns the path of the finished dump."""
    made = utcnow()
    dump = pathlib.Path(folder) / f"crownle-{made:{STAMP}}.dump"
    unfinished, listing = dump.with_name(dump.name + ".partial"), dump.with_suffix(".json")
    os.close(os.open(unfinished, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    conn = await connect(name)
    try:
        await checks.guard(conn, identity)
        # The dump and the manifest see the same moment, whatever the bot stores meanwhile.
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            await conn.execute("SET LOCAL lock_timeout = '5s'")
            snapshot = f"--snapshot={await conn.fetchval('SELECT pg_export_snapshot()')}"
            before = await sequences(conn)
            manifest = await describe(conn, snapshot)
            manifest["foreign"] = await checks.unexpected_objects(conn)
            run("pg_dump", "-Fc", LIMIT, snapshot, "-f", unfinished, name)
        # Sequences don't belong to a snapshot, so the dump has a value from in between.
        manifest["sequences"] = {"from": before, "to": await sequences(conn)}
    except BaseException:
        unfinished.unlink()
        raise
    finally:
        await conn.close()
    run("pg_restore", "-f", os.devnull, unfinished)        # it can be read to the end
    revision = os.environ.get("CROWNLE_REVISION") or None
    manifest |= {"format": 1, "created": made.isoformat(), "identity": identity,
                 # The version that stored the data, None if nobody knows, and the one of this tool.
                 "revision": revision, "tool_revision": os.environ.get("CROWNLE_TOOL_REVISION") or revision,
                 "pg_dump": run("pg_dump", "--version").strip(),
                 "size": unfinished.stat().st_size, "sha256": sha256(unfinished)}
    sync(unfinished)
    with open(os.open(listing, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=1)
    sync(listing)
    unfinished.rename(dump)                                 # only now does it count as a backup
    sync(dump.parent)
    return dump


def expire(folder, now):
    """Delete our own backup files over 14 days old, going by the time in their name."""
    removed = []
    for path in sorted(pathlib.Path(folder).iterdir()):
        ours = NAME.fullmatch(path.name)
        if not ours or path.is_symlink() or not path.is_file():
            continue
        made = datetime.datetime.strptime(ours[1], STAMP).replace(tzinfo=datetime.timezone.utc)
        if now - made > KEEP:
            path.unlink()
            removed.append(path.name)
    return removed


def upload(client, bucket, dump):
    """The manifest goes last, so that a backup with one is complete."""
    for path in (dump, dump.with_suffix(".json")):
        with open(path, "rb") as body:
            client.put_object(
                Bucket=bucket, Key=f"daily/{path.name}", Body=body, IfNoneMatch="*",
                ChecksumSHA256=base64.b64encode(bytes.fromhex(sha256(path))).decode())


async def main(folder=FOLDER):
    removed = expire(folder, utcnow())      # first, because it is due even if the rest fails
    dump = await back_up(folder, os.environ["RDS_DBNAME"], os.environ.get("DATABASE_IDENTITY"))
    manifest = json.loads(dump.with_suffix(".json").read_text(encoding="utf-8"))
    for thing in manifest["foreign"]:
        print(f"⚠️ Also in this database: {thing}")
    if bucket := os.environ.get("BACKUP_BUCKET"):
        if manifest["foreign"]:
            raise Failed(f"{dump} was made but NOT uploaded, because it holds more than Crownle's data")
        import boto3
        upload(boto3.client("s3", region_name=os.environ.get("AWS_REGION", "eu-central-1")), bucket, dump)
    print(f"Backup complete: {dump} ({manifest['size']} bytes, "
          f"{sum(t['rows'] for t in manifest['tables'].values())} rows), {len(removed)} old file(s) deleted", flush=True)


if __name__ == "__main__":
    try:
        asyncio.run(main(*sys.argv[1:2]))
    except (Failed, checks.Unsafe, asyncpg.PostgresError, OSError, KeyError) as e:
        sys.exit(f"❌ Backup failed: {type(e).__name__}: {in_short(e)}")
