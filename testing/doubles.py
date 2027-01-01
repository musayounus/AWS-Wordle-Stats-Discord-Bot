"""Stand-ins for the clock and the internet, so a test gives the same answer every time."""
import contextlib
import datetime
import os
import types

import aiohttp

from utils import admin_helpers, awards, worldwide

UTC = datetime.timezone.utc
ORDINARY = "2027-01-20T16:00"       # a Wednesday, in the middle of a month

# The moment the tests pretend it is. testing/parts.sh runs them at several.
NOW = datetime.datetime.fromisoformat(
    os.environ.get("CROWNLE_TEST_NOW") or ORDINARY).replace(tzinfo=UTC)


@contextlib.contextmanager
def clock_at(now):
    """Make utcnow(), and with it every date the bot works out, answer `now`."""
    class Frozen(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    real = admin_helpers.datetime
    admin_helpers.datetime = types.SimpleNamespace(**{**vars(datetime), "datetime": Frozen})
    try:
        yield
    finally:
        admin_helpers.datetime = real


@contextlib.contextmanager
def no_internet(last_puzzle):
    """Fixed data for the two things the bot downloads. Yields the list of other attempts.

    The bot treats a failed download as "no data" and carries on, so raising is not enough
    to notice one: the caller must check that the list stayed empty.
    """
    attempts = []

    class Session:
        def __init__(self, *args, **kwargs):
            attempts.append("aiohttp.ClientSession")
            raise OSError("tests have no internet")

    # The world averages 4.6 on every puzzle, and the answer is always CRANE.
    async def download():
        return {str(n): {"num": n, "answer": "CRANE", "sample": 1_800_000,
                         "individual": [0, 5, 15, 30, 25, 15], "cumulative": [0, 5, 20, 50, 75, 90]}
                for n in range(1700, last_puzzle + 1)}

    async def no_answer(_wordle_number):
        return None

    real = aiohttp.ClientSession, worldwide.download, awards.fetch_answer, worldwide._last_try
    aiohttp.ClientSession, worldwide.download, awards.fetch_answer = Session, download, no_answer
    worldwide._last_try = None
    try:
        yield attempts
    finally:
        (aiohttp.ClientSession, worldwide.download, awards.fetch_answer, worldwide._last_try) = real
