CREATE TABLE IF NOT EXISTS connected_ai_link (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    workspace TEXT NOT NULL,
    binding TEXT NOT NULL,
    reference TEXT NOT NULL UNIQUE,
    mode TEXT NOT NULL CHECK (mode IN ('enabled', 'paused', 'revoking'))
);

CREATE TABLE IF NOT EXISTS connected_ai_evidence (
    fact_id TEXT PRIMARY KEY,
    reference TEXT NOT NULL REFERENCES connected_ai_link(reference) ON DELETE CASCADE,
    run_id TEXT NOT NULL,
    fact_json TEXT NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (unixepoch())
);
