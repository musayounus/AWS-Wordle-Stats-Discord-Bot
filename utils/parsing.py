import re
import datetime
from zoneinfo import ZoneInfo

import discord

import config
from utils.admin_helpers import (
    NOT_VOIDED_SQL,
    WORDLE_START,
    current_wordle_number,
    open_puzzles,
    validate_wordle_number,
    wordle_date_for_number,
)
from utils.guild_context import current, guild_lock, update_settings
from utils.i18n import mark, t
from utils.leaderboard import FAIL_PENALTY, generate_leaderboard_embed
from utils.range_filters import (
    build_era_filter,
    build_window_filter,
    season_for_wordle,
    snapshot_comparable,
)
from utils import awards as awards_mod, worldwide
from utils.achievements import new_achievements
from utils.story import daily_story
from utils.user_resolver import (
    build_cache_from_mentions,
    extract_user_tokens,
    resolve_user,
)

SUMMARY_HEADER = "Here are yesterday's results:"

NEED_TIMEZONE = mark(
    "🕛 I can't tell which day this summary is for until I know your timezone. Once an "
    "admin sets it with `/setup`, I'll add these results."
)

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


def _last_game_started(message):
    """When the last game in a daily summary was started: the click the app replies to."""
    return getattr(getattr(message, "interaction_metadata", None), "created_at", None)


def possible_puzzles(message):
    """The one to three puzzles a daily summary can be about.

    It is posted once someone starts the next puzzle, so that one is open by now. And the
    puzzle it reports was still open when its last game was started.
    """
    oldest, newest = open_puzzles(message.created_at)
    candidates = list(range(oldest - 1, newest))
    started = _last_game_started(message)
    if started is not None:
        oldest, newest = open_puzzles(started)
        candidates = [n for n in candidates if oldest <= n <= newest] or candidates
    return candidates


def closest_puzzle(message, candidates, tz):
    """The candidate that needs players to live the fewest hours from the server's clock."""
    def hours_outside(moment, wordle_number):
        day = datetime.datetime.combine(wordle_date_for_number(wordle_number), datetime.time())
        hours = (moment.astimezone(tz).replace(tzinfo=None) - day) / datetime.timedelta(hours=1)
        return max(-hours, hours - 24, 0)

    started = _last_game_started(message)
    return min(candidates, key=lambda n: (
        hours_outside(message.created_at, n + 1)
        + (hours_outside(started, n) if started is not None else 0)))


async def date_summary(conn, message, group_streak):
    """Which puzzle a daily summary reports, or None if only the timezone could tell.

    The app never says, and the posting time is no guide: "someone starts the next
    puzzle" can be midnight in another country or the following evening. Checked against
    every summary the first server ever got (622), which this dates without a miss.
    """
    candidates = possible_puzzles(message)
    if group_streak is not None:
        # The channel's streak counts days, so any other summary of the same run gives
        # the exact number. Only if it is a candidate, so that no mistake can carry on:
        # numbers chained without a limit once drifted five days.
        linked = await conn.fetchval(
            """
            SELECT wordle_number + $1 - group_streak FROM summary_log
            WHERE (channel_id = $2 OR channel_id IS NULL)
              AND group_streak <> $1 AND (group_streak < $1) = (posted_at < $3)
              AND wordle_number + $1 - group_streak = ANY($4::int[])
            ORDER BY abs(extract(epoch FROM posted_at - $3)) LIMIT 1
            """,
            group_streak, message.channel.id, message.created_at, candidates,
        )
        if linked is not None:
            return linked
    if len(candidates) == 1:
        return candidates[0]
    if current().timezone is None:
        return None
    return closest_puzzle(message, candidates, ZoneInfo(current().timezone))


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


def late_tip():
    """What a player the daily summary missed can do. Puzzles end at different times
    around the world, so someone can finish after it is posted."""
    if current().allow_paste:
        return t("Finished late and missed the daily summary? Share or paste your result "
                 "and it still counts.")
    return t("Finished late and missed the daily summary? Share your result from the Wordle "
             "app and it still counts.")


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
        return t("This person {who} got it in **1/6**... You didn't cheat now, did you?..",
                 who=f"<@{user_id}>")
    if previous_best is None and not lively:
        return None
    if previous_best is None or attempts < previous_best:
        return t("{who} just beat their personal best with **{n}/6**. Good Job 👍",
                 who=f"<@{user_id}>", n=attempts)
    return None


def calculate_streak(wordles, voided=None):
    """Count consecutive Wordles played, up to the puzzles open right now.

    A streak ends once a missed puzzle is over everywhere. Ending it at the server's
    midnight showed players further west a 0 while they could still play.

    `voided` is a set of wordle numbers that should be skipped entirely —
    they neither break a streak nor count toward one. Covers both globally
    voided wordles and per-user voids.
    """
    oldest_open, newest_open = open_puzzles()
    voided = voided or set()
    played = {w for w in wordles if w <= newest_open and w not in voided}
    if not played:
        return 0
    latest_played = max(played)
    if any(w not in voided for w in range(latest_played + 1, oldest_open)):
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

    async with guild_lock(current().guild_id), bot.pg_pool.acquire() as conn:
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
        # The day can already be closed here while the puzzle is still open further west.
        if current().allow_paste and attempts is not None and await conn.fetchval(
            """
            SELECT EXISTS (SELECT 1 FROM summary_log WHERE wordle_number = $1)
               AND $2 <= (SELECT MIN(attempts) FROM scores WHERE wordle_number = $1)
            """,
            wordle_number, attempts,
        ):
            await crown_best(conn, [wordle_number])

    await remember_channel(bot, message.channel)
    if note:
        await safe_send(message.channel, note)
    return True


async def record_summary(conn, message, *, overwrite=True, crown_fallback=False):
    """Store one daily summary from the official app.

    Returns (wordle_number, notes, scores stored), or None if this message was already
    processed. Without a timezone some can't be dated: those come back with None for the
    number, and nothing is stored. /import uses the same path, with `overwrite` off so it
    never replaces a recorded score, and `crown_fallback` on for old summaries that
    marked no winner.
    """
    summary_lines = message.content.strip().splitlines()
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

        wordle_number = await date_summary(conn, message, group_streak)
        if wordle_number is None:
            return None, [], 0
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

        if current().allow_paste or (crown_fallback and not crown_users):
            field = {uid: (uname, a) for uid, uname, a in results
                     if a is not None and uid not in banned}
            if current().allow_paste:
                # The app only knows its own players. Pasted results compete too.
                field.update({r["user_id"]: (r["username"], r["attempts"]) for r in await conn.fetch(
                    """
                    SELECT user_id, username, attempts FROM scores
                    WHERE wordle_number = $1 AND attempts IS NOT NULL
                      AND user_id NOT IN (SELECT user_id FROM banned_users)
                    """,
                    wordle_number)})
                for table in ("crowns", "uncontended_crowns"):
                    await conn.execute(f"DELETE FROM {table} WHERE wordle_number = $1", wordle_number)
            best = min((a for _, a in field.values()), default=None)
            crown_users = [(uid, uname) for uid, (uname, a) in field.items() if a == best]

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

        await log_day(conn, message.id, message.created_at, wordle_number, group_streak,
                      message.channel.id)
    return wordle_number, notes, stored


async def log_day(conn, message_id, posted_at, wordle_number, group_streak=None, channel_id=None):
    await conn.execute(
        """
        INSERT INTO summary_log (message_id, posted_at, wordle_number, group_streak, channel_id)
        VALUES ($1, $2, $3, $4, $5)
        ON CONFLICT (guild_id, message_id) DO NOTHING
        """,
        message_id, posted_at, wordle_number, group_streak, channel_id,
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
        if wordle_number is None:
            await safe_send(message.channel, t(NEED_TIMEZONE))
            return
        await post_day_results(
            bot, output_channel(bot, message.channel), wordle_number, message.id, notes)


async def crown_best(conn, days):
    """Give each day's crown to its best recorded result, pasted or official."""
    async with conn.transaction():
        for table in ("crowns", "uncontended_crowns"):
            await conn.execute(f"DELETE FROM {table} WHERE wordle_number = ANY($1::int[])", days)
        await conn.execute(
            """
            INSERT INTO crowns (user_id, username, wordle_number, date)
            SELECT user_id, username, wordle_number, date FROM (
                SELECT *, RANK() OVER (PARTITION BY wordle_number ORDER BY attempts) AS place
                FROM scores
                WHERE wordle_number = ANY($1::int[]) AND attempts IS NOT NULL
                  AND user_id NOT IN (SELECT user_id FROM banned_users)
            ) ranked WHERE place = 1
            """,
            days,
        )
        await conn.execute(
            """
            INSERT INTO uncontended_crowns (user_id, username, wordle_number, date)
            SELECT MIN(user_id), MIN(username), wordle_number, MIN(date) FROM crowns
            WHERE wordle_number = ANY($1::int[])
            GROUP BY wordle_number HAVING COUNT(*) = 1
            """,
            days,
        )


async def award_missing_crowns(conn, up_to_wordle):
    """Crown the best solvers of finished days that no official summary covered."""
    days = await conn.fetch(
        """
        SELECT DISTINCT wordle_number FROM scores
        WHERE wordle_number <= $1
          AND wordle_number NOT IN (SELECT wordle_number FROM summary_log)
          AND wordle_number NOT IN (SELECT wordle_number FROM crowns)
        """,
        up_to_wordle,
    )
    await crown_best(conn, [r["wordle_number"] for r in days])


async def close_day(bot, now=None):
    """Finish yesterday for a server that pastes results instead of using the app.

    Crowns, the leaderboard post and every award hang off the official summary. A
    server that never gets one is closed out at noon the next day. Results from places
    where the puzzle is still open then keep counting, and can still take the crown.
    True if there was a day to close.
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
                # No message to key on, so the day itself is the id. Negative, so it
                # can never collide with a Discord one.
                await log_day(conn, -wordle_number, now, wordle_number)
        channel = bot.get_channel(settings.post_channel_id or settings.last_channel_id or 0)
        await post_day_results(bot, channel, wordle_number, -wordle_number, [])
    return True


async def post_day_results(bot, channel, wordle_number, message_id, notes):
    """Rank the finished day, record any awards that are due, and post the results.

    `channel` may be None when there is nowhere to post: everything is still recorded.
    """
    settings = current()
    # The day after the puzzle, whatever the clock says where this is posted. A month's
    # last puzzle can be reported on the 30th here or on the 1st.
    today = wordle_date_for_number(wordle_number) + datetime.timedelta(days=1)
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
        comparable = bool(prior) and snapshot_comparable(prior[0]["wordle_number"], summary_season)
        if comparable:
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

        # What the first summary of a new period brings: a week, the all-time board again
        # (so the daily repost doesn't spam the channel); a month, last month's board and
        # winner; a quarter or a year, the awards for the one that just ended.
        seen = await conn.fetchrow(
            "SELECT " + ", ".join(
                f"bool_or(date_trunc('{p}', day) = date_trunc('{p}', $2::date)) AS {p}"
                for p in ("week", "month", "quarter", "year"))
            + " FROM (SELECT DATE '2021-06-20' + wordle_number AS day"   # the day after it
            "         FROM summary_log WHERE message_id <> $1) others",
            message_id, today,
        )

        # A summary lists everyone at once, so this is the group's whole day.
        group = await conn.fetchrow(
            f"""
            SELECT AVG(COALESCE(s.attempts, {FAIL_PENALTY})) AS average, COUNT(*) AS players
            FROM scores s
            WHERE s.wordle_number = $1 AND s.user_id NOT IN (SELECT user_id FROM banned_users)
              AND {NOT_VOIDED_SQL.format(alias='s')}
            """, wordle_number)
        world = await worldwide.results(conn, wordle_number) if group["players"] > 1 else None
        # What the day was about, for the bottom of the daily post.
        highlights = "" if settings.post_mode == "quiet" else "\n".join(filter(None, (
            await daily_story(conn, wordle_number, current_ranks,
                              prior_by_user if comparable else {}),
            worldwide.group_line(wordle_number, group["average"], world) if world else "",
            await new_achievements(conn, wordle_number))))

        award_posts = []

        if not seen["quarter"]:
            q_year, q_num = awards_mod.previous_quarter(today)
            # Starts at Q3 2026; every quarter after that, indefinitely.
            if awards_mod.quarter_eligible(q_year, q_num):
                start, end = awards_mod.quarter_bounds(q_year, q_num)
                floor = await awards_mod.quarterly_min_games(conn, start, end)
                won = await awards_mod.compute_awards(conn, start, end, floor)
                if won:
                    await awards_mod.record_awards(conn, "quarter", q_year, q_num, won)
                    award_posts.append(("quarter", q_year, q_num, won))

        if not seen["year"]:
            y = awards_mod.previous_year(today)
            if awards_mod.year_eligible(y):
                start, end = awards_mod.year_bounds(y)
                # Proportional floor: year windows vary in length, so it is
                # derived from the days actually available in the window.
                floor = await awards_mod.attendance_floor(conn, start, end)
                won = await awards_mod.compute_awards(conn, start, end, floor)
                if won:
                    await awards_mod.record_awards(conn, "year", y, 0, won)
                    award_posts.append(("year", y, 0, won))

        prev_winners, month_awards = [], {}
        prev_year = prev_month_num = None
        if not seen["month"]:
            last_of_prev = today.replace(day=1) - datetime.timedelta(days=1)
            prev_year, prev_month_num = last_of_prev.year, last_of_prev.month
            # Era cutover: skip the recap for any month entirely in the legacy
            # era (April 2026 and earlier). First real monthly recap lands at
            # the start of June 2026 covering May 2026.
            if (prev_year, prev_month_num) <= (2026, 4):
                prev_year = prev_month_num = None
            else:
                month_floor = await awards_mod.monthly_min_games(
                    conn, prev_year, prev_month_num)
                prev_winners = await conn.fetch(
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
                    ORDER BY avg_attempts ASC, games_played DESC
                    FETCH FIRST 1 ROW WITH TIES
                    """,
                    prev_year, prev_month_num,
                )
                if not await conn.fetchval(
                    "SELECT 1 FROM monthly_winners WHERE year = $1 AND month = $2",
                    prev_year, prev_month_num,
                ):
                    await conn.executemany(
                        """
                        INSERT INTO monthly_winners
                            (year, month, user_id, username, avg_attempts, games_played)
                        VALUES ($1, $2, $3, $4, $5, $6)
                        """,
                        [(prev_year, prev_month_num, w["user_id"], w["username"],
                          w["avg_attempts"], w["games_played"]) for w in prev_winners],
                    )
                month_awards = await awards_mod.puzzle_awards(
                    conn, last_of_prev.replace(day=1), last_of_prev + datetime.timedelta(days=1))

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
        settings.post_mode == "lively" and (ranks_changed or not seen["week"])
    ):
        embed = await generate_leaderboard_embed(bot, deltas=deltas, **summary_window)
        if highlights:
            embed.add_field(name="\u200b", value=highlights[:1024], inline=False)
        embed.set_footer(text=late_tip())
        await safe_send(channel, embed=embed)
    elif highlights and settings.post_mode == "lively":
        await safe_send(channel, highlights)

    if not seen["month"] and prev_winners:
        monthly_embed = await generate_leaderboard_embed(
            bot, year=prev_year, month=prev_month_num,
            min_games=month_floor,
        )
        await safe_send(channel, embed=monthly_embed)
        await safe_send(
            channel,
            t("🏆 Congratulations to {who} for taking **1st place in {month}** with an average "
              "of **{average}** over {games} games! 🎉",
              who=awards_mod.name_all([f"<@{w['user_id']}>" for w in prev_winners], t(" and ")),
              month=awards_mod.period_label("month", prev_year, prev_month_num),
              average=prev_winners[0]["avg_attempts"], games=prev_winners[0]["games_played"])
        )

    if month_awards:
        await safe_send(channel, embed=awards_mod.award_embed(
            "month", prev_year, prev_month_num, month_awards))

    # Quarter and year boundaries are also month boundaries, so these land
    # after the monthly recap on the same day: quarter first, then year.
    for *period, won in award_posts:
        await safe_send(channel, embed=awards_mod.award_embed(*period, won))
        if "champion" in won:
            await safe_send(channel, awards_mod.champion_message(*period, won["champion"]))