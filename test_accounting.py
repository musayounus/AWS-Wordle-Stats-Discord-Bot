"""Self-check: a check that fails, is skipped, disappears or never runs can't look like a pass.

Run: testing/run.sh -- python test_accounting.py
"""
import contextlib
import io
import pathlib
import tempfile

from testing import suite

GOOD = '''
def test_a(): pass
def test_b(): pass
def test_c(): pass
for name in ("test_a", "test_b", "test_c"):
    globals()[name]()
    print("ok ", name)
'''


def run(source, listed="test_a test_b test_c", *args):
    """(exit status, counts that are not zero, what was printed) of a run of one test file."""
    with tempfile.TemporaryDirectory() as folder:
        file, path = pathlib.Path(folder, "t.py"), pathlib.Path(folder, "checks.txt")
        file.write_text(source, encoding="utf-8")
        path.write_text(f"{file}\n" + "".join(f"    {n}\n" for n in listed.split()), encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = suite.main([str(file), *args], path)
    words = out.getvalue().splitlines()[-1].split()[4:]
    return status, {k: int(v) for k, v in zip(words[::2], words[1::2]) if v != "0"}, out.getvalue()


def test_all_of_them_passing():
    assert run(GOOD)[:2] == (0, {"mandatory": 3, "passed": 3})


def test_a_check_that_disappeared():
    status, counts, text = run(GOOD.replace('"test_b", ', ""))
    assert (status, counts) == (1, {"mandatory": 3, "passed": 2, "not-run": 1}), counts
    assert "did not run: test_b" in text


def test_a_skipped_check():
    for how, counted in (('print("skipped ", name); continue', "skipped"), ("continue", "not-run")):
        status, counts, _ = run(GOOD.replace("    globals()", f"    if name == 'test_b': {how}\n    globals()"))
        assert (status, counts) == (1, {"mandatory": 3, "passed": 2, counted: 1}), counts


def test_a_file_that_ends_early_without_an_error():
    status, counts, _ = run(GOOD.replace('    print("ok ", name)', '    print("ok ", name); raise SystemExit(0)'))
    assert (status, counts) == (1, {"mandatory": 3, "passed": 1, "not-run": 2}), counts


def test_a_file_without_checks():
    assert run("")[:2] == (1, {"mandatory": 3, "not-run": 3})
    assert run("", listed="")[0] == 1


def test_a_whole_group_that_disappeared():
    """In the output of a full run, where nobody is left to report the missing one."""
    def group(when, *files):
        return "".join(f"--- {f}\nok  something\n" for f in files) + f"RESULT {when} files {len(files)} passed 1\n"

    with tempfile.TemporaryDirectory() as folder:
        path = pathlib.Path(folder, "checks.txt")
        path.write_text("# comment x9\nonce.py\n    a check x3\ndated.py x2\n", encoding="utf-8")
        once, one, two = group("-", "once.py"), group("2027-01-20T16:00", "dated.py"), group("2027-03-01T16:00", "dated.py")
        assert suite.uncovered(once + one + two, path) == []
        for output, name in ((one + two, "once.py"), (once + one, "dated.py"), (once, "dated.py"), (once + one + one, "dated.py"),
                             (once + one + two + two, "dated.py"), (once + one + "--- dated.py\nTraceback\n", "dated.py")):
            assert [p.split()[0] for p in suite.uncovered(output, path)] == [name], output
        assert len(suite.uncovered("", path)) == 2


def test_a_failing_check():
    status, counts, text = run(GOOD.replace("def test_b(): pass", "def test_b(): assert 1 == 2"))
    assert (status, counts) == (1, {"mandatory": 3, "passed": 1, "failed": 1, "not-run": 1}), counts
    assert "in or before test_b" in text and "did not run: test_c" in text
    status, counts, _ = run('print("ok  test_a")\nprint("FAIL test_b - no")\nprint("ok  test_c")\nraise SystemExit(1)')
    assert (status, counts) == (1, {"mandatory": 3, "passed": 2, "failed": 1}), counts
    assert run(GOOD + "raise SystemExit(3)")[:2] == (1, {"mandatory": 3, "passed": 3, "failed": 1})


def test_a_check_nobody_listed():
    assert run(GOOD, "test_a test_b")[:2] == (1, {"mandatory": 2, "passed": 2, "unlisted": 1})
    assert run(GOOD + 'print("ok  test_a")')[:2] == (1, {"mandatory": 3, "passed": 3, "unlisted": 1})


def test_a_test_file_nobody_listed():
    status, _, text = run(GOOD, "test_a test_b test_c", "--complete")      # only t.py is on that list
    assert status == 1 and "test_accounting.py is not in testing/checks.txt" in text


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok ", name)
