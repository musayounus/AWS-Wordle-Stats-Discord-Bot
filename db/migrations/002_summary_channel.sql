-- Which channel a daily summary came from. The Wordle app keeps a separate group streak
-- in each, and the streak is what dates a summary. Unknown for the ones already stored.
ALTER TABLE summary_log ADD COLUMN channel_id BIGINT;
