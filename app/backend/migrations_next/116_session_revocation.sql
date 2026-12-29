-- Signing out and changing a password end sessions before their tokens expire.
ALTER TABLE users ADD COLUMN IF NOT EXISTS sessions_valid_after timestamptz;

CREATE TABLE IF NOT EXISTS revoked_sessions (
    token_hash text PRIMARY KEY,
    expires_at timestamptz NOT NULL
);
