-- Cast and crew from MovieVault, for films TMDB gives no cast for.
-- App-Guidance: server-cast-and-crew.md §12, MovieVault contract credits-1.

-- MovieVault's list as downloaded, one row per title of theirs.
CREATE TABLE IF NOT EXISTS movievault_credits (
    film_id     uuid PRIMARY KEY,
    tmdb        text,
    tmdb_tv     text,
    imdb        text,
    record      jsonb NOT NULL,
    record_hash text NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_movievault_credits_tmdb ON movievault_credits(tmdb);
CREATE INDEX IF NOT EXISTS idx_movievault_credits_tmdb_tv ON movievault_credits(tmdb_tv);
CREATE INDEX IF NOT EXISTS idx_movievault_credits_imdb ON movievault_credits(imdb);

CREATE TABLE IF NOT EXISTS movievault_credits_state (
    singleton       boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    origin          text NOT NULL,
    cursor          text NOT NULL,
    attributions    jsonb NOT NULL DEFAULT '[]'::jsonb,
    max_age_days    integer NOT NULL,
    last_success_at timestamptz NOT NULL DEFAULT now()
);

-- 'movievault' on what came from there, so it can be replaced, taken away again
-- and left out of a backup. NULL is everything else.
ALTER TABLE movie_credits ADD COLUMN IF NOT EXISTS source text;
CREATE INDEX IF NOT EXISTS idx_movie_credits_movievault ON movie_credits(movie_id) WHERE source = 'movievault';

-- People are recognised by number. The primary key starts with the person.
CREATE INDEX IF NOT EXISTS idx_person_identifiers_identifier ON person_identifiers(identifier);

-- Which list of MovieVault a film shows.
ALTER TABLE movie_credit_lookups ADD COLUMN IF NOT EXISTS movievault_hash text;
