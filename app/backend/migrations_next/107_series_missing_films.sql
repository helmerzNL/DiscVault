-- The films TMDB lists in a series, for "20 of 26" and the missing films.
-- App-Guidance: containers-box-sets-vaults-collections.md §5.6.

-- A cache, not library data: a missing film is never a record. films is a list of
-- {filmId, title, releaseDate, posterUrl} in release order.
CREATE TABLE IF NOT EXISTS tmdb_series_films (
    series_id   text PRIMARY KEY,
    films       jsonb NOT NULL DEFAULT '[]'::jsonb,
    checked_at  timestamptz,
    retry_after timestamptz NOT NULL DEFAULT now()
);
