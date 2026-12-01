import hashlib
import json
import stat
from uuid import uuid4
from zipfile import ZipFile

import pytest

from deploy.backup_archive import BackupError, stage_restore, validate_backup, write_backup
from hub.errors import HubError
from hub.printing import MockPrinterAdapter, PrintService, mock_capability_profile
from hub.store import Store


def new_pairing(store, name, recovered=None):
    code, _ = store.issue_code()
    session = store.pair(code, name, "127.0.0.1")
    store.confirm(session["sessionId"], True, recover_device_id=recovered)
    return store.claim(session["sessionId"], session["pollToken"])


@pytest.fixture
def archive_data(tmp_path):
    store = Store(tmp_path / "data")
    store.initialize()
    device = new_pairing(store, "Old phone")
    owner = device["deviceId"]
    source = tmp_path / "source.pdf"
    contents = b"%PDF-1.7\nsynthetic backup fixture"
    source.write_bytes(contents)
    with store.write() as db:
        asset = store.save_asset(
            db, owner, source, name="fixture.pdf", mime="application/pdf", kind="original",
            page_count=1, warnings=[], sensitive=True,
        )
        db.execute(
            "INSERT INTO asset_tasks (id,owner_id,source_asset_id,state) VALUES (?,?,?,'Running')",
            (uuid4().hex, owner, asset),
        )
    adapter = MockPrinterAdapter()
    profile = store.directory / "capability-profile.json"
    profile.write_text(json.dumps(mock_capability_profile(adapter)))
    journal = PrintService(store.database, profile, adapter=adapter)
    orders = {
        "preview_id": "preview-fixture", "printer_id": adapter.queue.id,
        "cap_version": journal.capabilities(adapter.queue.id)["capVersion"], "spec": {},
        "ready_path": store.path(asset), "ready_sha256": hashlib.sha256(contents).hexdigest(),
    }
    attempted = journal.submit(owner, str(uuid4()), **orders)["jobId"]
    assert journal.process_next()
    queued = journal.submit(owner, str(uuid4()), **orders)["jobId"]
    (store.temporary / "uncommitted").write_text("not backed up")
    archive = tmp_path / "backup.zip"
    assert write_backup(store.directory, archive)["assets"] == 1
    return store, device, asset, attempted, queued, contents, archive


def test_archive_restores_documents_but_never_dispatches_old_jobs(tmp_path, archive_data):
    original, device, asset, attempted, queued, contents, archive = archive_data
    owner, old_token = device["deviceId"], device["token"]
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600
    assert validate_backup(archive)["assets"] == 1
    with ZipFile(archive) as backup:
        assert set(backup.namelist()) == {
            "manifest.json", "data/hub.sqlite3", "data/capability-profile.json",
            f"data/assets/{asset}", f"data/print-spool/{queued}.pdf",
        }
    target = tmp_path / "restore"
    target.mkdir(mode=0o700)
    result = stage_restore(archive, target)
    assert result["revokedDevices"] == result["unknownPrintJobs"] == result["cancelledPrintJobs"] == 1
    assert result["cancelledAssetTasks"] == 1
    restored = Store(target)
    assert not restored.admin_token_path.exists()
    restored.initialize()
    assert restored.hub_id == original.hub_id
    assert restored.path(asset).read_bytes() == contents
    assert restored.admin_token_path.read_text() != original.admin_token_path.read_text()
    with pytest.raises(HubError):
        restored.authenticate(old_token)
    assert original.authenticate(old_token) == owner
    new = new_pairing(restored, "Recovered phone", recovered=owner)
    assert new["deviceId"] == owner and restored.authenticate(new["token"]) == owner
    assert restored.asset(owner, asset)["sensitive"]
    fresh_adapter = MockPrinterAdapter()
    journal = PrintService(restored.database, target / "capability-profile.json", adapter=fresh_adapter)
    journal.recover()
    assert journal.get(owner, attempted)["state"] == "Unknown"
    assert journal.get(owner, queued)["state"] == "Cancelled"
    assert not journal.process_next() and not fresh_adapter.submissions
    assert list(journal.spool_dir.iterdir()) == []


@pytest.mark.parametrize("change", ["bad-hash", "unsafe-name"])
def test_restore_rejects_invalid_archive_without_leaving_partial_files(tmp_path, archive_data, change):
    _, _, asset, _, _, _, archive = archive_data
    invalid = tmp_path / "invalid.zip"
    with ZipFile(archive) as source, ZipFile(invalid, "w") as copy:
        for file in source.namelist():
            contents = source.read(file)
            if change == "bad-hash" and file == f"data/assets/{asset}":
                contents = bytes([contents[0] ^ 1]) + contents[1:]
            copy.writestr(file, contents)
        if change == "unsafe-name":
            copy.writestr("../outside", b"untrusted")
    target = tmp_path / "restore"
    target.mkdir(mode=0o700)
    with pytest.raises(BackupError):
        stage_restore(invalid, target)
    assert list(target.iterdir()) == []
    assert not (tmp_path / "outside").exists()
