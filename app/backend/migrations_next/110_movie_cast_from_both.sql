-- MovieVault first, TMDB for what is missing: a film can show people of both.
-- App-Guidance: server-cast-and-crew.md section 12.

-- The film's own cast is TMDB's answer, so MovieVault's other people stand beside
-- it. False for a cast from an import, which nothing is added to.
ALTER TABLE movie_credit_lookups ADD COLUMN IF NOT EXISTS tmdb_cast boolean NOT NULL DEFAULT false;
