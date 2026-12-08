ALTER TABLE diagnostics_meta
    ADD COLUMN last_gap_seq INTEGER NOT NULL DEFAULT 0;

UPDATE diagnostics_meta
SET last_gap_seq = COALESCE(
    (
        SELECT MAX(update_seq)
        FROM diagnostic_issues
        WHERE issue_code = 'diagnostics_monitoring_gap'
    ),
    0
)
WHERE id = 1;

CREATE TABLE diagnostic_issues_new (
    event_id TEXT PRIMARY KEY,
    dedup_key TEXT NOT NULL,
    rule_name TEXT NOT NULL,
    issue_code TEXT NOT NULL,
    subject TEXT NOT NULL,
    impact TEXT NOT NULL CHECK (impact IN ('outage', 'degraded', 'minor')),
    status TEXT NOT NULL CHECK (status IN ('active', 'resolved', 'merged')),
    first_seen_at TEXT NOT NULL,
    last_confirmed_at TEXT NOT NULL,
    resolved_at TEXT,
    merged_into_event_id TEXT,
    update_seq INTEGER NOT NULL UNIQUE,
    CHECK (
        (status = 'merged' AND merged_into_event_id IS NOT NULL AND merged_into_event_id <> event_id)
        OR (status <> 'merged' AND merged_into_event_id IS NULL)
    )
);

INSERT INTO diagnostic_issues_new (
    event_id,
    dedup_key,
    rule_name,
    issue_code,
    subject,
    impact,
    status,
    first_seen_at,
    last_confirmed_at,
    resolved_at,
    merged_into_event_id,
    update_seq
)
SELECT
    event_id,
    dedup_key,
    rule_name,
    issue_code,
    subject,
    impact,
    status,
    first_seen_at,
    last_confirmed_at,
    resolved_at,
    NULL,
    update_seq
FROM diagnostic_issues;

DROP TABLE diagnostic_issues;

ALTER TABLE diagnostic_issues_new RENAME TO diagnostic_issues;

CREATE UNIQUE INDEX IF NOT EXISTS idx_diagnostic_issues_active_dedup
    ON diagnostic_issues(dedup_key)
    WHERE status = 'active';

CREATE INDEX IF NOT EXISTS idx_diagnostic_issues_update_seq
    ON diagnostic_issues(update_seq);

CREATE INDEX IF NOT EXISTS idx_diagnostic_issues_status_resolved
    ON diagnostic_issues(status, resolved_at);

CREATE INDEX IF NOT EXISTS idx_diagnostic_issues_rule_status
    ON diagnostic_issues(rule_name, status);

CREATE INDEX IF NOT EXISTS idx_diagnostic_issues_merged_into
    ON diagnostic_issues(merged_into_event_id)
    WHERE status = 'merged';
