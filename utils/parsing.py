import re
import datetime
from zoneinfo import ZoneInfo

import discord

import config
from utils.admin_helpers import (
    NOT_VOIDED_SQL,
    WORDLE_START,
    current_wordle_number,
    sync_uncontended_for_wordle,
    validate_wordle_number,
    wordle_date_for_number,
)
from utils.guild_context import current, guild_lock, update_settings
from utils.leaderboard import FAIL_PENALTY, generate_leaderboard_embed
from utils.range_filters import (
    build_era_filter,
    build_window_filter,
    season_for_wordle,
    snapshot_comparable,
)
from utils import awards as awards_mod
from utils.user_resolver import (
    build_cache_from_mentions,
    extract_user_tokens,
    resolve_user,
)

SUMMARY_HEADER = "Here are yesterday's results:"

# The New York Times share text groups thousands ("Wordle 1,418 3/6"); the Discord
# app does not. Some locales use a dot or a narrow space.
RESULT_RE = re.compile(
    r"Wordle\s+(\d{1,3}(?:[,.\u00a0\u202f]?\d{3})*)\s+([1-6X])/6", re.IGNORECASE)


def find_result(text):
    """(wordle_number, attempts) from a shared result, or None. attempts is None for X."""
    m = RESULT_RE.search(text or "")
    if not m:
        return None
    raw = m.group(2).upper()
    return int(re.sub(r"\D", "", m.group(1))), None if raw == "X" else int(raw)


def is_timely(wordle_number, posted_at):
    """True for a puzzle that was live somewhere when the message was posted.

    Players may only paste a current result. Otherwise anyone could post a perfect
    score for every puzzle there has ever been.
    """
    utc_day = (posted_at.astimezone(datetime.timezone.utc).date() - WORDLE_START).days
    return abs(wordle_number - utc_day) <= 1


def summary_local_date(posted_at):
    """The server's calendar date when a daily summary was posted.

    The Wordle app posts shortly after local midnight, so without a timezone the
    nearest midnight gives the day: before 12:00 UTC it is the UTC date, after that
    the local date has already moved on. Matches 620 of the first 621 summaries
    recorded. Only UTC+12 and beyond need /setup to be exact.
    """
    if current().timezone:
        return posted_at.astimezone(ZoneInfo(current().timezone)).date()
    utc = posted_at.astimezone(datetime.timezone.utc)
    return utc.date() + datetime.timedelta(days=1 if utc.hour >= 12 else 0)


async def safe_send(channel, *args, **kwargs):
    """Send, tolerating a channel the bot cannot post in. Scores are already saved."""
    try:
        await channel.send(*args, **kwargs)
    except (discord.Forbidden, discord.NotFound) as e:
        print(f"⚠️ Could not post in channel {getattr(channel, 'id', '?')}: {e}", flush=True)


def output_channel(bot, fallback):
    """Where automatic posts go: the /setup channel, else where the result was."""
    if current().post_channel_id:
        return bot.get_channel(current().post_channel_id) or fallback
    return fallback


async def remember_channel(bot, channel):
    """Note where results are posted, for posts that no message triggers."""
    if current().last_channel_id != channel.id:
        await update_settings(bot.pg_pool, current().guild_id, last_channel_id=channel.id)


async def untracked_users(conn):
    """(banned, opted out) user ids. Neither is recorded."""
    return (
        {r["user_id"] for r in await conn.fetch("SELECT user_id FROM banned_users")},
        {r["user_id"] for r in await conn.fetch("SELECT user_id FROM opt_outs")},
    )


async def store_score(conn, user_id, username, wordle_number, date, attempts, overwrite=True):
    """Write one result to scores and keep fails in step. False if one was already
    there and `overwrite` is off."""
    action = ("DO UPDATE SET attempts = $5, username = $2" if overwrite else "DO NOTHING")
    status = await conn.execute(
        f"""
        INSERT INTO scores (user_id, username, wordle_number, date, attempts)
        VALUES ($1, $2, $3, $4, $5)
        ON CONFLICT (guild_id, user_id, wordle_number) {action}
        """,
        user_id, username, wordle_number, date, attempts,
    )
    if status.endswith(" 0"):
        return False
    if attempts is None:
        await conn.execute(
            """
            INSERT INTO fails (user_id, username, wordle_number, date)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (guild_id, user_id, wordle_number) DO NOTHING
            """,
            user_id, username, wordle_number, date,
        )
    else:
        await conn.execute(
            "DELETE FROM fails WHERE user_id = $1 AND wordle_number = $2",
            user_id, wordle_number,
        )
    return True


async def milestone(conn, user_id, wordle_number, attempts, already_known):
    """A 1/6 or personal-best message for this result, or None."""
    if attempts is None or current().post_mode == "quiet" or config.TESTING_MODE:
        return None
    previous_best = await conn.fetchval(
        """
        SELECT MIN(attempts) FROM scores
        WHERE user_id = $1 AND attempts IS NOT NULL AND wordle_number != $2
        """,
        user_id, wordle_number,
    )
    lively = current().post_mode == "lively"
    # A share is announced when it is posted. Only lively mode repeats it when the
    # summary lists the same result, or calls a first ever game a personal best.
    if already_known and not lively:
        return None
    if attempts == 1:
        return f"This person <@{user_id}> got it in **1/6**... You didn't cheat now, did you?.."
    if previous_best is None and not lively:
        return None
    if previous_best is None or attempts < previous_best:
        return f"<@{user_id}> just beat their personal best with **{attempts}/6**. Good Job 👍"
    return None


def calculate_streak(wordles, current_wordle=None, voided=None):
    """Count consecutive Wordles played up to current_wordle.

    `voided` is a set of wordle numbers that should be skipped entirely —
    they neither break a streak nor count toward one. Covers both globally
    voided wordles and per-user voids.
    """
    if current_wordle is None:
        current_wordle = current_wordle_number()
    voided = voided or set()
    played = {w for w in wordles if w <= current_wordle and w not in voided}
    if not played:
        return 0

    # effective_current = largest non-voided wordle ≤ current_wordle.
    effective_current = current_wordle
    while effective_current > 0 and effective_current in voided:
        effective_current -= 1
    if effective_current <= 0:
        return 0

    # Find the most recent played wordle (skipping voids doesn't matter —
    # played set already excludes voids). Streak is live only if it's
    # effective_current or the day before (after skipping voids).
    latest_played = max(played)
    day_before = effective_current - 1
    while day_before > 0 and day_before in voided:
        day_before -= 1
    if latest_played < day_before:
        return 0

    # Walk backwards from latest_played, counting played days and skipping
    # voided numbers (they don't break the chain).
    streak = 0
    cursor = latest_played
    while cursor > 0 and cursor in played:
        streak += 1
        cursor -= 1
        while cursor > 0 and cursor in voided:
            cursor -= 1
    return streak


def _get_effective_user(message):
    """For bot-authored slash-command results (e.g., Wordle APP /share),
    return the invoking user from interaction metadata. Otherwise the author.
    """
    if not message.author.bot:
        return message.author
    meta = getattr(message, "interaction_metadata", None) or getattr(message, "interaction", None)
    user = getattr(meta, "user", None) if meta is not None else None
    if user is None:
        return message.author
    if message.guild is not None:
        member = message.guild.get_member(user.id)
        if member is not None:
            return member
    return user


def extract_message_text(message):
    """Collect a message's displayable text across plain content, embed
    title/description, and Components V2 trees (Container > Section/TextDisplay).
    Needed because Components V2 messages (e.g., Wordle APP /share) leave
    `message.content` empty and carry text inside nested components.
    """
    parts = []
    if message.content:
        parts.append(message.content)
    for e in message.embeds:
        if e.title:
            parts.append(e.title)
        if e.description:
            parts.append(e.description)

    def _walk(c):
        content = getattr(c, "content", None)
        if isinstance(content, str) and content:
            parts.append(content)
        for attr in ("children", "components"):
            sub = getattr(c, attr, None)
            if isinstance(sub, (list, tuple)):
                for s in sub:
                    _walk(s)
        accessory = getattr(c, "accessory", None)
        if accessory is not None:
            _walk(accessory)

    for c in getattr(message, "components", None) or []:
        _walk(c)
    return "\n".join(parts)


async def parse_wordle_message(bot, message, overwrite=True):
    """Record a shared or pasted result. True if it was stored."""
    found = find_result(extract_message_text(message))
    if not found:
        return False
    wordle_number, attempts = found
    err = validate_wordle_number(wordle_number)
    if err:
        print(f"[parse_wordle_message] rejected wn={wordle_number} from {message.author}: {err}", flush=True)
        return False
    user = _get_effective_user(message)

    async with bot.pg_pool.acquire() as conn:
        banned, opted_out = await untracked_users(conn)
        if user.id in banned or user.id in opted_out:
            return False
        already_known = await conn.fetchval(
            "SELECT 1 FROM scores WHERE user_id = $1 AND wordle_number = $2",
            user.id, wordle_number,
        )
        stored = await store_score(
            conn, user.id, user.display_name, wordle_number,
            wordle_date_for_number(wordle_number), attempts, overwrite=overwrite,
        )
        if not stored:
            return False
        note = await milestone(conn, user.id, wordle_number, attempts, already_known)

    await remember_channel(bot, message.channel)
    if note:
        await safe_send(message.channel, note)
    return True


async def record_summary(conn, message, *, overwrite=True, crown_fallback=False):
    """Store one daily summary from the official app.

    Returns (wordle_number, notes, scores stored), or None if this message was already
    processed. /import uses the same path, with `overwrite` off so it never replaces a
    recorded score, and `crown_fallback` on for old summaries that marked no winner.
    """
    summary_lines = message.content.strip().splitlines()
    local_date = summary_local_date(message.created_at)
    tentative_wordle = (local_date - datetime.timedelta(days=1) - WORDLE_START).days
    summary_pattern = re.compile(r"(\d|X)/6:\s+(.*)")

    streak_match = re.search(r"(\d+)\s*day streak", message.content)
    group_streak = int(streak_match.group(1)) if streak_match else None

    async with conn.transaction():
        # Idempotency: if we've already processed this message, skip entirely.
        existing = await conn.fetchval(
            "SELECT wordle_number FROM summary_log WHERE message_id = $1",
            message.id,
        )
        if existing is not None:
            return None

        # Anchor the number on the play date, never on the last stored number.
        # The previous version chained off MAX(wordle_number), so any one-off
        # bump fed into the next day's calculation and the offset could only
        # grow — it reached +5 before the 2026-09 resync migration.
        wordle_number = tentative_wordle
        claimed = await conn.fetchrow(
            """
            SELECT group_streak FROM summary_log
            WHERE wordle_number = $1 ORDER BY posted_at LIMIT 1
            """,
            tentative_wordle,
        )
        if claimed is not None:
            # This day is already recorded, so this is a second summary. Either:
            #   * the Wordle app posting tomorrow's results late tonight, once a
            #     player in a later timezone triggers the next puzzle — the group
            #     streak continues the series, so it really is the next wordle; or
            #   * a duplicate summary source, whose group streak restarts from 1 —
            #     same day, so let its results merge into the day already recorded
            #     instead of inventing a new one.
            prev_streak = claimed["group_streak"]
            if (
                group_streak is not None
                and prev_streak is not None
                and group_streak == prev_streak + 1
            ):
                wordle_number = tentative_wordle + 1

        # Hard ceiling: a summary can never describe a puzzle that has not
        # happened yet. This is the backstop that makes unbounded drift
        # impossible even if the group-streak signal is missing or wrong.
        wordle_number = min(wordle_number, current_wordle_number(local_date))
        date = wordle_date_for_number(wordle_number)

        cache = build_cache_from_mentions(message)

        results = []
        unresolved = []
        for line in summary_lines:
            match = summary_pattern.search(line)
            if not match:
                continue
            raw_attempt = match.group(1)
            attempts = None if raw_attempt.upper() == "X" else int(raw_attempt)
            user_section = match.group(2)
            for token in extract_user_tokens(user_section):
                uid, uname = await resolve_user(
                    message.guild, token, cache=cache, conn=conn
                )
                if uid is None:
                    unresolved.append(token[1])
                    continue
                results.append((uid, uname, attempts))

        if unresolved:
            print(
                f"⚠️ Wordle #{wordle_number}: skipped {len(unresolved)} "
                f"unresolvable token(s): {unresolved}",
                flush=True,
            )
        if not results:
            # Worth noticing: if Discord ever changes the format, every server
            # goes quiet at once and this is the only trace.
            print(f"⚠️ Summary {message.id} yielded no scores. Format change?", flush=True)

        crown_users = []
        for line in summary_lines:
            if line.startswith("👑"):
                for token in extract_user_tokens(line):
                    uid, uname = await resolve_user(
                        message.guild, token, cache=cache, conn=conn
                    )
                    if uid is None:
                        continue
                    crown_users.append((uid, uname))
        if crown_fallback and not crown_users:
            best = min((a for _, _, a in results if a is not None), default=None)
            if best is not None:
                crown_users = [(uid, uname) for uid, uname, a in results if a == best]

        banned, opted_out = await untracked_users(conn)
        notes, stored = [], 0
        for user_id, username, attempts in results:
            if user_id in banned or user_id in opted_out:
                continue
            already_known = await conn.fetchval(
                "SELECT 1 FROM scores WHERE user_id = $1 AND wordle_number = $2",
                user_id, wordle_number,
            )
            if await store_score(conn, user_id, username, wordle_number, date,
                                 attempts, overwrite=overwrite):
                stored += 1
            note = await milestone(conn, user_id, wordle_number, attempts, already_known)
            if note:
                notes.append(note)

        for uid, uname in crown_users:
            if uid in opted_out:
                continue
            await conn.execute("""
                INSERT INTO crowns (user_id, username, wordle_number, date)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT DO NOTHING
            """, uid, uname, wordle_number, date)

        # Counted before opt-outs are dropped: sharing first place with someone
        # who is not tracked is still sharing it.
        if len(crown_users) == 1 and crown_users[0][0] not in opted_out:
            solo_id, solo_name = crown_users[0]
            await conn.execute("""
                INSERT INTO uncontended_crowns (user_id, username, wordle_number, date)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (guild_id, user_id, wordle_number) DO NOTHING
            """, solo_id, solo_name, wordle_number, date)

        await log_day(conn, message.id, message.created_at, wordle_number, group_streak)
    return wordle_number, notes, stored


async def log_day(conn, message_id, posted_at, wordle_number, group_streak=None):
    await conn.execute(
        """
        INSERT INTO summary_log (message_id, posted_at, wordle_number, group_streak)
        VALUES ($1, $2, $3, $4)
        ON CONFLICT (guild_id, message_id) DO NOTHING
        """,
        message_id, posted_at, wordle_number, group_streak,
    )


async def parse_summary_message(bot, message):
    if SUMMARY_HEADER not in (message.content or ""):
        return
    # Only accept summaries from the official Wordle Discord app — ignore
    # anyone else posting the same header text (admin tests, copy-paste, etc).
    if message.author.id != config.OFFICIAL_WORDLE_BOT_ID:
        return

    async with guild_lock(current().guild_id):
        async with bot.pg_pool.acquire() as conn:
            recorded = await record_summary(conn, message)
        if recorded is None:
            return
        wordle_number, notes, _ = recorded
        await remember_channel(bot, message.channel)
        await post_day_results(
            bot, output_channel(bot, message.channel),
            wordle_number, message.id, message.created_at,
            summary_local_date(message.created_at), notes,
        )


async def award_missing_crowns(conn, up_to_wordle):
    """Crown the best solvers of finished days that no official summary covered."""
    await conn.execute(
        """
        WITH open_days AS (
            SELECT wordle_number, MIN(attempts) AS best FROM scores
            WHERE attempts IS NOT NULL AND wordle_number <= $1
              AND user_id NOT IN (SELECT user_id FROM banned_users)
              AND wordle_number NOT IN (SELECT wordle_number FROM summary_log)
              AND wordle_number NOT IN (SELECT wordle_number FROM crowns)
            GROUP BY wordle_number
        )
        INSERT INTO crowns (user_id, username, wordle_number, date)
        SELECT s.user_id, s.username, s.wordle_number, s.date
        FROM scores s JOIN open_days d
          ON d.wordle_number = s.wordle_number AND d.best = s.attempts
        WHERE s.user_id NOT IN (SELECT user_id FROM banned_users)
        ON CONFLICT DO NOTHING
        """,
        up_to_wordle,
    )


async def close_day(bot, now=None):
    """Finish yesterday for a server that pastes results instead of using the app.

    Crowns, the leaderboard post and every award hang off the official summary. A
    server that never gets one is closed out at noon the next day, when the puzzle is
    over everywhere. True if there was a day to close.
    """
    settings = current()
    now = now or datetime.datetime.now(datetime.timezone.utc)
    local = now.astimezone(ZoneInfo(settings.tz_name))
    if not settings.allow_paste or local.hour < 12:
        return False
    wordle_number = current_wordle_number(local.date()) - 1

    async with guild_lock(settings.guild_id):
        async with bot.pg_pool.acquire() as conn:
            if not await conn.fetchval(
                """
                SELECT EXISTS (SELECT 1 FROM scores WHERE wordle_number = $1)
                   AND NOT EXISTS (SELECT 1 FROM summary_log WHERE wordle_number = $1)
                """,
                wordle_number,
            ):
                return False
            async with conn.transaction():
                await award_missing_crowns(conn, wordle_number)
                await sync_uncontended_for_wordle(conn, wordle_number)
                # No message to key on, so the day itself is the id. Negative, so it
                # can never collide with a Discord one.
                await log_day(conn, -wordle_number, now, wordle_number)
        channel = bot.get_channel(settings.post_channel_id or settings.last_channel_id or 0)
        await post_day_results(bot, channel, wordle_number, -wordle_number, now,
                               local.date(), [])
    return True


async def post_day_results(bot, channel, wordle_number, message_id, posted_at,
                           local_today, notes):
    """Rank the finished day, record any awards that are due, and post the results.

    `channel` may be None when there is nowhere to post: everything is still recorded.
    """
    settings = current()
    async with bot.pg_pool.acquire() as conn:
        # Snapshot the ranking and diff it against the latest prior snapshot, so
        # the auto-post below can show ⬆️/⬇️ arrows when ranks change.
        #
        # Everything about this post - the snapshot, the board and the arrow
        # gate - is windowed on the season of *this summary's* wordle, not on
        # today. A summary reports yesterday, so on 1 October it covers
        # 30 September and belongs to Q3; windowing on today would rank the
        # brand-new, empty Q4 instead. `summary_window` is passed to
        # generate_leaderboard_embed below so the two cannot drift apart.
        summary_season = season_for_wordle(wordle_number)
        summary_window = (
            dict(quarter=summary_season[1], year=summary_season[0])
            if summary_season else dict(season="all")
        )
        rank_window_filter, _ = build_window_filter(**summary_window)
        rank_era_filter, _ = build_era_filter("current", column="s.wordle_number")
        current_ranks = await conn.fetch(f"""
            SELECT
                s.user_id,
                MAX(s.username) AS username,
                COUNT(*) AS games_played,
                ROUND(AVG(COALESCE(s.attempts, {FAIL_PENALTY}))::numeric, 2) AS avg_attempts,
                RANK() OVER (
                    ORDER BY ROUND(AVG(COALESCE(s.attempts, {FAIL_PENALTY}))::numeric, 2) ASC NULLS LAST,
                             COUNT(*) DESC
                ) AS rank
            FROM scores s
            WHERE s.user_id NOT IN (SELECT user_id FROM banned_users)
              AND {NOT_VOIDED_SQL.format(alias='s')}
              {rank_window_filter} {rank_era_filter}
            GROUP BY s.user_id
        """)

        prior = await conn.fetch(
            """
            SELECT user_id, rank, wordle_number
            FROM leaderboard_snapshots
            WHERE wordle_number = (
                SELECT MAX(wordle_number) FROM leaderboard_snapshots
                WHERE wordle_number < $1
            )
            """,
            wordle_number,
        )
        prior_by_user = {r["user_id"]: r["rank"] for r in prior}

        # A snapshot from an earlier season ranked a different set of games, so
        # diffing against it would show every player swinging wildly on the
        # first day of a season. Drop the arrows for that one post instead.
        deltas = {}
        if prior and snapshot_comparable(prior[0]["wordle_number"], summary_season):
            for r in current_ranks:
                yr = prior_by_user.get(r["user_id"])
                if yr is None:
                    continue
                d = yr - r["rank"]
                if d != 0:
                    deltas[r["user_id"]] = d

        if current_ranks:
            await conn.executemany(
                """
                INSERT INTO leaderboard_snapshots
                    (wordle_number, user_id, rank, avg_attempts, games_played)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (guild_id, wordle_number, user_id) DO UPDATE
                  SET rank = EXCLUDED.rank,
                      avg_attempts = EXCLUDED.avg_attempts,
                      games_played = EXCLUDED.games_played
                """,
                [
                    (wordle_number, r["user_id"], r["rank"],
                     r["avg_attempts"], r["games_played"])
                    for r in current_ranks
                ],
            )

        ranks_changed = bool(deltas) and bool(prior_by_user)

        # Post the all-time leaderboard only on the first summary of each ISO
        # week (server-local), so the daily repost doesn't spam the channel.
        posted_this_week = await conn.fetchval(
            """
            SELECT 1 FROM summary_log
            WHERE message_id <> $1
              AND date_trunc('week', (posted_at AT TIME ZONE $2)::date)
                  = date_trunc('week', ($3::timestamptz AT TIME ZONE $2)::date)
            LIMIT 1
            """,
            message_id, settings.tz_name, posted_at,
        )

        # First summary of a new calendar month (server-local) → post previous
        # month's leaderboard with the monthly games floor and crown the winner.
        posted_this_month = await conn.fetchval(
            """
            SELECT 1 FROM summary_log
            WHERE message_id <> $1
              AND date_trunc('month', (posted_at AT TIME ZONE $2)::date)
                  = date_trunc('month', ($3::timestamptz AT TIME ZONE $2)::date)
            LIMIT 1
            """,
            message_id, settings.tz_name, posted_at,
        )

        # First summary of a new calendar quarter (server-local) → the four
        # quarterly awards for the quarter that just ended.
        posted_this_quarter = await conn.fetchval(
            """
            SELECT 1 FROM summary_log
            WHERE message_id <> $1
              AND date_trunc('quarter', (posted_at AT TIME ZONE $2)::date)
                  = date_trunc('quarter', ($3::timestamptz AT TIME ZONE $2)::date)
            LIMIT 1
            """,
            message_id, settings.tz_name, posted_at,
        )

        # First summary of a new calendar year (server-local) → the same four
        # awards over the year that just ended.
        posted_this_year = await conn.fetchval(
            """
            SELECT 1 FROM summary_log
            WHERE message_id <> $1
              AND date_trunc('year', (posted_at AT TIME ZONE $2)::date)
                  = date_trunc('year', ($3::timestamptz AT TIME ZONE $2)::date)
            LIMIT 1
            """,
            message_id, settings.tz_name, posted_at,
        )

        award_embeds = []

        if not posted_this_quarter:
            q_year, q_num = awards_mod.previous_quarter(local_today)
            # Starts at Q3 2026; every quarter after that, indefinitely.
            if awards_mod.quarter_eligible(q_year, q_num):
                start, end = awards_mod.quarter_bounds(q_year, q_num)
                floor = await awards_mod.quarterly_min_games(conn, start, end)
                won = await awards_mod.compute_awards(conn, start, end, floor)
                if won:
                    await awards_mod.record_awards(conn, "quarter", q_year, q_num, won)
                    award_embeds.append(
                        awards_mod.award_embed("quarter", q_year, q_num, won)
                    )

        if not posted_this_year:
            y = awards_mod.previous_year(local_today)
            if awards_mod.year_eligible(y):
                start, end = awards_mod.year_bounds(y)
                # Proportional floor: year windows vary in length, so it is
                # derived from the days actually available in the window.
                floor = await awards_mod.attendance_floor(conn, start, end)
                won = await awards_mod.compute_awards(conn, start, end, floor)
                if won:
                    await awards_mod.record_awards(conn, "year", y, 0, won)
                    award_embeds.append(awards_mod.award_embed("year", y, 0, won))

        prev_winner = None
        prev_year = prev_month_num = None
        if not posted_this_month:
            last_of_prev = local_today.replace(day=1) - datetime.timedelta(days=1)
            prev_year, prev_month_num = last_of_prev.year, last_of_prev.month
            # Era cutover: skip the recap for any month entirely in the legacy
            # era (April 2026 and earlier). First real monthly recap lands at
            # the start of June 2026 covering May 2026.
            if (prev_year, prev_month_num) <= (2026, 4):
                prev_year = prev_month_num = None
            else:
                month_floor = await awards_mod.monthly_min_games(
                    conn, prev_year, prev_month_num)
                prev_winner = await conn.fetchrow(
                    f"""
                    SELECT
                        s.user_id,
                        MAX(s.username) AS username,
                        ROUND(AVG(COALESCE(s.attempts, {FAIL_PENALTY}))::numeric, 2) AS avg_attempts,
                        COUNT(*) AS games_played
                    FROM scores s
                    WHERE s.user_id NOT IN (SELECT user_id FROM banned_users)
                      AND {NOT_VOIDED_SQL.format(alias='s')}
                      AND s.wordle_number >= {int(settings.era_start_wordle)}
                      AND EXTRACT(YEAR FROM s.date) = $1
                      AND EXTRACT(MONTH FROM s.date) = $2
                    GROUP BY s.user_id
                    HAVING COUNT(*) >= {int(month_floor)}
                    ORDER BY avg_attempts ASC, games_played DESC, s.user_id ASC
                    LIMIT 1
                    """,
                    prev_year, prev_month_num,
                )
                if prev_winner is not None:
                    await conn.execute(
                        """
                        INSERT INTO monthly_winners
                            (year, month, user_id, username, avg_attempts, games_played)
                        VALUES ($1, $2, $3, $4, $5, $6)
                        ON CONFLICT (guild_id, year, month) DO NOTHING
                        """,
                        prev_year, prev_month_num,
                        prev_winner["user_id"], prev_winner["username"],
                        prev_winner["avg_attempts"], prev_winner["games_played"],
                    )

    if config.TESTING_MODE or channel is None:
        return

    if settings.post_mode == "lively":
        for note in notes:
            await safe_send(channel, note)
    elif notes:
        await safe_send(channel, "\n".join(notes)[:2000])

    # Lively servers already see the board after every share, so the daily one is
    # kept for days it changed, plus once a week. Balanced posts it once a day.
    if settings.post_mode == "balanced" or (
        settings.post_mode == "lively" and (ranks_changed or not posted_this_week)
    ):
        embed = await generate_leaderboard_embed(bot, deltas=deltas, **summary_window)
        await safe_send(channel, embed=embed)

    if not posted_this_month and prev_winner is not None:
        month_name = datetime.date(prev_year, prev_month_num, 1).strftime("%B %Y")
        monthly_embed = await generate_leaderboard_embed(
            bot, year=prev_year, month=prev_month_num,
            min_games=month_floor,
        )
        await safe_send(channel, embed=monthly_embed)
        await safe_send(
            channel,
            f"🏆 Congratulations to <@{prev_winner['user_id']}> for taking "
            f"**1st place in {month_name}** with an average of "
            f"**{prev_winner['avg_attempts']}** over {prev_winner['games_played']} games! 🎉"
        )

    # Quarter and year boundaries are also month boundaries, so these land
    # after the monthly recap on the same day: quarter first, then year.
    for embed in award_embeds:
        await safe_send(channel, embed=embed)