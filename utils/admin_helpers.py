"""Shared helpers for admin slash commands.

- Wordle-number validation and date conversion
- Auto-derivation of uncontended_crowns from crowns for a single wordle
"""

import datetime
from typing import Optional
from zoneinfo import ZoneInfo

from utils.guild_context import current


WORDLE_START = datetime.date(2021, 6, 19)


# SQL fragment to exclude voided wordles from any read query over a table `t`
# that has columns `user_id` and `wordle_number`. Usage:
#   AND {NOT_VOIDED_SQL.format(alias='s')}
NOT_VOIDED_SQL = (
    "{alias}.wordle_number NOT IN (SELECT wordle_number FROM voided_wordles) "
    "AND NOT EXISTS ("
    "SELECT 1 FROM voided_user_wordles v "
    "WHERE v.user_id = {alias}.user_id AND v.wordle_number = {alias}.wordle_number"
    ")"
)


def utcnow() -> datetime.datetime:
    """The time now. Everything that depends on the clock asks here, so tests can set it."""
    return datetime.datetime.now(datetime.timezone.utc)


def wordle_today() -> datetime.date:
    """Today's date on the current server's clock (UTC until it sets a timezone)."""
    return utcnow().astimezone(ZoneInfo(current().tz_name)).date()


def current_wordle_number(today: Optional[datetime.date] = None) -> int:
    """Today's Wordle number, in the server's timezone.

    Summaries are numbered from their local day, so this must use the
    same clock. Using the host clock (UTC) left this one behind the newest
    stored wordle for the last few hours of every local day, which silently
    dropped that day from streaks and made admin commands reject it as future.
    """
    if today is None:
        today = wordle_today()
    return (today - WORDLE_START).days


def open_puzzles(at: Optional[datetime.datetime] = None) -> tuple:
    """(oldest, newest) puzzle that someone, somewhere can be playing at this moment.

    A puzzle opens at each player's own midnight, so it is live for 50 hours: from
    midnight in UTC+14 until the day ends in UTC-12. Players don't share the server's
    clock, so whether a result is too early or too late is a question for these two.
    """
    at = (at or utcnow()).astimezone(datetime.timezone.utc)
    return tuple(((at + datetime.timedelta(hours=h)).date() - WORDLE_START).days
                 for h in (-12, 14))


async def reject_bad_wordle(interaction, wordle_number: int) -> bool:
    """Validate a wordle number, replying and returning True if it is bad.

    Usage, at the top of any admin command taking a wordle number:
        if await reject_bad_wordle(interaction, wordle_number):
            return
    """
    err = validate_wordle_number(wordle_number)
    if err:
        await interaction.response.send_message(f"❌ {err}", ephemeral=True)
        return True
    return False


def wordle_date_for_number(wordle_number: int) -> datetime.date:
    return WORDLE_START + datetime.timedelta(days=wordle_number)


def validate_wordle_number(wordle_number: int) -> Optional[str]:
    if wordle_number < 0:
        return "Wordle number cannot be negative."
    if wordle_number > open_puzzles()[1]:
        return (
            f"Wordle number {wordle_number} is in the future "
            f"(today's Wordle is #{current_wordle_number()})."
        )
    return None


async def load_voided_set(conn, user_id: Optional[int] = None) -> set:
    """Return the set of wordle numbers that should be skipped for streak
    purposes: global voids ∪ this user's per-user voids (if user_id given).
    """
    rows = await conn.fetch("SELECT wordle_number FROM voided_wordles")
    voided = {r["wordle_number"] for r in rows}
    if user_id is not None:
        user_rows = await conn.fetch(
            "SELECT wordle_number FROM voided_user_wordles WHERE user_id = $1",
            user_id,
        )
        voided.update(r["wordle_number"] for r in user_rows)
    return voided


async def load_voided_sets(conn):
    """load_voided_set for every player at once, as a function of the user id."""
    everyone, own = await load_voided_set(conn), {}
    for r in await conn.fetch("SELECT user_id, wordle_number FROM voided_user_wordles"):
        own.setdefault(r["user_id"], set()).add(r["wordle_number"])
    return lambda user_id: everyone | own.get(user_id, set())


async def sync_uncontended_for_wordle(conn, wordle_number: int) -> None:
    """Reflect the crowns table's exactly-one-holder rule in uncontended_crowns
    for this single wordle. Deletes any existing uncontended row for the wordle
    and inserts a fresh one only if `crowns` has exactly one holder.
    """
    crowns = await conn.fetch(
        "SELECT user_id, username, date FROM crowns WHERE wordle_number = $1",
        wordle_number,
    )
    await conn.execute(
        "DELETE FROM uncontended_crowns WHERE wordle_number = $1",
        wordle_number,
    )
    if len(crowns) == 1:
        row = crowns[0]
        await conn.execute(
            """
            INSERT INTO uncontended_crowns (user_id, username, wordle_number, date)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (guild_id, user_id, wordle_number) DO NOTHING
            """,
            row["user_id"], row["username"], wordle_number, row["date"],
        )
