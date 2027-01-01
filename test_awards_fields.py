"""Self-check for the single award-field table.

Run: python test_awards_fields.py

The announcement embed and the /quarterly_champions listing both walk FIELDS.
The point of one table is that a new award cannot appear in one surface and go
missing from the other, and that the compact labels stay compact.
"""
from utils.awards import COMPACT_FIELDS, FIELDS

EXPECTED = (
    "champion", "average", "uncontended", "solve", "aces",
    "metronome", "improved", "world", "streak", "best_month", "hardest",
)


def test_categories_and_order():
    assert tuple(f[0] for f in FIELDS) == EXPECTED


def test_compact_view_matches_the_table():
    """Same categories, same order, same emoji - only the label differs."""
    assert tuple(c for c, _, _ in COMPACT_FIELDS) == EXPECTED
    assert [e for _, e, _ in COMPACT_FIELDS] == [f[1] for f in FIELDS]
    assert len(COMPACT_FIELDS) == len(FIELDS)


def test_every_row_is_complete():
    for row in FIELDS:
        category, emoji, quarter, year, compact = row
        assert category and emoji and quarter and year and compact
        assert len(row) == 5


def test_announcement_labels_are_period_specific():
    by_cat = {f[0]: f for f in FIELDS}
    assert by_cat["solve"][2] == "Solve of the Quarter"
    assert by_cat["solve"][3] == "Solve of the Year"
    assert by_cat["hardest"][2] == "Hardest Wordle of the Quarter"
    assert by_cat["hardest"][3] == "Hardest Wordle of the Year"


def test_compact_labels_stay_shorter():
    """The listing shows up to 25 periods per embed, so these must not grow
    into the spelled-out announcement forms."""
    for category, _, quarter, _, compact in FIELDS:
        assert len(compact) <= len(quarter), category
    assert dict((c, l) for c, _, l in COMPACT_FIELDS)["solve"] == "Best Solve"
    assert dict((c, l) for c, _, l in COMPACT_FIELDS)["hardest"] == "Hardest Wordle"


def _row(category, user_id, detail, period_type="quarter", year=2026, period=3):
    return dict(period_type=period_type, year=year, period=period, category=category,
                user_id=user_id, username=None, metric=1, detail=detail, games_played=1)


def test_tally_counts_aces_and_skips_hardest():
    from utils.awards import award_tally
    rows = [
        _row("champion", 1, "x"),
        _row("champion", 1, "x", period=4),
        _row("champion", 2, "x", period_type="year", period=0),
        _row("aces", None, "<@1>, <@3>"),
        _row("hardest", None, "Wordle #1888 · MURKY (2026-08-20)"),
    ]
    t = award_tally(rows)
    assert t["champion"] == {1: ["Q3 2026", "Q4 2026"], 2: ["2026"]}
    assert t["aces"] == {1: ["Q3 2026"], 3: ["Q3 2026"]}
    assert "hardest" not in t


def test_embed_fields_are_spaced_and_unknown_categories_show():
    from utils.awards import SPACER, award_embed
    awards = {
        "champion": [dict(user_id=1, metric=88.0999999, games_played=75,
                          detail="88.1/100 — 3.88 avg, 75 games")],
        "streak": [dict(user_id=2, metric=92, games_played=92, detail="92 days")],
        "unbroken": [dict(user_id=3, metric=5, games_played=5, detail="retired award")],
    }
    e = award_embed("quarter", 2026, 3, awards)
    assert all(f.value.endswith(SPACER) for f in e.fields)
    assert "**88.1/100**" in e.fields[0].value
    assert e.fields[-1].name == "• Unbroken"


def _streaks(n):
    return [dict(user_id=10**17 + i, metric=92, games_played=92, detail="92 days in a row")
            for i in range(n)]


def test_tied_winners_are_all_named():
    from utils.awards import award_embed
    tied = {
        "streak": _streaks(2),
        "average": [dict(user_id=1, metric=3.5, games_played=90, detail=""),
                    dict(user_id=2, metric=3.5, games_played=80, detail="")],
    }
    average, streak = (f.value for f in award_embed("quarter", 2026, 4, tied).fields)
    assert streak.startswith(f"<@{10**17}>, <@{10**17 + 1}> — **92** days in a row")
    # What differs between them gets a line each.
    assert "<@1> — **3.5** over 90 games\n<@2> — **3.5** over 80 games" in average


def test_a_huge_tie_still_fits_in_a_field():
    from utils.awards import award_embed
    solve = [dict(user_id=10**17 + i, metric=3, games_played=None,
                  detail=f"2/6 on Wordle #{2000 + i} (2026-11-01) — the rest of the group "
                         "averaged 5.00 across 300 players") for i in range(300)]
    aces = [dict(user_id=None, metric=200, games_played=200,
                 detail=", ".join(f"<@{10**17 + i}>" for i in range(200)))]
    e = award_embed("year", 2026, 0, {"streak": _streaks(500), "solve": solve, "aces": aces})
    assert len(e.fields) == 3 and len(e) < 6000
    for f in e.fields:
        assert len(f.value) <= 1024 and "more" in f.value, f.value


def test_champions_are_congratulated():
    from utils.awards import champion_message
    one = dict(user_id=1, metric=95.1, games_played=244)
    text = champion_message("year", 2026, 0, [one])
    assert "Congratulations to <@1>" in text and "Champion of 2026" in text
    assert "95.1/100" in text and "244 games" in text
    text = champion_message("quarter", 2026, 4, [one, dict(one, user_id=2), dict(one, user_id=3)])
    assert "<@1>, <@2> and <@3>" in text and "Champions of Q4 2026" in text
    assert len(champion_message("year", 2026, 0, _streaks(500))) < 2000


RAW = {"num": 1790, "answer": "WAVER", "cumulative": [0, 2, 7, 20, 41, 70],
       "individual": [0, 2, 5, 13, 21, 29], "sample": 1779858}
WAVER = dict(answer="WAVER", guesses=[0, 2, 5, 13, 21, 29], solved=70, players=1779858, average=5.6)


def test_only_sound_puzzles_are_kept():
    from utils.worldwide import parse_puzzle
    assert parse_puzzle(RAW) == (1790, "WAVER", [0, 2, 5, 13, 21, 29], 70, 1779858, 5.6)
    for broken in ({}, None, dict(RAW, individual=[1, 2]), dict(RAW, individual=["a"] * 6),
                   dict(RAW, individual=[50] * 6), dict(RAW, cumulative=None),
                   dict(RAW, sample=0), dict(RAW, answer="@everyone"), dict(RAW, answer=5)):
        assert parse_puzzle(broken) is None, broken


def test_worldwide_line():
    from utils.worldwide import worldwide_line
    assert worldwide_line(WAVER) == "🌍 Worldwide (1.8M players): 5.6 average, 70% solved it"
    assert worldwide_line(WAVER, 2).endswith("70% solved it, only 2% in 2 or fewer")
    assert worldwide_line(WAVER, 1).endswith("fewer than 1% in 1")
    # A common result is nothing to point out, and a fail has no share.
    assert worldwide_line(WAVER, 6) == worldwide_line(WAVER, None) == worldwide_line(WAVER)
    assert worldwide_line(None) == ""


def test_the_daily_comparison_adds_up():
    from utils.worldwide import group_line
    world = dict(WAVER, average=3.99)
    assert "**3.75**, the world **4.0**. You beat the world by 0.25!" in group_line(2021, 3.75, world)
    assert "The world won by 0.50" in group_line(2021, 4.5, world)
    assert "Dead level" in group_line(2021, 4, world)


def test_worldwide_line_sits_last_in_the_solve():
    from utils.awards import award_embed
    from utils.worldwide import worldwide_line
    solve = dict(user_id=1, metric=3.67, games_played=None, detail=(
        "2/6 on Wordle #1790 · WAVER (2026-05-14) — the rest of the group averaged 5.67 "
        "across 6 players\n" + worldwide_line(WAVER, 2)))
    e = award_embed("month", 2026, 5, {"solve": [solve]})
    assert e.title == "🏆 May 2026 Awards 🏆" and "Solve of the Month" in e.fields[0].name
    lines = e.fields[0].value.split("\n")
    assert lines[1].endswith("**3.67** better.") and lines[2].startswith("🌍 Worldwide")


def test_wordle_label():
    from utils.awards import wordle_label
    assert wordle_label(1888, "MURKY") == "Wordle #1888 · MURKY"
    assert wordle_label(1888) == "Wordle #1888"


ANSWER_1888 = b'{"id": 1, "solution": "murky", "print_date": "2026-08-20", "days_since_launch": 1888}'


def look_up(body=b"", status=200, error=None):
    """(what fetch_answer(1888) returns, the addresses it asked) for one response.

    Only the connection is replaced: reading and checking the response is the real code.
    """
    import asyncio
    import json
    from unittest import mock

    import aiohttp
    from utils.awards import fetch_answer
    asked = []

    class Response:
        def __init__(self):
            self.status = status

        async def __aenter__(self):
            if error:
                raise error
            return self

        async def __aexit__(self, *_):
            pass

        async def json(self, content_type="application/json"):
            return json.loads(body)

    class Session:
        def __init__(self, timeout):
            assert timeout.total == 5, "an award must not wait long for a decoration"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        def get(self, url):
            asked.append(url)
            return Response()

    with mock.patch.object(aiohttp, "ClientSession", Session):
        return asyncio.run(fetch_answer(1888)), asked


def test_answer_lookup_reads_the_puzzle_of_that_day():
    assert look_up(ANSWER_1888) == (
        "MURKY", ["https://www.nytimes.com/svc/wordle/v2/2026-08-20.json"])


def test_answer_lookup_falls_back_to_none():
    """Whatever goes wrong, the awards are posted without the word."""
    import asyncio

    import aiohttp
    for name, response in {
        "no such day": dict(body=ANSWER_1888, status=404),
        "the site is broken": dict(body=ANSWER_1888, status=500),
        "nothing": dict(body=b""),
        "a web page": dict(body=b"<html>Are you a robot?</html>"),
        "cut off": dict(body=ANSWER_1888[:40]),
        "not an object": dict(body=b'["murky"]'),
        "another puzzle": dict(body=ANSWER_1888.replace(b"1888", b"1889")),
        "no puzzle number": dict(body=b'{"solution": "murky"}'),
        "no word": dict(body=b'{"days_since_launch": 1888}'),
        "an empty word": dict(body=ANSWER_1888.replace(b"murky", b"")),
        "not a word": dict(body=ANSWER_1888.replace(b"murky", b"<b>1</b>")),
        "a number": dict(body=ANSWER_1888.replace(b'"murky"', b"7")),
        "too slow": dict(error=asyncio.TimeoutError()),
        "no connection": dict(error=aiohttp.ClientConnectionError("refused")),
        "no name server": dict(error=OSError("Name or service not known")),
    }.items():
        answer, asked = look_up(**response)
        assert answer is None and len(asked) == 1, (name, answer)


def test_messages_respect_embed_caps():
    import discord
    from cogs.period_awards import chunk_embeds
    embeds = [discord.Embed(description="x" * 1000) for _ in range(13)]
    batches = chunk_embeds(embeds)
    assert sum(len(b) for b in batches) == 13
    assert all(len(b) <= 10 and sum(len(e) for e in b) <= 6000 for b in batches)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
    print("\nAll award field checks passed.")
