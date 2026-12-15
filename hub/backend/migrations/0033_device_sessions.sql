CREATE TABLE device_sessions (
    id TEXT PRIMARY KEY NOT NULL,
    client TEXT NOT NULL CHECK (client IN ('web', 'ios')),
    label TEXT NOT NULL,
    token_sha256 BLOB NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    revoked_at INTEGER
);
