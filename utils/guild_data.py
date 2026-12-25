"""Deleting stored data: a player's, or a whole server's."""
import re

# Every table holding one server's data. Row-level security limits each statement
# below to the current server.
PLAYER_TABLES = (
    "scores", "fails", "crowns", "uncontended_crowns", "leaderboard_snapshots",
    "voided_user_wordles", "monthly_winners", "period_awards",
)
GUILD_TABLES = PLAYER_TABLES + (
    "summary_log", "voided_wordles", "banned_users", "opt_outs",
)


async def delete_player(conn, user_id):
    """Remove one player from the current server. Returns the rows deleted."""
    removed = 0
    async with conn.transaction():
        for table in PLAYER_TABLES:
            status = await conn.execute(f"DELETE FROM {table} WHERE user_id = $1", user_id)
            removed += int(status.split()[-1])
        # The 1/6 roll-call names several players in one award, so take only this
        # one out of it, and drop the award once nobody is left.
        for row in await conn.fetch(
            "SELECT period_type, year, period, detail FROM period_awards "
            "WHERE category = 'aces' AND detail LIKE $1", f"%<@{user_id}>%",
        ):
            kept = [p for p in row["detail"].split(", ") if f"<@{user_id}>" not in p]
            key = (row["period_type"], row["year"], row["period"])
            where = "WHERE category = 'aces' AND period_type = $1 AND year = $2 AND period = $3"
            if kept:
                times = sum(int(m.group(1)) if (m := re.search(r"×(\d+)", p)) else 1
                            for p in kept)
                await conn.execute(
                    f"UPDATE period_awards SET detail = $4, metric = $5, games_played = $6 {where}",
                    *key, ", ".join(kept), times, len(kept))
            else:
                await conn.execute(f"DELETE FROM period_awards {where}", *key)
            removed += 1
    return removed


async def delete_guild(conn):
    """Remove everything stored for the current server except its settings row."""
    async with conn.transaction():
        for table in GUILD_TABLES:
            await conn.execute(f"DELETE FROM {table}")
