"""Self-check for the solve distribution chart: the numbers drawn, not only that it draws.

Run: testing/run.sh -- python test_distribution.py [out.png]

Passing a path also writes a sample chart there, for eyeballing the style.
"""
import contextlib
import sys

from matplotlib.figure import Figure

from cogs.distribution import BAR, FAIL, PEAK, ROWS, render_distribution

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
SAMPLE = {1: 3, 2: 41, 3: 212, 4: 318, 5: 160, 6: 64, None: 29}
GAMES = sum(SAMPLE.values())
AVERAGE = sum((attempts or 7) * games for attempts, games in SAMPLE.items()) / GAMES
SUBTITLE = f"{GAMES} games · avg {AVERAGE:.2f} · 11 players"


@contextlib.contextmanager
def drawn():
    """The figures as they were just before becoming pictures."""
    figures, real = [], Figure.savefig

    def savefig(self, *args, **kwargs):
        figures.append(self)
        return real(self, *args, **kwargs)

    Figure.savefig = savefig
    try:
        yield figures
    finally:
        Figure.savefig = real


def test_the_sample_adds_up():
    assert (GAMES, round(AVERAGE, 2)) == (827, 4.09), (GAMES, AVERAGE)


def test_every_bar_shows_its_own_count():
    with drawn() as figures:
        render_distribution(SAMPLE, "Title", SUBTITLE)
    ax, = figures[0].axes
    expected = [SAMPLE[key] for key, _ in ROWS]
    assert [t.get_text() for t in ax.texts] == [str(n) for n in expected]
    assert [t.get_text() for t in ax.get_yticklabels()] == ["1", "2", "3", "4", "5", "6", "X"]
    # As long as its count, except that a tiny one still has room for its number.
    least = max(expected) * 0.07
    assert [round(p.get_width(), 6) for p in ax.patches] == [round(max(n, least), 6) for n in expected]
    from matplotlib.colors import to_hex
    assert [to_hex(p.get_facecolor()) for p in ax.patches] == [BAR, BAR, BAR, PEAK, BAR, BAR, FAIL]
    assert {"Title", SUBTITLE} <= {t.get_text() for t in figures[0].texts}


def test_world_markers_sit_at_their_share():
    world = {1: 0.0, 2: 0.05, 3: 0.2, 4: 0.3, 5: 0.25, 6: 0.15, None: 0.05}
    with drawn() as figures:
        render_distribution(SAMPLE, "Title", SUBTITLE, world)
    ax, = figures[0].axes
    lines, = ax.collections
    for row, ((key, _), segment) in enumerate(zip(ROWS, lines.get_segments())):
        assert abs(segment[0][0] - world[key] * GAMES) < 1e-6, key
        assert segment[0][1] < row < segment[1][1], key


def test_typical():
    png = render_distribution(SAMPLE, "Solve Distribution · Q3 2026", SUBTITLE)
    assert png.startswith(PNG_SIGNATURE)


def test_missing_rows_are_zero():
    assert render_distribution({4: 5}, "Solve Distribution").startswith(PNG_SIGNATURE)


def test_world_markers():
    # A share of the world far above ours must not run off the chart.
    world = {1: 0.0, 2: 0.05, 3: 0.2, 4: 0.3, 5: 0.25, 6: 0.15, None: 0.05}
    assert render_distribution(SAMPLE, "Solve Distribution", SUBTITLE, world) != \
        render_distribution(SAMPLE, "Solve Distribution", SUBTITLE)
    assert render_distribution({1: 1}, "Solve Distribution", None, world).startswith(PNG_SIGNATURE)


def test_only_fails():
    assert render_distribution({None: 2}, "Solve Distribution").startswith(PNG_SIGNATURE)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"ok  {name}")
    if len(sys.argv) > 1:
        with open(sys.argv[1], "wb") as f:
            f.write(render_distribution(
                SAMPLE, "Solve Distribution · Q3 2026", SUBTITLE,
                {1: 0.0, 2: 0.05, 3: 0.22, 4: 0.34, 5: 0.24, 6: 0.11, None: 0.04}))
        print(f"wrote {sys.argv[1]}")
