-- Films seen without a real cover of their own release (sync-contract §4h).
--
-- MovieVault shows a general film poster until a cover of the release exists. When one arrives,
-- the film is refreshed once so it takes it over. Only a film listed here is refreshed: without
-- the list, an upgrade would fetch the artwork of every film whose release has a cover.
CREATE TABLE IF NOT EXISTS movievault_v2_cover_awaited (
    movie_id uuid NOT NULL REFERENCES movies(id) ON DELETE CASCADE,
    release_id uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (movie_id, release_id)
);
