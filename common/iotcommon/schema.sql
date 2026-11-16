-- Schéma de la base `platform` (contrat, section 8).
-- Idempotent : peut être rejoué à chaque démarrage de l'ingestion.

CREATE TABLE IF NOT EXISTS nodes (
    node        TEXT PRIMARY KEY,
    network     TEXT NOT NULL,
    native_id   TEXT,
    role        TEXT,
    period_s    INTEGER NOT NULL,
    meta        JSONB NOT NULL DEFAULT '{}'::jsonb,
    first_seen  TIMESTAMPTZ,
    last_seen   TIMESTAMPTZ,
    temperature DOUBLE PRECISION,
    humidity    DOUBLE PRECISION,
    pressure    DOUBLE PRECISION,
    battery     DOUBLE PRECISION,
    link        JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS measurements (
    id          BIGSERIAL PRIMARY KEY,
    node        TEXT NOT NULL,
    msg_id      TEXT NOT NULL,
    received_at TIMESTAMPTZ NOT NULL,
    temperature DOUBLE PRECISION NOT NULL,
    humidity    DOUBLE PRECISION NOT NULL,
    pressure    DOUBLE PRECISION NOT NULL,
    battery     DOUBLE PRECISION NOT NULL,
    link        JSONB NOT NULL DEFAULT '{}'::jsonb,
    query_token INTEGER,
    -- Dédoublonnage : un même message d'un même nœud n'est stocké qu'une fois.
    CONSTRAINT measurements_node_msg_unique UNIQUE (node, msg_id)
);
CREATE INDEX IF NOT EXISTS measurements_node_time ON measurements (node, received_at DESC);

CREATE TABLE IF NOT EXISTS rejects (
    id          BIGSERIAL PRIMARY KEY,
    node        TEXT,
    network     TEXT,
    received_at TIMESTAMPTZ NOT NULL,
    reason      TEXT NOT NULL,
    details     JSONB NOT NULL DEFAULT '[]'::jsonb
);
CREATE INDEX IF NOT EXISTS rejects_time ON rejects (received_at DESC);

CREATE TABLE IF NOT EXISTS queries (
    id          UUID PRIMARY KEY,
    node        TEXT NOT NULL,
    network     TEXT NOT NULL,
    token       INTEGER NOT NULL,
    state       TEXT NOT NULL,
    detail      TEXT NOT NULL DEFAULT '',
    created_at  TIMESTAMPTZ NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL,
    expires_at  TIMESTAMPTZ NOT NULL,
    duration_ms INTEGER
);
CREATE INDEX IF NOT EXISTS queries_time ON queries (created_at DESC);

CREATE TABLE IF NOT EXISTS counters (
    name  TEXT PRIMARY KEY,
    value BIGINT NOT NULL DEFAULT 0
);
INSERT INTO counters (name) VALUES ('received'), ('accepted'), ('rejected'), ('deduplicated'), ('replays')
ON CONFLICT (name) DO NOTHING;
