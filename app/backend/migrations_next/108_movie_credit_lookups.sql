-- What Core knows about the cast and crew of a film, apart from the list itself.
-- App-Guidance: server-cast-and-crew.md, sync-contract.md §4g.

-- identity is what was looked up ("movie:tmdb:603"), so a corrected TMDB id is
-- noticed. retry_after NULL means: do not ask again. published_hash is the list
-- the apps were last sent, so an unchanged list is not sent twice.
-- No rows are added here: the worker takes over the films that already have
-- credits, and looks up the others.
CREATE TABLE IF NOT EXISTS movie_credit_lookups (
    movie_id       uuid PRIMARY KEY REFERENCES movies(id) ON DELETE CASCADE,
    identity       text NOT NULL,
    state          text NOT NULL CHECK (state IN ('ready', 'pending', 'unavailable')),
    checked_at     timestamptz NOT NULL DEFAULT now(),
    retry_after    timestamptz,
    published_hash text
);
