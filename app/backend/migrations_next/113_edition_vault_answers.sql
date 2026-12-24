-- "No" to a Vault suggestion for a film owned on more than one disc.
-- App-Guidance: containers-box-sets-vaults-collections.md §6.
-- Kept per disc: a disc bought later is not in here, so the film is asked again.
-- No foreign key on user_id: an instance without authentication uses the nil id.
CREATE TABLE IF NOT EXISTS edition_vault_answers (
    user_id     uuid NOT NULL,
    movie_id    uuid NOT NULL REFERENCES movies(id) ON DELETE CASCADE,
    answered_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, movie_id)
);
