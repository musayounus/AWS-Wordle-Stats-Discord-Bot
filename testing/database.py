"""Databases for tests, in a PostgreSQL server that is provably disposable.

The tests drop databases and roles. That is only safe on a server made for the purpose, and
an address, a setting or a name can't prove that on its own: localhost can be a tunnel to a
real server. So testing/run.sh starts a new one on a network of its own, and
`require_disposable` refuses to go on unless everything seen from the inside agrees.
"""
import contextlib
import os
import pathlib
import secrets
import socket
import struct
import time
from urllib.parse import urlsplit, urlunsplit

import asyncpg

from testing.site import sitecustomize as offline

MAX_AGE = 3600      # seconds since the server's data directory was created
INTERNET = (("1.1.1.1", 443), ("8.8.8.8", 53))
HOST_NAMES = ("host.docker.internal", "gateway.docker.internal")
REAL_SETTINGS = ("DISCORD_BOT_TOKEN", "DATABASE_URL", "RDS_", "AWS_")


class NotDisposable(Exception):
    pass


def answers(host, port):
    """True if a machine is there: a refused connection is an answer too."""
    try:
        socket.create_connection((host, port), timeout=1).close()
        return True
    except ConnectionRefusedError:
        return True
    except OSError:
        return False


def gateway():
    """Where Docker puts the computer itself on a container's network: its first address."""
    with open("/proc/net/route") as routes:
        for line in list(routes)[1:]:
            _, network, _, _, _, _, _, mask, *_ = line.split()
            if mask != "00000000":
                return socket.inet_ntoa(struct.pack("<L", int(network, 16) + (1 << 24)))


def ways_out():
    """Everything beyond the test database that this process can reach."""
    found = []
    with offline.probing():
        found += [f"the internet ({host})" for host, port in INTERNET if answers(host, port)]
        for name in HOST_NAMES:
            try:
                socket.getaddrinfo(name, None)
                found.append(f"this computer ({name})")
            except OSError:
                pass
        host, own = gateway(), {a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None)}
        database = {a[4][0] for a in socket.getaddrinfo(urlsplit(os.environ["TEST_ADMIN_DSN"]).hostname, None)}
        if host not in own | database and answers(host, 9):
            found.append(f"this computer (gateway {host})")
    return found


def objections(server, environ, token, identity, reachable, env_file):
    """Every reason not to trust this server and this process with a DROP statement."""
    found = []
    if server["version"] // 10000 != 17:
        found.append(f"PostgreSQL {server['version'] // 10000}, not 17")
    if not 0 <= server["age"] <= MAX_AGE:
        found.append(f"its data directory was created {server['age']:.0f} seconds ago")
    if not token or server["token"] != token:
        found.append("it was not started for this run")
    if not identity or server["identity"] != identity:
        found.append("it is not the server this run started")
    if server["databases"]:
        found.append(f"it already holds {server['databases']}")
    if server["roles"]:
        found.append(f"it already has the roles {server['roles']}")
    if reachable:
        found.append("this process can reach " + ", ".join(reachable))
    if env_file:
        found.append("there is a .env file here")
    found += [f"{name} is set" for name in sorted(environ) if name.startswith(REAL_SETTINGS)]
    return found


async def inspect(conn):
    return {
        "version": await conn.fetchval("SELECT current_setting('server_version_num')::int"),
        "identity": await conn.fetchval("SELECT system_identifier::text FROM pg_control_system()"),
        # The upper half of the system identifier is the moment initdb ran. It can't be set.
        "age": time.time() - await conn.fetchval(
            "SELECT (system_identifier >> 32) FROM pg_control_system()"),
        "token": await conn.fetchval("SELECT current_setting('crownle.test_run', true)"),
        "databases": await conn.fetchval(
            "SELECT string_agg(datname, ', ') FROM pg_database "
            "WHERE datname NOT IN ('postgres', 'template0', 'template1')"),
        "roles": await conn.fetchval(
            "SELECT string_agg(rolname, ', ') FROM pg_roles "
            "WHERE rolname <> 'postgres' AND rolname NOT LIKE 'pg\\_%'"),
    }


async def require_disposable(conn):
    found = objections(
        await inspect(conn), os.environ, os.environ.get("CROWNLE_TEST_RUN"),
        os.environ.get("CROWNLE_TEST_SERVER"), ways_out(), pathlib.Path(".env").exists())
    if found:
        raise NotDisposable("Refusing to touch this database server: " + "; ".join(found)
                            + ". Use testing/run.sh.")


@contextlib.asynccontextmanager
async def temporary(conn, kind, name):
    """A DATABASE or ROLE that is removed again only if this created it.

    If it exists already, CREATE fails and nothing is ever dropped.
    """
    await conn.execute(f"CREATE {kind} {name}")
    try:
        yield name
    finally:
        await conn.execute(f"DROP {kind} {name}")


class Databases:
    """Creates databases owned by one ordinary role, and removes exactly those.

        async with Databases() as dbs:
            dsn = await dbs.create()
    """

    async def __aenter__(self):
        self.admin_dsn = os.environ["TEST_ADMIN_DSN"]
        self.admin = await asyncpg.connect(self.admin_dsn)
        self.made, self.role = [], None
        try:
            await require_disposable(self.admin)
            # Random names, so there is never anything to drop beforehand.
            role = f"crownle_selftest_{secrets.token_hex(4)}"
            await self.admin.execute(f"CREATE ROLE {role} LOGIN PASSWORD 'selftest'")
            self.role = role
        except BaseException:
            await self.admin.close()
            raise
        return self

    async def create(self):
        name = f"{self.role}_{len(self.made)}"
        await self.admin.execute(f"CREATE DATABASE {name} OWNER {self.role}")
        self.made.append(name)
        return self.dsn(name)

    def dsn(self, name, admin=False):
        u = urlsplit(self.admin_dsn)
        login = f"{u.username}:{u.password}" if admin else f"{self.role}:selftest"
        return urlunsplit((u.scheme, f"{login}@{u.hostname}:{u.port or 5432}", f"/{name}", "", ""))

    async def __aexit__(self, *exc):
        # Only names recorded after their CREATE succeeded.
        try:
            for name in self.made:
                await self.admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
            await self.admin.execute(f"DROP ROLE {self.role}")
        finally:
            await self.admin.close()
