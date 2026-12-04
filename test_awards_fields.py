"""Self-check for the single award-field table.

Run: python test_awards_fields.py

The announcement embed and the /quarterly_champions listing both walk FIELDS.
The point of one table is that a new award cannot appear in one surface and go
missing from the other, and that the compact labels stay compact.
"""
from utils.awards import COMPACT_FIELDS, FIELDS

EXPECTED = (
    "champion", "average", "uncontended", "solve", "aces",
    "metronome", "improved", "streak", "best_month", "hardest",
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
        _row("hardest", None, "Wordle #1888 · ||MURKY|| (2026-08-20)"),
    ]
    t = award_tally(rows)
    assert t["champion"] == {1: ["Q3 2026", "Q4 2026"], 2: ["2026"]}
    assert t["aces"] == {1: ["Q3 2026"], 3: ["Q3 2026"]}
    assert "hardest" not in t


def test_embed_fields_are_spaced_and_unknown_categories_show():
    from utils.awards import SPACER, award_embed
    awards = {
        "champion": dict(user_id=1, metric=88.0999999, games_played=75,
                         detail="88.1/100 — 3.88 avg, 75 games"),
        "streak": dict(user_id=2, metric=92, games_played=92, detail="92 days"),
        "unbroken": dict(user_id=3, metric=5, games_played=5, detail="retired award"),
    }
    e = award_embed("quarter", 2026, 3, awards)
    assert all(f.value.endswith(SPACER) for f in e.fields)
    assert "**88.1/100**" in e.fields[0].value
    assert e.fields[-1].name == "• Unbroken"


def test_wordle_label():
    from utils.awards import wordle_label
    assert wordle_label(1888, "MURKY") == "Wordle #1888 · ||MURKY||"
    assert wordle_label(1888) == "Wordle #1888"


def test_answer_lookup_falls_back_to_none():
    """A day the feed has no puzzle for must not break the awards."""
    import asyncio
    from utils.awards import fetch_answer
    assert asyncio.run(fetch_answer(-5000)) is None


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
