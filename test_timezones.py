"""Self-check: players, servers and daily summaries in different time zones.

Run: python test_timezones.py

Every moment here is a wall clock somewhere. Bugs hid for as long as the tests kept the
players and their server in the same place. Needs no token or database.
"""
import contextlib
import datetime
import types
from zoneinfo import ZoneInfo

import utils.admin_helpers as ah
from utils import guild_context as gc
from utils.admin_helpers import WORDLE_START, open_puzzles, validate_wordle_number
from utils.parsing import calculate_streak, closest_puzzle, possible_puzzles

UTC = datetime.timezone.utc
LA, NY, LONDON = "America/Los_Angeles", "America/New_York", "Europe/London"
RIYADH, KARACHI, KOLKATA = "Asia/Riyadh", "Asia/Karachi", "Asia/Kolkata"
TOKYO, AUCKLAND = "Asia/Tokyo", "Pacific/Auckland"

DAY = datetime.date(2026, 11, 20)
N = (DAY - WORDLE_START).days
OPENS = datetime.datetime(2026, 11, 19, 10, tzinfo=UTC)     # midnight in UTC+14
CLOSES = datetime.datetime(2026, 11, 21, 12, tzinfo=UTC)    # the day ends in UTC-12


def at(place, hour, minute=0, day=0):
    """`hour`:`minute` in `place`, `day` days after puzzle N's own date."""
    local = datetime.datetime.combine(
        DAY + datetime.timedelta(days=day), datetime.time(hour, minute), ZoneInfo(place))
    return local.astimezone(UTC)


@contextlib.contextmanager
def moment(now, server=None):
    """Pretend it is `now`, in a server whose clock is set to `server`."""
    class Frozen(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    ah.datetime = types.SimpleNamespace(**{**vars(datetime), "datetime": Frozen})
    try:
        with gc.using(gc.GuildSettings(guild_id=1, timezone=server)):
            yield
    finally:
        ah.datetime = datetime


def summary(started, posted):
    """A daily summary: when its last game was started, and when it was posted."""
    return types.SimpleNamespace(
        created_at=posted, interaction_metadata=types.SimpleNamespace(created_at=started))


def check_a_puzzle_is_open_from_the_first_midnight_to_the_last():
    minute = datetime.timedelta(minutes=1)
    for now, live in ((OPENS - minute, False), (OPENS, True), (CLOSES - minute, True), (CLOSES, False)):
        oldest, newest = open_puzzles(now)
        assert (oldest <= N <= newest) == live, now


def check_two_or_three_puzzles_are_open_at_once():
    """50 hours each, one new one a day: for two hours a day there are three."""
    noon = datetime.datetime(2026, 11, 20, 12, tzinfo=UTC)
    second = datetime.timedelta(seconds=1)
    ten = noon - datetime.timedelta(hours=2)
    for now, expected in ((ten - second, (N - 1, N)), (ten, (N - 1, N + 1)),
                          (noon - second, (N - 1, N + 1)), (noon, (N, N + 1))):
        assert open_puzzles(now) == expected, now
    for minute in range(24 * 60):
        now = ten + datetime.timedelta(minutes=minute)
        oldest, newest = open_puzzles(now)
        assert newest - oldest + 1 == (3 if ten <= now < noon else 2), now


def check_results_from_ahead_of_the_server_count():
    for place, hour, server in ((TOKYO, 8, NY), (AUCKLAND, 7, LONDON), (KARACHI, 0, RIYADH), (TOKYO, 8, None)):
        with moment(at(place, hour), server):
            assert validate_wordle_number(N) is None, (place, server)
            assert "future" in validate_wordle_number(N + 1), (place, server)


def check_a_streak_lasts_until_the_missed_puzzle_is_over():
    ten = range(N - 10, N)      # today's puzzle not played yet
    for place, hour, server in ((LA, 17, None), (NY, 20, RIYADH), (LONDON, 22, RIYADH), (LA, 23, TOKYO)):
        with moment(at(place, hour), server):
            assert calculate_streak(ten) == 10, (place, server)
            assert calculate_streak([*ten, N]) == 11, (place, server)
    with moment(OPENS):         # the first place on Earth has just reached the new day
        assert calculate_streak([*ten, N]) == 11
    with moment(CLOSES):
        assert calculate_streak(ten) == 0
        assert calculate_streak(ten, voided={N}) == 10, "a voided day breaks nothing"
        assert calculate_streak([]) == 0


def check_a_summary_is_dated_by_the_servers_clock():
    for story, server, started, posted in (
        ("the first player of the day gets up at 8", NY, at(NY, 21), at(NY, 8, day=1)),
        ("friends who only play in the evening", NY, at(NY, 20, 30), at(NY, 20, day=1)),
        ("London starts the next puzzle at midnight", NY, at(NY, 17), at(LONDON, 0, 5, day=1)),
        ("Kolkata starts the next puzzle at midnight", LONDON, at(LONDON, 15), at(KOLKATA, 0, 5, day=1)),
        ("Karachi starts the next puzzle at midnight", RIYADH, at(RIYADH, 15), at(KARACHI, 0, 5, day=1)),
        ("the last game was in Los Angeles, after midnight here", NY, at(LA, 22, 30), at(NY, 7, day=1)),
        ("New Zealand", AUCKLAND, at(AUCKLAND, 20), at(AUCKLAND, 0, 10, day=1)),
        ("Los Angeles, mid-morning", LA, at(LA, 23, 30), at(LA, 9, day=1)),
    ):
        message = summary(started, posted)
        found = closest_puzzle(message, possible_puzzles(message), ZoneInfo(server))
        assert found == N, f"{story}: {found - N:+}"


def check_without_a_clock_only_certain_days_are_used():
    for place in (LONDON, RIYADH, KOLKATA):
        assert possible_puzzles(summary(at(place, 19), at(place, 0, 20, day=1))) == [N], place
    # An evening in New York is also a late night in London, one puzzle on.
    assert possible_puzzles(summary(at(NY, 20, 30), at(NY, 20, day=1))) == [N, N + 1]
    # No click on record: the posting time still rules most days out.
    bare = types.SimpleNamespace(created_at=at(LONDON, 0, 20, day=1))
    assert possible_puzzles(bare) == [N - 1, N]


if __name__ == "__main__":
    for name, check in list(globals().items()):
        if name.startswith("check_"):
            check()
            print("ok ", name)
