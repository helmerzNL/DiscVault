-- #1002: films added from the apps, the add screen, the box-set builder or a
-- plugin import were saved without an owner, which left them out of
-- "My library". Give each one the best owner on record, in this order: the
-- person the audit log names as having added it, whoever shared it into a media
-- group (the same attribution lending already falls back to), the instance owner.
-- updated_at stays as it is: nothing about the film itself changed.
WITH creators AS (
    SELECT DISTINCT ON (a.target_id) a.target_id, a.actor_user_id
    FROM audit_events a
    WHERE a.event_type = 'movie.updated'
      AND a.target_type = 'movie'
      AND a.metadata->>'created' = 'true'
      AND a.actor_user_id IS NOT NULL
    ORDER BY a.target_id, a.created_at, a.id
)
UPDATE movies m
SET owner_id = c.actor_user_id
FROM creators c
WHERE m.owner_id IS NULL
  AND c.target_id = m.id::text;

WITH shared AS (
    SELECT DISTINCT ON (mgm.movie_id) mgm.movie_id, u.id AS user_id
    FROM media_group_movies mgm
    JOIN media_groups g ON g.id = mgm.group_id
    JOIN users u ON u.id::text = COALESCE(NULLIF(mgm.metadata->>'added_by', ''), g.created_by::text)
    ORDER BY mgm.movie_id, mgm.created_at, mgm.group_id
)
UPDATE movies m
SET owner_id = s.user_id
FROM shared s
WHERE m.owner_id IS NULL
  AND s.movie_id = m.id;

WITH instance_owner AS (
    SELECT u.id
    FROM users u
    JOIN user_roles ur ON ur.user_id = u.id
    JOIN roles r ON r.id = ur.role_id
    WHERE r.key = 'owner'
    ORDER BY
        CASE WHEN u.status = 'active' THEN 0 ELSE 1 END,
        u.created_at ASC,
        u.id ASC
    LIMIT 1
)
UPDATE movies m
SET owner_id = instance_owner.id
FROM instance_owner
WHERE m.owner_id IS NULL;
