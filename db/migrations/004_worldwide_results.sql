-- Awards saved before they carried worldwide results. Later ones look theirs up.
DO $$
BEGIN
    -- Row-level security applies here too, so name the server whose rows these are.
    PERFORM set_config('app.guild_id', current_setting('app.home_guild_id', true), true);
    UPDATE period_awards a SET detail = a.detail || E'\n' || w.line
    FROM (VALUES
        ('solve', 1790, '🌍 Worldwide (1.8M players): 5.6 average, 70% solved it, only 2% in 2 or fewer'),
        ('solve', 1880, '🌍 Worldwide (1.8M players): 4.6 average, 97% solved it, only 1% in 2 or fewer'),
        ('solve', 1964, '🌍 Worldwide (1.8M players): 4.2 average, 98% solved it, fewer than 1% in 2 or fewer'),
        ('hardest', 1888, '🌍 Worldwide (1.8M players): 4.6 average, 95% solved it'),
        ('hardest', 1973, '🌍 Worldwide (1.8M players): 5.2 average, 79% solved it')
    ) AS w (category, puzzle, line)
    WHERE a.category = w.category AND a.detail LIKE '%Wordle #' || w.puzzle || ' %'
      AND a.detail NOT LIKE '%Worldwide%';
    PERFORM set_config('app.guild_id', '', true);
END $$;
