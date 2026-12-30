-- What an import job created so far, one row per film or container. A rerun of
-- an interrupted job reads it to know which records were its own, for the
-- report and for undoing the import. It was a list inside background_jobs.result
-- that was rewritten whole after every row, which grows with the square of the
-- file's length.
CREATE TABLE IF NOT EXISTS import_job_records (
    job_id uuid NOT NULL REFERENCES background_jobs(id) ON DELETE CASCADE,
    record_type text NOT NULL CHECK (record_type IN ('movie', 'container')),
    record_id uuid NOT NULL,
    PRIMARY KEY (job_id, record_type, record_id)
);
