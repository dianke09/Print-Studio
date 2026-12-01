CREATE TABLE asset_tasks_p3 (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES paired_devices(id),
    source_asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    result_asset_id TEXT REFERENCES assets(id) ON DELETE CASCADE,
    state TEXT NOT NULL CHECK (state IN ('Queued','Running','Succeeded','Failed','Cancelled')),
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK (cancel_requested IN (0,1)),
    error_json TEXT,
    operation TEXT NOT NULL DEFAULT 'convert' CHECK (operation IN ('convert','render','layout','matting','scan','pdf')),
    options_json TEXT NOT NULL DEFAULT '{}',
    mask_asset_id TEXT REFERENCES assets(id) ON DELETE CASCADE,
    result_json TEXT
);
INSERT INTO asset_tasks_p3
    SELECT id, owner_id, source_asset_id, result_asset_id, state, cancel_requested, error_json,
           operation, options_json, mask_asset_id, result_json FROM asset_tasks;
DROP TABLE asset_tasks;
ALTER TABLE asset_tasks_p3 RENAME TO asset_tasks;
CREATE INDEX asset_tasks_source ON asset_tasks(source_asset_id);
CREATE INDEX asset_tasks_mask ON asset_tasks(mask_asset_id);
CREATE INDEX asset_tasks_active ON asset_tasks(state) WHERE state IN ('Queued','Running');
CREATE UNIQUE INDEX asset_tasks_current_conversion
    ON asset_tasks(source_asset_id) WHERE operation='convert' AND state IN ('Queued','Running','Succeeded');
CREATE TABLE asset_task_inputs (
    task_id TEXT NOT NULL REFERENCES asset_tasks(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    PRIMARY KEY (task_id, position)
);
CREATE INDEX asset_task_inputs_asset ON asset_task_inputs(asset_id);
CREATE TABLE asset_task_outputs (
    task_id TEXT NOT NULL REFERENCES asset_tasks(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    PRIMARY KEY (task_id, position)
);
CREATE INDEX asset_task_outputs_asset ON asset_task_outputs(asset_id);
PRAGMA user_version = 4;
