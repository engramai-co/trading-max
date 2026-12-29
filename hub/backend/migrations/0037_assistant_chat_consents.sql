CREATE TABLE assistant_chat_consents (
    integration_id TEXT PRIMARY KEY REFERENCES integration_settings(integration_id) ON DELETE CASCADE,
    destination TEXT NOT NULL,
    integration_revision INTEGER NOT NULL,
    preferences_revision INTEGER NOT NULL
);

CREATE INDEX assistant_deleted_connections ON settings_audit(integration_id, audit_id)
WHERE action = 'integration.deleted';
