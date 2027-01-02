"""Self-check: the tests can only ever drop things in a server made for them.

Run: testing/run.sh -- python test_database_guard.py
"""
import asyncio
import contextlib
import os
import pathlib
import secrets
import subprocess
import sys
import tempfile

import asyncpg

from testing import database
from testing.database import (
    MAX_AGE, Databases, NotDisposable, objections, temporary, ways_out,
)

GOOD = {"version": 170004, "age": 12.0, "token": "t0ken", "identity": "77", "databases": None, "roles": None}


def why_not(server=None, environ=None, token="t0ken", identity="77", reachable=(), env_file=False):
    return objections({**GOOD, **(server or {})}, environ or {"PATH": "/bin"}, token, identity,
                      reachable, env_file)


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
        "another server": dict(server={"identity": "78"}),
        "no identity here": dict(identity=None),
        "a way out": dict(reachable=["the internet"]),
        "a settings file": dict(env_file=True),
        "the bot's token": dict(environ={"DISCORD_BOT_TOKEN": "x"}),
        "a real database address": dict(environ={"RDS_HOST": "x"}),
        "AWS access": dict(environ={"AWS_PROFILE": "x"}),
    }.items():
        assert len(why_not(**case)) == 1, (name, why_not(**case))


async def check_this_environment_really_is_closed():
    assert ways_out() == []
    assert not pathlib.Path(".env").exists()


@contextlib.asynccontextmanager
async def watching():
    """Every statement sent over connections opened in the meantime."""
    sent, real = [], asyncpg.connect

    async def watched(*args, **kwargs):
        conn = await real(*args, **kwargs)
        conn.add_query_logger(lambda record: sent.append(record.query))
        return conn

    asyncpg.connect = watched
    try:
        yield sent
    finally:
        asyncpg.connect = real


@contextlib.contextmanager
def set_to(owner, name, value):
    real = getattr(owner, name)
    setattr(owner, name, value)
    try:
        yield
    finally:
        setattr(owner, name, real)


async def names(conn):
    return {r[0] for r in await conn.fetch(
        "SELECT datname FROM pg_database UNION SELECT rolname FROM pg_roles")}


def unique():
    return f"bystander_{secrets.token_hex(4)}"


async def check_any_other_connection_fails_the_process():
    """Even when the code that tried swallows the refusal, as the bot does."""
    def run(code):
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
        return done.returncode, done.stderr

    assert run("print(1)")[0] == 0
    assert run("import asyncio, asyncpg, os\n"
               "async def main(): await (await asyncpg.connect(os.environ['TEST_ADMIN_DSN'])).close()\n"
               "asyncio.run(main())")[0] == 0
    for code in ("import asyncio\nfrom utils.awards import fetch_answer\n"
                 "assert asyncio.run(fetch_answer(1888)) is None",
                 "import asyncio, asyncpg, os\nfrom utils.worldwide import refresh\n"
                 "assert asyncio.run(refresh(None)) == 0",
                 "import socket\ntry: socket.create_connection(('10.1.2.3', 5432), 1)\nexcept OSError: pass"):
        status, error = run(code)
        assert status == 70 and "UNEXPECTED NETWORK USE" in error, (code, status, error)


async def check_a_refused_server_is_left_alone():
    """Every statement sent to a server that fails the checks only reads."""
    token = os.environ["CROWNLE_TEST_RUN"]
    os.environ["CROWNLE_TEST_RUN"] = "not this server's"
    try:
        async with watching() as sent:
            async with Databases():
                raise AssertionError("trusted a server that was not started for this run")
    except NotDisposable as e:
        assert "not started for this run" in str(e)
    finally:
        os.environ["CROWNLE_TEST_RUN"] = token
    assert sent and all(q.lstrip().startswith("SELECT") for q in sent), sent


async def check_cleanup_removes_only_what_was_made():
    async with Databases() as dbs:
        before = await names(dbs.admin)
        async with temporary(dbs.admin, "DATABASE", unique()) as bystander:
            # A second set on the same server, as the guard alone would refuse.
            with set_to(database, "require_disposable", lambda _conn: asyncio.sleep(0)):
                async with Databases() as more:
                    first, second = await more.create(), await more.create()
                    assert first != second
                    own = await asyncpg.connect(first)
                    assert not await own.fetchval(
                        "SELECT rolsuper OR rolbypassrls OR rolcreatedb OR rolcreaterole "
                        "FROM pg_roles WHERE rolname = current_user"), "tests must use an ordinary role"
                    await own.close()
            assert await names(dbs.admin) == before | {bystander}
        assert await names(dbs.admin) == before


async def check_a_refusal_never_deletes_what_was_there():
    """These very checks, run against a server that holds somebody's database."""
    async with Databases() as dbs:
        async with temporary(dbs.admin, "DATABASE", unique()) as somebodys:
            there = await names(dbs.admin)
            for check in (check_cleanup_removes_only_what_was_made, check_a_failed_creation_deletes_nothing):
                async with watching() as sent:
                    try:
                        await check()
                        raise AssertionError("trusted a server with somebody's database")
                    except NotDisposable as e:
                        assert somebodys in str(e)
                assert sent and all(q.lstrip().startswith("SELECT") for q in sent), sent
                assert await names(dbs.admin) == there


async def check_a_failed_creation_deletes_nothing():
    """The name is taken, so CREATE fails, and the owner keeps what is theirs."""
    async with Databases() as dbs:
        for kind in ("DATABASE", "ROLE"):
            async with temporary(dbs.admin, kind, unique()) as taken:
                try:
                    async with temporary(dbs.admin, kind, taken):
                        raise AssertionError("created it twice")
                except (asyncpg.DuplicateDatabaseError, asyncpg.DuplicateObjectError):
                    pass
                assert taken in await names(dbs.admin), kind

        # The same for Databases itself, with its random names forced to collide.
        with set_to(database, "require_disposable", lambda _conn: asyncio.sleep(0)), \
                set_to(database.secrets, "token_hex", lambda _n: "taken"):
            async with temporary(dbs.admin, "ROLE", "crownle_selftest_taken") as role:
                try:
                    async with Databases():
                        raise AssertionError("took over somebody's role")
                except asyncpg.DuplicateObjectError:
                    pass
                assert role in await names(dbs.admin)
            async with temporary(dbs.admin, "DATABASE", "crownle_selftest_taken_0") as name:
                try:
                    async with Databases() as more:
                        await more.create()
                        raise AssertionError("took over somebody's database")
                except asyncpg.DuplicateDatabaseError:
                    pass
                left = await names(dbs.admin)
                assert name in left and "crownle_selftest_taken" not in left


async def check_privileged_containers_only_on_a_runner_that_is_thrown_away():
    with tempfile.TemporaryDirectory() as folder:
        docker, used = pathlib.Path(folder, "docker"), pathlib.Path(folder, "used")
        docker.write_text(f"#!/bin/sh\necho x >> {used}\nexit 1\n")
        docker.chmod(0o755)
        for settings in ({}, {"GITHUB_ACTIONS": "true"}, {"RUNNER_ENVIRONMENT": "github-hosted"},
                         {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "self-hosted"},
                         {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted"}):
            done = subprocess.run(["bash", "testing/check_systemd.sh"], capture_output=True, text=True,
                                  env={"PATH": f"{folder}:{os.environ['PATH']}", **settings})
            allowed = len(settings) == 2 and "self-hosted" not in settings.values()
            assert used.exists() == allowed and (done.returncode == 2) != allowed, (settings, done)
            assert ("Refusing" in done.stdout) != allowed, settings


if __name__ == "__main__":
    for name, check in list(globals().items()):
        if name.startswith("check_"):
            asyncio.run(check())
            print("ok ", name)
