-- The original single-server schema. A no-op on a database that already has it.
CREATE TABLE IF NOT EXISTS scores (
    id SERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL,
    username TEXT NOT NULL,
    wordle_number INTEGER NOT NULL,
    date DATE NOT NULL,
    attempts INTEGER,
    CONSTRAINT scores_user_id_wordle_number_key UNIQUE (user_id, wordle_number)
);
CREATE TABLE IF NOT EXISTS fails (
    id SERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL,
    username TEXT NOT NULL,
    wordle_number INTEGER NOT NULL,
    date DATE NOT NULL,
    CONSTRAINT fails_user_id_wordle_number_key UNIQUE (user_id, wordle_number)
);
CREATE TABLE IF NOT EXISTS crowns (
    id SERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL,
    username TEXT NOT NULL,
    wordle_number INTEGER NOT NULL,
    date DATE NOT NULL,
    CONSTRAINT crowns_user_id_wordle_number_key UNIQUE (user_id, wordle_number)
);
CREATE TABLE IF NOT EXISTS uncontended_crowns (
    id SERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL,
    username TEXT NOT NULL,
    wordle_number INTEGER NOT NULL,
    date DATE NOT NULL,
    CONSTRAINT uncontended_crowns_user_id_wordle_number_key UNIQUE (user_id, wordle_number)
);
CREATE TABLE IF NOT EXISTS banned_users (
    id SERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL,
    username TEXT NOT NULL,
    CONSTRAINT banned_users_user_id_key UNIQUE (user_id)
);
CREATE TABLE IF NOT EXISTS voided_wordles (
    wordle_number INTEGER PRIMARY KEY,
    voided_at TIMESTAMPTZ DEFAULT NOW(),
    reason TEXT
);
CREATE TABLE IF NOT EXISTS voided_user_wordles (
    user_id BIGINT NOT NULL,
    wordle_number INTEGER NOT NULL,
    voided_at TIMESTAMPTZ DEFAULT NOW(),
    reason TEXT,
    PRIMARY KEY (user_id, wordle_number)
);
CREATE TABLE IF NOT EXISTS summary_log (
    message_id BIGINT PRIMARY KEY,
    posted_at TIMESTAMPTZ NOT NULL,
    wordle_number INTEGER NOT NULL,
    group_streak INTEGER
);
CREATE TABLE IF NOT EXISTS monthly_winners (
    year INTEGER NOT NULL,
    month INTEGER NOT NULL,
    user_id BIGINT NOT NULL,
    username TEXT NOT NULL,
    avg_attempts NUMERIC,
    games_played INTEGER,
    recorded_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (year, month)
);
-- user_id and username are nullable: the hardest-Wordle award describes a day.
CREATE TABLE IF NOT EXISTS period_awards (
    period_type TEXT NOT NULL,
    year INTEGER NOT NULL,
    period INTEGER NOT NULL,
    category TEXT NOT NULL,
    user_id BIGINT,
    username TEXT,
    metric NUMERIC,
    detail TEXT,
    games_played INTEGER,
    recorded_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (period_type, year, period, category)
);
CREATE TABLE IF NOT EXISTS leaderboard_snapshots (
    wordle_number INTEGER NOT NULL,
    user_id BIGINT NOT NULL,
    rank INTEGER NOT NULL,
    avg_attempts NUMERIC,
    games_played INTEGER,
    captured_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (wordle_number, user_id)
);
