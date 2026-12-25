-- One database, many Discord servers.
--
-- Every row belongs to a guild, and row-level security hides all others. The bot
-- sets app.guild_id on each connection it takes from the pool (db/pool.py). With
-- it unset, reads match nothing and writes fail the NOT NULL: mistakes fail closed.
--
-- Existing rows go to the guild in app.home_guild_id, set by db/migrate.py.

CREATE TABLE guild_settings (
    guild_id BIGINT PRIMARY KEY,
    timezone TEXT,                              -- NULL: inferred from summary times
    post_channel_id BIGINT,                     -- NULL: reply where the result was posted
    last_channel_id BIGINT,                     -- where a result was last recorded
    post_mode TEXT NOT NULL DEFAULT 'balanced'
        CHECK (post_mode IN ('lively', 'balanced', 'quiet')),
    allow_paste BOOLEAN NOT NULL DEFAULT TRUE,
    era_start_wordle INTEGER NOT NULL DEFAULT 0,
    monthly_min_games INTEGER,                  -- NULL: a share of the days played
    quarterly_min_games INTEGER,                -- NULL: a share of the days played
    joined_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    left_at TIMESTAMPTZ                         -- purged 30 days after this
);

CREATE TABLE opt_outs (
    user_id BIGINT NOT NULL,
    opted_out_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (user_id)
);

DO $$
DECLARE
    home BIGINT := NULLIF(current_setting('app.home_guild_id', true), '')::bigint;
    has_rows BOOLEAN;
    t TEXT;
    cols TEXT;
    con TEXT;
BEGIN
    FOR t, cols IN VALUES
        ('scores', 'user_id, wordle_number'),
        ('fails', 'user_id, wordle_number'),
        ('crowns', 'user_id, wordle_number'),
        ('uncontended_crowns', 'user_id, wordle_number'),
        ('banned_users', 'user_id'),
        ('opt_outs', 'user_id'),
        ('voided_wordles', 'wordle_number'),
        ('voided_user_wordles', 'user_id, wordle_number'),
        ('summary_log', 'message_id'),
        ('monthly_winners', 'year, month'),
        ('period_awards', 'period_type, year, period, category'),
        ('leaderboard_snapshots', 'wordle_number, user_id')
    LOOP
        EXECUTE format('SELECT EXISTS (SELECT 1 FROM %I)', t) INTO has_rows;
        IF has_rows AND home IS NULL THEN
            RAISE EXCEPTION '% has rows but no home guild was given', t;
        END IF;

        EXECUTE format('ALTER TABLE %I ADD COLUMN guild_id BIGINT', t);
        EXECUTE format('UPDATE %I SET guild_id = $1', t) USING home;
        EXECUTE format('ALTER TABLE %I ALTER COLUMN guild_id SET NOT NULL', t);
        EXECUTE format(
            'ALTER TABLE %I ALTER COLUMN guild_id SET DEFAULT '
            'NULLIF(current_setting(''app.guild_id'', true), '''')::bigint', t);

        -- Swap the natural key for one led by guild_id. Tables with a surrogate
        -- id keep it as their primary key.
        SELECT conname INTO con FROM pg_constraint
        WHERE conrelid = t::regclass
          AND contype = CASE WHEN EXISTS (
              SELECT 1 FROM information_schema.columns
              WHERE table_schema = 'public' AND table_name = t AND column_name = 'id'
          ) THEN 'u' ELSE 'p' END;
        EXECUTE format('ALTER TABLE %I DROP CONSTRAINT %I', t, con);
        EXECUTE format('ALTER TABLE %I ADD CONSTRAINT %I %s (guild_id, %s)', t, con,
                       CASE WHEN con LIKE '%\_pkey' THEN 'PRIMARY KEY' ELSE 'UNIQUE' END, cols);

        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        -- FORCE, because the bot's role owns these tables and owners are exempt.
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format(
            'CREATE POLICY guild_isolation ON %I USING '
            '(guild_id = NULLIF(current_setting(''app.guild_id'', true), '''')::bigint)', t);
    END LOOP;

    -- The original server keeps exactly the behaviour it had.
    IF home IS NOT NULL THEN
        INSERT INTO guild_settings (guild_id, timezone, post_mode, allow_paste,
                                    era_start_wordle, monthly_min_games, quarterly_min_games)
        VALUES (home, 'Asia/Riyadh', 'lively', FALSE, 1777, 23, 69);
    END IF;
END $$;

DROP INDEX IF EXISTS idx_leaderboard_snapshots_wordle;   -- the new key covers it
CREATE INDEX idx_scores_guild_date ON scores (guild_id, date);
CREATE INDEX idx_scores_guild_wordle ON scores (guild_id, wordle_number);
DROP INDEX IF EXISTS idx_summary_log_posted_at;
CREATE INDEX idx_summary_log_guild_posted ON summary_log (guild_id, posted_at);
