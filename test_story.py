"""Self-check for the daily story and achievements, from plain numbers.

Run: python test_story.py
"""
from utils.achievements import ACHIEVEMENTS, progress
from utils.story import tell

A, B, C, D = 1, 2, 3, 4
NAMES = {A: "Ann", B: "Bo_b", C: "Cy", D: "Di"}


def story(results, crowns, **more):
    return tell(results, crowns, 100, names=NAMES, **more)


def test_a_crown_run_ends():
    held = {97: {A}, 98: {A}, 99: {A, B}, 100: {B}}
    assert story({A: 4, B: 3}, held) == (
        "⚔️ **Ann**'s crown run is over after 3 days, ended by **Bo\\_b**.")
    assert story({A: 4, B: 3}, {**held, 97: {C}}) == "", "two days is no run"
    assert "after 3 days" in story({A: 4, B: 3}, {96: {A}, 97: {A}, 99: {A}, 100: {B}}, voided={98})


def test_a_crown_run_goes_on():
    assert story({A: 3}, {98: {A}, 99: {A}, 100: {A}}) == "👑 **Ann**: 3 crowns in a row."
    both = {n: {A, C} for n in (98, 99, 100)}
    assert story({A: 3, C: 3}, both) == "👑 **Ann** and **Cy**: 3 crowns in a row."


def test_the_lead_changes():
    assert story({A: 2}, {100: {A}}, ranks={A: 1, C: 2}, before={A: 2, C: 1}) == (
        "📈 **Ann** takes first place from **Cy**.")
    assert story({A: 2}, {100: {A}}, ranks={A: 1, C: 1}, before={A: 2, C: 1}) == "", "only level"
    assert story({A: 2}, {100: {A}}, ranks={A: 1, C: 2}, before={}) == "", "a new season"


def test_an_upset_and_a_drought():
    places = {A: 1, B: 2, C: 3, D: 4}
    assert story({D: 2, A: 4}, {100: {D}}, ranks=places, before=places).startswith("🎯 An upset: **Di**")
    assert story({A: 2}, {60: {A}, 100: {A}}) == "👑 **Ann** wins a first crown in 40 days."
    assert story({A: 2}, {100: {A}}) == "", "a first crown ever is an achievement instead"


def test_the_whole_group():
    assert story({A: None, B: None, C: None}, {}) == "💀 Nobody solved this one."
    assert story({A: 3, B: 2, C: 3}, {100: {B}}) == "✨ Everyone got it in 3 or fewer."
    assert story({A: None, B: None}, {}) == "" and story({}, {}) == ""


def test_counting_and_runs():
    earned, now = progress({n: 4 for n in range(1, 101)})
    assert earned == {"games_10": 10, "games_100": 100, "streak_7": 7, "streak_30": 30,
                      "streak_100": 100, "clean": 50, "repeat": 5}
    assert now["games"] == now["streak"] == 100
    gap = {n: 4 for n in range(1, 9) if n != 5}
    assert "streak_7" not in progress(gap)[0]
    assert progress(gap, voided={5})[0]["streak_7"] == 8, "a voided day is stepped over"


def test_single_results():
    earned, _ = progress({1: None, 2: 3, 3: 2, 4: 1})
    assert {k: earned.get(k) for k in ("bounce", "two", "one")} == {"bounce": 2, "two": 3, "one": 4}
    assert "bounce" not in progress({1: 3})[0], "there was no fail before it"
    assert "clean" not in progress({n: None if n == 30 else 4 for n in range(1, 60)})[0]


def test_crowns_and_the_world():
    earned, _ = progress({n: 3 for n in range(1, 7)}, crowns={2, 3, 4}, solo={4},
                         world={n: 5.0 if n == 6 else 3.5 for n in range(1, 7)})
    assert (earned["crown"], earned["hat_trick"], earned["world"], earned["giant"]) == (2, 4, 5, 6)
    assert "solo_10" not in earned
    assert "world" not in progress({n: 4 for n in range(1, 9)}, world={n: 4.0 for n in range(1, 9)})[0]


def test_the_table_is_sound():
    keys = [a[0] for a in ACHIEVEMENTS]
    assert len(set(keys)) == len(keys) and len({a[2] for a in ACHIEVEMENTS}) == len(keys)
    for counter in {a[4] for a in ACHIEVEMENTS}:
        goals = [a[5] for a in ACHIEVEMENTS if a[4] == counter]
        assert goals == sorted(goals), f"{counter}: progress() expects the smallest goal first"


if __name__ == "__main__":
    import sys
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"ok  {name}")
