"""Self-check: a result is never stored in the old database without being taken along.

Run: testing/run.sh -- python test_upgrade_switch.py

The old version is started, or somebody writes, at the worst moments of an upgrade. With the
same stand-ins as test_upgrade.py. No write here has a time limit: each waits as long as it has to.
"""
import asyncio
import subprocess
import sys

import asyncpg

from db import recovery
from test_recovery import quiet, refusal
from test_upgrade import NEW, OLD, SUDO, Machine

CLOSED = "stores nothing any more"
# A stand-in for mv, which the script also uses for its record.
AT_THE_SWITCH = """#!/bin/bash
[[ "${@: -1}" == */current ]] || exec /bin/mv "$@"
"""
# Takes the place of `python -m db.recovery close`. While it has the database locked, the old
# version is started and somebody stores a result, which then waits for the lock. Then this happens:
DRIVER = """
import asyncio, os, pathlib, signal, subprocess, sys
sys.path.insert(0, os.getcwd())
from db import backup, recovery
live, unit, what, folder = os.environ["RDS_DBNAME"], UNIT, WHAT, pathlib.Path(os.environ["STATE"])
say = recovery.step

def step(name):
    say(name)
    if name == "close":
        subprocess.run(["systemctl", "start", unit], check=True)
        writer = subprocess.Popen(["psql", "-X", "-d", live, "-c", SQL], stdout=open(folder / "said", "w"),
                                  stderr=subprocess.STDOUT, start_new_session=True)
        ask = ("SELECT COUNT(*) FROM pg_stat_activity WHERE datname = '%s' AND wait_event_type = 'Lock' "
               "AND application_name = 'psql'" % live)
        while backup.run("psql", "-XAtd", "template1", "-c", ask).strip() != "1":
            pass
        if what == "the writer dies":
            writer.kill()
        if what == "the second stop fails":
            (folder / "faults").write_text("stop %s=refused" % unit)
    if (name, what) in (("before the commit", "killed before it is closed"), ("closed", "killed after it is closed")):
        os.kill(os.getpid(), signal.SIGKILL)

recovery.step = step
asyncio.run(recovery.main(*sys.argv[1:]))
"""
DRIVEN = """#!/bin/bash
while [ $# -gt 0 ]; do case $1 in -n) shift;; -u) shift 2;; *) break;; esac; done
case "$*" in *"-m db.recovery close "*) exec "${@:1:$#-4}" "$STATE/driver.py" "${@: -2}" ;; esac
exec "$@"
"""


def old_one(m, first):
    """(its service, what the script has to be told, its database)"""
    return (OLD, {"OLD_SERVICE": OLD}, m.live) if first else (NEW, {}, m.in_use()["RDS_DBNAME"])


async def plays(m, database, number):
    """A result that the version in use stores."""
    conn = await asyncpg.connect(m.dsn(database))
    try:
        await conn.execute("SELECT set_config('app.guild_id', '999', false)")
        await conn.execute("INSERT INTO scores (user_id, username, wordle_number, date, attempts) "
                           "VALUES (1, 'Sam', $1, '2026-09-01', 2)", number)
    finally:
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


async def check_a_write_that_waits_during_the_switch(m):
    """It was sent in time, and nobody answers it until the old database is given up, or isn't."""
    (m.root / "bin/sudo").write_text(DRIVEN)
    m.uses(m.live, m.identity)
    number = 1970
    for first in (True, False):
        for what, status in (("killed before it is closed", 1), ("killed after it is closed", 1), ("the second stop fails", 3),
                             ("the writer dies", 0), ("", 0)):
            if first and m.current():
                m.forget()                                  # as if it were the first upgrade again
                m.systemctl("enable", OLD)
                m.systemctl("disable", NEW)
                with quiet():
                    await recovery.reopen(m.live, m.identity)
            unit, options, database = old_one(m, first)
            number += 1
            before = await m.everything(database)
            sql = ("INSERT INTO scores (guild_id, user_id, username, wordle_number, date, attempts) "
                   f"VALUES (999, 1, 'Sam', {number}, '2026-09-01', 2)")
            (m.state / "driver.py").write_text(
                f"UNIT, WHAT, SQL = {unit!r}, {what!r}, {sql!r}\n" + DRIVER)
            got, out = m.upgrade("origin/main", **options)
            m.faults()
            while await m.admin.fetchval("SELECT COUNT(*) FROM pg_stat_activity WHERE datname = $1 "
                                         "AND application_name = 'psql'", database):
                await asyncio.sleep(0.05)
            case, said = (first, what), (m.state / "said").read_text()
            assert got == status, (case, out)
            if status == 1:
                # It is open, in use, and has every result that was accepted.
                assert "running again" in out and m.unit(unit) == "active" and "== switch" not in out, (case, out)
                assert await has(m, database, number) == (what == "killed before it is closed"), case
                assert ("INSERT 0 1" in said) == (what == "killed before it is closed"), (case, said)
                await plays(m, database, number + 100)
            else:
                assert await m.everything(database) == before, case
                assert CLOSED in said or what == "the writer dies", (case, said)
                assert m.in_use()["RDS_DBNAME"] != database and CLOSED in await refusal(plays(m, database, number)), case
                # Once it can't be stopped, the new one isn't started next to it. Nothing goes back either.
                assert m.unit(NEW) == ("active" if status == 0 else "inactive") or (status, first) == (3, False), case
                assert "Going back" not in out and ("could not be stopped" in out) == (status == 3), (case, out)
            m.systemctl("stop", OLD)
            m.systemctl("stop", NEW)
    status, out = m.upgrade("origin/main")
    assert status == 0, out


async def check_a_switch_that_fails_changes_nothing(m):
    """Then the old version is still the one in use, so it gets its database back."""
    m.uses(m.live, m.identity)
    for first in (True, False):
        unit, options, database = old_one(m, first)
        was = m.current()
        (m.root / "bin/mv").write_text(AT_THE_SWITCH + "exit 1\n")
        (m.root / "bin/mv").chmod(0o755)
        status, out = m.upgrade("origin/main", **options)
        assert status == 1 and "== switch" in out and "running again" in out, out
        assert m.current() == was and m.unit(unit) == "active" and m.after_a_reboot() == [unit]
        await plays(m, database, 1985 + first)
        (m.root / "bin/mv").unlink()
        status, out = m.upgrade("origin/main", **options)
        assert status == 0 and await has(m, m.in_use()["RDS_DBNAME"], 1985 + first), out


async def check_after_the_switch_the_link_decides_nothing(m):
    """The new version can't be started, and by then somebody has changed `current`."""
    m.uses(m.live, m.identity)
    for first in (True, False):
        unit, options, database = old_one(m, first)
        was = m.current()
        # It is there, and then it is as it was before.
        (m.root / "bin/mv").write_text(AT_THE_SWITCH + f"/bin/mv \"$@\" && rm '{m.app}/current'\n"
                                       + (f"ln -s '{was}' '{m.app}/current'\n" if was else ""))
        (m.root / "bin/mv").chmod(0o755)
        m.faults(f"start {NEW}=refused")
        status, out = m.upgrade("origin/main", **options)
        m.faults()
        (m.root / "bin/mv").unlink()
        assert status == 3 and "Going back" not in out and m.unit(unit) == "inactive", out
        assert CLOSED in await refusal(plays(m, database, 1982))
        (m.app / "current").unlink(missing_ok=True)
        (m.app / "current").symlink_to(max((m.app / "releases").iterdir()))


async def check_a_lost_link_is_not_a_first_upgrade(m):
    """What was in use before the first upgrade is long out of date, and has to stay closed."""
    m.uses(m.live, m.identity)
    assert m.upgrade("origin/main")[0] == 1, "nobody said that it is the first one"
    status, out = m.upgrade("origin/main", OLD_SERVICE=OLD)
    assert status == 0, out
    now = m.current()
    m.calls(clear=True)
    for what in ("lost", "a folder"):
        (m.app / "current").unlink()
        if what == "a folder":
            (m.app / "current").mkdir()
        for command in ("origin/main", "--reopen"):
            for options in ({}, {"OLD_SERVICE": OLD}):
                status, out = m.upgrade(command, **options)
                assert status == 1 and "doesn't say which version is in use" in out, (what, command, options, out)
        assert m.calls() == [] and m.unit(NEW) == "active"
        assert CLOSED in await refusal(plays(m, m.live, 1981)), what
        if what == "a folder":
            (m.app / "current").rmdir()
        (m.app / "current").symlink_to(now)
    assert m.upgrade("origin/main")[0] == 0


async def check_a_link_that_was_put_back_is_noticed(m):
    """The newest results are in B, and `current` names A again. Nothing may be opened or copied from A."""
    m.uses(m.live, m.identity)
    assert m.upgrade("origin/main", OLD_SERVICE=OLD)[0] == 0
    a, a_database = m.current(), m.in_use()["RDS_DBNAME"]
    assert m.upgrade("origin/main")[0] == 0
    b, b_database, link, record = m.current(), m.in_use()["RDS_DBNAME"], m.app / "current", m.app / "in-use"
    await plays(m, b_database, 1978)
    said, before = record.read_text(), (await m.everything(a_database), await m.everything(b_database))
    m.calls(clear=True)

    async def refused(why, *options):
        for command in ("origin/main", "--reopen"):
            for more in options or ({},):
                status, out = m.upgrade(command, **more)
                assert status == 1 and (why in out or command == "--reopen" and "nothing to open" in out), (why, command, out)
        assert m.calls() == [] and m.unit(NEW) == "active", "the bot never noticed"
        assert CLOSED in await refusal(plays(m, a_database, 1979))
        assert (await m.everything(a_database), await m.everything(b_database)) == before

    link.unlink()
    link.symlink_to(a)
    await refused("in-use says")
    record.unlink()                                         # without a record nothing is certain
    await refused("in-use says")
    record.write_text(f"release={a}\nnext=\n")              # both are wrong: then the database tells
    await refused("another database has taken its place")
    # The link is lost, and the service was enabled once but isn't now.
    record.write_text(said)
    link.unlink()
    m.systemctl("disable", NEW)
    m.calls(clear=True)
    await refused("doesn't say which version is in use", {}, {"OLD_SERVICE": OLD})
    link.symlink_to(b)
    status, out = m.upgrade("origin/main")
    assert status == 0 and await has(m, m.in_use()["RDS_DBNAME"], 1978), out
    # Cut off after the switch, before that was recorded: the link is right, and nothing is opened.
    record.write_text(f"release={b}\nnext={m.current()}\n")
    assert "nothing to open" in m.upgrade("--reopen")[1]
    status, out = m.upgrade("origin/main")
    assert status == 0 and await has(m, m.in_use()["RDS_DBNAME"], 1978), out


async def check_repairing_a_first_upgrade_that_ended_after_the_switch(m):
    """The repair is an ordinary upgrade. It must not leave a bot that is gone after a reboot."""
    for fault in (f"stop {OLD}=refused", f"enable {NEW}=refused"):
        if m.current():
            m.forget()
            m.systemctl("stop", NEW)
            m.systemctl("disable", NEW)
            await recovery.reopen(m.live, m.identity)
        m.uses(m.live, m.identity)
        m.systemctl("start", OLD)
        m.systemctl("enable", OLD)
        m.faults()
        (m.root / "bin/mv").write_text(AT_THE_SWITCH + f"echo '{fault}' > {m.state}/faults\nexec /bin/mv \"$@\"\n")
        (m.root / "bin/mv").chmod(0o755)
        status, out = m.upgrade("origin/main", OLD_SERVICE=OLD)
        assert status == 3 and m.current() and CLOSED in await refusal(plays(m, m.live, 1980)), (fault, out)
        m.faults()
        (m.root / "bin/mv").unlink()
        status, out = m.upgrade("origin/main")
        assert status == 0 and m.after_a_reboot() == [NEW], (fault, out)


async def check_opening_it_by_hand_waits_for_no_upgrade(m):
    m.uses(m.live, m.identity)
    process = subprocess.Popen(["bash", "ops/upgrade.sh", "origin/main"], env=m.env(OLD_SERVICE=OLD),
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for line in process.stdout:
        if line.startswith("== check"):
            break
    status, out = m.upgrade("--reopen", OLD_SERVICE=OLD)
    assert status == 1 and "another upgrade is running" in out, out
    process.stdout.read()
    assert process.wait(60) == 0
    # Afterwards there is nothing to open, and the one that was given up stays closed.
    status, out = m.upgrade("--reopen")
    assert status == 1 and "nothing to open" in out, out
    assert CLOSED in await refusal(plays(m, m.live, 1975)) and m.unit(NEW) == "active"


async def check_a_power_cut_between_closing_and_switching(m):
    """The one moment at which no version can store anything. It is loud, and one command ends it."""
    m.uses(m.live, m.identity)
    for first in (True, False):
        unit, options, database = old_one(m, first)
        identity = m.identity if first else m.in_use()["DATABASE_IDENTITY"]
        was, before = m.current(), await m.everything(database)
        (m.root / "bin/mv").write_text(AT_THE_SWITCH + "kill -9 0\n")          # everything the script started, and itself
        (m.root / "bin/mv").chmod(0o755)
        process = subprocess.run(["bash", "ops/upgrade.sh", "origin/main"], env=m.env(**options), start_new_session=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        assert process.returncode == -9 and "== switch" in process.stdout and m.current() == was, process.stdout
        assert CLOSED in await refusal(plays(m, database, 1990))
        if not first:
            m.systemctl("start", NEW)
            while m.unit(NEW) == "activating":
                await asyncio.sleep(0.1)
            assert m.unit(NEW) == "failed" and "crownle_closed" in m.log.read_text(), "it says what is wrong"
        status, out = m.upgrade("--reopen", **options)
        assert status == 0 and f"{database} is open" in out, out
        assert await m.everything(database) == before
        await plays(m, database, 1990 + first)
        (m.root / "bin/mv").unlink()
        # The same when the script itself goes back, and can't open it again.
        (m.root / "bin/sudo").write_text("""#!/bin/bash
case "$*" in
    *"db.recovery close "*) touch "$STATE/closing"; """ + f"bash {m.root}/bin/real-sudo" + """ "$@"; exit 1 ;;
    *"db.recovery reopen") [ ! -e "$STATE/closing" ] || exit 1 ;;
esac
""" + f'exec bash {m.root}/bin/real-sudo "$@"\n')
        (m.root / "bin/real-sudo").write_text(SUDO)
        status, out = m.upgrade("origin/main", CROWNLE_WAIT="10", **options)
        assert status == 4 and "NO BOT IS RUNNING" in out and m.unit(unit) in ("inactive", "failed") and "running again" not in out and m.current() == was, out
        # And if it is closed from the time before, and can't be opened at the start of the next attempt.
        status, out = m.upgrade("origin/main", CROWNLE_WAIT="10", **options)
        assert status == 4 and "NO BOT IS RUNNING" in out and m.unit(unit) in ("inactive", "failed") and "== migrate" not in out, out
        (m.root / "bin/sudo").write_text(SUDO)
        (m.state / "closing").unlink()
        with quiet():
            await recovery.reopen(database, identity)
        status, out = m.upgrade("origin/main", **options)
        assert status == 0 and await has(m, m.in_use()["RDS_DBNAME"], 1990 + first), out
    # Whoever doesn't look, and just runs the upgrade again, gets there too.
    (m.root / "bin/mv").write_text(AT_THE_SWITCH + "kill -9 0\n")
    (m.root / "bin/mv").chmod(0o755)
    subprocess.run(["bash", "ops/upgrade.sh", "origin/main"], env=m.env(), start_new_session=True, capture_output=True)
    assert CLOSED in await refusal(plays(m, m.in_use()["RDS_DBNAME"], 1992))
    (m.root / "bin/mv").unlink()
    status, out = m.upgrade("origin/main")
    assert status == 0, out


async def main(*only):
    for name, check in list(globals().items()):
        if name.startswith("check_") and (not only or name in only):
            async with Machine() as m:
                await check(m)
            print("ok ", name, flush=True)


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
