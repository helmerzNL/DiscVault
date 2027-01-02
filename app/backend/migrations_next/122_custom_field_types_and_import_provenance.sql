-- Two more custom field types: several choices at once, and an amount of money.
--
-- Neither needs a new value column. A `multiselect` value is the chosen option
-- keys in `value_text`, separated by one space: a key is `[a-z][a-z0-9_]*`, so
-- a space can never be part of one, and "which films have this choice" is
-- `key = ANY(string_to_array(value_text, ' '))`. A `currency` value is a number
-- in `value_number`; the type only says how it is entered and shown.
--
-- Keeping the four columns means the backup archive and the "exactly one
-- value" CHECK are untouched.

ALTER TABLE custom_field_definitions
    DROP CONSTRAINT IF EXISTS custom_field_definitions_type;

ALTER TABLE custom_field_definitions
    ADD CONSTRAINT custom_field_definitions_type CHECK (
        field_type IN ('text', 'number', 'date', 'boolean', 'select', 'multiselect', 'currency'));

-- Where a film's release facts came from when an import wrote them.
-- Rules: App-Guidance projects/discvault/specs/collection-import-normalization.md §17.
--
-- One row per film per import run that filled something. `fields` maps a field
-- to a fingerprint of the value the import wrote, so a value the owner changed
-- afterwards is told apart from the imported one. `{"*": null}` stands for an
-- import from before this table: every field, unknown which.
--
-- Rows are only ever added. The table is never part of the sync to the apps and
-- never sent anywhere: it exists so that what an import brought in can be kept
-- out of, or taken back from, anything that is shared.
CREATE TABLE IF NOT EXISTS movie_import_provenance (
    id          uuid PRIMARY KEY,
    movie_id    uuid NOT NULL REFERENCES movies(id) ON DELETE CASCADE,
    plugin_id   text NOT NULL,
    fields      jsonb NOT NULL,
    imported_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_movie_import_provenance_movie
    ON movie_import_provenance(movie_id, imported_at);

-- Films an import touched before this table existed. `import_source` was
-- overwritten by a later import and never said which fields, so each gets the
-- "every field" mark of the import that touched it last.
INSERT INTO movie_import_provenance (id, movie_id, plugin_id, fields, imported_at)
SELECT gen_random_uuid(), m.id, m.metadata->>'import_source', '{"*": null}'::jsonb, m.created_at
FROM movies m
WHERE COALESCE(m.metadata->>'import_source', '') <> ''
  AND NOT EXISTS (SELECT 1 FROM movie_import_provenance p WHERE p.movie_id = m.id);

-- Cast and crew an import read from the owner's file are stored as changes
-- beside the list, like the owner's own. `import_source` marks them, and a
-- marked change is never sent to MovieVault by itself.
ALTER TABLE movie_credit_edits
    ADD COLUMN IF NOT EXISTS import_source text;
