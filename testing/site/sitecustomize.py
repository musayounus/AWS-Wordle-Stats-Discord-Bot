"""Python loads this by itself at start-up, in every process in the test containers.

It allows connections to the test database and nothing else. The bot carries on when a
download fails, so refusing one is not enough to notice it: a process that tried also ends
with an error, whatever it did about the refusal.
"""
import atexit
import contextlib
import os
import socket
import sys
from urllib.parse import urlsplit

LOOPBACK = {None, "", "localhost", "127.0.0.1", "::1", b"localhost"}
unexpected = []
_probing = False


@contextlib.contextmanager
def probing():
    """For the checks that prove there is no way out, which have to try."""
    global _probing
    _probing = True
    try:
        yield
    finally:
        _probing = False


def _allowed():
    host = urlsplit(os.environ.get("TEST_ADMIN_DSN", "")).hostname
    if not host:
        return set()
    return {host, host.encode(), *(a[4][0] for a in socket.getaddrinfo(host, None))}


def _watch(event, args):
    if event == "socket.getaddrinfo":
        host = args[0]
    elif event == "socket.connect" and isinstance(args[1], tuple):
        host = args[1][0]
    else:
        return
    if _probing or host in LOOPBACK or host in _database:
        return
    unexpected.append(host)
    raise ConnectionRefusedError(f"tests may not connect to {host}")


def _finish():
    if unexpected:
        sys.stdout.flush()
        print(f"UNEXPECTED NETWORK USE: {unexpected}", file=sys.stderr, flush=True)
        os._exit(70)


if "CROWNLE_TEST_RUN" in os.environ:
    # One copy of the state, whichever name it is imported by.
    sys.modules.setdefault("testing.site.sitecustomize", sys.modules[__name__])
    _database = _allowed()
    sys.addaudithook(_watch)
    atexit.register(_finish)
