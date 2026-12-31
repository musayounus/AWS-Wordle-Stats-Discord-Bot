"""Achievements, worked out from a player's results every time they are asked for.

Nothing is stored, so corrected, voided, deleted and imported results are always right,
and old results can't set off a flood of posts: the daily post names only what was
reached on the very puzzle it reports.
"""
from collections import Counter

from discord.utils import escape_markdown

from utils.admin_helpers import NOT_VOIDED_SQL, load_voided_sets, open_puzzles
from utils.i18n import mark, t

# key, emoji, name, how to get it, what is counted, how many it takes
ACHIEVEMENTS = (
    ("games_10", "🌱", mark("Regular"), mark("Play 10 games"), "games", 10),
    ("games_100", "💯", mark("Centurion"), mark("Play 100 games"), "games", 100),
    ("games_365", "📆", mark("Full Circle"), mark("Play 365 games"), "games", 365),
    ("games_1000", "🗿", mark("Legend"), mark("Play 1,000 games"), "games", 1000),
    ("streak_7", "🔥", mark("Warming Up"), mark("Play 7 days in a row"), "streak", 7),
    ("streak_30", "🌋", mark("On Fire"), mark("Play 30 days in a row"), "streak", 30),
    ("streak_100", "🚀", mark("Unstoppable"), mark("Play 100 days in a row"), "streak", 100),
    ("streak_365", "🌟", mark("Every Single Day"), mark("Play 365 days in a row"), "streak", 365),
    ("two", "✌️", mark("Two Good"), mark("Solve one in 2 guesses"), "twos", 1),
    ("one", "🎯", mark("Hole in One"), mark("Solve one in 1 guess"), "ones", 1),
    ("sixes", "😅", mark("Too Close"), mark("Solve 10 on the last guess"), "sixes", 10),
    ("clean", "🛡️", mark("Unbreakable"), mark("Solve 50 in a row without a fail"), "clean", 50),
    ("repeat", "🔁", mark("Broken Record"), mark("Get the same score 5 games in a row"), "same", 5),
    ("bounce", "🪃", mark("Bounce Back"), mark("Solve one in 3 or fewer right after a fail"), "bounce", 1),
    ("crown", "👑", mark("First Crown"), mark("Win a crown"), "crowns", 1),
    ("crowns_50", "🏰", mark("Royalty"), mark("Win 50 crowns"), "crowns", 50),
    ("hat_trick", "🎩", mark("Hat-Trick"), mark("Win a crown 3 days in a row"), "crown_run", 3),
    ("solo_10", "🐺", mark("Lone Wolf"), mark("Win 10 crowns alone"), "solo", 10),
    ("world", "🌍", mark("World Class"), mark("Beat the world's average 5 games in a row"), "world_run", 5),
    ("giant", "⚔️", mark("Giant Slayer"),
     mark("Solve one in 3 or fewer when the world averages 5 or more"), "giants", 1),
)

MAX_ANNOUNCED = 5


def progress(results, crowns=(), solo=(), world=None, voided=()):
    """({key: the puzzle it was earned on}, {counter: where it stands now}).

    `results` maps puzzle numbers to attempts, None for a fail. `world` maps them to the
    world's average. Voided days neither break a run nor count towards one.
    """
    world, voided = world or {}, set(voided)
    waiting = {}
    for key, _, _, _, counter, goal in ACHIEVEMENTS:
        waiting.setdefault(counter, []).append((goal, key))
    now, earned = Counter(), {}

    def reach(counter, value, puzzle):
        now[counter] = value
        goals = waiting[counter]        # smallest goal first, as in the table
        while goals and value >= goals[0][0]:
            earned[goals.pop(0)[1]] = puzzle

    def follows(before, puzzle):
        return before is not None and set(range(before + 1, puzzle)) <= voided

    played = crowned = previous = None
    for n in sorted(set(results) | set(crowns)):
        if n in crowns:
            reach("crowns", now["crowns"] + 1, n)
            reach("crown_run", now["crown_run"] + 1 if follows(crowned, n) else 1, n)
            crowned = n
            if n in solo:
                reach("solo", now["solo"] + 1, n)
        if n not in results:
            continue
        attempts = results[n]
        reach("games", now["games"] + 1, n)
        reach("streak", now["streak"] + 1 if follows(played, n) else 1, n)
        reach("clean", now["clean"] + 1 if attempts else 0, n)
        reach("same", (now["same"] + 1 if attempts == previous else 1) if attempts else 0, n)
        for guesses, counter in ((1, "ones"), (2, "twos"), (6, "sixes")):
            if attempts == guesses:
                reach(counter, now[counter] + 1, n)
        good = attempts is not None and attempts <= 3
        if good and played is not None and previous is None:
            reach("bounce", now["bounce"] + 1, n)
        if n in world:
            beaten = attempts is not None and attempts < world[n]
            reach("world_run", now["world_run"] + 1 if beaten else 0, n)
            if good and world[n] >= 5:
                reach("giants", now["giants"] + 1, n)
        played, previous = n, attempts
    return earned, now


async def for_players(conn, user_ids):
    """{user_id: progress()} for each of these players, over everything they ever played."""
    async def rows(table, columns):
        return await conn.fetch(
            f"SELECT s.user_id, {columns} FROM {table} s WHERE s.user_id = ANY($1::bigint[]) "
            f"AND s.user_id NOT IN (SELECT user_id FROM banned_users) "
            f"AND {NOT_VOIDED_SQL.format(alias='s')}", list(user_ids))

    results, crowns, solo = {}, {}, {}
    for r in await rows("scores", "s.wordle_number, s.attempts"):
        results.setdefault(r["user_id"], {})[r["wordle_number"]] = r["attempts"]
    for table, held in (("crowns", crowns), ("uncontended_crowns", solo)):
        for r in await rows(table, "s.wordle_number"):
            held.setdefault(r["user_id"], set()).add(r["wordle_number"])
    world = {r["wordle_number"]: r["average"]
             for r in await conn.fetch("SELECT wordle_number, average FROM puzzle_results")}
    voided_for = await load_voided_sets(conn)
    found, oldest_open = {}, open_puzzles()[0]
    for uid in user_ids:
        played, voided = results.get(uid, {}), voided_for(uid)
        earned, now = progress(played, crowns.get(uid, ()), solo.get(uid, ()), world, voided)
        # As in calculate_streak: a streak is over once a missed puzzle is over everywhere.
        if played and any(n not in voided for n in range(max(played) + 1, oldest_open)):
            now["streak"] = 0
        found[uid] = earned, now
    return found


async def new_achievements(conn, wordle_number):
    """The lines announcing what was unlocked on this puzzle, or ""."""
    names = {r["user_id"]: r["username"] for r in await conn.fetch(
        "SELECT user_id, username FROM scores WHERE wordle_number = $1 ORDER BY user_id",
        wordle_number)}
    lines = []
    for uid, (earned, _) in (await for_players(conn, names)).items():
        for key, emoji, name, how, _, _ in ACHIEVEMENTS:
            if earned.get(key) == wordle_number:
                lines.append(t("🏅 {who} unlocked {emoji} **{name}**: {how}",
                               who=f"**{escape_markdown(names[uid])}**", emoji=emoji,
                               name=t(name), how=t(how)))
    if len(lines) > MAX_ANNOUNCED:
        lines[MAX_ANNOUNCED:] = [t("…and {n} more", n=len(lines) - MAX_ANNOUNCED)]
    return "\n".join(lines)
