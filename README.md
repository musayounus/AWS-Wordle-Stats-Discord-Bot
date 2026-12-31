<div align="center">

<img src="docs/logo.png" alt="Crownle logo" width="120">

# Crownle

**Leaderboards, streaks and seasonal awards for your Discord server's daily Wordle, running 24/7 on AWS.**

[![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![discord.py](https://img.shields.io/badge/discord.py-2.x-5865F2?logo=discord&logoColor=white)](https://discordpy.readthedocs.io/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-17-4169E1?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![AWS](https://img.shields.io/badge/AWS-EC2%20·%20S3%20·%20Secrets%20Manager-232F3E?logo=amazonaws&logoColor=white)](https://aws.amazon.com/)
[![Tests](https://github.com/musayounus/AWS-Wordle-Stats-Discord-Bot/actions/workflows/tests.yml/badge.svg)](https://github.com/musayounus/AWS-Wordle-Stats-Discord-Bot/actions/workflows/tests.yml)
[![License: view only](https://img.shields.io/badge/License-view%20only-lightgrey.svg)](LICENSE)

[Support server](https://discord.gg/RJZx569DBd) · [Privacy policy](https://musayounus.github.io/AWS-Wordle-Stats-Discord-Bot/privacy) · [Terms of service](https://musayounus.github.io/AWS-Wordle-Stats-Discord-Bot/terms)

</div>

---

My Discord server has played Wordle together every day for years. This bot turned that
habit into a league: it reads scores straight out of chat, ranks everyone by average
attempts, tracks streaks and daily wins, and hands out quarterly and yearly awards —
all without anyone typing a score twice. It started in one server and now serves any
number of them, each with its own private leaderboard.

Scores arrive three ways: the official Wordle app's `/share`, its daily results
summary, or a pasted `Wordle 1,418 3/6`. Anyone who finishes after the summary, in a later
time zone for example, shares or pastes their result and it still counts; the daily post and
`/help` tell players so. The bot parses all three, resolves
mentions and display names to real Discord users, and stores everything in PostgreSQL
17 on AWS.

<p align="center">
  <img src="docs/leaderboard.png" alt="The /leaderboard embed" width="380">
</p>

<p align="center"><i><code>/leaderboard</code> — ranked by average, with rank movement since the last puzzle (sample players)</i></p>

## Highlights

- **Isolated by the database, not by discipline.** Every server's rows sit behind
  PostgreSQL row-level security, so a query that forgets to filter returns nothing
  rather than another server's scores.
- **Seasons that reset without deleting anything.** Every board is a query window, so a
  new quarter starts standings fresh while the full history stays queryable.
- **The right puzzle in any time zone.** The Wordle app's daily summary never says which
  puzzle it is about, and can arrive at any hour. The bot works it out from the group
  streak and from which puzzles were open on Earth at that moment: 622 real summaries
  on record, no misses.
- **Idempotent ingestion.** Replays, edits and duplicate summaries converge on the same
  rows — every write is an upsert keyed on the server, player and puzzle.
- **Ranked by more than average.** Crowns for daily wins, uncontended crowns for solo
  wins, streaks, fails, rank-change arrows, and a weighted composite champion score.
- **A story, not just a table.** The daily post says what was special about the day: a
  crown run ended, an upset, a new leader, an achievement unlocked.
- **Seven languages.** English, Arabic, Spanish, Brazilian Portuguese, French, German and
  Turkish, chosen per server. A test fails if a single text is missing in any of them.
- **Corrections without data loss.** Bad days are *voided* — globally or per user —
  rather than deleted, and every board honours those voids in one shared SQL fragment.
- **Built to run unattended.** systemd service with a single-instance guard, credentials
  from Secrets Manager via an instance role, logs and alarms in CloudWatch.

## Commands

| Command | What it shows |
|---|---|
| `/leaderboard` | Ranking by average attempts, with ▲▼ arrows against the last puzzle |
| `/stats` | Your average, best score, games played and fails, and how you compare with the world on the same puzzles |
| `/streak` · `/streaks` | Your current streak · the top 15 |
| `/crowns` | Daily first-place finishes per player |
| `/uncontended` | First places won outright, with nobody tied |
| `/fails_leaderboard` | Who has missed the most (`X/6`) |
| `/distribution` | Solve distribution chart, server-wide or for one player, against the world's |
| `/puzzle` | One puzzle: its answer, how the world did and how your group did |
| `/versus` | You against another player on the puzzles you both played; by default, your closest rival |
| `/achievements` | What you have unlocked out of 20, and how close the rest is |
| `/monthly_champions` | The 1st-place finisher of every past month |
| `/quarterly_champions` · `/yearly_champions` | Award winners per quarter and per year |
| `/award_history` | Every award with all its past winners and win counts |
| `/award_winners` | Players ranked by total awards won |
| `/voided_wordles` · `/voided_user_wordles` | Which days don't count, and for whom |
| `/help` · `/banned_users` | Command reference · current exclusions |
| `/delete_my_data` · `/track_me` | Delete your data and opt out · opt back in |

Most boards accept `era`, `season`, `year`, `month`, `quarter` and `min_games` to slice
any window of history.

<details>
<summary><b>Admin commands</b> (15 — need Manage Server)</summary>

| Command | Purpose |
|---|---|
| `/setup` | Language, post channel, timezone, how much to post, and who may paste results |
| `/add_scores` · `/remove_scores` | Set or delete one player's result for a puzzle |
| `/add_fails` · `/remove_fails` | Adjust `X/6` records directly |
| `/add_crowns` · `/remove_crowns` | Award or revoke a daily win |
| `/void_wordle` · `/unvoid_wordle` | Void a puzzle for everyone |
| `/void_user_wordle` · `/unvoid_user_wordle` | Void one player's result |
| `/ban_user` · `/unban_user` | Exclude a user from every board |
| `/import` | Backfill scores from a channel's message history |
| `/reset_leaderboard` | Hard wipe of this server — rarely needed, since seasons reset by window |

</details>

## Core concepts

### One database, many servers

Every table carries a `guild_id`, and row-level security hides all rows but the current
server's. The server being served lives in a `ContextVar`
([`utils/guild_context.py`](utils/guild_context.py)), set once per command or event. The
pool passes it to PostgreSQL each time it hands out a connection
([`db/pool.py`](db/pool.py)):

```sql
CREATE POLICY guild_isolation ON scores
    USING (guild_id = NULLIF(current_setting('app.guild_id', true), '')::bigint);
```

The alternative was a `WHERE guild_id = …` in every query, around two hundred of them,
where a single omission leaks one community's data into another. Here the omission is
harmless: with no server set, reads match nothing and writes fail. `guild_id` also
defaults to the current server, so the queries that existed before didn't have to change.

Before the switch, old and new code were run side by side on a copy of the original
server's data. Every post and stored row from 40 simulated days matched line for line.

[`test_guild_isolation.py`](test_guild_isolation.py) proves it against a real PostgreSQL:
the same player and puzzle in two servers, twenty summaries processed at once, and
imports, deletions and purges that must touch only one side.

### No setup needed

A new server works from its first message. Shared and pasted results name their puzzle.
The app's daily summaries don't, but most can only be about one day, and once one is
certain the group streak dates the rest. If a summary could be about two days and no
timezone is set, the bot asks for it instead of guessing, then adds what was waiting.

Servers that paste results instead of using the app never get a daily summary, so the bot
closes their day itself: crowns, ranks, the leaderboard post and any awards that are due.

### Boards are query windows, not tables

Nothing is ever deleted to "reset" a leaderboard. Every board composes its `WHERE`
clause from shared filters in [`utils/range_filters.py`](utils/range_filters.py):

- **Era** — `build_era_filter()`. Puzzles at or above a server's era start are current;
  earlier ones are reachable with `era=legacy`, and `era=combined` counts both.
- **Season** — `build_window_filter()`. The default board shows the quarter in
  progress, so standings start fresh every three months. `season=all` restores the
  full era.
- **Precedence** — explicit `quarter`, then `year`/`month`, then the season default.
  That order is load-bearing: the monthly recap passes a year and month and must get a
  whole month, not a month intersected with the current quarter.

The consequence is that a "reset" costs one predicate and loses no history.

### "Yesterday's results", but whose yesterday?

The Wordle app posts its daily summary once somebody starts the next puzzle. That can be
midnight in whichever country is furthest ahead, or the following evening in a group that
plays late. The message names no puzzle, and a wrong guess is expensive: an earlier
version derived each day's number from the last stored one, so a single off-by-one fed
the next day's and the error could only grow. It reached **+5 days** before being resynced.

`date_summary` in [`utils/parsing.py`](utils/parsing.py) narrows it down in three steps:

1. **What is possible.** A puzzle is open for 50 hours, from the first midnight on Earth
   to the last. The one being reported was still open when its last game was started, and
   the next one is open now. That leaves one to three candidates.
2. **The group streak** counts days, so any other summary of the same run gives the exact
   number, but only if it is a candidate. That limit is what makes drift impossible.
3. **The server's timezone** settles anything left: the candidate that needs players to
   live the fewest hours from the server's clock.

The same 50-hour window keeps everything else fair. A streak only ends once the missed
puzzle is over everywhere, a result from a country already on the next day is accepted,
and where pasted results count, someone further west can still take the crown after the
day was closed. [`test_timezones.py`](test_timezones.py) covers it with players and
servers on different continents.

### Three ingestion paths, one idempotent pipeline

[`cogs/events.py`](cogs/events.py) routes every message by priority — daily summary,
Wordle app `/share`, then pasted text. Each path converges on the same writes, and
`/import` replays a channel's history through the very same code:

- Summaries are gated on the official app's user ID, so nobody can fake one, and logged
  by `message_id` in `summary_log` so reprocessing is a no-op.
- Scores upsert on `(guild_id, user_id, wordle_number)`; crowns and bans use
  `ON CONFLICT DO NOTHING`.
- Pasted results only count for a puzzle that is live, and only the first one counts, so
  nobody can farm old puzzles or improve a score by pasting again.
- Summary lines are messy — multiple players per line, display names with spaces, a mix
  of mentions and plain text. [`utils/user_resolver.py`](utils/user_resolver.py)
  resolves them to real members and reports anything it can't match instead of guessing.

### Awards worth arguing about

Each quarter and year, [`utils/awards.py`](utils/awards.py) computes eleven awards and
posts them automatically: best average, most uncontended crowns, the standout solve,
one-guess solves, the most consistent scorer, most improved, longest streak, best month,
furthest ahead of the world's average on the puzzles they played,
the group's hardest puzzle — and an overall **champion**. Players who tie share the
award. The solve and the hardest puzzle, which are also picked every month, show the
answer and how players worldwide did on it (WordleBot results collected by
[Engaging Data](https://engaging-data.com/wordle-guess-distribution/)).

The champion isn't just the best average. Five components are min-max normalised to
0–100 across the qualifying field, then weighted: average 40%, crowns 25%, uncontended
15%, best solve 10%, games played 10% (`CHAMPION_WEIGHTS` in [`config.py`](config.py)).
An attendance floor keeps someone who showed up twice from winning on a fluke — in the
first quarter it ran, it excluded the best raw average in the group, who played 39 days of 91.

<p align="center">
  <img src="docs/awards.png" alt="Quarterly awards embed" width="600">
</p>

<p align="center"><i><code>/quarterly_champions</code> — computed and posted the moment a quarter rolls over (sample players)</i></p>

The ▲▼ arrows on `/leaderboard` come from `leaderboard_snapshots`, a per-puzzle
rank snapshot written as each day is processed.

<p align="center">
  <img src="docs/distribution.png" alt="Solve distribution chart" width="560">
</p>

<p align="center"><i><code>/distribution</code> — rendered server-side with matplotlib and posted as a PNG</i></p>

### Achievements are worked out, never stored

[`utils/achievements.py`](utils/achievements.py) replays a player's results through one
function and notes the puzzle each achievement was reached on. Nothing is saved, so a
corrected, voided, deleted or imported result needs no clean-up, and the daily post simply
names whatever was reached on the puzzle it reports. Loading years of history with `/import`
therefore can't set off a flood of announcements. For a day with 1,100 players it takes
under a second.

### Every text in seven languages

The English text is its own key: `t("{n} days in a row", n=92)` looks it up in
[`utils/translations.json`](utils/translations.json) for the language of the server being
served, and falls back to English. [`test_i18n.py`](test_i18n.py) reads the source to find
every text, then fails on a missing translation, a leftover one, a lost placeholder, broken
formatting, or a command description over Discord's limit. The slash-command menus follow
each player's own Discord language, except Arabic, which Discord doesn't offer there.

## Architecture

```mermaid
flowchart LR
  subgraph Discord
    U[Players]
    W[Official Wordle app]
  end

  subgraph AWS["AWS · eu-central-1 · VPC"]
    subgraph EC2["EC2 · systemd"]
      BOT["wordle-bot<br/>discord.py + asyncpg"]
      PG[("PostgreSQL 17<br/>localhost only")]
    end
    SM[Secrets Manager]
    S3[(S3 nightly backups)]
    CW[CloudWatch Logs & Alarms]
    SNS[SNS alerts]
  end

  U -->|scores, slash commands| BOT
  W -->|/share, daily summary| BOT
  BOT -->|asyncpg over SSL| PG
  BOT -->|DB credentials per connection| SM
  PG -->|pg_dump| S3
  EC2 --> CW --> SNS
  BOT -->|embeds, charts| U
```

```
bot.py                  entry point — pool, cog discovery, command sync
config.py               all env-based configuration
cogs/                   one Cog per feature domain (17 of them)
  events.py             on_message routing to the parsers
  server.py             joining, /setup, daily close-out, data retention
  privacy.py            /delete_my_data, /track_me
  leaderboard.py        /leaderboard, /stats
  admin.py              data management commands
  ...
utils/
  guild_context.py      which server is being served, and its settings
  parsing.py            score + summary parsing, streak calculation
  range_filters.py      shared era / date / season SQL windows
  awards.py             quarterly and yearly award computation
  leaderboard.py        ranking queries and embed rendering
  story.py              what was special about a day, in one line
  achievements.py       what each player has unlocked
  i18n.py               texts, dates and command menus in each server's language
  worldwide.py          how players everywhere did, copied once a day
  user_resolver.py      names and mentions to Discord users
  admin_helpers.py      void SQL, puzzle-number arithmetic
db/
  migrations/           versioned schema, applied by migrate.py
  pool.py               asyncpg pool that binds each connection to a server
  backup.py             nightly dump to S3
ops/                    upgrade script with automatic rollback, log rotation
aws/secrets.py          DB credentials from Secrets Manager
```

## Data model

Twelve tables in PostgreSQL 17 behind row-level security, plus `guild_settings`. Every key
starts with `guild_id`, and is chosen so that re-processing a message is harmless:

| Table | Key, after `guild_id` | Notes |
|---|---|---|
| `scores` | `(user_id, wordle_number)` | `attempts` is `NULL` for an `X/6` fail |
| `fails` | `(user_id, wordle_number)` | Dedicated fail tracking |
| `crowns` | `(user_id, wordle_number)` | One row per daily first place |
| `uncontended_crowns` | `(user_id, wordle_number)` | One row per *solo* first place |
| `voided_wordles` | `wordle_number` | Puzzle voided for everyone |
| `voided_user_wordles` | `(user_id, wordle_number)` | Puzzle voided for one player |
| `banned_users` | `user_id` | Excluded from every board |
| `monthly_winners` | `(year, month, user_id)` | Recorded 1st place per calendar month |
| `period_awards` | `(period_type, year, period, category, user_id)` | Quarterly and yearly awards |
| `leaderboard_snapshots` | `(wordle_number, user_id)` | Powers the ▲▼ rank arrows |
| `summary_log` | `message_id` | Makes summary processing idempotent |
| `opt_outs` | `user_id` | Players who asked not to be tracked |

`puzzle_results` is the exception: one public row per puzzle with the worldwide results, the
same for every server.

Every board query excludes banned users and honours both void tables through a single
shared `NOT_VOIDED_SQL` fragment, so a new board can't accidentally forget either rule.

## Infrastructure

| Concern | Service | Why |
|---|---|---|
| Compute | EC2 `t3.micro`, Amazon Linux | Long-lived gateway connection, cheap to run 24/7 |
| Database | PostgreSQL 17 on the instance | Bound to localhost, SSL-only, SCRAM auth |
| Backups | S3 | Nightly `pg_dump`, private bucket, 14-day retention |
| Secrets | Secrets Manager | No credentials in code, on disk or in env files |
| Identity | IAM role + instance profile | Instance fetches its own secrets; no static keys |
| Network | VPC + security groups | Only SSH from an allow-list is open; the database has no network listener |
| Observability | CloudWatch + SNS | Log shipping, disk and memory metrics, alarms including a liveness check, email alerts |

<details>
<summary><b>How each piece is wired</b></summary>

**EC2 / systemd** — the bot runs as `wordle-bot.service`, restarting automatically on
failure. A PID check at startup ([`bot.py`](bot.py)) refuses to boot a second instance,
which matters because two gateway connections would double-process every message.
stdout is appended to `/var/log/wordle-bot/bot.log` and shipped to CloudWatch Logs.

**PostgreSQL** — version 17, listening on `localhost` only with SCRAM authentication and
TLS. The bot connects with `ssl="require"` through an `asyncpg` pool of 1–10 connections
([`db/pool.py`](db/pool.py)), created once in `setup_hook` and shared by every cog.

**S3 backups** — a systemd timer runs `pg_dump` every night and uploads the archive to a
private bucket that expires objects after 14 days. The bot's own database role can't take
one: row-level security applies to it too.

**Secrets Manager** — the database username and password are fetched with `boto3`
using the EC2 instance role ([`aws/secrets.py`](aws/secrets.py)), re-read for every
new connection. Nothing sensitive lives in `.env` beyond the Discord token and the
secret's ARN, and rotating the password needs no redeploy.

**IAM** — the instance role carries only what the bot uses: read access to its own
secret, write-only access to the backup bucket, and CloudWatch log/metric writes.

**VPC** — the security group opens nothing but SSH from an allow-list. The database
has no network listener at all, so it is unreachable from outside the instance even
with valid credentials.

**CloudWatch + SNS** — logs stream to `/wordle-bot/application`. Alarms publish to an
SNS topic that emails the admin: EC2 CPU, EC2 status checks (wired to instance
auto-recovery), disk space, free memory — and a liveness alarm built on the bot's own 5-minute
heartbeat, which runs `SELECT 1` first, so a silently hung process or an unreachable
database pages someone instead of going unnoticed.

</details>

## Running it

```bash
pip install -r requirements.txt
```

Create a `.env` with:

```ini
DISCORD_BOT_TOKEN=...      # bot token
RDS_SECRET_ARN=...         # Secrets Manager ARN holding the DB credentials
RDS_HOST=...               # PostgreSQL host
# optional: AWS_REGION, RDS_DBNAME, RDS_PORT, TESTING_MODE
```

To run it without AWS, set `DATABASE_URL=postgres://user:password@localhost/crownle`
instead of the `RDS_*` values. The role must own the database and must not be a superuser,
because superusers bypass row-level security.

Global tunables — season start, attendance floor, champion weights — are environment
variables in [`config.py`](config.py). Everything a server might want to change is in
`guild_settings`.

```bash
python -m db.migrate      # create or update the schema
python bot.py
```

On the production host:

```bash
sudo systemctl restart wordle-bot.service
sudo tail -f /var/log/wordle-bot/bot.log
```

## Tests

Dependency-free assertion scripts, no framework, run by GitHub Actions on every push. Only the
isolation test needs a database:

```bash
python test_seasons.py           # season cutover, quarter rollover, filter precedence
python test_timezones.py         # players, servers and summaries in different time zones
python test_awards_fields.py     # one award table drives both award surfaces
python test_distribution.py      # chart binning, empty buckets, all-fails
python test_help_fields.py       # /help stays under Discord's 1024-char field cap
python test_commands.py          # every command fits Discord's limits and is gated right
python test_story.py             # which story a day gets, and when achievements are reached
python test_i18n.py              # every text in every language, placeholders and limits
TEST_ADMIN_DSN=postgres://postgres:pw@localhost/postgres \
  python test_guild_isolation.py # two servers, one database, nothing crosses
python utils/user_resolver.py    # name and mention resolution self-check
```

The precedence tests exist because that ordering is the easiest thing to break: get it
wrong and the monthly recap silently reports a partial month.

## License

All rights reserved: the code is here to read, not to copy or run ([details](LICENSE)). Wordle is a trademark of The New York Times Company. Crownle is an
independent hobby project, not affiliated with or endorsed by The New York Times. Built with [discord.py](https://github.com/Rapptz/discord.py) and
[asyncpg](https://github.com/MagicStack/asyncpg).
