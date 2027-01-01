"""Self-check: exactly one bot can run, and nothing else can keep it from starting.

Run: python test_single_instance.py
"""
import contextlib
import pathlib
import subprocess
import sys
import tempfile
import time

HOLD = """
import sys, time
from utils import single_instance
lock = single_instance.take(sys.argv[1])
print("running" if lock else "refused", flush=True)
if lock:
    exec(sys.argv[2])
"""


@contextlib.contextmanager
def bots(path, count=1, then="sys.stdin.read()"):
    started = [subprocess.Popen([sys.executable, "-c", HOLD, str(path), then], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True) for _ in range(count)]
    try:
        yield started
    finally:
        for p in started:
            p.kill()
            p.wait()
            p.stdout.close()
            with contextlib.suppress(OSError, ValueError):
                p.stdin.close()


def said(p):
    return p.stdout.readline().strip()


def test_of_many_at_once_one_runs(path):
    for _ in range(5):
        with bots(path, 8) as started:
            assert sorted(map(said, started)) == ["refused"] * 7 + ["running"]


def test_it_is_free_again_however_the_last_one_ended(path):
    for end in ("close", "kill", "crash"):
        with bots(path, then="sys.stdin.read()" if end != "crash" else "sys.stdin.read(); raise SystemExit(3)") as (one,):
            assert said(one) == "running", end
            with bots(path) as (two,):
                assert said(two) == "refused", end
            one.kill() if end == "kill" else one.stdin.close()
            assert one.wait(10) == {"close": 0, "crash": 3}.get(end, one.returncode), end
            with bots(path) as (three,):
                assert said(three) == "running", end


def test_a_leftover_file_means_nothing(path):
    for text in ("", "12345", "1\n" * 1000):
        path.write_text(text)
        with bots(path) as (one,):
            assert said(one) == "running"


def test_other_programs_do_not_matter(path):
    # Named like the bot, started from its folder, and one that the bot started itself.
    others = [subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", name])
              for name in ("bot.py", "robot.py")]
    spawn = "import subprocess; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)']); print('child', flush=True)"
    try:
        time.sleep(0.3)
        with bots(path, then=spawn) as (one,):
            assert said(one) == "running" and said(one) == "child"
            one.wait(10)
            with bots(path) as (two,):
                assert said(two) == "running", "a program it started must not inherit the lock"
    finally:
        for p in others:
            p.kill()
            p.wait()


def main():
    for name, check in list(globals().items()):
        if name.startswith("test_"):
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
                check(pathlib.Path(folder) / "lock")
            print("ok ", name, flush=True)


if __name__ == "__main__":
    main()
