-- How players everywhere did on each puzzle: public numbers, the same for every server,
-- so no guild_id and no row-level security. `guesses` is the percentage that needed 1 to
-- 6 guesses. `average` counts a fail as 7, like the leaderboards do.
CREATE TABLE puzzle_results (
    wordle_number INTEGER PRIMARY KEY,
    answer TEXT NOT NULL,
    guesses INTEGER[] NOT NULL CHECK (cardinality(guesses) = 6),
    solved INTEGER NOT NULL,
    players INTEGER NOT NULL,
    average NUMERIC NOT NULL
);
