ALTER TABLE pair_sessions ADD COLUMN recover_device_id TEXT REFERENCES paired_devices(id);
PRAGMA user_version = 6;
