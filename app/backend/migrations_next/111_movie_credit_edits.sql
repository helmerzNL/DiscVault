-- Cast and crew a user changed. The change is kept beside the list it changes,
-- so a refresh from TMDB or MovieVault cannot overwrite it.
-- App-Guidance: cast-and-crew-contributions.md, sync-contract.md §4g.6.

-- from_line NULL adds a line, to_line NULL removes one. removed is the source's
-- row the change replaced, so that "Restore" can put it back without a refresh.
-- job_id is the job that sends the change to MovieVault, once there is one.
CREATE TABLE IF NOT EXISTS movie_credit_edits (
    id         uuid PRIMARY KEY,
    movie_id   uuid NOT NULL REFERENCES movies(id) ON DELETE CASCADE,
    from_line  jsonb,
    to_line    jsonb,
    removed    jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_by uuid,
    job_id     text,
    queued_at  timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (from_line IS NOT NULL OR to_line IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS idx_movie_credit_edits_movie ON movie_credit_edits(movie_id, created_at);

-- The log of what was sent also holds cast lines.
ALTER TABLE movievault_v2_contributions
    DROP CONSTRAINT IF EXISTS movievault_v2_contributions_entity_type_check;
ALTER TABLE movievault_v2_contributions
    ADD CONSTRAINT movievault_v2_contributions_entity_type_check
    CHECK (entity_type IN ('release', 'box_set', 'film_credits'));
