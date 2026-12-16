-- A container (typically a box set) may be linked to the TV series it holds.
--
-- The link lives on the container, not on its member discs: the discs carry their
-- own movies.series_id (063), and a box set of a show is a statement about the
-- whole of it -- "this box set is that series" -- which the discs cannot make
-- individually. Linking a container also fills the series on member discs that
-- have none (never re-pointing one that already belongs elsewhere); that is done
-- by the route, not by a trigger, so each disc change reaches sync as an edit.
--
-- ON DELETE SET NULL: deleting a series must not delete or block a container.
-- Not published on the sync wire in this version; native clients do not model it.

ALTER TABLE containers
    ADD COLUMN IF NOT EXISTS series_id uuid REFERENCES series(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_containers_series
    ON containers(series_id) WHERE series_id IS NOT NULL;
