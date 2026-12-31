-- Tied players share an award, so a category can have several winners: one row each.
-- NULLS NOT DISTINCT, because the awards without a single winner store no user_id.
DO $$
DECLARE
    con TEXT;
BEGIN
    SELECT conname INTO STRICT con FROM pg_constraint
    WHERE conrelid = 'period_awards'::regclass AND contype IN ('p', 'u');
    EXECUTE format('ALTER TABLE period_awards DROP CONSTRAINT %I', con);
    ALTER TABLE period_awards ADD CONSTRAINT period_awards_winner_key
        UNIQUE NULLS NOT DISTINCT (guild_id, period_type, year, period, category, user_id);

    SELECT conname INTO STRICT con FROM pg_constraint
    WHERE conrelid = 'monthly_winners'::regclass AND contype IN ('p', 'u');
    EXECUTE format('ALTER TABLE monthly_winners DROP CONSTRAINT %I', con);
    ALTER TABLE monthly_winners ADD PRIMARY KEY (guild_id, year, month, user_id);

    -- Credit the players an earlier Longest Streak award left out. A streak as long as the
    -- quarter is tied by everyone else who played all of it. Row-level security applies
    -- here too, so name the server whose rows these are.
    IF NULLIF(current_setting('app.home_guild_id', true), '') IS NOT NULL THEN
        PERFORM set_config('app.guild_id', current_setting('app.home_guild_id'), true);
        INSERT INTO period_awards
            (period_type, year, period, category, user_id, username, metric, detail, games_played)
        SELECT a.period_type, a.year, a.period, a.category, s.user_id, MAX(s.username),
               a.metric, a.detail, COUNT(DISTINCT s.wordle_number)
        FROM period_awards a
        CROSS JOIN LATERAL (SELECT make_date(a.year, a.period * 3 - 2, 1) AS first_day) q
        JOIN scores s ON s.date >= q.first_day AND s.date < q.first_day + INTERVAL '3 months'
        WHERE a.period_type = 'quarter' AND a.category = 'streak'
          AND a.metric = (q.first_day + INTERVAL '3 months')::date - q.first_day
          AND s.user_id NOT IN (SELECT user_id FROM banned_users)
        GROUP BY a.period_type, a.year, a.period, a.category, a.metric, a.detail, s.user_id
        HAVING COUNT(DISTINCT s.wordle_number) = a.metric
        ON CONFLICT DO NOTHING;
        PERFORM set_config('app.guild_id', '', true);
    END IF;
END $$;
