"""How players everywhere did on each puzzle.

The numbers are what the NYT's WordleBot shows for its daily sample of players, collected
by engaging-data.com. A copy is kept in `puzzle_results`, so the site is asked about once
a day and past puzzles outlive it. Everything here is optional: with no numbers, whatever
would have shown them says nothing.
"""
import json
import time

import aiohttp

from utils.i18n import t
from utils.leaderboard import FAIL_PENALTY

URL = "https://engaging-data.com/pages/scripts/wordlebot/wordlepuzzles.js"
RETRY_AFTER = 3600
_last_try = None


async def download():
    """The site's whole file as {number: puzzle}. It is a script: `wordlepuzzles={...}`"""
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        async with session.get(URL) as resp:
            resp.raise_for_status()
            text = await resp.text(encoding="utf-8")
    return json.loads(text[text.index("{"):].rstrip("; \r\n"))


def parse_puzzle(raw):
    """A `puzzle_results` row, or None for an entry that doesn't look right."""
    try:
        guesses, solved = [int(p) for p in raw["individual"]], int(raw["cumulative"][5])
        number, players, answer = int(raw["num"]), int(raw["sample"]), raw["answer"].upper()
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return None
    # Percentages are rounded, so six of them can add up to slightly over 100.
    if (len(guesses) != 6 or min(guesses) < 0 or sum(guesses) > 103 or players <= 0
            or not 0 <= solved <= 100 or not answer.isalpha()):
        return None
    failed = max(0, 100 - sum(guesses))
    average = (sum(n * p for n, p in enumerate(guesses, 1)) + FAIL_PENALTY * failed) / 100
    return number, answer, guesses, solved, players, round(average, 2)


async def refresh(conn):
    """Bring our copy up to date. Returns the puzzles read, 0 if the site is no help."""
    global _last_try
    _last_try = time.monotonic()
    try:
        rows = [r for r in map(parse_puzzle, (await download()).values()) if r]
    except Exception as e:
        print(f"⚠️ No worldwide results today: {type(e).__name__}: {e}", flush=True)
        return 0
    await conn.executemany(
        """
        INSERT INTO puzzle_results (wordle_number, answer, guesses, solved, players, average)
        VALUES ($1, $2, $3, $4, $5, $6)
        ON CONFLICT (wordle_number) DO UPDATE
          SET answer = EXCLUDED.answer, guesses = EXCLUDED.guesses, solved = EXCLUDED.solved,
              players = EXCLUDED.players, average = EXCLUDED.average
          WHERE puzzle_results IS DISTINCT FROM EXCLUDED
        """, rows)
    return len(rows)


async def results(conn, wordle_number):
    """One puzzle's row, or None. A puzzle too new for our copy is worth asking for, but
    not every time: many servers' summaries arrive together."""
    query = "SELECT * FROM puzzle_results WHERE wordle_number = $1"
    row = await conn.fetchrow(query, wordle_number)
    if row is None and (_last_try is None or time.monotonic() - _last_try > RETRY_AFTER):
        await refresh(conn)
        row = await conn.fetchrow(query, wordle_number)
    return row


def worldwide_line(row, attempts=None):
    """`🌍 Worldwide (1.8M players): 5.6 average, 70% solved it`, or "" if unknown.

    `attempts` adds how few did as well as the solve being praised.
    """
    if row is None:
        return ""
    line = t("🌍 Worldwide ({players}M players): {average} average, {solved}% solved it",
             players=f"{row['players'] / 1e6:.1f}", average=f"{row['average']:.1f}",
             solved=row["solved"])
    if attempts:
        same = sum(row["guesses"][:attempts])
        if 0 < same < 25:
            line += (t(", only {share}% in {n} or fewer", share=same, n=attempts) if attempts > 1
                     else t(", only {share}% in 1", share=same))
        elif not same:
            line += (t(", fewer than 1% in {n} or fewer", n=attempts) if attempts > 1
                     else t(", fewer than 1% in 1"))
    return line


def group_line(wordle_number, group_average, row):
    """The daily comparison between a server and everyone else."""
    # Compare what is shown, so the difference always adds up for the reader.
    group, world = round(float(group_average), 2), round(float(row["average"]), 1)
    gap = round(world - group, 2)
    verdict = (t("You beat the world by {gap}! 🎉", gap=f"{gap:.2f}") if gap > 0
               else t("The world won by {gap}.", gap=f"{-gap:.2f}") if gap < 0
               else t("Dead level with the world."))
    return t("🌍 Wordle #{number}: your group averaged **{group}**, the world **{world}**.",
             number=wordle_number, group=f"{group:.2f}", world=f"{world:.1f}") + f" {verdict}"
