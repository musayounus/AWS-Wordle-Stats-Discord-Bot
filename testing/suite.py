"""Runs test files and compares what they checked with what they have to check.

    python -m testing.suite FILE...     --complete also fails for a test file nobody listed
    python -m testing.suite --covered   given the output of a full run: did all of it happen?

testing/checks.txt names every mandatory check. A test file prints one line per check:
`ok  name`, `FAIL name` or `skipped name`. Passing means that every check on the list said
ok: one that failed, was skipped, never ran or is not on the list makes the run fail, even
when the file itself ended without an error.
"""
import collections
import glob
import os
import pathlib
import re
import subprocess
import sys

CHECKS = pathlib.Path(__file__).with_name("checks.txt")
LINE = re.compile(r"^\[?(ok|fail|skipped)\]?[ \t]+(.+)$", re.M | re.I)
COUNTS = ("mandatory", "passed", "failed", "skipped", "not-run", "unlisted")


def read_checks(path=CHECKS):
    """{file: [names of its checks]}. The names are indented under their file."""
    checks = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith(" "):
            checks[file].append(line.strip())
        elif line and not line.startswith("#"):
            file = line.split()[0]
            checks[file] = []
    return checks


def uncovered(output, path=CHECKS):
    """Files that a full run didn't get to as often, or at as many moments, as the list says."""
    wanted = {name: int(times or 1) for name, times in re.findall(
        r"^([^ #\n]+)(?: x(\d+))?$", path.read_text(encoding="utf-8"), re.M)}
    runs, group = collections.defaultdict(list), []
    for file, when in re.findall(r"^(?:--- (\S+)|RESULT (\S+) .*)$", output, re.M):
        if file:
            group.append(file)
        else:       # the end of a group, which ran at one moment
            for name in group:
                runs[name].append(when)
            group = []
    return [f"{name} ran at {len(set(runs[name]))} different moments in {len(runs[name])} runs, not {times}"
            for name, times in wanted.items() if not len(set(runs[name])) == len(runs[name]) == times]


def reported(output):
    """{"ok": Counter of names, "fail": ..., "skipped": ...} from a file's output."""
    found = {"ok": collections.Counter(), "fail": collections.Counter(), "skipped": collections.Counter()}
    for word, rest in LINE.findall(output):
        # The name ends where a detail begins: " -> got", " - error" or "  (37 commands)".
        found[word.lower()][re.split(r" -> | - |  \(", rest.strip())[0]] += 1
    return found


def account(mandatory, output, status):
    """(counts, problems) for one file."""
    said, problems = reported(output), []
    left = collections.Counter(mandatory)
    counts = dict.fromkeys(COUNTS, 0)
    counts["mandatory"] = len(mandatory)
    for word, count in (("ok", "passed"), ("fail", "failed"), ("skipped", "skipped")):
        expected, extra = said[word] & left, said[word] - left
        left -= expected
        counts[count] = expected.total()
        counts["unlisted"] += extra.total()
        if word != "ok":
            problems += [f"{count}: {name}" for name in expected]
        problems += [f"not in testing/checks.txt: {name}" for name in extra]
    missing = [name for name in mandatory if name in left]
    if status and not counts["failed"]:
        # An exception ends a file, so the check it was in never got to say anything.
        counts["failed"] = 1
        problems.append(f"failed: ended with status {status}"
                        + (f" in or before {missing[0]}" if missing else " after its checks"))
        if missing:
            left[missing[0]] -= 1
    left = +left
    counts["not-run"] = left.total()
    problems += [f"did not run: {name}" for name in missing if name in left]
    if not mandatory:
        problems.append("no mandatory checks are listed for it")
    return counts, problems


def main(args, path=CHECKS):
    checks, total, files = read_checks(path), collections.Counter(), [a for a in args if a != "--complete"]
    ok = bool(files)
    if "--complete" in args:
        for file in sorted(set(glob.glob("test_*.py")) - set(checks)):
            ok = False
            print(f"PROBLEM {file} is not in testing/checks.txt")
    for file in files:
        print(f"--- {file}", flush=True)
        run = subprocess.run([sys.executable, file], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, encoding="utf-8")
        print(run.stdout, end="", flush=True)
        counts, problems = account(checks.get(file, []), run.stdout, run.returncode)
        total.update(counts)
        for problem in problems:
            ok = False
            print(f"PROBLEM {file} {problem}")
    when = os.environ.get("CROWNLE_TEST_NOW") or "-"
    print(f"RESULT {when} files {len(files)} " + " ".join(f"{c} {total[c]}" for c in COUNTS), flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    if sys.argv[1:] == ["--covered"]:
        missing = uncovered(sys.stdin.read())
        print("\n".join(f"PROBLEM {m}" for m in missing) or "Every group of tests has run.")
        sys.exit(bool(missing))
    sys.exit(main(sys.argv[1:]))
