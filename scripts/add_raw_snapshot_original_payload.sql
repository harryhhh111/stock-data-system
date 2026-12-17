BEGIN;

CREATE TABLE IF NOT EXISTS raw_snapshot_original_payload (
    snapshot_id          BIGINT PRIMARY KEY REFERENCES raw_snapshot_version(snapshot_id),
    payload_text         TEXT NOT NULL,
    content_hash         CHAR(64) NOT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

COMMENT ON TABLE raw_snapshot_original_payload IS
    'ASCII-escaped original JSON payload; preserves Unicode under SQL_ASCII without modifying raw_snapshot_version';

COMMIT;
