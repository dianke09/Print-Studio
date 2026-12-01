from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from hub.main import create_admin, create_public
from hub.printing import MockPrinterAdapter
from hub.runtime import Runtime
from hub.settings import Settings

API = "/api/v1"
CONSENT = {"X-PrintStudio-Allow-Cleartext": "once"}
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


@pytest.fixture
def hub(tmp_path):
    runtime = Runtime(Settings(data_dir=tmp_path / "data", min_free_bytes=0), print_adapter=MockPrinterAdapter())
    with TestClient(create_public(runtime), client=("127.0.0.1", 50000)) as client:
        yield runtime, client


def pair(runtime, name):
    code, _ = runtime.store.issue_code()
    session = runtime.store.pair(code, name, "127.0.0.1")
    runtime.store.confirm(session["sessionId"], True)
    device = runtime.store.claim(session["sessionId"], session["pollToken"])
    return device["deviceId"], {"Authorization": "Bearer " + device["token"]}


def test_status_is_authenticated_and_content_free(hub):
    runtime, client = hub
    assert client.get(API + "/health").status_code == 200
    assert client.get(API + "/status").status_code == 401
    _, owner = pair(runtime, "status-device")
    response = client.get(API + "/status", headers=owner)
    assert response.status_code == 200, response.json()
    assert response.headers["cache-control"] == "no-store"
    data = response.json()["data"]
    assert set(data) == {
        "version", "transport", "freeBytes", "storageLow", "workers", "printQueues",
        "mattingAvailable", "deviceScanningAvailable",
    }
    assert data["transport"] == "http"
    assert data["freeBytes"] >= 0
    assert data["storageLow"] is False
    assert data["workers"] == {"print": True, "documents": True, "maintenance": True}
    assert data["printQueues"] == 1
    assert data["deviceScanningAvailable"] is False


def test_current_device_revocation_requires_consent_and_preserves_other_pairing(hub):
    runtime, client = hub
    device_id, owner = pair(runtime, "current-device")
    _, other = pair(runtime, "other-device")
    route = API + "/devices/current/revoke"
    assert client.post(route).status_code == 401
    assert client.post(route, headers=owner).status_code == 403
    assert client.get(API + "/status", headers=owner).status_code == 200

    response = client.post(route, headers={**owner, **CONSENT})
    assert response.status_code == 200, response.json()
    assert response.json()["data"] == {"deviceId": device_id, "revoked": True}
    assert client.get(API + "/status", headers=owner).status_code == 401
    assert client.get(API + "/status", headers=other).status_code == 200


def test_privacy_dry_run_and_confirmation_are_scoped_to_current_device(hub):
    runtime, client = hub
    _, owner = pair(runtime, "cleanup-device")
    _, other = pair(runtime, "other-device")
    owner_consent = {**owner, **CONSENT}
    other_consent = {**other, **CONSENT}
    summary_route = API + "/privacy"
    cleanup_route = summary_route + "/cleanup"
    assert client.get(summary_route).status_code == 401
    assert client.get(summary_route, headers=owner).status_code == 403
    assert client.post(cleanup_route, headers=owner, json={"scope": "photos", "dryRun": True}).status_code == 403

    image = (FIXTURES / "p0-album.png").read_bytes()
    uploads = [
        client.post(API + "/assets", headers={**device, "X-PrintStudio-Sensitive": "true"},
                    files={"file": ("photo.png", image, "image/png")})
        for device in (owner_consent, other_consent)
    ]
    assert all(response.status_code == 201 for response in uploads)
    owner_asset, other_asset = (response.json()["data"]["assetId"] for response in uploads)
    owner_file = API + f"/assets/{owner_asset}/download"
    other_file = API + f"/assets/{other_asset}/download"

    summary = client.get(summary_route, headers=owner_consent)
    assert summary.status_code == 200, summary.json()
    assert summary.json()["data"]["photoFiles"] >= 1
    assert summary.json()["data"]["photoBytes"] >= len(image)
    dry_run = client.post(cleanup_route, headers=owner_consent, json={"scope": "photos", "dryRun": True})
    assert dry_run.status_code == 200, dry_run.json()
    preview = dry_run.json()["data"]
    assert preview["files"] >= 1 and preview["dryRun"] is True
    omitted = client.post(cleanup_route, headers=owner_consent, json={"scope": "photos", "dryRun": False})
    assert omitted.status_code == 422 and omitted.json()["error"]["code"] == "PRIVACY_CONFIRM_REQUIRED"
    assert client.get(owner_file, headers=owner_consent).content == image

    applied = client.post(cleanup_route, headers=owner_consent, json={
        "scope": "photos", "dryRun": False, "confirm": "DELETE",
    })
    assert applied.status_code == 200, applied.json()
    assert applied.json()["data"] == {**preview, "dryRun": False}
    assert client.get(owner_file, headers=owner_consent).status_code == 404
    assert client.get(other_file, headers=other_consent).content == image
    assert client.get(summary_route, headers=owner_consent).json()["data"]["photoFiles"] == 0


def test_upgrade_maintenance_blocks_public_and_admin_mutations(hub):
    runtime, client = hub
    _, owner = pair(runtime, "upgrade-device")
    marker = runtime.store.directory / "upgrade.pending"
    marker.touch()
    assert client.get(API + "/health").status_code == 503
    response = client.post(API + "/assets", headers={**owner, "Content-Length": "999999999"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "HUB_MAINTENANCE"
    assert response.json()["error"]["retryable"] is True
    auth = {"Authorization": "Bearer " + runtime.store.admin_token_path.read_text().strip()}
    with TestClient(create_admin(runtime), client=("127.0.0.1", 50001)) as admin:
        assert admin.get(API + "/admin/devices", headers=auth).status_code == 200
        assert admin.post(API + "/admin/pair-codes", headers=auth).status_code == 503
    marker.unlink()
    assert client.get(API + "/status", headers=owner).status_code == 200


def test_admin_can_approve_recovery_but_cannot_recover_on_rejection(hub):
    runtime, client = hub
    device_id, previous = pair(runtime, "device-to-recover")
    upload = client.post(API + "/assets", headers=previous, files={"file": ("notes.txt", b"Test notes.")})
    assert upload.status_code == 201, upload.json()
    asset_id = upload.json()["data"]["assetId"]
    runtime.store.revoke(device_id)
    code, _ = runtime.store.issue_code()
    pending = client.post(API + "/pair", json={"code": code, "deviceName": "recovery-device"})
    assert pending.status_code == 201, pending.json()
    session = pending.json()["data"]
    auth = {"Authorization": "Bearer " + runtime.store.admin_token_path.read_text().strip()}
    with TestClient(create_admin(runtime), client=("127.0.0.1", 50001)) as admin:
        route = API + f"/admin/pair/{session['sessionId']}/confirm"
        failed = admin.post(route, headers=auth, json={"approve": False, "recoverDeviceId": device_id})
        assert failed.status_code == 422
        assert failed.json()["error"]["code"] == "INVALID_PAIR_RECOVERY"
        recovered = admin.post(route, headers=auth, json={"approve": True, "recoverDeviceId": device_id})
        assert recovered.status_code == 200, recovered.json()
    claim = client.post(API + f"/pair/{session['sessionId']}/claim", json={"pollToken": session["pollToken"]})
    assert claim.status_code == 200, claim.json()
    restored = claim.json()["data"]
    assert restored["deviceId"] == device_id
    assert client.get(API + "/status", headers=previous).status_code == 401
    download = client.get(API + f"/assets/{asset_id}/download", headers={"Authorization": "Bearer " + restored["token"]})
    assert download.status_code == 200 and download.content == b"Test notes."
