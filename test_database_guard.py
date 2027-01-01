"""Self-check: the tests can only ever drop things in a server made for them.

Run: testing/run.sh -- python test_database_guard.py
"""
import asyncio
import os
import pathlib

import asyncpg

from testing import database
from testing.database import MAX_AGE, Databases, NotDisposable, objections, outside_is_reachable

GOOD = {"version": 170004, "age": 12.0, "token": "t0ken", "databases": None, "roles": None}


def why_not(server=None, environ=None, token="t0ken", reachable=False, env_file=False):
    return objections({**GOOD, **(server or {})}, environ or {"PATH": "/bin"}, token, reachable, env_file)


async def check_each_warning_sign_is_enough_to_refuse():
    assert why_not() == []
    for name, case in {
        "another version": dict(server={"version": 160004}),
        "an old server": dict(server={"age": MAX_AGE + 1}),
        "a clock that disagrees": dict(server={"age": -5}),
        "no token on the server": dict(server={"token": None}),
        "another run's token": dict(server={"token": "other"}),
        "no token here": dict(token=None),
        "no token on either side": dict(server={"token": None}, token=None),
        "someone's database": dict(server={"databases": "shop"}),
        "someone's role": dict(server={"roles": "wordleadmin"}),
        "a way out": dict(reachable=True),
        "a settings file": dict(env_file=True),
        "the bot's token": dict(environ={"DISCORD_BOT_TOKEN": "x"}),
        "a real database address": dict(environ={"RDS_HOST": "x"}),
        "AWS access": dict(environ={"AWS_PROFILE": "x"}),
    }.items():
        assert len(why_not(**case)) == 1, (name, why_not(**case))


async def check_this_environment_really_is_closed():
    assert not outside_is_reachable()
    assert not pathlib.Path(".env").exists()


async def check_a_refused_server_is_left_alone():
    """Every statement sent to a server that fails the checks only reads."""
    sent, real = [], asyncpg.connect

    async def watched(*args, **kwargs):
        conn = await real(*args, **kwargs)
        conn.add_query_logger(lambda record: sent.append(record.query))
        return conn

    token = os.environ["CROWNLE_TEST_RUN"]
    os.environ["CROWNLE_TEST_RUN"] = "not this server's"
    database.asyncpg.connect = watched
    try:
        async with Databases():
            raise AssertionError("trusted a server that was not started for this run")
    except NotDisposable as e:
        assert "not started for this run" in str(e)
    finally:
        database.asyncpg.connect, os.environ["CROWNLE_TEST_RUN"] = real, token
    assert sent and all(q.lstrip().startswith("SELECT") for q in sent), sent


async def check_cleanup_removes_only_what_was_made():
    async def names(conn):
        return {r[0] for r in await conn.fetch(
            "SELECT datname FROM pg_database UNION SELECT rolname FROM pg_roles")}

    conn = await asyncpg.connect(os.environ["TEST_ADMIN_DSN"])
    try:
        before = await names(conn)
        async with Databases() as dbs:
            first, second = await dbs.create(), await dbs.create()
            assert first != second
            await conn.execute("CREATE DATABASE bystander")
            own = await asyncpg.connect(first)
            assert not await own.fetchval(
                "SELECT rolsuper OR rolbypassrls OR rolcreatedb OR rolcreaterole "
                "FROM pg_roles WHERE rolname = current_user"), "tests must use an ordinary role"
            await own.close()
        assert await names(conn) == before | {"bystander"}
    finally:
        await conn.execute("DROP DATABASE IF EXISTS bystander")
        await conn.close()


if __name__ == "__main__":
    for name, check in list(globals().items()):
        if name.startswith("check_"):
            asyncio.run(check())
            print("ok ", name)
