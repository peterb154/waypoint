-- Each job's real Places spend (issue #21). The worker's stdout log line is lost
-- on every container rebuild, so keep the counts on the job row to re-tune
-- EST_USD_PER_SCORE from. Added to (not overwritten) when a parked job re-runs.

ALTER TABLE sweep_jobs ADD COLUMN IF NOT EXISTS places_search  INTEGER NOT NULL DEFAULT 0;
ALTER TABLE sweep_jobs ADD COLUMN IF NOT EXISTS places_details INTEGER NOT NULL DEFAULT 0;
-- (town, mode) verdicts stored: the denominator for $/score.
ALTER TABLE sweep_jobs ADD COLUMN IF NOT EXISTS scores         INTEGER NOT NULL DEFAULT 0;
