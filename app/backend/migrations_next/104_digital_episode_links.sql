-- This is a source snapshot, not part of the collection. Keep ranges intact
-- so a double episode still opens one file, even after a season refresh.
CREATE TABLE IF NOT EXISTS digital_media_episodes (
    show_item_id uuid NOT NULL REFERENCES digital_media_items(id) ON DELETE CASCADE,
    external_id text NOT NULL,
    season_number integer NOT NULL CHECK (season_number >= 0),
    episode_number integer NOT NULL CHECK (episode_number >= 0),
    episode_number_end integer NOT NULL CHECK (episode_number_end >= episode_number),
    playback_url text NOT NULL,
    PRIMARY KEY (show_item_id, external_id)
);

CREATE INDEX IF NOT EXISTS idx_digital_media_episodes_season
    ON digital_media_episodes(show_item_id, season_number, episode_number);
