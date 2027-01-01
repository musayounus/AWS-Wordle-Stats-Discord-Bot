"""Self-check: an upgrade either ends with the new version running, or with the old one untouched.

Run: testing/run.sh -- python test_upgrade.py

Runs ops/upgrade.sh itself, with real Git, real databases and the real bot up to the point
where it would connect to Discord. Only `sudo` and `systemctl` are stand-ins.
"""
import asyncio
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import asyncpg

from db import checks
from test_migrations import HOME
from test_recovery import Place
from test_startup import RUN

OLD = "wordle-bot.service"

SUDO = """#!/bin/bash
# What sudo would run, without changing the user.
while [ $# -gt 0 ]; do case $1 in -n) shift;; -u) shift 2;; *) break;; esac; done
exec "$@"
"""

# `start` runs the bot once, to its end: what matters is what it says and how it ends.
SYSTEMCTL = f"""#!/bin/bash
echo "$*" >> "$STATE/calls"
case "$1 $2" in
    "stop "*) rm -f "$STATE/active";;
    "start {OLD}") touch "$STATE/active";;
    "start crownle.service")
        cd "$CROWNLE_ROOT/current"
        set -a; source "$STATE/bot.env"; source release.env; set +a
        # The release's own code, not the one these tests were started from.
        PYTHONPATH=$PWD:{os.path.abspath("testing/site")} venv/bin/python "$STATE/run.py" >> "$CROWNLE_LOG" 2>&1
        status=$?; echo "$status" >> "$STATE/ended"
        [ $status = 0 ] && touch "$STATE/active"; exit 0;;
    "is-active "*) [ -f "$STATE/active" ];;
esac
"""

# A release's Python without installing anything, for the runs that are not about that.
QUICK = f"""#!/bin/bash
[ "$1 $2" = "-m venv" ] || exit 9
mkdir -p "$3/bin"
printf '#!/bin/bash\\n[ "$1 $2" = "-m pip" ] && exit 0\\nexec {sys.executable} "$@"\\n' > "$3/bin/python"
chmod +x "$3/bin/python"
"""

SOUND = "print('💓 Heartbeat: bot is alive', flush=True)"


class Machine(Place):
    """Place, plus what ops/upgrade.sh expects to find on the server."""

    async def __aenter__(self):
        await super().__aenter__()
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.state, self.log = self.root / "state", self.root / "bot.log"
        for folder in ("state", "bin", "app/releases", "backups"):
            (self.root / folder).mkdir(parents=True)
        self.log.write_text("an older line with Heartbeat in it\n")
        for name, text in (("sudo", SUDO), ("systemctl", SYSTEMCTL), ("quick-python", QUICK)):
            (self.root / "bin" / name).write_text(text)
            (self.root / "bin" / name).chmod(0o755)
        (self.state / "run.py").write_text(RUN)
        self.git = self.root / "origin"
        shutil.copytree(".", self.git, ignore=shutil.ignore_patterns("__pycache__", "testing"))
        self.sh("git init -q -b main . && git add -A && git commit -q -m one", self.git)
        self.sh(f"git clone -q {self.git} app/repo", self.root)
        self.app = self.root / "app"
        self.calls(clear=True)
        (self.state / "active").touch()
        return self

    async def __aexit__(self, *exc):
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

    def env(self, then=SOUND, python="quick-python", **more):
        # Shell quoting for `source`, as systemd would read the same file.
        host = f"postgres://{self.role}:selftest@{os.environ['PGHOST']}:5432/x"
        (self.state / "bot.env").write_text(
            f"DISCORD_BOT_TOKEN=synthetic\nDATABASE_URL={host}\nTHEN=\"{then}\"\nHOME={self.root}\n")
        return {**os.environ, "PATH": f"{self.root}/bin:{os.environ['PATH']}", "STATE": str(self.state),
                "CROWNLE_ROOT": str(self.app), "CROWNLE_BACKUPS": str(self.root / "backups"),
                "CROWNLE_LOG": str(self.log), "CROWNLE_WAIT": "3", "PYTHON": python,
                "PIP_NO_INDEX": "1", "PIP_FIND_LINKS": "/wheels", **more}

    def upgrade(self, *args, **options):
        """(exit status, output)"""
        done = subprocess.run(["bash", "ops/upgrade.sh", *map(str, args)], env=self.env(**options),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=200)
        return done.returncode, done.stdout

    def calls(self, clear=False):
        file = self.state / "calls"
        found = file.read_text().splitlines() if file.exists() else []
        if clear:
            file.write_text("")
        return [c for c in found if not c.startswith("is-active")]

    def current(self):
        link = self.app / "current"
        return pathlib.Path(os.readlink(link)) if link.is_symlink() else None

    def in_use(self):
        return dict(line.split("=", 1) for line in (self.current() / "release.env").read_text().splitlines())

    def running(self):
        return (self.state / "active").exists()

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
    assert m.calls(clear=True)[-1] == f"start {OLD}" and m.running() and m.current() is None
    assert await m.everything(source) == before
    approval = re.search(r"approve it with ([0-9a-f]{64})", out)[1]
    assert len(list((m.root / "backups").glob("*.changes"))) == 1
    shutil.rmtree(m.root / "backups")
    (m.root / "backups").mkdir()
    # What whoever starts it has in their own settings says nothing about the database.
    status, out = m.upgrade("origin/main", HOME, approval, python=sys.executable, OLD_SERVICE=OLD, CROWNLE_REVISION="mine")
    assert status == 0 and "== done" in out, out
    assert m.calls(clear=True) == [f"stop {OLD}", "start crownle.service"] and m.running()
    assert await m.everything(source) == before, "the old bot can start again at any time"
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
    assert m.calls() == ["stop crownle.service", "start crownle.service"]
    assert m.current() != first and (m.current() / "utils/new_thing.py").exists() and m.files(first) == kept
    assert m.in_use()["CROWNLE_REVISION"] == sha and m.in_use()["RDS_DBNAME"] != settings["RDS_DBNAME"]
    manifest = newest()
    assert manifest["identity"] == settings["DATABASE_IDENTITY"]
    assert (manifest["revision"], manifest["tool_revision"]) == (one, sha), "the old version's data, saved by the new one"


async def settled(m):
    """One version in use, as after a first upgrade."""
    m.uses(m.live, m.identity)
    status, out = m.upgrade("origin/main")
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


async def check_every_failure_before_discord_goes_back(m):
    old, database, before = await settled(m)
    settings, known = m.in_use(), set(await m.copies())
    migration, last = "db/migrations/007_test.sql", (m.git / "bot.py").read_text(encoding="utf-8")
    for file, text, why in (
        (migration, "ALTER TABLE scores ADD COLUMN x INT; SELECT 1 / 0;", "division by zero"),
        (migration, "SET LOCAL row_security = off; ALTER TABLE scores NO FORCE ROW LEVEL SECURITY; "
                    "UPDATE scores SET attempts = 1 WHERE wordle_number = 1700; "
                    "ALTER TABLE scores FORCE ROW LEVEL SECURITY;", "not approved: scores -1 +1"),
        (migration, "CREATE TABLE notes (guild_id BIGINT, user_id BIGINT);", "public.notes is not one of"),
        ("cogs/crowns.py", "raise RuntimeError('this feature is broken')\n", "Going back"),
        ("bot.py", last.replace("def main():", "def main():\n    return 1", 1), "Going back"),
    ):
        sha = m.commit(file, text)
        status, out = m.upgrade(sha)
        assert status == 1 and why in out and "Going back" in out, (why, out)
        assert m.calls(clear=True)[-2:] == ["stop crownle.service", "start crownle.service"] and m.running(), why
        assert m.current() == old and m.in_use() == settings and await m.everything(database) == before, why
        for name in set(await m.copies()) - known:
            # Either removed again, or never connected to Discord.
            await m.admin.execute(f"DROP DATABASE {name}")
        m.undo_commit()
    status, out = m.upgrade("origin/main")
    assert status == 0, out


async def check_after_discord_nothing_goes_back(m):
    """The new database may hold results by then, which the old one doesn't have."""
    old, _, _ = await settled(m)
    for then in ("raise RuntimeError('crash')", "pass"):
        status, out = m.upgrade("origin/main", then=then)
        assert status == 3 and "connected but not healthy" in out and "Going back" not in out, out
        assert m.current() != old and m.calls(clear=True) == ["stop crownle.service", "start crownle.service"]
        assert "Startup checks passed" in m.log.read_text()


async def check_being_killed_leaves_one_whole_version(m):
    old, database, before = await settled(m)
    for moment in ("== build", "== stop and back up", "== migrate a copy", "== compare", "== start"):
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
        assert now == old or moment == "== start", moment
        assert await m.everything(database) == before, moment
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
        assert m.running() and calls[-1] == "start crownle.service", (sign, moment, status, calls, rest)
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
    assert first.returncode == 0 and m.calls() == ["stop crownle.service", "start crownle.service"]
    assert m.upgrade("origin/main")[0] == 0, "and then it is free again"


async def check_the_bot_and_its_backup_read_the_same_settings(_m):
    bot, nightly = (pathlib.Path(f"ops/{n}.service").read_text() for n in ("crownle", "crownle-backup"))
    shared = "EnvironmentFile=/opt/crownle/current/release.env\n"
    assert shared in bot and shared in nightly and "RDS_DBNAME" not in bot + nightly
    script = pathlib.Path("ops/upgrade.sh").read_text(encoding="utf-8")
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
