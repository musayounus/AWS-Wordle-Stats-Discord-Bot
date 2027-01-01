"""Self-check: what is installed is what is recorded, down to the exact version.

Run: testing/run.sh -- python test_dependencies.py

testing/check_dependencies.sh installs everything from nothing, which needs the internet.
"""
import importlib.metadata
import re


def plain(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def recorded():
    """{package: (version, its conditions, number of hashes)}"""
    found, name = {}, None
    for line in open("requirements.txt", encoding="utf-8"):
        if line[0] not in " #\n":
            name, version, condition = re.fullmatch(r"([\w.-]+)==([\w.]+)( ; .+?)? \\\n", line).groups()
            found[plain(name)] = [version, condition, 0]
        elif name:
            found[plain(name)][2] += line.count("--hash=sha256:")
    return found


def test_every_package_has_one_version_and_its_hashes():
    assert len(recorded()) > 20 and all(hashes for _, _, hashes in recorded().values())


def test_everything_used_directly_is_recorded():
    direct = {plain(line.strip()) for line in open("requirements.in", encoding="utf-8") if line[0] not in "#\n"}
    assert direct and direct <= set(recorded()), direct - set(recorded())


def test_exactly_the_recorded_packages_are_installed():
    installed = {plain(d.metadata["Name"]): d.version for d in importlib.metadata.distributions()}
    for tool in ("pip", "setuptools", "wheel"):
        installed.pop(tool, None)
    other_pythons = {n for n, (_, condition, _) in recorded().items() if condition and ">= '3.13'" in condition}
    assert installed == {n: v for n, (v, _, _) in recorded().items() if n not in other_pythons}


def test_the_images_are_fixed_too():
    fixed = r"@sha256:[0-9a-f]{64}$"
    assert re.search(r"^FROM python:3\.12-slim" + fixed, open("testing/Dockerfile", encoding="utf-8").read(), re.M)
    assert re.search(r"^POSTGRES=postgres:17" + fixed, open("testing/run.sh", encoding="utf-8").read(), re.M)


if __name__ == "__main__":
    for name, check in list(globals().items()):
        if name.startswith("test_"):
            check()
            print("ok ", name)
