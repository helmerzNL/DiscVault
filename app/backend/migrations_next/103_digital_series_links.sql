ALTER TABLE digital_media_items ADD COLUMN IF NOT EXISTS tmdb_tv_id text;

CREATE INDEX IF NOT EXISTS idx_digital_media_items_tmdb_tv
    ON digital_media_items(tmdb_tv_id) WHERE media_type = 'show';
CREATE INDEX IF NOT EXISTS idx_series_identifiers_tmdb_tv
    ON series_identifiers(identifier, series_id) WHERE identifier_type = 'tmdb_tv';

-- One match per digital item. Several providers can confirm the same series,
-- but two live series claiming one TV id must not be resolved by row order.
CREATE OR REPLACE VIEW digital_media_matches AS
    SELECT d.id AS item_id, m.id AS movie_id, NULL::uuid AS series_id
    FROM digital_media_items d
    JOIN movies m ON m.id = d.matched_movie_id
    WHERE d.media_type = 'movie' AND m.media_type = 'MOVIE' AND m.deleted_at IS NULL
    UNION ALL
    SELECT d.id, NULL::uuid, tv.series_id
    FROM digital_media_items d
    JOIN (
        SELECT si.identifier, min(si.series_id::text)::uuid AS series_id
        FROM series_identifiers si
        JOIN series s ON s.id = si.series_id AND s.deleted_at IS NULL
        WHERE si.identifier_type = 'tmdb_tv'
        GROUP BY si.identifier
        HAVING count(DISTINCT si.series_id) = 1
    ) tv ON tv.identifier = d.tmdb_tv_id
    WHERE d.media_type = 'show';

-- Expand only when reading discs: a new season inherits the show link
-- immediately, without duplicating Jellyfin items or inflating source counts.
CREATE OR REPLACE VIEW digital_media_disc_links AS
    SELECT item_id, movie_id FROM digital_media_matches WHERE movie_id IS NOT NULL
    UNION ALL
    SELECT dm.item_id, m.id
    FROM digital_media_matches dm
    JOIN movies m ON m.series_id = dm.series_id
    WHERE m.media_type = 'SHOW' AND m.deleted_at IS NULL;
