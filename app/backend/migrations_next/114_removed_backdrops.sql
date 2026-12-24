-- A backdrop somebody removed stays removed (sync-contract §4.8c).
--
-- `movies.metadata.removed_backdrop_urls` is the stored truth and travels on the sync wire with the
-- rest of the metadata. Many code paths write artwork (sync, refresh, import, plugins, the gallery),
-- so the rule is enforced here once instead of in each of them: a removed image never becomes the
-- film's `backdrop_url` again, and its gallery links are hidden. Choosing it again takes it off the
-- list first (application code), and unhiding it in the gallery does the same (below).

-- A server path is the same image whatever origin a client put in front of it.
CREATE OR REPLACE FUNCTION discvault_artwork_key(url text) RETURNS text AS $$
    SELECT regexp_replace(btrim(url), '^https?://[^/]+(?=/api/next/)', '')
$$ LANGUAGE sql IMMUTABLE;

CREATE OR REPLACE FUNCTION discvault_removed_backdrop(metadata jsonb, url text) RETURNS boolean AS $$
    SELECT COALESCE(url, '') <> ''
       AND jsonb_typeof(metadata->'removed_backdrop_urls') = 'array'
       AND EXISTS (
            SELECT 1 FROM jsonb_array_elements_text(metadata->'removed_backdrop_urls') AS removed(value)
            WHERE discvault_artwork_key(removed.value) = discvault_artwork_key(url)
       )
$$ LANGUAGE sql IMMUTABLE;

CREATE OR REPLACE FUNCTION discvault_removed_backdrop_asset(film jsonb, asset uuid) RETURNS boolean AS $$
    SELECT EXISTS (
        SELECT 1 FROM media_assets ma
        WHERE ma.id = asset
          AND ma.kind = 'backdrop'
          AND (discvault_removed_backdrop(film, ma.source_url)
               OR discvault_removed_backdrop(film, '/api/next/media/assets/' || ma.id::text))
    )
$$ LANGUAGE sql STABLE;

CREATE OR REPLACE FUNCTION movies_strip_removed_backdrop() RETURNS trigger AS $$
BEGIN
    IF discvault_removed_backdrop(NEW.metadata, NEW.metadata->>'backdrop_url') THEN
        NEW.metadata := (NEW.metadata - 'backdrop_url' - 'backdrop') || '{"backdrop_locked": false}'::jsonb;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION movies_hide_removed_backdrops() RETURNS trigger AS $$
BEGIN
    IF jsonb_typeof(NEW.metadata->'removed_backdrop_urls') = 'array' THEN
        UPDATE entity_media em
        SET hidden_at = now(), is_primary = false
        WHERE em.entity_type = 'movie'
          AND em.entity_id = NEW.id
          AND em.role = 'backdrop'
          AND em.deleted_at IS NULL
          AND em.hidden_at IS NULL
          AND discvault_removed_backdrop_asset(NEW.metadata, em.media_id);
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION entity_media_keep_backdrop_removed() RETURNS trigger AS $$
DECLARE
    film jsonb;
BEGIN
    IF NEW.entity_type <> 'movie' OR NEW.role <> 'backdrop' OR NEW.deleted_at IS NOT NULL THEN
        RETURN NEW;
    END IF;
    SELECT metadata INTO film FROM movies WHERE id = NEW.entity_id;
    IF NOT COALESCE(discvault_removed_backdrop_asset(film, NEW.media_id), false) THEN
        RETURN NEW;
    END IF;
    IF TG_OP = 'UPDATE' AND OLD.hidden_at IS NOT NULL AND NEW.hidden_at IS NULL THEN
        -- Somebody unhid it in the gallery: it is wanted again.
        UPDATE movies m
        SET metadata = m.metadata || jsonb_build_object('removed_backdrop_urls', COALESCE((
                SELECT jsonb_agg(removed.value)
                FROM jsonb_array_elements_text(m.metadata->'removed_backdrop_urls') AS removed(value)
                WHERE NOT EXISTS (
                    SELECT 1 FROM media_assets ma
                    WHERE ma.id = NEW.media_id
                      AND discvault_artwork_key(removed.value) IN (
                          discvault_artwork_key(COALESCE(ma.source_url, '')),
                          '/api/next/media/assets/' || ma.id::text)
                )
            ), '[]'::jsonb)),
            updated_at = now()
        WHERE m.id = NEW.entity_id;
        RETURN NEW;
    END IF;
    NEW.hidden_at := COALESCE(NEW.hidden_at, now());
    NEW.is_primary := false;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_movies_strip_removed_backdrop ON movies;
CREATE TRIGGER trg_movies_strip_removed_backdrop
    BEFORE INSERT OR UPDATE OF metadata ON movies
    FOR EACH ROW EXECUTE FUNCTION movies_strip_removed_backdrop();

DROP TRIGGER IF EXISTS trg_movies_hide_removed_backdrops ON movies;
CREATE TRIGGER trg_movies_hide_removed_backdrops
    AFTER INSERT OR UPDATE OF metadata ON movies
    FOR EACH ROW EXECUTE FUNCTION movies_hide_removed_backdrops();

DROP TRIGGER IF EXISTS trg_entity_media_keep_backdrop_removed ON entity_media;
CREATE TRIGGER trg_entity_media_keep_backdrop_removed
    BEFORE INSERT OR UPDATE ON entity_media
    FOR EACH ROW EXECUTE FUNCTION entity_media_keep_backdrop_removed();
