-- Containers get a private free-text notes field, alongside the public
-- description. NULL means "no notes"; the apps and the PWA treat an empty
-- string and NULL the same way.
ALTER TABLE containers
    ADD COLUMN IF NOT EXISTS notes text;

-- Apps pick the new field up through the catalog: ask for one republish so
-- containers already on a device are re-sent with the (empty) notes key.
INSERT INTO background_jobs (job_type, status, payload)
SELECT 'sync.catalog_republish', 'pending', jsonb_build_object(
    'reason', 'container_notes_added',
    'migration', '100',
    'entities', jsonb_build_array('container')
)
WHERE EXISTS (SELECT 1 FROM containers)
  AND NOT EXISTS (
      SELECT 1 FROM background_jobs
      WHERE job_type = 'sync.catalog_republish'
        AND (payload->>'migration' = '100'
             OR (status = 'pending' AND (
                 payload->'entities' IS NULL OR payload->'entities' ? 'container'
             )))
  );
