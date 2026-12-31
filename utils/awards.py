"""Period award calculations, shared by the quarterly and yearly awards.

Eleven awards are computed over a completed period and announced on the first
summary of the next one:

  champion     — weighted composite across average, crowns, solve, participation
  average      — best (lowest) average, subject to a games floor
  uncontended  — most solo first places
  solve        — most impressive single day, relative to everyone else that day
  metronome    — lowest spread of scores, i.e. never a disaster round
  improved     — biggest drop in average from the first half to the second
  world        — furthest below the world's average on the puzzles they played
  streak       — longest consecutive run of days played
  aces         — everyone who solved in a single guess (a roll-call, not a winner)
  best_month   — strongest calendar month inside the period
  hardest      — the day the group collectively struggled most (no player)

A tie is shared: everyone level on the figure an award announces wins it.

Every query is scoped to the current era, excludes banned users, and honours
voided wordles, matching the rest of the leaderboards.
"""
import datetime
import math
import re

import aiohttp
import discord

import config
from utils import worldwide
from utils.admin_helpers import (
    NOT_VOIDED_SQL, load_voided_sets, open_puzzles, wordle_date_for_number,
)
from utils.guild_context import current
from utils.i18n import mark, month_and_year, month_name, t
from utils.leaderboard import FAIL_PENALTY
from utils.range_filters import quarter_bounds, quarter_of
from utils.worldwide import worldwide_line

# The single source of truth for award categories: order, emoji and labels.
#
# Three label columns, because the two surfaces have different room. The
# announcement embed (also used by /quarterly_champions and /yearly_champions)
# covers one period and can spell it out; /award_history and /award_winners pack
# every period into one embed and need the compact form. Anything iterating awards should walk this table rather than keep its own
# list, or a new award silently goes missing from one of the two.
#
#      category, emoji, quarter label, year label, compact label
FIELDS = (
    ("champion", "🏆", "Champion", "Champion", "Champion"),
    ("average", "📊", "Best Average", "Best Average", "Best Average"),
    ("uncontended", "🥇", "Most Uncontended Crowns", "Most Uncontended Crowns",
     "Most Uncontended"),
    ("solve", "🧠", "Solve of the Quarter", "Solve of the Year", "Best Solve"),
    ("aces", "⭐", "1/6 Solves", "1/6 Solves", "1/6 Solves"),
    ("metronome", "🎯", "The Metronome", "The Metronome", "The Metronome"),
    ("improved", "📈", "Most Improved", "Most Improved", "Most Improved"),
    ("world", "🌍", "Beat the World", "Beat the World", "Beat the World"),
    ("streak", "🔥", "Longest Streak", "Longest Streak", "Longest Streak"),
    ("best_month", "📅", "Best Month of the Quarter", "Best Month of the Year",
     "Best Month"),
    ("hardest", "💀", "Hardest Wordle of the Quarter", "Hardest Wordle of the Year",
     "Hardest Wordle"),
)

# The monthly post has these two alone.
MONTH_LABELS = {"solve": mark("Solve of the Month"),
                "hardest": mark("Hardest Wordle of the Month")}

# (category, emoji, compact label) in announcement order, for the listing cogs.
COMPACT_FIELDS = tuple((c, emoji, compact) for c, emoji, _, _, compact in FIELDS)

# ── period arithmetic ─────────────────────────────────────────────────────────

# quarter_of and quarter_bounds are imported from utils.range_filters, which
# owns the date-window arithmetic shared with the season filters.


def year_bounds(year: int):
    """Return (start, end) dates for a calendar year; end is exclusive."""
    return datetime.date(year, 1, 1), datetime.date(year + 1, 1, 1)


def previous_quarter(d: datetime.date):
    """The (year, quarter) immediately before the one containing `d`."""
    q = quarter_of(d)
    return (d.year - 1, 4) if q == 1 else (d.year, q - 1)


def previous_year(d: datetime.date) -> int:
    return d.year - 1


def quarter_eligible(year: int, quarter: int) -> bool:
    """Awards start at QUARTERLY_FIRST_* and run every quarter after.

    No upper bound, so all four quarters fire every year from then on. Each is
    announced on the first day of the following quarter, which puts a Q4
    announcement in the next calendar year.
    """
    return (year, quarter) >= (
        config.QUARTERLY_FIRST_YEAR,
        config.QUARTERLY_FIRST_QUARTER,
    )


def year_eligible(year: int) -> bool:
    return year >= config.YEARLY_FIRST_YEAR


def _scope(alias="s"):
    return (
        f"{alias}.user_id NOT IN (SELECT user_id FROM banned_users) "
        f"AND {NOT_VOIDED_SQL.format(alias=alias)} "
        f"AND {alias}.wordle_number >= {int(current().era_start_wordle)}"
    )


def _one_each(rows):
    """The first row for each player, for awards one player can tie with themselves."""
    first = {}
    for r in rows:
        first.setdefault(r["user_id"], r)
    return list(first.values())


async def best_average(conn, start, end, min_games):
    """Lowest average over the period, subject to the games floor."""
    return await conn.fetch(
        f"""
        SELECT * FROM (SELECT s.user_id, MAX(s.username) AS username,
               ROUND(AVG(COALESCE(s.attempts, {FAIL_PENALTY}))::numeric, 2) AS metric,
               COUNT(*) AS games_played
        FROM scores s
        WHERE {_scope()} AND s.date >= $1 AND s.date < $2
        GROUP BY s.user_id
        HAVING COUNT(*) >= {int(min_games)}
        ORDER BY metric ASC FETCH FIRST 1 ROW WITH TIES) best
        ORDER BY games_played DESC, user_id
        """,
        start, end,
    )


async def most_uncontended(conn, start, end):
    """Most solo first places. No games floor — the count is the achievement."""
    return await conn.fetch(
        f"""
        SELECT * FROM (SELECT s.user_id, MAX(s.username) AS username,
               COUNT(DISTINCT s.wordle_number) AS metric,
               (SELECT COUNT(*) FROM scores sc
                WHERE sc.user_id = s.user_id AND sc.date >= $1 AND sc.date < $2
                  AND {_scope('sc')}) AS games_played
        FROM uncontended_crowns s
        WHERE {_scope()} AND s.date >= $1 AND s.date < $2
        GROUP BY s.user_id
        ORDER BY metric DESC FETCH FIRST 1 ROW WITH TIES) best
        ORDER BY games_played DESC, user_id
        """,
        start, end,
    )


# Per-day delta of a player against everyone else who played that day.
# X/6 counts as FAIL_PENALTY so a day of failures makes a low score shine.
_SOLVE_CTE = f"""
    WITH day AS (
        SELECT s.wordle_number, s.user_id, s.username, s.date, s.attempts,
               COALESCE(s.attempts, {FAIL_PENALTY})::numeric AS eff
        FROM scores s
        WHERE {{scope}} AND s.date >= $1 AND s.date < $2
    ), agg AS (
        SELECT wordle_number, SUM(eff) AS total, COUNT(*) AS players
        FROM day GROUP BY wordle_number
    ), rated AS (
        SELECT day.user_id, day.username, day.date, day.wordle_number, day.attempts,
               agg.players - 1 AS others,
               (agg.total - day.eff) / NULLIF(agg.players - 1, 0) AS others_avg,
               ((agg.total - day.eff) / NULLIF(agg.players - 1, 0)) - day.eff AS delta
        FROM day JOIN agg USING (wordle_number)
        WHERE agg.players - 1 >= {{min_others}}
    )
"""


def _solve_cte():
    return _SOLVE_CTE.format(scope=_scope(), min_others=int(config.SOLVE_MIN_OTHERS))


async def best_solve(conn, start, end):
    """The single most impressive day, measured against that day's field."""
    return _one_each(await conn.fetch(
        _solve_cte() + """
        SELECT * FROM (SELECT user_id, username, date, wordle_number, attempts, others,
               ROUND(others_avg, 2) AS others_avg,
               ROUND(delta, 2) AS metric
        FROM rated
        ORDER BY metric DESC FETCH FIRST 1 ROW WITH TIES) best
        ORDER BY attempts ASC NULLS LAST, others DESC, date, user_id
        """,
        start, end,
    ))


async def ace_solves(conn, start, end):
    """Everyone who solved in a single guess. A roll-call, not a contest.

    1/6 is the rarest result in the game — two in the whole era so far — and
    they are usually by different players, so crowning one winner would bury
    the others.
    """
    return await conn.fetch(
        f"""
        SELECT s.user_id, MAX(s.username) AS username, COUNT(*) AS n
        FROM scores s
        WHERE {_scope()} AND s.attempts = 1 AND s.date >= $1 AND s.date < $2
        GROUP BY s.user_id
        ORDER BY n DESC, MAX(s.username) ASC
        """,
        start, end,
    )


async def metronome(conn, start, end, min_games):
    """Lowest spread of scores — never a disaster round.

    Population stddev, not sample, so a player is measured on the games they
    actually played rather than as a sample of some larger set.
    """
    return await conn.fetch(
        f"""
        SELECT * FROM (SELECT s.user_id, MAX(s.username) AS username,
               ROUND(STDDEV_POP(COALESCE(s.attempts, {FAIL_PENALTY}))::numeric, 2) AS metric,
               ROUND(AVG(COALESCE(s.attempts, {FAIL_PENALTY}))::numeric, 2) AS avg_att,
               COUNT(*) AS games_played
        FROM scores s
        WHERE {_scope()} AND s.date >= $1 AND s.date < $2
        GROUP BY s.user_id
        HAVING COUNT(*) >= {int(min_games)}
        ORDER BY metric ASC FETCH FIRST 1 ROW WITH TIES) best
        ORDER BY avg_att, games_played DESC, user_id
        """,
        start, end,
    )


async def most_improved(conn, start, end, min_games):
    """Biggest drop in average from the first half of the period to the second.

    Each half needs its own floor, otherwise a player with two games in the
    first half and a good second half wins on noise.
    """
    midpoint = start + datetime.timedelta(days=(end - start).days // 2)
    half_floor = max(5, int(min_games) // 3)
    return await conn.fetch(
        f"""
        SELECT * FROM (SELECT s.user_id, MAX(s.username) AS username,
               ROUND(AVG(COALESCE(s.attempts, {FAIL_PENALTY}))
                     FILTER (WHERE s.date < $3)::numeric, 2) AS first_half,
               ROUND(AVG(COALESCE(s.attempts, {FAIL_PENALTY}))
                     FILTER (WHERE s.date >= $3)::numeric, 2) AS second_half,
               COUNT(*) AS games_played,
               ROUND((AVG(COALESCE(s.attempts, {FAIL_PENALTY})) FILTER (WHERE s.date < $3)
                    - AVG(COALESCE(s.attempts, {FAIL_PENALTY})) FILTER (WHERE s.date >= $3)
                     )::numeric, 2) AS metric
        FROM scores s
        WHERE {_scope()} AND s.date >= $1 AND s.date < $2
        GROUP BY s.user_id
        HAVING COUNT(*) FILTER (WHERE s.date < $3) >= {half_floor}
           AND COUNT(*) FILTER (WHERE s.date >= $3) >= {half_floor}
        ORDER BY metric DESC NULLS LAST FETCH FIRST 1 ROW WITH TIES) best
        ORDER BY second_half, user_id
        """,
        start, end, midpoint,
    )


async def beat_the_world(conn, start, end, min_games):
    """Furthest below the average of players everywhere, on the puzzles each one played.
    Skipping the hard days helps a plain average. It doesn't help here."""
    return await conn.fetch(
        f"""
        SELECT * FROM (SELECT s.user_id, MAX(s.username) AS username,
               ROUND(AVG(COALESCE(s.attempts, {FAIL_PENALTY}))::numeric, 2) AS average,
               ROUND(AVG(w.average), 2) AS world,
               ROUND(AVG(w.average), 2)
                 - ROUND(AVG(COALESCE(s.attempts, {FAIL_PENALTY}))::numeric, 2) AS metric,
               COUNT(*) AS games_played
        FROM scores s JOIN puzzle_results w USING (wordle_number)
        WHERE {_scope()} AND s.date >= $1 AND s.date < $2
        GROUP BY s.user_id
        HAVING COUNT(*) >= {int(min_games)}
        ORDER BY metric DESC FETCH FIRST 1 ROW WITH TIES) best
        WHERE metric > 0
        ORDER BY games_played DESC, user_id
        """,
        start, end,
    )


def _longest_run(numbers, voided):
    """Longest run of consecutive wordles, treating voided days as bridgeable
    rather than streak-breaking — matching calculate_streak's rule."""
    nums = sorted(set(numbers))
    if not nums:
        return 0
    best = run = 1
    for prev, nxt in zip(nums, nums[1:]):
        if set(range(prev + 1, nxt)) <= voided:
            run += 1
        else:
            run = 1
        best = max(best, run)
    return best


async def longest_streak(conn, start, end):
    """Longest unbroken run of days played inside the window."""
    rows = await conn.fetch(
        f"""
        SELECT s.user_id, MAX(s.username) AS username,
               array_agg(DISTINCT s.wordle_number) AS wordles
        FROM scores s
        WHERE {_scope()} AND s.date >= $1 AND s.date < $2
        GROUP BY s.user_id
        """,
        start, end,
    )
    if not rows:
        return []
    voided_for = await load_voided_sets(conn)
    runs = [{"user_id": r["user_id"], "username": r["username"],
             "metric": _longest_run(r["wordles"], voided_for(r["user_id"])),
             "games_played": len(r["wordles"])} for r in rows]
    longest = max(r["metric"] for r in runs)
    return sorted((r for r in runs if r["metric"] == longest), key=lambda r: r["user_id"])


async def best_month(conn, start, end):
    """The single best calendar month by average inside the period."""
    rows = await conn.fetch(
        f"""
        SELECT s.user_id, MAX(s.username) AS username,
               EXTRACT(YEAR FROM s.date)::int AS yr,
               EXTRACT(MONTH FROM s.date)::int AS mon,
               ROUND(AVG(COALESCE(s.attempts, {FAIL_PENALTY}))::numeric, 2) AS metric,
               COUNT(*) AS games_played
        FROM scores s
        WHERE {_scope()} AND s.date >= $1 AND s.date < $2
        GROUP BY s.user_id, yr, mon
        ORDER BY metric ASC, games_played DESC, s.user_id ASC
        """,
        start, end,
    )
    floors, best = {}, []
    for r in rows:
        if best and r["metric"] != best[0]["metric"]:
            break
        month = (r["yr"], r["mon"])
        if month not in floors:
            floors[month] = await monthly_min_games(conn, *month)
        if r["games_played"] >= floors[month]:
            best.append(r)
    return _one_each(best)


async def hardest_wordle(conn, start, end):
    """The day the group collectively struggled most. Not a player award."""
    return await conn.fetchrow(
        f"""
        SELECT s.wordle_number, MIN(s.date) AS date,
               ROUND(AVG(COALESCE(s.attempts, {FAIL_PENALTY}))::numeric, 2) AS metric,
               COUNT(*) AS players,
               COUNT(*) FILTER (WHERE s.attempts IS NULL) AS fails
        FROM scores s
        WHERE {_scope()} AND s.date >= $1 AND s.date < $2
        GROUP BY s.wordle_number
        HAVING COUNT(*) >= {int(config.SOLVE_MIN_OTHERS) + 1}
        ORDER BY metric DESC, fails DESC, players DESC, s.wordle_number ASC
        LIMIT 1
        """,
        start, end,
    )


def _normalise(value, low, high, invert=False):
    """Min-max to 0-100. A uniform field gives everyone 100, which is
    rank-neutral — it cannot change the ordering either way."""
    if high == low:
        return 100.0
    scaled = (value - low) / (high - low) * 100.0
    return 100.0 - scaled if invert else scaled


async def champion(conn, start, end, min_games):
    """Weighted composite across average, crowns, uncontended, solve, games."""
    base = await conn.fetch(
        f"""
        SELECT s.user_id, MAX(s.username) AS username, COUNT(*) AS games,
               AVG(COALESCE(s.attempts, {FAIL_PENALTY}))::numeric AS avg_att
        FROM scores s
        WHERE {_scope()} AND s.date >= $1 AND s.date < $2
        GROUP BY s.user_id
        HAVING COUNT(*) >= {int(min_games)}
        """,
        start, end,
    )
    if not base:
        return []

    crowns = {
        r["user_id"]: r["n"]
        for r in await conn.fetch(
            f"""SELECT s.user_id, COUNT(DISTINCT s.wordle_number) AS n FROM crowns s
                WHERE {_scope()} AND s.date >= $1 AND s.date < $2
                GROUP BY s.user_id""",
            start, end,
        )
    }
    uncons = {
        r["user_id"]: r["n"]
        for r in await conn.fetch(
            f"""SELECT s.user_id, COUNT(DISTINCT s.wordle_number) AS n
                FROM uncontended_crowns s
                WHERE {_scope()} AND s.date >= $1 AND s.date < $2
                GROUP BY s.user_id""",
            start, end,
        )
    }
    solves = {
        r["user_id"]: float(r["best"])
        for r in await conn.fetch(
            _solve_cte() + """
            SELECT user_id, MAX(delta) AS best FROM rated GROUP BY user_id
            """,
            start, end,
        )
        if r["best"] is not None
    }

    field = [
        {
            "user_id": r["user_id"],
            "username": r["username"],
            "games": int(r["games"]),
            "avg": float(r["avg_att"]),
            "crowns": int(crowns.get(r["user_id"], 0)),
            "uncons": int(uncons.get(r["user_id"], 0)),
            "solve": solves.get(r["user_id"], 0.0),
        }
        for r in base
    ]

    keys = ("avg", "crowns", "uncons", "solve", "games")
    low = {k: min(p[k] for p in field) for k in keys}
    high = {k: max(p[k] for p in field) for k in keys}
    w = config.CHAMPION_WEIGHTS

    for p in field:
        parts = {
            "avg": _normalise(p["avg"], low["avg"], high["avg"], invert=True),
            "crowns": _normalise(p["crowns"], low["crowns"], high["crowns"]),
            "uncons": _normalise(p["uncons"], low["uncons"], high["uncons"]),
            "solve": _normalise(p["solve"], low["solve"], high["solve"]),
            "games": _normalise(p["games"], low["games"], high["games"]),
        }
        p["score"] = round(sum(parts[k] * w[k] / 100 for k in keys), 1)

    field.sort(key=lambda p: (-p["score"], p["avg"], -p["games"], p["user_id"]))
    return [p for p in field if p["score"] == field[0]["score"]]


async def available_days(conn, start, end):
    """Distinct wordle days with scores in the window, era-scoped.

    Used to size the yearly floor: year windows vary (2026 is era-scoped to
    1 May-31 Dec, later years are full) so a fixed number cannot serve both.
    Deriving from real days also absorbs any day the group missed.
    """
    return await conn.fetchval(
        f"""
        SELECT COUNT(DISTINCT s.wordle_number) FROM scores s
        WHERE {_scope()} AND s.date >= $1 AND s.date < $2
        """,
        start, end,
    ) or 0


async def attendance_floor(conn, start, end):
    """Games floor for a window: ATTENDANCE_FRACTION of the days actually played.

    Sized on real days, so a server that joined halfway through can still have
    winners. MIN_AWARD_GAMES stops a two-day-old server crowning someone.
    """
    days = await available_days(conn, start, end)
    return max(int(config.MIN_AWARD_GAMES),
               math.ceil(days * float(config.ATTENDANCE_FRACTION)))


async def quarterly_min_games(conn, start, end):
    fixed = current().quarterly_min_games
    return fixed if fixed is not None else await attendance_floor(conn, start, end)


async def monthly_min_games(conn, year, month):
    fixed = current().monthly_min_games
    if fixed is not None:
        return fixed
    start = datetime.date(year, month, 1)
    end = datetime.date(year + month // 12, month % 12 + 1, 1)
    return await attendance_floor(conn, start, end)


async def puzzle_awards(conn, start, end):
    """The best solve and the hardest day, with the answer and how the world did. Like
    compute_awards, which includes these; the monthly post announces them alone."""
    awards = {}
    solves = await best_solve(conn, start, end)
    if solves:
        # Only for the ones there is room to name, however many tied.
        days = list(dict.fromkeys(w["wordle_number"] for w in solves))[:MAX_NAMED]
        facts = {n: await puzzle_facts(conn, n) for n in days}
        awards["solve"] = []
        for w in solves:
            label, stats = facts.get(w["wordle_number"], (wordle_label(w["wordle_number"]), None))
            shown = "X" if w["attempts"] is None else w["attempts"]
            detail = t("{result}/6 on {puzzle} ({date}) — the rest of the group averaged "
                       "{average} across {n} players", result=shown, puzzle=label,
                       date=w["date"], average=w["others_avg"], n=w["others"])
            awards["solve"].append({
                "user_id": w["user_id"], "username": w["username"],
                "metric": w["metric"], "games_played": None,
                "detail": f"{detail}\n{worldwide_line(stats, w['attempts'])}".rstrip()})

    hard = await hardest_wordle(conn, start, end)
    if hard is not None:
        label, stats = await puzzle_facts(conn, hard["wordle_number"])
        detail = t("{puzzle} ({date}) — the group averaged {average} with {fails} fails "
                   "across {n} players", puzzle=label, date=hard["date"],
                   average=hard["metric"], fails=hard["fails"], n=hard["players"])
        awards["hardest"] = [{
            "user_id": None, "username": None,
            "metric": hard["metric"], "games_played": hard["players"],
            "detail": f"{detail}\n{worldwide_line(stats)}".rstrip()}]
    return awards


async def compute_awards(conn, start, end, min_games):
    """Return {category: [a record per winner]} for the window; categories with no
    winner are omitted so the caller can simply skip announcing them."""
    awards = {}

    def award(category, winners, metric, detail):
        if winners:
            awards[category] = [
                {"user_id": w["user_id"], "username": w["username"], "metric": w[metric],
                 "games_played": w.get("games_played", w.get("games")), "detail": detail(w)}
                for w in winners]

    award("average", await best_average(conn, start, end, min_games), "metric",
          lambda w: t("{average} average over {games} games",
                      average=w["metric"], games=w["games_played"]))

    award("uncontended", await most_uncontended(conn, start, end), "metric",
          lambda w: t("{n} uncontended crowns", n=w["metric"]))

    award("champion", await champion(conn, start, end, min_games), "score", lambda w: t(
        "{score}/100 — {average} avg, {crowns} crowns, {solo} uncontended, "
        "best solve +{solve}, {games} games", score=w["score"], average=f"{w['avg']:.2f}",
        crowns=w["crowns"], solo=w["uncons"], solve=f"{w['solve']:.2f}", games=w["games"]))

    aces = await ace_solves(conn, start, end)
    if aces:
        roll_call = ", ".join(
            f"<@{r['user_id']}>" + (f" ×{r['n']}" if r["n"] > 1 else "")
            for r in aces
        )
        awards["aces"] = [{
            "user_id": None, "username": None,
            "metric": sum(r["n"] for r in aces), "games_played": len(aces),
            "detail": roll_call,
        }]

    award("metronome", await metronome(conn, start, end, min_games), "metric", lambda w: t(
        "most consistent scorer — results typically land within {spread} of their "
        "{average} average, over {games} games", spread=w["metric"],
        average=w["avg_att"], games=w["games_played"]))

    improved = await most_improved(conn, start, end, min_games)
    award("improved", [w for w in improved if w["metric"] is not None and w["metric"] > 0],
          "metric", lambda w: t("{before} → {after}, an improvement of {gap}", before=w["first_half"],
                              after=w["second_half"], gap=w["metric"]))

    award("world", await beat_the_world(conn, start, end, min_games), "metric", lambda w: t(
        "{average} average, when the world averaged {world} on the same {n} puzzles",
        average=w["average"], world=w["world"], n=w["games_played"]))

    award("streak", await longest_streak(conn, start, end), "metric",
          lambda w: t("{n} days in a row", n=w["metric"]))

    award("best_month", await best_month(conn, start, end), "metric", lambda w: t(
        "{average} average in {month} over {games} games", average=w["metric"],
        month=month_name(w["mon"]), games=w["games_played"]))

    awards.update(await puzzle_awards(conn, start, end))
    return awards


async def fetch_answer(wordle_number):
    """The day's answer from the NYT's public Wordle feed, or None.

    Only decoration for the awards that name a puzzle, so any failure (network,
    timeout, unexpected payload) quietly falls back to no word.
    """
    day = wordle_date_for_number(wordle_number)
    url = f"https://www.nytimes.com/svc/wordle/v2/{day.isoformat()}.json"
    try:
        timeout = aiohttp.ClientTimeout(total=5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(content_type=None)
        if data.get("days_since_launch") != wordle_number:
            return None
        word = data.get("solution")
        return word.upper() if isinstance(word, str) and word.isalpha() else None
    except Exception:
        return None


def wordle_label(wordle_number, answer=None):
    """`Wordle #1888 · MURKY`, or just the number when the word is unknown."""
    base = f"Wordle #{wordle_number}"
    return f"{base} · {answer}" if answer else base


async def puzzle_facts(conn, wordle_number):
    """(label with its answer, worldwide results). Neither while someone, somewhere can
    still be playing it: a period can end here while its last puzzle is open further west."""
    if wordle_number >= open_puzzles()[0]:
        return wordle_label(wordle_number), None
    world = await worldwide.results(conn, wordle_number)
    answer = world["answer"] if world else await fetch_answer(wordle_number)
    return wordle_label(wordle_number, answer), world


async def record_awards(conn, period_type, year, period, awards):
    """Persist awards. Idempotent: re-running never duplicates or overwrites.

    `period` is the quarter number, or 0 for a whole year.
    """
    given = {r["category"] for r in await conn.fetch(
        "SELECT category FROM period_awards WHERE period_type = $1 AND year = $2 AND period = $3",
        period_type, year, period)}
    await conn.executemany(
        """
        INSERT INTO period_awards
            (period_type, year, period, category, user_id, username,
             metric, detail, games_played)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
        """,
        [(period_type, year, period, category, a["user_id"], a["username"],
          a["metric"], a["detail"], a["games_played"])
         for category, winners in awards.items() if category not in given for a in winners],
    )


def period_label(period_type, year, period):
    if period_type == "month":
        return month_and_year(year, period)
    return t("Q{quarter} {year}", quarter=period, year=year) if period_type == "quarter" else str(year)


# A trailing blank line on every field. Discord stacks non-inline fields with
# almost no gap, which read as one cluttered block.
SPACER = "\n​"


# In a big server hundreds can tie, for example on a perfect streak. Discord allows 1024
# characters in a field and 6000 in a message.
MAX_NAMED = 10
MAX_FIELD = 500


def name_all(who, joiner=", "):
    """`A, B, C`, or the first few `and 40 more`."""
    if len(who) > MAX_NAMED:
        return t("{names} and {n} more", names=", ".join(who[:MAX_NAMED]),
                 n=f"{len(who) - MAX_NAMED:,}")
    return ", ".join(who[:-1]) + joiner + who[-1] if len(who) > 1 else who[0]


def _credit(winners, text):
    """Every winner, then what they did. Tied players it is identical for share a line."""
    groups = {}
    for a in winners:
        groups.setdefault(text(a), []).append(f"<@{a['user_id']}>")
    lines, left = [], len(winners)
    for did, who in groups.items():
        line = f"{name_all(who)} — {did}"
        if lines and len("\n".join(lines)) + len(line) > MAX_FIELD:
            break
        lines.append(line)
        left -= len(who)
    if left:
        lines.append(t("…and {n} more", n=f"{left:,}"))
    return "\n".join(lines)


def award_embed(period_type, year, period, awards):
    """One embed carrying every award won. Returns None if nothing qualified."""
    if not awards:
        return None
    label = period_label(period_type, year, period)
    embed = discord.Embed(
        title=t("🏆 {period} Awards 🏆", period=label),
        description=t("Congratulations to the winners of {period}!", period=label),
        color=0xF1C40F,
    )

    def solve(a):
        # Split the detail so the day and the comparison sit on their own
        # lines, matching how the Hardest Wordle award reads.
        group, _, worldwide = a["detail"].partition("\n")
        where, _, versus = group.partition(" — ")
        return (f"{where}\n{versus[:1].upper()}{versus[1:]} — "
                + t("**{gap}** better.", gap=a["metric"])
                + (f"\n{worldwide}" if worldwide else ""))

    did = {
        "champion": lambda a: (f"**{round(float(a['metric']), 1)}/100**\n"
                               f"{a['detail'].split('—', 1)[1].strip()}"),
        "average": lambda a: t("**{average}** over {games} games",
                               average=a["metric"], games=a["games_played"]),
        "uncontended": lambda a: t("**{n}** solo first places", n=a["metric"]),
        "solve": solve,
        "metronome": lambda a: t(
            "the most consistent scorer in the group.\n"
            "Results typically land within **{spread}** of their own average — very few "
            "disaster days ({games} games).", spread=a["metric"], games=a["games_played"]),
        "world": lambda a: t("**{gap}** better than the world", gap=a["metric"])
        + f"\n{a['detail']}",
        "streak": lambda a: t("**{n}** days in a row", n=a["metric"]),
    }
    for category, emoji, quarter_name, year_name, _compact in FIELDS:
        winners = awards.get(category)
        if not winners:
            continue
        name = year_name if period_type == "year" else quarter_name
        if period_type == "month":
            name = MONTH_LABELS.get(category, name)
        if category == "aces":
            a = winners[0]
            text = {
                ("quarter", True): mark("Solved in a single guess — the only one all quarter. Take a bow. 🎉"),
                ("quarter", False): mark("Solved in a single guess — **{n}** times this quarter. Take a bow. 🎉"),
                ("year", True): mark("Solved in a single guess — the only one all year. Take a bow. 🎉"),
                ("year", False): mark("Solved in a single guess — **{n}** times this year. Take a bow. 🎉"),
            }[period_type, a["metric"] == 1]
            value = f"{name_all(a['detail'].split(', '))}\n{t(text, n=a['metric'])}"
        elif category == "hardest":
            # No player: this award describes the day itself.
            value = winners[0]["detail"]
        else:
            value = _credit(winners, did.get(category, lambda a: a["detail"]))
        embed.add_field(name=f"{emoji} {t(name)}", value=value + SPACER, inline=False)
    # Stored categories FIELDS no longer lists (a retired award) still show,
    # rather than silently vanishing from the history.
    known = {f[0] for f in FIELDS}
    for category, winners in awards.items():
        if category not in known:
            embed.add_field(name=f"• {category.replace('_', ' ').title()}",
                            value=winners[0]["detail"] + SPACER, inline=False)
    return embed


def champion_message(period_type, year, period, winners):
    """The line that congratulates a quarter's or a year's champion by name."""
    who = name_all([f"<@{w['user_id']}>" for w in winners], t(" and "))
    text = (mark("🏆 Congratulations to {who}, **Champion of {period}**, with a score of "
                 "**{score}/100** over {games} games! 🎉") if len(winners) == 1
            else mark("🏆 Congratulations to {who}, **Champions of {period}**, with a score of "
                      "**{score}/100**! 🎉"))
    return t(text, who=who, period=period_label(period_type, year, period),
             score=round(float(winners[0]["metric"]), 1), games=winners[0]["games_played"])


MENTION = re.compile(r"<@(\d+)>")


def award_tally(rows):
    """{category: {user_id: [period labels]}} across every stored award row.

    Rows need period_type, year, period, category, user_id, detail. Aces is a
    roll-call, so every mentioned player is credited. Hardest describes a day,
    not a player, so it is left out.
    """
    tally = {}
    for r in rows:
        if r["category"] == "hardest":
            continue
        label = period_label(r["period_type"], r["year"], r["period"])
        winners = ([int(m) for m in MENTION.findall(r["detail"] or "")]
                   if r["user_id"] is None else [r["user_id"]])
        for uid in winners:
            tally.setdefault(r["category"], {}).setdefault(uid, []).append(label)
    return tally
