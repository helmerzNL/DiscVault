-- Old snapshots have no parent ID. Only a new full sync can supply it.
ALTER TABLE digital_media_episodes ADD COLUMN IF NOT EXISTS season_external_id text;
