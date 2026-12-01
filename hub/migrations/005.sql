ALTER TABLE assets ADD COLUMN created_at INTEGER NOT NULL DEFAULT 0;
ALTER TABLE assets ADD COLUMN library_kind TEXT NOT NULL DEFAULT 'internal'
    CHECK (library_kind IN ('internal', 'original', 'work'));

UPDATE assets SET
    created_at=MAX(0, expires_at-86400),
    library_kind=CASE
        WHEN kind='original' AND parent_id IS NULL THEN 'original'
        WHEN kind='original' OR EXISTS (
            SELECT 1 FROM asset_tasks AS task
            WHERE task.result_asset_id=assets.id AND task.operation IN ('convert', 'render', 'layout', 'pdf', 'scan')
        ) OR EXISTS (
            SELECT 1 FROM asset_task_outputs AS output JOIN asset_tasks AS task ON task.id=output.task_id
            WHERE output.asset_id=assets.id AND task.operation IN ('render', 'layout', 'pdf', 'scan')
        ) THEN 'work'
        ELSE 'internal'
    END;

CREATE INDEX assets_library_order
    ON assets(owner_id, created_at DESC, id DESC) WHERE library_kind!='internal';

CREATE TABLE asset_library (
    asset_id TEXT PRIMARY KEY REFERENCES assets(id) ON DELETE CASCADE,
    favorite INTEGER NOT NULL DEFAULT 0 CHECK (favorite IN (0, 1)),
    category TEXT
);

CREATE INDEX asset_library_favorites ON asset_library(asset_id) WHERE favorite=1;

CREATE VIEW library_retained_assets AS
WITH RECURSIVE
    favorites(id, owner_id) AS (
        SELECT assets.id, assets.owner_id FROM assets JOIN asset_library ON asset_library.asset_id=assets.id
        WHERE asset_library.favorite=1
    ),
    ancestors(id, owner_id) AS (
        SELECT id, owner_id FROM favorites
        UNION
        SELECT parent.id, parent.owner_id FROM ancestors
        JOIN assets AS child ON child.id=ancestors.id
        JOIN assets AS parent ON parent.id=child.parent_id AND parent.owner_id=ancestors.owner_id
    )
SELECT id AS asset_id FROM ancestors
UNION
SELECT backing.id FROM assets AS backing JOIN favorites ON favorites.id=backing.parent_id
WHERE backing.owner_id=favorites.owner_id AND backing.kind='canonical';

PRAGMA user_version = 5;
