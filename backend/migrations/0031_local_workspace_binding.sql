CREATE TABLE IF NOT EXISTS state_instance (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    instance_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);

INSERT OR IGNORE INTO state_instance (singleton, instance_id, created_at)
VALUES (
    1,
    lower(hex(randomblob(16))),
    strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
);

CREATE TABLE IF NOT EXISTS job_sync_accounts (
    job_id TEXT PRIMARY KEY REFERENCES jobs(job_id) ON DELETE CASCADE,
    snapshot_run_id TEXT NOT NULL,
    account_fingerprints_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_job_sync_accounts_run
    ON job_sync_accounts(snapshot_run_id);
