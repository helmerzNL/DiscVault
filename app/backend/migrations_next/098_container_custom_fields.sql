ALTER TABLE custom_field_definitions
    ADD COLUMN applies_to text[] NOT NULL DEFAULT '{movie}',
    ADD CONSTRAINT custom_field_definitions_applies_to CHECK (
        cardinality(applies_to) > 0
        AND applies_to <@ ARRAY['movie', 'container']::text[]
    );

CREATE TABLE container_custom_field_values (
    container_id  uuid NOT NULL REFERENCES containers(id) ON DELETE CASCADE,
    field_id      uuid NOT NULL REFERENCES custom_field_definitions(id) ON DELETE RESTRICT,
    value_text    text,
    value_number  numeric,
    value_date    date,
    value_boolean boolean,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (container_id, field_id),
    CHECK (num_nonnulls(value_text, value_number, value_date, value_boolean) = 1)
);

CREATE INDEX idx_container_custom_field_values_field
    ON container_custom_field_values (field_id);

INSERT INTO background_jobs (job_type, status, payload)
SELECT 'sync.catalog_republish', 'pending', jsonb_build_object(
    'reason', 'custom_field_targets_added',
    'migration', '098',
    'entities', jsonb_build_array('custom_field')
)
WHERE EXISTS (SELECT 1 FROM custom_field_definitions)
  AND NOT EXISTS (
      SELECT 1 FROM background_jobs
      WHERE job_type = 'sync.catalog_republish'
        AND (payload->>'migration' = '098'
             OR (status = 'pending' AND (
                 payload->'entities' IS NULL OR payload->'entities' ? 'custom_field'
             )))
  );
