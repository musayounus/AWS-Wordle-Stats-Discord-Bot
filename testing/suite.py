"""Runs test files one by one and counts their checks: python -m testing.suite FILE...

Every test file prints `ok  name` (or `[ok] name`) per check and ends with a non-zero status on failure.
A file that checked nothing counts as a failure, so a skipped test can't look like a pass.
"""
import os
import re
import subprocess
import sys


def main(files):
    passed = failed = 0
    for file in files:
        print(f"--- {file}", flush=True)
        run = subprocess.run([sys.executable, file], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, encoding="utf-8")
        print(run.stdout, end="", flush=True)
        ok = len(re.findall(r"^\[?ok\b", run.stdout, re.M | re.I))
        passed += ok
        if run.returncode or not ok:
            failed += 1
            print(f"FAIL {file}: " + ("no check ran" if not run.returncode
                                      else f"stopped with status {run.returncode}"))
    when = os.environ.get("CROWNLE_TEST_NOW") or "any date"
    print(f"RESULT {when:<20} files {len(files):>2}   checks passed {passed:>3}   "
          f"failed {failed}   skipped 0", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
