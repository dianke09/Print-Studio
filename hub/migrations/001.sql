CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pair_codes (
    code_hash TEXT PRIMARY KEY,
    expires_at INTEGER NOT NULL,
    used_at INTEGER
);
CREATE TABLE IF NOT EXISTS pair_sessions (
    id TEXT PRIMARY KEY,
    poll_hash TEXT NOT NULL,
    name TEXT NOT NULL,
    peer TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending','approved','rejected','claimed')),
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS paired_devices (
    id TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    revoked_at INTEGER
);
CREATE TABLE IF NOT EXISTS assets (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES paired_devices(id),
    parent_id TEXT REFERENCES assets(id),
    sha256 TEXT NOT NULL,
    name TEXT NOT NULL,
    mime TEXT NOT NULL,
    bytes INTEGER NOT NULL CHECK (bytes > 0),
    kind TEXT NOT NULL CHECK (kind IN ('original','canonical','ready')),
    sensitive INTEGER NOT NULL CHECK (sensitive IN (0,1)),
    page_count INTEGER,
    warnings_json TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS assets_expires ON assets(expires_at);
CREATE INDEX IF NOT EXISTS assets_sha256 ON assets(sha256);
CREATE INDEX IF NOT EXISTS assets_parent ON assets(parent_id);
CREATE TABLE IF NOT EXISTS print_previews (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES paired_devices(id),
    asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    ready_asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    spec_json TEXT NOT NULL,
    counts_json TEXT NOT NULL,
    cap_version TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);
PRAGMA user_version = 1;
