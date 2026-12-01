from hashlib import sha256
import json
import time
from uuid import uuid4

from hub.printing import MockPrinterAdapter, PrintService, mock_capability_profile
from hub.runtime import Runtime
from hub.settings import Settings
from hub.store import Store


def test_gated_start_does_not_dispatch_until_upgrade_commits(tmp_path):
    data = tmp_path / "data"
    store = Store(data)
    store.initialize()
    adapter = MockPrinterAdapter()
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps(mock_capability_profile(adapter)), encoding="utf-8")
    journal = PrintService(store.database, profile, adapter=adapter)
    pdf = tmp_path / "ready.pdf"
    pdf.write_bytes(b"%PDF-1.7\nsynthetic print snapshot")
    job = journal.submit(
        "test-device", str(uuid4()), preview_id="preview-1", printer_id=adapter.queue.id,
        cap_version=journal.capabilities(adapter.queue.id)["capVersion"], spec={},
        ready_path=pdf, ready_sha256=sha256(pdf.read_bytes()).hexdigest(),
    )
    marker = data / "upgrade.pending"
    marker.touch()
    runtime = Runtime(Settings(data_dir=data, profile=profile), print_adapter=adapter)
    runtime.start()
    try:
        time.sleep(0.3)
        assert runtime.maintenance_mode()
        assert journal.get("test-device", job["jobId"])["state"] == "Queued"
        assert not adapter.submissions
        marker.unlink()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if journal.get("test-device", job["jobId"])["state"] == "Submitted":
                break
            time.sleep(0.05)
        else:
            raise AssertionError("Queued job was not released after the upgrade committed")
        assert len(adapter.submissions) == 1
    finally:
        runtime.shutdown()
