CREATE INDEX IF NOT EXISTS idx_jobs_watchlist_follow_up
    ON jobs(status, job_id) WHERE follow_up_research = 1;
