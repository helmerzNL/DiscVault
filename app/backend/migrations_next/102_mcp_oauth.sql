-- OAuth 2.1 for the MCP endpoint (AI apps). Spec: App-Guidance
-- projects/discvault/specs/mcp-oauth-ai-apps.md.
--
-- Three tables, all additive. Existing API tokens (api_access_tokens) are not
-- touched: both credentials live side by side. Every secret is stored as a
-- SHA-256 hash; the dvoc_ / dvoa_ / dvor_ prefixes are not secret.

CREATE TABLE IF NOT EXISTS mcp_oauth_clients (
    client_id       text PRIMARY KEY,
    client_name     text NOT NULL,
    redirect_uris   jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_at      timestamptz NOT NULL DEFAULT now(),
    -- Set the first time a code is issued for the client. A client that never
    -- received a grant is removed by the clean-up; one that has tokens never is.
    first_grant_at  timestamptz
);

CREATE TABLE IF NOT EXISTS mcp_oauth_codes (
    code_hash        text PRIMARY KEY,
    client_id        text NOT NULL REFERENCES mcp_oauth_clients(client_id) ON DELETE CASCADE,
    user_id          uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    redirect_uri     text NOT NULL,
    code_challenge   text NOT NULL,
    resource         text NOT NULL,
    credential_epoch text NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now(),
    expires_at       timestamptz NOT NULL,
    used_at          timestamptz
);

CREATE INDEX IF NOT EXISTS idx_mcp_oauth_codes_expires ON mcp_oauth_codes(expires_at);

-- One row per consent = one token family. The current access and refresh hash
-- live on the row; rotation replaces them, and the previous refresh hash is
-- kept so that presenting it again is recognised as reuse.
CREATE TABLE IF NOT EXISTS mcp_oauth_grants (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    client_id             text NOT NULL REFERENCES mcp_oauth_clients(client_id) ON DELETE CASCADE,
    user_id               uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    resource              text NOT NULL,
    credential_epoch      text NOT NULL,
    permission_keys       jsonb NOT NULL DEFAULT '[]'::jsonb,
    access_hash           text NOT NULL UNIQUE,
    access_expires_at     timestamptz NOT NULL,
    refresh_hash          text NOT NULL UNIQUE,
    refresh_expires_at    timestamptz NOT NULL,
    previous_refresh_hash text,
    created_at            timestamptz NOT NULL DEFAULT now(),
    last_used_at          timestamptz,
    revoked_at            timestamptz,
    revoked_reason        text
);

CREATE INDEX IF NOT EXISTS idx_mcp_oauth_grants_user
    ON mcp_oauth_grants(user_id, revoked_at, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_mcp_oauth_grants_prev_refresh
    ON mcp_oauth_grants(previous_refresh_hash) WHERE previous_refresh_hash IS NOT NULL;
