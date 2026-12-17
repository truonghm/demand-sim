ALTER TABLE dataset_version ADD COLUMN IF NOT EXISTS schema_definition_id uuid REFERENCES schema_definition(id);

CREATE TABLE IF NOT EXISTS version_source (
    version_id uuid NOT NULL REFERENCES dataset_version(id),
    role text NOT NULL,
    source_version_id uuid NOT NULL REFERENCES dataset_version(id),
    PRIMARY KEY (version_id, role)
);
