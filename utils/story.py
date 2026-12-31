"""The one line that says what was special about a day."""
from discord.utils import escape_markdown

from utils.admin_helpers import NOT_VOIDED_SQL, load_voided_set
from utils.awards import name_all
from utils.i18n import t

LOOK_BACK = 400     # days of crowns
RUN = 3             # crowns in a row worth mentioning
DROUGHT = 30        # days without one
FEW = 3             # players needed before "everyone" or "nobody" means something


def tell(results, crowns, wordle_number, ranks=None, before=None, voided=(), names=None):
    """The day's story, or "" for an ordinary day. The first that fits is told.

    `results` is {player: attempts or None}, `crowns` {puzzle: {players}}, `ranks` and
    `before` {player: place in the season} after and before this day.
    """
    ranks, before, names = ranks or {}, before or {}, names or {}

    def who(players):
        return name_all([f"**{escape_markdown(names.get(p) or str(p))}**"
                         for p in sorted(players)], t(" and "))

    def run(player, day):
        """Crowns in a row up to `day`, stepping over voided days."""
        length = 0
        while day in voided or player in crowns.get(day, ()):
            length += day not in voided
            day -= 1
        return length

    winners = crowns.get(wordle_number, set())
    solved = [a for a in results.values() if a is not None]

    if len(results) >= FEW and not solved:
        return t("💀 Nobody solved this one.")

    leaders, led = ({p for p, place in table.items() if place == 1} for table in (ranks, before))
    if len(leaders) == 1 and led and not leaders & led:
        return t("📈 {name} takes first place from {others}.", name=who(leaders), others=who(led))

    if winners:
        runs = {p: run(p, wordle_number - 1)
                for day in crowns if day < wordle_number for p in crowns[day] - winners}
        loser = max(runs, key=lambda p: (runs[p], -p), default=None)
        if loser is not None and runs[loser] >= RUN:
            return t("⚔️ {name}'s crown run is over after {n} days, ended by {winners}.",
                     name=who([loser]), n=runs[loser], winners=who(winners))

    if len(winners) == 1:
        winner, = winners
        if len(before) > FEW and before.get(winner) == max(before.values()) and winner not in led:
            return t("🎯 An upset: {name}, last in the standings, takes the crown alone.",
                     name=who(winners))
        earlier = [day for day in crowns if day < wordle_number and winner in crowns[day]]
        if earlier and wordle_number - max(earlier) >= DROUGHT:
            return t("👑 {name} wins a first crown in {n} days.", name=who(winners),
                     n=wordle_number - max(earlier))

    if len(results) >= FEW and len(solved) == len(results) and max(solved) <= 3:
        return t("✨ Everyone got it in {n} or fewer.", n=max(solved))

    runs = {p: run(p, wordle_number) for p in winners}
    if runs and max(runs.values()) >= RUN:
        longest = max(runs.values())
        return t("👑 {name}: {n} crowns in a row.",
                 name=who([p for p in runs if runs[p] == longest]), n=longest)
    return ""


async def daily_story(conn, wordle_number, ranks, before):
    """`ranks` and `before` as in tell(). `before` is empty when it was another season."""
    voided = await load_voided_set(conn)
    if wordle_number in voided:
        return ""
    allowed = ("s.user_id NOT IN (SELECT user_id FROM banned_users) "
               f"AND {NOT_VOIDED_SQL.format(alias='s')}")
    today = await conn.fetch(
        f"SELECT s.user_id, s.username, s.attempts FROM scores s "
        f"WHERE s.wordle_number = $1 AND {allowed}", wordle_number)
    held = await conn.fetch(
        f"SELECT s.user_id, s.username, s.wordle_number FROM crowns s "
        f"WHERE s.wordle_number BETWEEN $1 AND $2 AND {allowed} ORDER BY s.wordle_number",
        wordle_number - LOOK_BACK, wordle_number)
    crowns, names = {}, {}
    for r in held:
        crowns.setdefault(r["wordle_number"], set()).add(r["user_id"])
        names[r["user_id"]] = r["username"]
    names.update({r["user_id"]: r["username"] for r in ranks})
    names.update({r["user_id"]: r["username"] for r in today})
    return tell({r["user_id"]: r["attempts"] for r in today}, crowns, wordle_number,
                {r["user_id"]: r["rank"] for r in ranks}, before, voided, names)
