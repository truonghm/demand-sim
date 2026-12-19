CREATE TABLE IF NOT EXISTS schema_definition (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    client_id uuid NOT NULL REFERENCES client(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    table_name text NOT NULL,
    revision integer NOT NULL,
    definition jsonb NOT NULL,
    UNIQUE (client_id, table_name, revision)
);
CREATE TABLE IF NOT EXISTS validation_rule (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    client_id uuid NOT NULL REFERENCES client(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    code text NOT NULL,
    revision integer NOT NULL,
    definition jsonb NOT NULL,
    UNIQUE (client_id, code, revision)
);
