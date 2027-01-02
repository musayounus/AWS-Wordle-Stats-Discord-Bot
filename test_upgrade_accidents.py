"""Self-check: whatever goes wrong during an upgrade, results are never left behind in an old database.

Run: testing/run.sh -- python test_upgrade_accidents.py

With the same stand-ins as test_upgrade.py. testing/check_systemd.sh has the real ones.
"""
import asyncio
import os
import signal
import subprocess
import sys
import time

import asyncpg

from db import checks
from test_upgrade import NEW, OLD, CHECK, STAYS, WHOLE, Machine, settled


async def check_after_discord_nothing_goes_back(m):
    """The new database may hold results by then, which the old one doesn't have.

    Whatever becomes of the log. Each of these stored a result and then went wrong.
    """
    await settled(m)
    crash, folder = "raise RuntimeError('crash')", m.root / "logs"
    for then, log, wait, ends in (
        (crash, m.log, "75", "failed"), ("pass", m.log, "75", "inactive"),
        (f"open('{m.log}', 'w').close(); {crash}", m.log, "75", "failed"),          # rotated by copying and emptying
        (f"os.rename('{m.log}', '{m.log}.1'); {crash}", m.log, "75", "failed"),     # rotated by renaming
        (f"os.remove('{m.log}'); {crash}", m.log, "75", "failed"),
        (crash, "/dev/null", "75", "failed"),                   # nothing is ever written, or much too late
        (STAYS, "/dev/null", "20", "activating"),               # connected, and never healthy
        ("os.kill(os.getpid(), 9)", m.log, "75", "failed"),
    ):
        old, before = m.current(), m.in_use()["RDS_DBNAME"]
        status, out = m.upgrade("origin/main", then=then, stores=True, LOG=str(log), CROWNLE_WAIT=wait)
        assert status == 3 and "live but not healthy" in out and "Going back" not in out and "== done" not in out, (then, out)
        assert m.calls(clear=True) == WHOLE and m.unit(NEW) == ends, (then, m.unit(NEW))
        assert m.current() != old and await m.stored(m.in_use()["RDS_DBNAME"]), then
        # Repairing forward starts from there, and loses nothing either.
        assert before != m.in_use()["RDS_DBNAME"]
    status, out = m.upgrade("origin/main")
    assert status == 0 and await m.stored(m.in_use()["RDS_DBNAME"]), out


async def check_commands_to_systemd_that_go_wrong(m):
    """None of them may end with two versions, or with a success that isn't one."""
    old, database, before = await settled(m)
    for faults, status_, words, unit in (
        # It can't be stopped, with or without an error: it goes on, and nothing was copied.
        ((f"stop {NEW}=ignored",), 1, "could not be stopped: it is active", "active"),
        ((f"stop {NEW}=refused",), 1, "could not be stopped: it is active", "active"),
        ((f"start {CHECK}=refused",), 1, "It is running again", "active"),
        ((f"start {CHECK}=refused", f"stop {CHECK}=refused"), 1, "It is running again", "active"),
        # Nor can the old one be started again, with or without an error.
        ((f"start {CHECK}=refused", f"start {NEW}=ignored"), 4, "IT DID NOT COME UP", "inactive"),
        ((f"start {CHECK}=refused", f"start {NEW}=refused"), 4, "IT DID NOT COME UP", "inactive"),
        ((f"start {NEW}=ignored",), 3, "live but not healthy: crownle.service is inactive", "inactive"),
        ((f"start {NEW}=refused",), 3, "live but not healthy: crownle.service is inactive", "inactive"),
    ):
        m.faults(*faults)
        was = m.current()
        status, out = m.upgrade("origin/main")
        assert (status, m.unit(NEW)) == (status_, unit) and words in out and "== done" not in out, (faults, status, out)
        assert ("running again" in out) == (status == 1), faults
        assert (m.current() == was) == (status != 3), faults
        m.faults()
        if status != 1:
            m.systemctl("start", NEW)
            while m.unit(NEW) == "activating":
                time.sleep(0.1)
    assert await m.everything(database) == before
    # Nor does a failure leave the old database locked, just before the switch: the old bot needs it.
    (m.root / "bin/sync").write_text("#!/bin/bash\nexit 1\n")
    (m.root / "bin/sync").chmod(0o755)
    was = m.current()
    status, out = m.upgrade("origin/main", CROWNLE_WAIT="40")
    assert status == 1 and "running again" in out and m.current() == was and m.unit(NEW) == "active", out
    (m.root / "bin/sync").unlink()

    # The first time there are two services, which makes it easier to end up with both.
    (m.app / "current").unlink()
    m.systemctl("stop", NEW)
    m.uses(m.live, m.identity)
    for faults, status_, units, reboot in (
        ((f"stop {OLD}=ignored",), 1, ("active", "inactive"), [OLD]),
        ((f"disable {OLD}=refused",), 1, ("active", "inactive"), [OLD]),
        ((f"start {NEW}=refused",), 3, ("inactive", "inactive"), [NEW]),
    ):
        m.systemctl("start", OLD)
        m.systemctl("enable", OLD)
        m.systemctl("disable", NEW)
        m.faults(*faults)
        status, out = m.upgrade("origin/main", OLD_SERVICE=OLD)
        assert status == status_ and (m.unit(OLD), m.unit(NEW)) == units and m.after_a_reboot() == reboot, (faults, status, out)
    (m.app / "current").unlink()
    m.faults()
    status, out = m.upgrade("origin/main", OLD_SERVICE="wordel-bot.service")
    assert status == 1 and "wordel-bot.service is not installed" in out, out


async def check_the_old_one_started_again_meanwhile(m):
    """By another person or program, after the copy was made: then the copy may be out of date.

    The single-server bot, because it knows nothing of the lock that would stop a later one.
    """
    m.uses(m.live, m.identity)
    process = subprocess.Popen(["bash", "ops/upgrade.sh", "origin/main"], env=m.env(OLD_SERVICE=OLD),
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for line in process.stdout:
        if line.startswith("== check"):
            m.systemctl("start", OLD)
            break
    rest = process.stdout.read()
    assert process.wait(60) == 1 and f"{OLD} was started again" in rest and "== switch" not in rest, rest
    assert m.current() is None and (m.unit(OLD), m.unit(NEW)) == ("active", "inactive") and m.after_a_reboot() == [OLD]


async def plays(m, database, number):
    """A result that the version in use stores."""
    conn = await asyncpg.connect(m.dsn(database))
    await conn.execute("SELECT set_config('app.guild_id', '999', false)")
    await conn.execute("INSERT INTO scores (user_id, username, wordle_number, date, attempts) "
                       "VALUES (1, 'Sam', $1, '2026-09-01', 2)", number)
    await conn.close()


async def has(m, database, number):
    conn = await asyncpg.connect(m.dsn(database, admin=True))
    found = await conn.fetchval("SELECT COUNT(*) FROM scores WHERE wordle_number = $1", number)
    await conn.close()
    return found == 1


async def check_a_result_stored_while_upgrading_is_never_left_behind(m):
    """The old one is started, stores a result and is stopped again, all before anyone looks at it.

    Nobody would find it running. So the database itself has to show it, whenever it happened.
    """
    number = 1950
    for first in (True, False):
        if first:
            m.uses(m.live, m.identity)
        unit, options = (OLD, {"OLD_SERVICE": OLD}) if first else (NEW, {})
        # After the copy was made, for the first one: a result that is in time for it is no accident.
        for moment in ("== check", "== migrate", "== open", *(() if first else ("== migrate a copy", "== copy", "== mark"))):
            was, database, number = m.current(), m.live if first else m.in_use()["RDS_DBNAME"], number + 1
            process = subprocess.Popen(["bash", "ops/upgrade.sh", "origin/main"], env=m.env(**options),
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            for line in process.stdout:
                if line.strip() == moment or line.startswith("== check") and moment == "== check":
                    break
            m.systemctl("start", unit)
            await plays(m, database, number)
            m.systemctl("stop", unit)
            rest = process.stdout.read()
            status = process.wait(60)
            assert await has(m, database, number), moment
            if moment == "== check":                        # long after it was copied
                assert status == 1 and "has changed since it was copied" in rest and "== switch" not in rest, rest
            if status == 0:                                 # it was in time to be copied
                assert not first and await has(m, m.in_use()["RDS_DBNAME"], number), (moment, rest)
            else:
                assert status == 1 and "running again" in rest and m.current() == was and m.unit(unit) == "active", (moment, rest)
                assert not first or m.after_a_reboot() == [OLD], moment
        status, out = m.upgrade("origin/main", **options)
        assert status == 0, out
        for n in range(1951, number + 1):
            assert await has(m, m.in_use()["RDS_DBNAME"], n), "the next attempt takes all of them along"


async def check_the_old_one_started_during_the_switch_stores_nothing(m):
    """After the last look at it: there is always a last moment."""
    m.uses(m.live, m.identity)
    for unit, options in ((OLD, {"OLD_SERVICE": OLD}), (NEW, {})):
        database = m.live if unit == OLD else m.in_use()["RDS_DBNAME"]
        before, tried = await m.everything(database), m.root / f"tried {unit}"
        (m.root / "bin/mv").write_text(
            f"""#!/bin/bash
systemctl start {unit}
psql -X -d {database} -c "SET lock_timeout = '500ms'; INSERT INTO scores (guild_id, user_id, username, wordle_number, date, attempts) VALUES (999, 1, 'Sam', 1960, '2026-09-01', 2)" > '{tried}' 2>&1
exec /bin/mv "$@"
""")
        (m.root / "bin/mv").chmod(0o755)
        status, out = m.upgrade("origin/main", **options)
        assert status == 0 and "lock timeout" in tried.read_text(), (out, tried.read_text())
        assert await m.everything(database) == before
        # What runs now is the new version, not the old one that was quicker.
        assert m.unit(NEW) == "active" and m.unit(OLD) == "inactive" and m.in_use()["RDS_DBNAME"] != database
        conn = await asyncpg.connect(m.dsn("postgres", admin=True))
        connected = {r[0] for r in await conn.fetch("SELECT datname FROM pg_stat_activity WHERE usename = $1", m.role)}
        await conn.close()
        assert connected == {m.in_use()["RDS_DBNAME"]}, connected


async def check_being_killed_leaves_one_whole_version(m):
    old, database, before = await settled(m)
    for moment in ("== build", "== stop and back up", "== migrate a copy", "== compare", "== check", "== switch", "== start"):
        process = subprocess.Popen(["bash", "ops/upgrade.sh", "origin/main"], env=m.env(), start_new_session=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for line in process.stdout:
            if line.startswith(moment):
                break
        os.killpg(process.pid, signal.SIGKILL)              # like the computer losing power
        process.wait()
        process.stdout.close()
        time.sleep(0.5)
        now = m.current()
        assert (now / "bot.py").exists() and (now / "release.env").exists(), moment
        # What starts after the power is back is a version with the database that belongs to it.
        settings = m.in_use()
        conn = await asyncpg.connect(m.dsn(settings["RDS_DBNAME"]))
        await checks.guard(conn, settings["DATABASE_IDENTITY"])
        assert await checks.problems(conn) == [], moment
        await conn.close()
        assert now == old or moment in ("== switch", "== start"), moment
        assert await m.everything(database) == before, moment
        # Nobody restarts anything by itself here, so what runs is either that version or nothing.
        m.systemctl("start", NEW)
        while m.unit(NEW) == "activating":
            time.sleep(0.1)
        assert m.running(), moment
        old, database = now, settings["RDS_DBNAME"]
        before = await m.everything(database)
    status, out = m.upgrade("origin/main")
    assert status == 0, out


async def check_an_interrupted_upgrade_still_ends_with_one_version(m):
    """Ctrl+C, a closing terminal and `kill`, to the script alone or to everything it started."""
    old, database, before = await settled(m)
    everyone, script = os.killpg, os.kill
    for sign, moment, whom, watching in (
        *[(signal.SIGINT, "== migrate a copy", everyone, True)] * 4,        # once the worst moment: bash died here
        (signal.SIGTERM, "== stop and back up", everyone, True), (signal.SIGTERM, "== stop and back up", script, True),
        (signal.SIGHUP, "== copy", everyone, True), (signal.SIGINT, "== start", everyone, True),
        # The terminal is really gone, so what the script says can't be written any more.
        (signal.SIGHUP, "== migrate a copy", everyone, False),
    ):
        old, settings = m.current(), m.in_use()
        process = subprocess.Popen(["bash", "ops/upgrade.sh", "origin/main"], env=m.env(), start_new_session=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                   preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        for line in process.stdout:
            if line.startswith(moment):
                break
        if not watching:
            process.stdout.close()
        whom(process.pid, sign)
        rest = process.stdout.read() if watching else ""
        status, calls = process.wait(60), m.calls(clear=True)
        assert m.running() and calls[-1] == f"start {NEW}", (sign, moment, status, calls, rest)
        if watching:
            assert status == 0 and "== done" in rest and m.current() != old, (sign, moment, status, rest)
        else:
            assert status == 1 and m.current() == old and m.in_use() == settings, (sign, status)
    assert await m.everything(database) == before
    # While it is still building, it just stops. The bot never noticed.
    old = m.current()
    process = subprocess.Popen(["bash", "ops/upgrade.sh", "origin/main"], env=m.env(), start_new_session=True,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    process.stdout.readline()
    os.killpg(process.pid, signal.SIGTERM)
    process.communicate()
    assert process.returncode and m.calls() == [] and m.running() and m.current() == old


async def main(*only):
    for name, check in list(globals().items()):
        if name.startswith("check_") and (not only or name in only):
            async with Machine() as m:
                await check(m)
            print("ok ", name, flush=True)


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
