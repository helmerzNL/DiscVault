-- DiscVault Next: an own cover scan sent to MovieVault, one row per send.
--
-- A coupled client may not contribute an image itself; it asks this server,
-- which sends under its own MovieVault instance (App-Guidance
-- `contributing-own-photos-as-posters.md` §5b). The send is two legs -- signed
-- metadata, then the bytes -- and either can be interrupted, so the row is
-- what lets the next attempt finish the same contribution instead of opening
-- a second one.
--
-- Its own table rather than more rows in `movievault_v2_contributions`. That
-- log describes a field correction: `fields`, `base_revision`, an entity type
-- limited to release and box set. An image send has none of those and three
-- things that log has no column for: the `assetId` that must survive every
-- retry, whether the upload has gone through, and the image it came from.
--
-- One row per image, release and side, enforced below: that triple *is* the
-- idempotency the route promises. The `asset_id` is minted once, on insert,
-- and never changes -- MovieVault keys the upload on it, so a new one would be
-- a second contribution of the same photograph.
--
-- `media_id` has no foreign key, for the reason `movievault_v2_contributions`
-- gives for its entity ids: deleting the image locally does not retract what
-- was sent, and the record of it stays true without the row it came from.
--
-- `submitted_by` is the DiscVault user who confirmed the send. It stays here
-- and is never sent: MovieVault sees this server, not its users (§5a).

CREATE TABLE IF NOT EXISTS movievault_v2_asset_contributions (
    id              uuid PRIMARY KEY,
    media_id        uuid NOT NULL,
    movie_id        uuid REFERENCES movies(id) ON DELETE SET NULL,
    release_id      uuid NOT NULL,
    asset_type      varchar(16) NOT NULL CHECK (asset_type IN ('front_cover', 'back_cover')),
    asset_id        uuid NOT NULL,
    job_id          uuid,
    contribution_id varchar(128),
    status          varchar(32) NOT NULL DEFAULT 'queued',
    uploaded        boolean NOT NULL DEFAULT false,
    uploaded_at     timestamptz,
    last_error      varchar(160),
    submitted_by    uuid,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_movievault_v2_asset_contributions_target
    ON movievault_v2_asset_contributions(media_id, release_id, asset_type);

CREATE UNIQUE INDEX IF NOT EXISTS idx_movievault_v2_asset_contributions_asset
    ON movievault_v2_asset_contributions(asset_id);

-- The status poll knows the MovieVault contribution id and nothing else.
CREATE INDEX IF NOT EXISTS idx_movievault_v2_asset_contributions_contribution
    ON movievault_v2_asset_contributions(contribution_id)
    WHERE contribution_id IS NOT NULL;

-- The route's rate guard counts sends started in the last hour.
CREATE INDEX IF NOT EXISTS idx_movievault_v2_asset_contributions_created
    ON movievault_v2_asset_contributions(created_at);
