"""Self-check: an upgrade either ends with the new version running, or with the old one untouched.

Run: testing/run.sh -- python test_upgrade.py

Runs ops/upgrade.sh itself, with real Git, real databases and the real bot up to the point
where it would connect to Discord. Only `sudo`, `systemctl` and the length of a second are
stand-ins.
"""
import asyncio
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time

import asyncpg

from db import checks
from test_migrations import HOME
from test_recovery import Place
from test_startup import RUN

OLD, NEW, CHECK = "wordle-bot.service", "crownle.service", "crownle-check.service"
# What an upgrade asks of systemd, in this order, and what it does after a failure.
WHOLE = [f"stop {NEW}", f"start {CHECK}", f"enable {NEW}", f"stop {NEW}", f"start {NEW}"]
BACK = [f"stop {CHECK}", f"start {NEW}"]

SUDO = """#!/bin/bash
# What sudo would run, without changing the user.
while [ $# -gt 0 ]; do case $1 in -n) shift;; -u) shift 2;; *) break;; esac; done
exec "$@"
"""

# Does what systemd was seen to do with units like ours (a log of that is in the Phase 1 reports):
# "activating" until the bot reports that it works, "failed" or "inactive" when it has ended.
# A line "stop x.service=ignored" or "=refused" in the file `faults` makes that command go wrong.
SYSTEMCTL = f"""#!{sys.executable} -S
import os, pathlib, signal, socket, subprocess, sys, time
STATE, ROOT = (pathlib.Path(os.environ[n]) for n in ("STATE", "CROWNLE_ROOT"))
OLD, SERVICE, CHECK = "{OLD}", "crownle.service", "crownle-check.service"
verb, *rest = [a for a in sys.argv[1:] if a not in ("-q", "--no-block", "--value")]
unit = rest[-1]
state = lambda u: (STATE / u).read_text() if (STATE / u).exists() else "inactive"

def becomes(new):
    (STATE / (unit + "~")).write_text(new)
    (STATE / (unit + "~")).rename(STATE / unit)         # whole, for whoever reads it meanwhile
    if state(OLD) in ("active", "activating") and state(SERVICE) in ("active", "activating"):
        (STATE / "two at once").touch()

def bot(folder, *args, **more):
    env = dict(os.environ, **more)
    for file in (STATE / "bot.env", ROOT / folder / "release.env"):
        for line in file.read_text().splitlines():
            name, _, value = line.partition("=")
            env[name] = value
    # The release's own code, not the one these tests were started from.
    env["PYTHONPATH"] = str((ROOT / folder).resolve()) + ":{os.path.abspath("testing/site")}"
    with open(os.environ["LOG"], "a") as log:
        return subprocess.Popen([ROOT / folder / "venv/bin/python", STATE / "run.py", *args], cwd=ROOT / folder,
                                env=env, stdout=log, stderr=log, start_new_session=True,
                                preexec_fn=lambda: signal.pthread_sigmask(signal.SIG_UNBLOCK, [signal.SIGTERM]))

def end(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()

if verb == "is-enabled":
    print("enabled" if (STATE / (unit + " enabled")).exists() else "disabled")
    sys.exit()
if verb == "show":
    known = unit in (OLD, SERVICE, CHECK)
    print(state(unit) if "ActiveState" in rest else "loaded" if known else "not-found")
    sys.exit()
if verb == "supervise":
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
        address = STATE / "notify"
        address.unlink(missing_ok=True)
        s.bind(str(address))
        s.settimeout(0.1)
        process = bot("current", NOTIFY_SOCKET=str(address))
        signal.signal(signal.SIGTERM, lambda *_: (end(process), becomes("inactive"), os._exit(0)))
        signal.pthread_sigmask(signal.SIG_UNBLOCK, [signal.SIGTERM])        # blocked since before it was started
        while process.poll() is None:
            try:
                if s.recv(100) == b"READY=1":
                    becomes("active")
            except TimeoutError:
                pass
        becomes("failed" if process.returncode else "inactive")
    sys.exit()

with open(STATE / "calls", "a") as calls:
    print(verb, unit, file=calls)
faults = (STATE / "faults").read_text() if (STATE / "faults").exists() else ""
if verb + " " + unit + "=ignored" in faults.splitlines():
    sys.exit()
if verb + " " + unit + "=refused" in faults.splitlines():
    sys.exit(1)
if verb in ("enable", "disable"):
    (STATE / (unit + " enabled")).touch() if verb == "enable" else (STATE / (unit + " enabled")).unlink(missing_ok=True)
elif verb == "start" and unit == CHECK:
    process = bot("next", "--check")
    try:
        status = process.wait(float(os.environ.get("CHECK_LIMIT", 60)))
    except subprocess.TimeoutExpired:
        end(process)
        status = -1
    becomes("failed" if status else "inactive")
    sys.exit(bool(status))
elif verb == "start" and unit == OLD:
    becomes("active")
elif verb == "start" and state(unit) not in ("active", "activating"):
    becomes("activating")
    signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGTERM])      # a stop may come before it can handle one
    process = subprocess.Popen([sys.executable, "-S", __file__, "supervise", unit], start_new_session=True,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (STATE / "supervisor").write_text(str(process.pid))
elif verb == "stop":
    if unit == SERVICE and state(unit) in ("active", "activating"):
        os.kill(int((STATE / "supervisor").read_text()), signal.SIGTERM)
        while state(unit) in ("active", "activating"):
            time.sleep(0.05)
    elif unit != SERVICE:
        becomes("inactive")
"""

# A release's Python without installing anything, for the runs that are not about that.
QUICK = f"""#!/bin/bash
[ "$1 $2" = "-m venv" ] || exit 9
mkdir -p "$3/bin"
printf '#!/bin/bash\\n[ "$1 $2" = "-m pip" ] && exit 0\\nexec {sys.executable} "$@"\\n' > "$3/bin/python"
chmod +x "$3/bin/python"
"""

# What the bot does once it is connected. A sound one reports to systemd and goes on.
STAYS = "__import__('time').sleep(900)"
SOUND = f"__import__('__main__').ready(); {STAYS}"
# One that stores a result first, in the database it was given.
STORES = """
import asyncio, asyncpg, os, threading
async def store():
    conn = await asyncpg.connect(os.environ["DATABASE_URL"], database=os.environ["RDS_DBNAME"])
    await conn.execute("SELECT set_config('app.guild_id', '999', false)")
    await conn.execute("INSERT INTO scores (user_id, username, wordle_number, date, attempts) "
                       "VALUES (1, 'Sam', 1900, '2026-09-01', 2) ON CONFLICT DO NOTHING")
    await conn.close()
thread = threading.Thread(target=lambda: asyncio.run(store()))
thread.start()
thread.join()
"""


class Machine(Place):
    """Place, plus what ops/upgrade.sh expects to find on the server."""

    async def __aenter__(self):
        await super().__aenter__()
        self.ended = None
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.state, self.log = self.root / "state", self.root / "bot.log"
        for folder in ("state", "bin", "app/releases", "backups"):
            (self.root / folder).mkdir(parents=True)
        # A log says nothing about whether it worked, so this one lies.
        self.log.write_text("Startup checks passed\nHeartbeat\n")
        for name, text in (("sudo", SUDO), ("systemctl", SYSTEMCTL), ("quick-python", QUICK),
                           ("sleep", "#!/bin/bash\nexec /bin/sleep 0.2\n")):
            (self.root / "bin" / name).write_text(text)
            (self.root / "bin" / name).chmod(0o755)
        (self.state / "run.py").write_text(RUN)
        (self.state / "store.py").write_text(STORES)
        self.git = self.root / "origin"
        shutil.copytree(".", self.git, ignore=shutil.ignore_patterns("__pycache__", "testing"))
        self.sh("git init -q -b main . && git add -A && git commit -q -m one", self.git)
        self.sh(f"git clone -q {self.git} app/repo", self.root)
        self.app = self.root / "app"
        (self.state / OLD).write_text("active")
        (self.state / f"{OLD} enabled").touch()
        return self

    async def __aexit__(self, *exc):
        if exc == (None, None, None):
            assert not (self.state / "two at once").exists(), "two versions were active at the same time"
        self.faults()
        self.systemctl("stop", NEW)
        shutil.rmtree(self.root)
        await super().__aexit__(*exc)

    def sh(self, command, cwd):
        env = {**os.environ, **{f"GIT_{w}_{k}": v for w in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@t"))}}
        return subprocess.run(["bash", "-c", command], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout

    def commit(self, file, text):
        """A new version, in which `file` has other contents. Returns its hash."""
        (self.git / file).write_text(text, encoding="utf-8")
        self.sh(f"git add -A && git commit -q -m '{file}'", self.git)
        return self.sh("git rev-parse HEAD", self.git).strip()

    def undo_commit(self):
        self.sh("git reset -q --hard HEAD~1", self.git)

    def uses(self, name, identity):
        """The database that is in use before the first upgrade."""
        (self.app / "release.env").write_text(f"RDS_DBNAME={name}\nDATABASE_IDENTITY={identity}\n")

    def env(self, then=SOUND, python="quick-python", stores=False, **more):
        host = f"postgres://{self.role}:selftest@{os.environ['PGHOST']}:5432/x"
        if stores:
            then = f"exec(open('{self.state}/store.py').read(), dict()); {then}"
        (self.state / "bot.env").write_text(
            f"DISCORD_BOT_TOKEN=synthetic\nDATABASE_URL={host}\nTHEN={then}\nHOME={self.root}\n")
        return {**os.environ, "PATH": f"{self.root}/bin:{os.environ['PATH']}", "STATE": str(self.state),
                "CROWNLE_ROOT": str(self.app), "CROWNLE_BACKUPS": str(self.root / "backups"),
                "LOG": str(self.log), "CROWNLE_WAIT": "75", "PYTHON": python,
                "PIP_NO_INDEX": "1", "PIP_FIND_LINKS": "/wheels", **more}

    def upgrade(self, *args, **options):
        """(exit status, output)"""
        while int(time.time()) == self.ended:               # a release's folder is named by the second
            time.sleep(0.05)
        done = subprocess.run(["bash", "ops/upgrade.sh", *map(str, args)], env=self.env(**options),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=200)
        self.ended = int(time.time())
        return done.returncode, done.stdout

    def calls(self, clear=False):
        file = self.state / "calls"
        found = file.read_text().splitlines() if file.exists() else []
        if clear:
            file.write_text("")
        return [c for c in found if not c.startswith("reset-failed")]

    def systemctl(self, *args):
        subprocess.run([self.root / "bin/systemctl", *args], check=True, env=self.env())

    def faults(self, *lines):
        (self.state / "faults").write_text("\n".join(lines))

    def unit(self, name):
        return (self.state / name).read_text() if (self.state / name).exists() else "inactive"

    def after_a_reboot(self):
        """The units that would start by themselves."""
        return [u for u in (OLD, NEW) if (self.state / f"{u} enabled").exists()]

    async def stored(self, name):
        """Is the result there that a version stored after it had connected?"""
        conn = await asyncpg.connect(self.dsn(name, admin=True))
        found = await conn.fetchval("SELECT COUNT(*) FROM scores WHERE wordle_number = 1900")
        await conn.close()
        return bool(found)

    def current(self):
        link = self.app / "current"
        return pathlib.Path(os.readlink(link)) if link.is_symlink() else None

    def forget(self):
        """As if there had never been an upgrade."""
        for name in ("current", "in-use"):
            (self.app / name).unlink(missing_ok=True)
        self.systemctl("disable", NEW)

    def in_use(self):
        return dict(line.split("=", 1) for line in (self.current() / "release.env").read_text().splitlines())

    def running(self):
        return "active" in (self.unit(OLD), self.unit(NEW))

    def files(self, folder):
        return {str(f.relative_to(folder)): f.read_bytes() for f in folder.rglob("*")
                if f.is_file() and "__pycache__" not in f.parts}


async def check_the_first_and_the_next_upgrade(m):
    """From the single-server bot and its database, with everything really installed."""
    from test_migrations import contents, legacy
    conn = await legacy(m)
    source, identity = m.made[-1], await conn.fetchval(checks.IDENTITY)
    rows = await contents(conn)
    await conn.close()
    before = await m.everything(source)
    m.uses(source, identity)
    # It changes the data, so the first attempt only says what it would do.
    status, out = m.upgrade("origin/main", HOME, OLD_SERVICE=OLD)
    assert status == 1 and "not approved" in out and "Sam" not in out, out
    assert m.calls(clear=True) == [f"stop {OLD}", f"stop {CHECK}", f"enable {OLD}", f"start {OLD}"]
    assert m.unit(OLD) == "active" and m.current() is None and m.after_a_reboot() == [OLD]
    assert await m.everything(source) == before
    approval = re.search(r"approve it with ([0-9a-f]{64})", out)[1]
    assert len(list((m.root / "backups").glob("*.changes"))) == 1
    shutil.rmtree(m.root / "backups")
    (m.root / "backups").mkdir()
    # What whoever starts it has in their own settings says nothing about the database.
    status, out = m.upgrade("origin/main", HOME, approval, python=sys.executable, OLD_SERVICE=OLD, CROWNLE_REVISION="mine")
    assert status == 0 and "== done" in out, out
    assert m.calls(clear=True) == [
        f"stop {OLD}", f"start {CHECK}", f"disable {OLD}", f"enable {NEW}", f"stop {OLD}", f"start {NEW}"]
    assert (m.unit(OLD), m.unit(NEW)) == ("inactive", "active") and m.after_a_reboot() == [NEW]
    assert await m.everything(source) == before, "every row is still there"
    # But nothing is added to it, also if somebody starts the old bot by hand.
    conn = await asyncpg.connect(m.dsn(source))
    try:
        await conn.execute("INSERT INTO scores (user_id, username, wordle_number, date, attempts) "
                           "VALUES (1, 'Sam', 1801, '2026-05-25', 4)")
        raise AssertionError("the old database still takes results")
    except asyncpg.RaiseError as e:
        assert "replaced this database" in str(e)
    await conn.close()
    first, settings = m.current(), m.in_use()
    conn = await asyncpg.connect(m.dsn(settings["RDS_DBNAME"]))
    await checks.guard(conn, settings["DATABASE_IDENTITY"])
    assert await contents(conn, HOME) == rows and await checks.problems(conn) == []
    await conn.close()
    assert (first / "venv/bin/python").exists() and (first / "venv/lib").is_dir(), "packages of its own"
    version = subprocess.run([first / "venv/bin/python", "-c", "import discord, sys; print(discord.__file__)"],
                             capture_output=True, text=True, env={"PATH": os.environ["PATH"]}).stdout
    assert str(first) in version, version
    def newest():
        return json.loads(max((m.root / "backups").glob("*.json")).read_text())

    one = settings["CROWNLE_REVISION"]
    manifest = newest()
    assert manifest["identity"] == identity and manifest["migrations"] == [], "the single-server database"
    assert (manifest["revision"], manifest["tool_revision"]) == (None, one), "nobody said which version had stored it"

    # From then on the nightly backup follows the bot, through the same file.
    nightly = subprocess.run([sys.executable, "-m", "db.backup", str(m.root / "backups")],
                             env={**os.environ, **settings}, capture_output=True, text=True)
    assert nightly.returncode == 0 and "Backup complete" in nightly.stdout, nightly
    manifest = newest()
    assert manifest["identity"] == settings["DATABASE_IDENTITY"]
    assert manifest["revision"] == manifest["tool_revision"] == one
    wrong = subprocess.run([sys.executable, "-m", "db.backup", str(m.root / "backups")], capture_output=True, text=True,
                           env={**os.environ, **settings, "RDS_DBNAME": source})
    assert wrong.returncode and "but this database is" in wrong.stderr, "not the one the bot left behind"

    kept, sha = m.files(first), m.commit("utils/new_thing.py", "NEW = 1\n")
    status, out = m.upgrade(sha)
    assert status == 0, out
    assert m.calls(clear=True) == WHOLE
    assert m.current() != first and (m.current() / "utils/new_thing.py").exists() and m.files(first) == kept
    assert m.in_use()["CROWNLE_REVISION"] == sha and m.in_use()["RDS_DBNAME"] != settings["RDS_DBNAME"]
    manifest = newest()
    assert manifest["identity"] == settings["DATABASE_IDENTITY"]
    assert (manifest["revision"], manifest["tool_revision"]) == (one, sha), "the old version's data, saved by the new one"
    # The single-server bot has had its day. Naming it again would bring it back after a failure.
    now = m.current()
    status, out = m.upgrade("origin/main", OLD_SERVICE=OLD)
    assert status == 1 and "must never run again" in out and m.calls() == [] and m.current() == now, out


async def settled(m):
    """One version in use, as after a first upgrade."""
    m.uses(m.live, m.identity)
    status, out = m.upgrade("origin/main", OLD_SERVICE=OLD)
    assert status == 0, out
    m.calls(clear=True)
    database = m.in_use()["RDS_DBNAME"]
    return m.current(), database, await m.everything(database)


async def check_a_version_that_cannot_be_built_never_stops_the_bot(m):
    old, _, _ = await settled(m)
    kept, releases = m.files(old), sorted((m.app / "releases").iterdir())
    real = (m.git / "requirements.txt").read_text()
    for file, text, options, why in (
        ("requirements.txt", re.sub("sha256:[0-9a-f]{64}", "sha256:" + "0" * 64, real), {"python": sys.executable}, "HASH"),
        ("requirements.txt", "asyncpg==0.32.0\n", {"python": sys.executable}, "hashes are required"),
        ("bot.py", "def broken(:\n", {}, "SyntaxError"),
    ):
        sha = m.commit(file, text)
        status, out = m.upgrade(sha, **options)
        assert status == 1 and why.lower() in out.lower() and "Nothing has changed" in out, out
        assert m.calls() == [] and m.running() and m.current() == old and m.files(old) == kept
        assert sorted((m.app / "releases").iterdir()) == releases, "no half a version is left"
        m.undo_commit()
    status, out = m.upgrade("origin/nowhere")
    assert status == 1 and m.calls() == [], out
    # A folder with the new one's name is somebody's, perhaps the version in use. It isn't cleaned up.
    (m.root / "bin/date").write_text(f"#!/bin/bash\necho {old.name.rsplit('-', 1)[0]}\n")
    (m.root / "bin/date").chmod(0o755)
    status, out = m.upgrade("origin/main")
    assert status == 1 and "File exists" in out and m.calls() == [] and m.running(), out
    assert m.files(old) == kept and m.current() == old


async def check_every_failure_before_discord_goes_back(m):
    old, database, before = await settled(m)
    settings, known = m.in_use(), set(await m.copies())
    migration, last = "db/migrations/007_test.sql", (m.git / "bot.py").read_text(encoding="utf-8")
    for file, text, why in (
        (migration, "ALTER TABLE scores ADD COLUMN x INT; SELECT 1 / 0;", "division by zero"),
        (migration, "SELECT pg_sleep(0);", ""),             # fine, except that the check is never done: see below
        (migration, "SET LOCAL row_security = off; ALTER TABLE scores NO FORCE ROW LEVEL SECURITY; "
                    "UPDATE scores SET attempts = 1 WHERE wordle_number = 1700; "
                    "ALTER TABLE scores FORCE ROW LEVEL SECURITY;", "not approved: scores -1 +1"),
        (migration, "CREATE TABLE notes (guild_id BIGINT, user_id BIGINT);", "public.notes is not one of"),
        ("cogs/crowns.py", "raise RuntimeError('this feature is broken')\n", "without connecting"),
        ("bot.py", last.replace("async def check():", "async def check():\n    raise SystemExit(5)", 1), "without connecting"),
        ("bot.py", last.replace("async def check():", "async def check():\n    os.kill(os.getpid(), 9)", 1), "without connecting"),
    ):
        sha = m.commit(file, text)
        status, out = m.upgrade(sha, CHECK_LIMIT="60" if why else "0.3")       # as TimeoutStartSec would end it
        assert status == 1 and why in out and "Going back" in out and "running again" in out, (why, out)
        assert m.calls(clear=True) in (WHOLE[:1] + BACK, WHOLE[:2] + BACK) and m.running(), why
        assert m.current() == old and m.in_use() == settings and await m.everything(database) == before, why
        for name in set(await m.copies()) - known:
            # Either removed again, or never connected to Discord.
            await m.admin.execute(f"DROP DATABASE {name}")
        m.undo_commit()
    status, out = m.upgrade("origin/main")
    assert status == 0, out


async def check_only_one_upgrade_at_a_time(m):
    await settled(m)
    first = subprocess.Popen(["bash", "ops/upgrade.sh", "origin/main"], env=m.env(),
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for line in first.stdout:
        if line.startswith("== stop"):
            break
    releases = len(list((m.app / "releases").iterdir()))
    status, out = m.upgrade("origin/main")
    assert status == 1 and "another upgrade is running" in out, out
    assert len(list((m.app / "releases").iterdir())) == releases
    first.communicate()
    assert first.returncode == 0 and m.calls() == WHOLE
    assert m.upgrade("origin/main")[0] == 0, "and then it is free again"


async def check_the_bot_and_its_backup_read_the_same_settings(_m):
    bot, nightly = (pathlib.Path(f"ops/{n}.service").read_text() for n in ("crownle", "crownle-backup"))
    shared = "EnvironmentFile=/opt/crownle/current/release.env\n"
    assert shared in bot and shared in nightly and "RDS_DBNAME" not in bot + nightly
    script = pathlib.Path("ops/upgrade.sh").read_text(encoding="utf-8")
    # The check says something about the service only if both run the same way.
    def settings(name):
        text = pathlib.Path(f"ops/{name}.service").read_text(encoding="utf-8").split("[Service]")[1].split("[Install]")[0]
        return {line for line in text.replace("/next", "/current").replace(" --check", "").splitlines()
                if line and not line.startswith("#")}

    assert settings("crownle-check") ^ settings("crownle") == {
        "Type=oneshot", "TimeoutStartSec=2min", "Type=notify", "TimeoutStartSec=infinity", "Restart=on-failure",
        "RestartSec=15", "RestartPreventExitStatus=78"}
    assert ".log" not in re.sub(r"(?m)^\s*(#|echo).*", "", script).replace("upgrade.log", ""), "it decides nothing by a log"
    assert 'RDS_DBNAME="$RDS_DBNAME" DATABASE_IDENTITY="$DATABASE_IDENTITY"' in script
    assert f"RestartPreventExitStatus={re.search(r'NEEDS_ATTENTION = (\d+)', open('bot.py', encoding='utf-8').read())[1]}\n" in bot
    everything = script + bot + nightly + "".join(p.read_text(encoding="utf-8") for p in pathlib.Path("db").glob("*.py"))
    assert "--clean" not in everything and "DROP SCHEMA" not in everything, "nothing may empty a database in place"
    drops = re.findall(r".*DROP DATABASE.*", everything)
    assert len(drops) == 2, drops       # an unfinished copy of its own, and `discard`, which wants the mark


async def main(*only):
    for name, check in list(globals().items()):
        if name.startswith("check_") and (not only or name in only):
            async with Machine() as m:
                await check(m)
            print("ok ", name, flush=True)


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
