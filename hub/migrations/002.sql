CREATE TABLE conversion_tasks (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES paired_devices(id),
    source_asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    pdf_asset_id TEXT REFERENCES assets(id) ON DELETE CASCADE,
    state TEXT NOT NULL CHECK (state IN ('Queued','Running','Succeeded','Failed','Cancelled')),
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK (cancel_requested IN (0,1)),
    error_json TEXT
);
CREATE INDEX conversion_tasks_source ON conversion_tasks(source_asset_id);
CREATE UNIQUE INDEX conversion_tasks_current
    ON conversion_tasks(source_asset_id) WHERE state IN ('Queued','Running','Succeeded');
PRAGMA user_version = 2;
