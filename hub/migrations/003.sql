ALTER TABLE conversion_tasks RENAME TO asset_tasks;
ALTER TABLE asset_tasks RENAME COLUMN pdf_asset_id TO result_asset_id;
ALTER TABLE asset_tasks ADD COLUMN operation TEXT NOT NULL DEFAULT 'convert'
    CHECK (operation IN ('convert','render','layout','matting'));
ALTER TABLE asset_tasks ADD COLUMN options_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE asset_tasks ADD COLUMN mask_asset_id TEXT REFERENCES assets(id) ON DELETE CASCADE;
ALTER TABLE asset_tasks ADD COLUMN result_json TEXT;
DROP INDEX conversion_tasks_source;
DROP INDEX conversion_tasks_current;
CREATE INDEX asset_tasks_source ON asset_tasks(source_asset_id);
CREATE INDEX asset_tasks_mask ON asset_tasks(mask_asset_id);
CREATE INDEX asset_tasks_active ON asset_tasks(state) WHERE state IN ('Queued','Running');
CREATE UNIQUE INDEX asset_tasks_current_conversion
    ON asset_tasks(source_asset_id) WHERE operation='convert' AND state IN ('Queued','Running','Succeeded');
PRAGMA user_version = 3;
