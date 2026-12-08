CREATE TABLE IF NOT EXISTS diagnostics_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    epoch TEXT NOT NULL,
    last_evaluated_at TEXT,
    last_evaluation_status TEXT NOT NULL DEFAULT 'never'
        CHECK (last_evaluation_status IN ('never', 'ok', 'degraded')),
    backup_configured INTEGER NOT NULL DEFAULT 0 CHECK (backup_configured IN (0, 1)),
    backup_last_success_at TEXT,
    backup_expected_interval_seconds INTEGER,
    cursor_floor_seq INTEGER NOT NULL DEFAULT 0,
    next_seq INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS diagnostic_issues (
    event_id TEXT PRIMARY KEY,
    dedup_key TEXT NOT NULL,
    rule_name TEXT NOT NULL,
    issue_code TEXT NOT NULL,
    subject TEXT NOT NULL,
    impact TEXT NOT NULL CHECK (impact IN ('outage', 'degraded', 'minor')),
    status TEXT NOT NULL CHECK (status IN ('active', 'resolved')),
    first_seen_at TEXT NOT NULL,
    last_confirmed_at TEXT NOT NULL,
    resolved_at TEXT,
    update_seq INTEGER NOT NULL UNIQUE
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_diagnostic_issues_active_dedup
    ON diagnostic_issues(dedup_key)
    WHERE status = 'active';

CREATE INDEX IF NOT EXISTS idx_diagnostic_issues_update_seq
    ON diagnostic_issues(update_seq);

CREATE INDEX IF NOT EXISTS idx_diagnostic_issues_status_resolved
    ON diagnostic_issues(status, resolved_at);

CREATE INDEX IF NOT EXISTS idx_diagnostic_issues_rule_status
    ON diagnostic_issues(rule_name, status);

CREATE TABLE IF NOT EXISTS admin_credentials (
    credential_id TEXT PRIMARY KEY,
    label TEXT NOT NULL DEFAULT '',
    salt_hex TEXT NOT NULL,
    token_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    revoked_at TEXT
);

CREATE TABLE IF NOT EXISTS service_starts (
    start_id INTEGER PRIMARY KEY AUTOINCREMENT,
    service_name TEXT NOT NULL,
    started_at TEXT NOT NULL,
    pid INTEGER,
    instance_key TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_service_starts_unique
    ON service_starts(service_name, instance_key);

CREATE INDEX IF NOT EXISTS idx_service_starts_lookup
    ON service_starts(service_name, started_at);
