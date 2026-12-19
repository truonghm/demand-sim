CREATE TABLE IF NOT EXISTS job_result (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    client_id uuid NOT NULL REFERENCES client(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    job_id uuid NOT NULL REFERENCES job(id),
    table_name text NOT NULL,
    version_id uuid NOT NULL REFERENCES dataset_version(id),
    diagnostics jsonb NOT NULL,
    UNIQUE (job_id, table_name)
);
