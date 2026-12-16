-- Series suggestions and edition Vaults.
-- App-Guidance: containers-box-sets-vaults-collections.md §5 to §7.

-- The TMDB series of a film, cached per TMDB film id so two discs of one film
-- are looked up once. series_id NULL means "asked, none" (or not answered yet).
CREATE TABLE IF NOT EXISTS tmdb_film_series (
    film_id     text PRIMARY KEY,
    series_id   text,
    series_name text,
    checked_at  timestamptz NOT NULL DEFAULT now(),
    retry_after timestamptz NOT NULL DEFAULT now()
);

-- What a user answered to a suggestion. film_id '' is the answer to "create a
-- Collection for this series"; a film id is the answer to "add this film".
-- No foreign key on user_id: an instance without authentication uses the nil id.
CREATE TABLE IF NOT EXISTS series_suggestion_answers (
    user_id     uuid NOT NULL,
    series_id   text NOT NULL,
    film_id     text NOT NULL DEFAULT '',
    answer      text NOT NULL CHECK (answer IN ('accepted', 'dismissed')),
    answered_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, series_id, film_id)
);

-- Discs the automatic grouping has looked at. `placed` means it put the disc in
-- a Vault, so a user who took it out again is not overruled.
CREATE TABLE IF NOT EXISTS edition_vault_discs (
    movie_id uuid PRIMARY KEY REFERENCES movies(id) ON DELETE CASCADE,
    placed   boolean NOT NULL DEFAULT false,
    seen_at  timestamptz NOT NULL DEFAULT now()
);
