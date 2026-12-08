UPDATE admin_credentials
SET revoked_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
WHERE revoked_at IS NULL
  AND credential_id NOT IN (
      SELECT credential_id
      FROM admin_credentials
      WHERE revoked_at IS NULL
      ORDER BY created_at DESC, credential_id DESC
      LIMIT 1
  );

CREATE UNIQUE INDEX IF NOT EXISTS idx_admin_credentials_single_active
    ON admin_credentials((1))
    WHERE revoked_at IS NULL;
