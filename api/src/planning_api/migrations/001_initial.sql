CREATE TABLE IF NOT EXISTS client (
    id uuid PRIMARY KEY,
    name text UNIQUE NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS reviewer (
    client_id uuid NOT NULL REFERENCES client(id),
    name text NOT NULL,
    role text NOT NULL CHECK (role IN ('technical', 'meaning')),
    PRIMARY KEY (client_id, name)
);
CREATE TABLE IF NOT EXISTS dataset (
    id uuid PRIMARY KEY,
    client_id uuid NOT NULL REFERENCES client(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    name text NOT NULL,
    table_name text NOT NULL,
    current_version_id uuid
);
CREATE TABLE IF NOT EXISTS dataset_version (
    id uuid PRIMARY KEY,
    client_id uuid NOT NULL REFERENCES client(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    dataset_id uuid NOT NULL REFERENCES dataset(id),
    parent_id uuid REFERENCES dataset_version(id),
    object_key text NOT NULL UNIQUE,
    sha256 text NOT NULL,
    row_count bigint NOT NULL,
    column_types jsonb NOT NULL,
    operation text NOT NULL,
    manifest jsonb NOT NULL
);
DO $$ BEGIN
    ALTER TABLE dataset ADD CONSTRAINT dataset_current_version
        FOREIGN KEY (current_version_id) REFERENCES dataset_version(id);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;
CREATE TABLE IF NOT EXISTS record (
    id uuid PRIMARY KEY,
    client_id uuid NOT NULL REFERENCES client(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    kind text NOT NULL,
    document jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS record_scope ON record (client_id, kind);
CREATE TABLE IF NOT EXISTS job (
    id uuid PRIMARY KEY,
    client_id uuid NOT NULL REFERENCES client(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    kind text NOT NULL,
    idempotency_key text,
    request_hash text NOT NULL,
    request jsonb NOT NULL,
    status text NOT NULL DEFAULT 'queued',
    attempt integer NOT NULL DEFAULT 0,
    started_at timestamptz,
    heartbeat_at timestamptz,
    finished_at timestamptz,
    error jsonb,
    result jsonb,
    UNIQUE (client_id, kind, idempotency_key)
);
CREATE TABLE IF NOT EXISTS outbox (
    job_id uuid PRIMARY KEY REFERENCES job(id),
    dispatched_at timestamptz
);
INSERT INTO client(id, name) VALUES ('9887ede4-509e-4863-8998-586057a32181', 'demo')
ON CONFLICT DO NOTHING;
INSERT INTO reviewer(client_id, name, role) VALUES
    ('9887ede4-509e-4863-8998-586057a32181', 'technical', 'technical'),
    ('9887ede4-509e-4863-8998-586057a32181', 'planner', 'meaning')
ON CONFLICT DO NOTHING;
