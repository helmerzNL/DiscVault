-- DiscVault Next: bring devices that synced earlier in line with each role's
-- visibility. The worker re-sends the live films and containers once, and only
-- where some user's role sees less than everything (next_sync_access.py).
INSERT INTO background_jobs (job_type, status, payload)
SELECT
    'sync.catalog_republish',
    'pending',
    jsonb_build_object('reason', 'visibility_refresh', 'visibility', true, 'migration', '117')
WHERE (
        EXISTS (SELECT 1 FROM movies WHERE deleted_at IS NULL)
        OR EXISTS (SELECT 1 FROM containers WHERE deleted_at IS NULL)
  )
  AND NOT EXISTS (
      SELECT 1 FROM background_jobs
      WHERE job_type = 'sync.catalog_republish'
        AND payload->>'migration' = '117'
  );
