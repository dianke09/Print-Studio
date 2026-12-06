from dataclasses import replace
import hashlib
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from fastapi.testclient import TestClient
import pikepdf
import pytest

from hub.main import create_admin, create_public
from hub.printing import CUPSAdapter, MockPrinterAdapter, mock_capability_profile
from hub.printing.profile import A4, PHOTO_L
from hub.printing.types import SpoolObservation
from hub.runtime import Runtime
from hub.settings import Settings
from hub.store import Store, now

PREFIX = "/api/v1"
ADMIN = PREFIX + "/admin"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def pair_device(public, admin, admin_headers, name="试验手机"):
    issued = admin.post(ADMIN + "/pair-codes", headers=admin_headers)
    assert issued.status_code == 201
    code = issued.json()["data"]
    start = public.post(PREFIX + "/pair", json={"code": code["code"], "deviceName": name})
    assert start.status_code == 201
    session = start.json()["data"]
    route = PREFIX + f"/pair/{session['sessionId']}/claim"
    payload = {"pollToken": session["pollToken"]}
    pending = public.post(route, json=payload)
    assert pending.json()["data"]["state"] == "pending"
    assert public.post(PREFIX + "/pair", json={"code": code["code"], "deviceName": name}).status_code == 410
    assert admin.post(ADMIN + f"/pair/{session['sessionId']}/confirm", headers=admin_headers,
                      json={"approve": True}).status_code == 200
    paired = public.post(route, json=payload).json()["data"]
    assert public.post(route, json=payload).status_code == 410
    assert paired["hubId"] == json.loads(code["qrPayload"])["hubId"]
    return paired


@pytest.fixture
def apps(tmp_path):
    runtime = Runtime(Settings(data_dir=tmp_path / "data", min_free_bytes=0))
    with (
        TestClient(create_public(runtime), client=("127.0.0.1", 50000)) as public,
        TestClient(create_admin(runtime), client=("127.0.0.1", 50001)) as admin,
    ):
        yield runtime, public, admin, bearer(runtime.store.admin_token_path.read_text().strip())


def test_pairing_boundary_and_revocation(apps):
    runtime, public, admin, auth = apps
    assert public.get(PREFIX + "/health").status_code == 200
    assert public.get(PREFIX + "/printers").status_code == 401
    assert admin.post(ADMIN + "/pair-codes").status_code == 401
    assert public.post(ADMIN + "/pair-codes", headers=auth).status_code == 404
    with TestClient(create_admin(runtime), client=("192.168.1.7", 50001)) as remote_admin:
        assert remote_admin.post(ADMIN + "/pair-codes", headers=auth).status_code == 403
    device = pair_device(public, admin, auth)
    assert public.get(PREFIX + "/printers", headers=bearer(device["token"])).status_code == 200
    with sqlite3.connect(runtime.store.database) as database:
        device_hash, = database.execute("SELECT token_hash FROM paired_devices").fetchone()
        assert device_hash == hashlib.sha256(device["token"].encode()).hexdigest()
    revoked = admin.post(ADMIN + f"/devices/{device['deviceId']}/revoke", headers=auth)
    assert revoked.status_code == 200
    assert public.get(PREFIX + "/printers", headers=bearer(device["token"])).status_code == 401


def test_assets_and_print_ready_export(apps):
    _, public, admin, auth = apps
    owner = bearer(pair_device(public, admin, auth)["token"])
    other = bearer(pair_device(public, admin, auth, "另一台设备")["token"])
    source = (FIXTURES / "p0-print-a4.pdf").read_bytes()
    uploaded = public.post(PREFIX + "/assets", headers=owner,
                           files={"file": ("fixture.pdf", source, "application/pdf")})
    assert uploaded.status_code == 201, uploaded.json()
    asset = uploaded.json()["data"]
    assert asset["pageCount"] == 6
    assert asset["sha256"] == hashlib.sha256(source).hexdigest()
    endpoint = PREFIX + f"/assets/{asset['assetId']}"
    assert public.get(endpoint + "/download", headers=owner).content == source
    assert public.get(endpoint + "/download", headers=other).status_code == 404
    assert public.get(endpoint + "/pages/1", headers=owner).content.startswith(b"\x89PNG")
    assert public.get(endpoint + "/pages/7", headers=owner).status_code == 404

    created = public.post(PREFIX + "/print-previews", headers=owner, json={
        "assetId": asset["assetId"], "spec": {"pageRange": "1-5", "nUp": 2, "copies": 2, "duplex": "long"},
    })
    assert created.status_code == 201, created.json()
    preview = created.json()["data"]
    assert (preview["outputSides"], preview["sheetsPerCopy"], preview["totalSheets"]) == (3, 2, 4)
    ready = public.get(PREFIX + f"/assets/{preview['readyAssetId']}/download", headers=owner)
    assert ready.status_code == 200
    assert hashlib.sha256(ready.content).hexdigest() == preview["readySha256"]
    print_attempt = public.post(PREFIX + "/print-jobs", headers={**owner, "Idempotency-Key": str(uuid4())},
                                json={"previewId": preview["previewId"]})
    assert print_attempt.json()["error"]["code"] == "PRINTER_REQUIRED"


def test_verified_print_dispatch_idempotency_survives_preview_expiry(tmp_path):
    adapter = MockPrinterAdapter()
    profile = tmp_path / "mock-profile.json"
    profile.write_text(json.dumps(mock_capability_profile(adapter)))
    runtime = Runtime(Settings(data_dir=tmp_path / "data", profile=profile), print_adapter=adapter)
    with (
        TestClient(create_public(runtime), client=("127.0.0.1", 50000)) as public,
        TestClient(create_admin(runtime), client=("127.0.0.1", 50001)) as admin,
    ):
        auth = bearer(runtime.store.admin_token_path.read_text().strip())
        owner = bearer(pair_device(public, admin, auth)["token"])
        result = public.get(PREFIX + "/printers", headers=owner)
        printer, = result.json()["data"]["printers"]
        original = (FIXTURES / "p0-print-a4.pdf").read_bytes()
        asset = public.post(PREFIX + "/assets", headers=owner, files={"file": ("p0.pdf", original)})
        body = {
            "assetId": asset.json()["data"]["assetId"], "capVersion": "previous-version",
            "spec": {"printerId": printer["id"], "pageRange": "1-3,5"},
        }
        assert public.post(PREFIX + "/print-previews", headers=owner, json=body).status_code == 409
        body["capVersion"] = printer["capVersion"]
        prepared = public.post(PREFIX + "/print-previews", headers=owner, json=body)
        assert prepared.status_code == 201, prepared.json()
        preview = prepared.json()["data"]
        key_headers = {**owner, "Idempotency-Key": str(uuid4())}
        payload = {"previewId": preview["previewId"]}
        first = public.post(PREFIX + "/print-jobs", headers=key_headers, json=payload)
        assert first.status_code == 202, first.json()
        job_id = first.json()["data"]["jobId"]
        with runtime.store.write() as db:
            db.execute("UPDATE print_previews SET expires_at=0")
        retried = public.post(PREFIX + "/print-jobs", headers=key_headers, json=payload)
        assert retried.json()["data"]["jobId"] == job_id
        conflict = public.post(PREFIX + "/print-jobs", headers=key_headers,
                               json={**payload, "mediaConfirmed": True})
        assert conflict.status_code == 409
        for _ in range(60):
            status = public.get(PREFIX + f"/print-jobs/{job_id}", headers=owner)
            if status.json()["data"]["state"] == "Submitted":
                break
            time.sleep(0.05)
        assert status.json()["data"]["state"] == "Submitted"
        assert len(adapter.submissions) == 1
        _, _, pdf, options = adapter.submissions[0]
        assert hashlib.sha256(pdf).hexdigest() == preview["readySha256"]
        assert options["print-scaling"] == "none"


def test_airprint_a4_automatic_duplex_dispatch_revalidates_capabilities(tmp_path, monkeypatch):
    spool = MockPrinterAdapter("Brother_DCP_T735DW")
    attributes = {
        "printer-make-and-model": ["Brother DCP-T735DW series"],
        "media-supported": [A4],
        "media-type-supported": ["stationery"],
        "sides-supported": ["one-sided", "two-sided-long-edge", "two-sided-short-edge"],
        "print-color-mode-supported": ["monochrome", "color"],
        "print-scaling-supported": ["auto", "auto-fit", "fill", "fit", "none"],
        "document-format-supported": ["application/pdf"],
        "job-creation-attributes-supported": ["media", "media-type", "sides", "print-scaling"],
    }
    spool.queue = replace(
        spool.queue, uri="dnssd://Brother%20DCP-T735DW._ipp._tcp.local./", system_version="15.4",
        ipp_attributes=attributes,
        raw_options={
            "ColorModel": ["Gray", "*RGB"],
            "Duplex": ["None", "*DuplexNoTumble", "DuplexTumble"],
            "PageSize": ["*A4", "A4.Fullbleed", "A5", "A6", "Letter"],
            "MediaType": ["stationery", "photographic-glossy", "stationery-inkjet", "com.brother-bp71", "*any"],
        },
    )
    adapter = CUPSAdapter()
    monkeypatch.setattr(adapter, "discover_status", lambda: ([spool.queue], "ready"))
    monkeypatch.setattr("hub.printing.service.read_device_attributes", lambda _: {})
    for operation in ("submit", "query", "find_attempt", "cancel"):
        monkeypatch.setattr(adapter, operation, getattr(spool, operation))
    runtime = Runtime(Settings(data_dir=tmp_path / "data"), print_adapter=adapter)

    with (
        TestClient(create_public(runtime), client=("127.0.0.1", 50000)) as public,
        TestClient(create_admin(runtime), client=("127.0.0.1", 50001)) as admin,
    ):
        admin_auth = bearer(runtime.store.admin_token_path.read_text().strip())
        owner = bearer(pair_device(public, admin, admin_auth)["token"])
        assert not (runtime.store.directory / "capability-profile.json").exists()
        inventory = public.get(PREFIX + "/printers", headers=owner)
        assert inventory.status_code == 200, inventory.json()
        printer, = inventory.json()["data"]["printers"]
        caps_response = public.get(PREFIX + f"/printers/{printer['id']}/capabilities", headers=owner)
        assert caps_response.status_code == 200, caps_response.json()
        caps = caps_response.json()["data"]
        assert printer["capVersion"] == caps["capVersion"] != "unverified"
        assert printer["capabilityState"] == caps["capabilityState"] == "automatic"
        assert printer["verifiedCombinations"] == caps["verifiedCombinations"] == []
        assert printer["automaticCombinations"] == caps["automaticCombinations"]
        assert {item["spec"]["colorMode"] for item in caps["automaticCombinations"]} == {"auto", "mono", "color"}
        choices = {
            item["spec"]["duplex"]: item["spec"] for item in caps["automaticCombinations"]
            if item["spec"]["orientation"] == "portrait" and item["spec"]["colorMode"] == "mono"
        }
        assert choices.keys() == {"simplex", "long", "short"}

        source = (FIXTURES / "p0-print-a4.pdf").read_bytes()
        upload = public.post(PREFIX + "/assets", headers=owner, files={"file": ("fixture.pdf", source)})
        assert upload.status_code == 201, upload.json()
        previews = {}
        for mode in ("long", "short"):
            response = public.post(PREFIX + "/print-previews", headers=owner, json={
                "assetId": upload.json()["data"]["assetId"], "capVersion": caps["capVersion"],
                "spec": {**choices[mode], "printerId": printer["id"], "pageRange": "1-5"},
            })
            assert response.status_code == 201, response.json()
            previews[mode] = response.json()["data"]
            assert (previews[mode]["outputSides"], previews[mode]["totalSheets"]) == (5, 3)

        key = {**owner, "Idempotency-Key": str(uuid4())}
        accepted = public.post(PREFIX + "/print-jobs", headers=key, json={"previewId": previews["long"]["previewId"]})
        assert accepted.status_code == 202, accepted.json()
        job_id = accepted.json()["data"]["jobId"]
        for _ in range(60):
            job = public.get(PREFIX + f"/print-jobs/{job_id}", headers=owner).json()["data"]
            if job["state"] == "Submitted":
                break
            time.sleep(0.05)
        assert job["state"] == "Submitted", job
        (_, _, submitted, options), = spool.submissions
        assert options["media"] == A4 and options["print-scaling"] == "none"
        assert options["sides"] == "two-sided-long-edge"
        assert options["media-type"] == "stationery"
        assert options["print-color-mode"] == "monochrome"
        assert hashlib.sha256(submitted).hexdigest() == previews["long"]["readySha256"]

        spool.queue = replace(spool.queue, ipp_attributes={
            **attributes, "sides-supported": ["one-sided", "two-sided-long-edge"],
        })
        stale = public.post(
            PREFIX + "/print-jobs", headers={**owner, "Idempotency-Key": str(uuid4())},
            json={"previewId": previews["short"]["previewId"]},
        )
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "CAPABILITY_CHANGED"
        assert len(spool.submissions) == 1


def test_sensitive_transport_magic_and_expiry(apps):
    runtime, public, admin, auth = apps
    owner = bearer(pair_device(public, admin, auth)["token"])
    data = (FIXTURES / "p0-album.png").read_bytes()
    files = {"file": ("fixture.png", data, "image/png")}
    response = public.post(PREFIX + "/assets", headers={**owner, "X-PrintStudio-Sensitive": "true"}, files=files)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "INSECURE_TRANSPORT"
    once = {"X-PrintStudio-Allow-Cleartext": "once"}
    uploaded = public.post(
        PREFIX + "/assets", headers={**owner, **once, "X-PrintStudio-Sensitive": "true"}, files=files,
    )
    assert uploaded.status_code == 201, uploaded.json()
    asset_id = uploaded.json()["data"]["assetId"]
    url = PREFIX + f"/assets/{asset_id}/download"
    assert public.get(url, headers=owner).status_code == 403
    assert public.get(url, headers={**owner, **once}).content == data
    assert public.get(url, headers=owner).status_code == 403
    bad = public.post(PREFIX + "/assets", headers=owner, files={"file": ("fake.pdf", data, "application/pdf")})
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "UNSUPPORTED_FILE"
    with runtime.store.write() as db:
        db.execute("UPDATE assets SET expires_at = 0")
    assert public.get(url, headers=owner).status_code == 410
    runtime.store.cleanup()
    assert public.get(url, headers=owner).status_code == 404


def test_lan_boundary_and_request_size(tmp_path):
    settings = Settings(data_dir=tmp_path, lan_host="192.168.10.2", lan_cidr="192.168.10.0/24",
                        allow_http=True, max_file_bytes=1024)
    runtime = Runtime(settings)
    with TestClient(create_public(runtime), client=("192.168.11.7", 50000)) as public:
        assert public.get(PREFIX + "/health", headers={"X-Forwarded-For": "127.0.0.1"}).status_code == 403
    with TestClient(create_public(runtime), client=("192.168.10.7", 50000)) as public:
        assert public.get(PREFIX + "/health").status_code == 200
        assert public.post(PREFIX + "/assets", headers={"Content-Length": str(2 * 1024 * 1024)}).status_code == 413
    with pytest.raises(ValueError):
        replace(settings, allow_http=False)
    with pytest.raises(ValueError):
        replace(settings, lan_host="0.0.0.0", lan_cidr="0.0.0.0/0")


def wait_for_conversion(public, task_id, headers, *states):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        response = public.get(PREFIX + f"/tasks/{task_id}", headers=headers)
        assert response.status_code == 200, response.json()
        result = response.json()["data"]
        if result["state"] in states:
            return result
        time.sleep(0.05)
    pytest.fail(f"Conversion did not reach {states}: {result['state']}")


def test_text_conversion_produces_owned_printable_pdf(apps):
    _, public, admin, auth = apps
    owner = bearer(pair_device(public, admin, auth)["token"])
    other = bearer(pair_device(public, admin, auth, "另一台设备")["token"])
    consent = {**owner, "X-PrintStudio-Allow-Cleartext": "once"}
    content = "Print Studio: draft\nA second line.\n".encode()
    upload = public.post(
        PREFIX + "/assets", headers={**consent, "X-PrintStudio-Sensitive": "true"},
        files={"file": ("note.txt", content, "application/octet-stream")},
    )
    assert upload.status_code == 201, upload.json()
    asset = upload.json()["data"]
    assert (asset["mime"], asset["pageCount"]) == ("text/plain", 0)
    payload = {"assetId": asset["assetId"]}
    assert public.post(PREFIX + "/print-previews", headers=consent, json={**payload, "spec": {}}).status_code == 409
    assert public.post(PREFIX + "/conversions", headers=owner, json=payload).status_code == 403
    assert public.post(PREFIX + "/conversions", headers=other, json=payload).status_code == 404

    submitted = public.post(PREFIX + "/conversions", headers=consent, json=payload)
    assert submitted.status_code == 202, submitted.json()
    task_id = submitted.json()["data"]["taskId"]
    assert public.get(PREFIX + f"/tasks/{task_id}", headers=owner).status_code == 403
    assert public.get(PREFIX + f"/tasks/{task_id}", headers=other).status_code == 404
    assert public.post(PREFIX + f"/tasks/{task_id}/cancel", headers=other).status_code == 404
    task = wait_for_conversion(public, task_id, consent, "Succeeded", "Failed")
    assert task["state"] == "Succeeded", task
    assert task["pageCount"] == 1
    repeat = public.post(PREFIX + "/conversions", headers=consent, json=payload)
    assert repeat.json()["data"]["taskId"] == task_id

    download = PREFIX + f"/assets/{task['pdfAssetId']}/download"
    assert public.get(download, headers=owner).status_code == 403
    assert public.get(download, headers=other).status_code == 404
    assert public.get(download, headers=consent).content.startswith(b"%PDF")
    preview = public.post(
        PREFIX + "/print-previews", headers=consent, json={"assetId": task["pdfAssetId"], "spec": {}},
    )
    assert preview.status_code == 201, preview.json()
    assert preview.json()["data"]["outputSides"] == 1


def test_running_conversion_cancel_and_retry(apps):
    runtime, public, admin, auth = apps
    owner = bearer(pair_device(public, admin, auth)["token"])
    asset_id = public.post(
        PREFIX + "/assets", headers=owner, files={"file": ("note.txt", b"Print Studio")},
    ).json()["data"]["assetId"]

    def submit():
        response = public.post(PREFIX + "/conversions", headers=owner, json={"assetId": asset_id})
        assert response.status_code == 202, response.json()
        return response.json()["data"]["taskId"]

    runtime.documents.slot.acquire()
    try:
        task_id = submit()
        wait_for_conversion(public, task_id, owner, "Running")
        cancellation = public.post(PREFIX + f"/tasks/{task_id}/cancel", headers=owner)
        assert cancellation.status_code == 200
        assert cancellation.json()["data"]["cancelRequested"]
        task = wait_for_conversion(public, task_id, owner, "Cancelled")
        assert "pdfAssetId" not in task
    finally:
        runtime.documents.slot.release()
    next_task = submit()
    assert next_task != task_id
    result = wait_for_conversion(public, next_task, owner, "Succeeded", "Failed")
    assert result["state"] == "Succeeded", result


def test_conversion_migration_preserves_p0_database(tmp_path):
    store = Store(tmp_path)
    initial_schema = Path(__file__).resolve().parents[1] / "hub" / "migrations" / "001.sql"
    with store.connection() as db:
        db.executescript(initial_schema.read_text())
        db.execute("INSERT INTO settings VALUES ('hub_id', ?)", ("a" * 32,))
    store.initialize()
    store.initialize()
    assert store.hub_id == "a" * 32
    with store.connection() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 6
        assert db.execute("SELECT count(*) FROM asset_tasks").fetchone()[0] == 0


def test_photo_upgrade_preserves_completed_conversion(tmp_path):
    runtime = Runtime(Settings(data_dir=tmp_path))
    migrations = Path(__file__).resolve().parents[1] / "hub" / "migrations"
    owner, source, result, task_id = (uuid4().hex for _ in range(4))
    current = now()
    with runtime.store.connection() as db:
        for script in ("001.sql", "002.sql"):
            db.executescript((migrations / script).read_text())
        db.execute("INSERT INTO paired_devices VALUES (?, ?, ?, ?, ?, NULL)", (owner, "hash", "Phone", current, current))
        db.executemany(
            "INSERT INTO assets VALUES (?, ?, ?, 'sha', ?, ?, 100, ?, 0, ?, '[]', ?)",
            [
                (source, owner, None, "source.txt", "text/plain", "original", 0, current + 3600),
                (result, owner, source, "source.pdf", "application/pdf", "canonical", 1, current + 3600),
            ],
        )
        db.execute(
            "INSERT INTO conversion_tasks VALUES (?, ?, ?, ?, 'Succeeded', 0, NULL)", (task_id, owner, source, result),
        )
    runtime.store.assets.mkdir()
    for asset_id in (source, result):
        runtime.store.path(asset_id).touch()
    runtime.store.initialize()
    assert runtime.conversions.get(owner, task_id) == {
        "taskId": task_id, "state": "Succeeded", "cancelRequested": False,
        "pdfAssetId": result, "pageCount": 1, "warnings": [],
    }


def test_photo_render_and_exact_size_sheet(apps):
    runtime, public, admin, auth = apps
    owner = bearer(pair_device(public, admin, auth)["token"])
    other = bearer(pair_device(public, admin, auth, "另一台设备")["token"])
    consent = {**owner, "X-PrintStudio-Allow-Cleartext": "once"}
    response = public.get(PREFIX + "/photo/presets", headers=owner)
    assert response.status_code == 200
    catalog = response.json()["data"]
    preset = next(item for item in catalog["presets"] if item["id"] == "1-inch")
    assert (preset["pixelWidth"], preset["pixelHeight"]) == (295, 413)
    sizes = {paper["id"]: paper["widthMm"] for paper in catalog["paperSizes"]}
    assert sizes["4r-inch"] == 101.6 and sizes["4r-metric"] == 102

    original = (FIXTURES / "p0-album.png").read_bytes()
    source = public.post(
        PREFIX + "/assets", headers=owner, files={"file": ("photo.png", original, "image/png")},
    ).json()["data"]["assetId"]
    body = {
        "sourceAssetId": source,
        "recipe": {
            "recipeVersion": 1, "resizeMode": "fill", "background": "#FFFFFF",
            "outputSpec": {"unit": "mm", "width": 25, "height": 35, "dpi": 300, "format": "png"},
        },
    }
    assert public.post(PREFIX + "/photo/render", headers=owner, json=body).status_code == 403
    response = public.post(PREFIX + "/photo/render", headers=consent, json=body)
    assert response.status_code == 202, response.json()
    task_id = response.json()["data"]["taskId"]
    assert public.get(PREFIX + f"/tasks/{task_id}", headers=owner).status_code == 403
    assert public.get(PREFIX + f"/tasks/{task_id}", headers=other).status_code == 404
    task = wait_for_conversion(public, task_id, consent, "Succeeded", "Failed")
    assert task["state"] == "Succeeded", task
    image = task["result"]
    assert (image["widthPx"], image["heightPx"], image["mime"]) == (295, 413, "image/png")
    retry = public.post(PREFIX + "/photo/render", headers=consent, json=body)
    assert retry.json()["data"]["taskId"] == task_id
    download = PREFIX + f"/assets/{image['assetId']}/download"
    assert public.get(download, headers=owner).status_code == 403
    assert public.get(download, headers=consent).content.startswith(b"\x89PNG")
    page = public.get(PREFIX + f"/assets/{image['assetId']}/pages/1", headers=consent)
    assert page.status_code == 200 and page.content.startswith(b"\x89PNG")
    with runtime.store.connection() as db:
        canonical_id = db.execute(
            "SELECT id FROM assets WHERE parent_id=? AND kind='canonical'", (image["assetId"],),
        ).fetchone()[0]
    with pikepdf.open(runtime.store.path(canonical_id)) as pdf:
        assert tuple(float(value) for value in pdf.pages[0].mediabox)[2:] == pytest.approx(
            (25 * 72 / 25.4, 35 * 72 / 25.4), abs=0.001,
        )

    layout = public.post(PREFIX + "/photo/layout", headers=consent, json={
        "assetId": image["assetId"], "paper": "4r-inch", "photoWidthMm": 25, "photoHeightMm": 35,
        "count": 4, "marginMm": [3, 3, 3, 3], "gapMm": 2, "orientation": "portrait",
        "rotatePhotos": True, "cutMarks": True,
    })
    assert layout.status_code == 202, layout.json()
    sheet = wait_for_conversion(public, layout.json()["data"]["taskId"], consent, "Succeeded", "Failed")
    assert sheet["state"] == "Succeeded", sheet
    result = sheet["result"]
    assert (result["placedCount"], result["paperWidthMm"], result["paperHeightMm"]) == (4, 101.6, 152.4)
    exported = public.get(PREFIX + f"/assets/{result['assetId']}/download", headers=consent)
    assert exported.status_code == 200
    with pikepdf.open(BytesIO(exported.content)) as pdf:
        assert tuple(float(value) for value in pdf.pages[0].mediabox)[2:] == pytest.approx((288, 432))
    assert public.get(PREFIX + f"/assets/{source}/download", headers=owner).content == original


def test_scan_pdf_and_library_flow(apps):
    _, public, admin, admin_auth = apps
    owner = bearer(pair_device(public, admin, admin_auth)["token"])
    other = bearer(pair_device(public, admin, admin_auth, "另一台设备")["token"])
    consent = {**owner, "X-PrintStudio-Allow-Cleartext": "once"}
    upload = public.post(
        PREFIX + "/assets", headers=owner,
        files={"file": ("page.png", (FIXTURES / "p0-album.png").read_bytes(), "image/png")},
    )
    assert upload.status_code == 201
    source = upload.json()["data"]["assetId"]
    edges = public.post(PREFIX + "/scan/edges", headers=consent, json={"assetId": source})
    assert edges.status_code == 200 and len(edges.json()["data"]["corners"]) == 4
    scan = {"pages": [{"assetId": source, "filter": "color"}, {"assetId": source, "rotation": 90}], "paper": "a4"}
    assert public.post(PREFIX + "/scan/photos", headers=owner, json=scan).status_code == 403
    response = public.post(PREFIX + "/scan/photos", headers=consent, json=scan)
    assert response.status_code == 202, response.json()
    scan_id = response.json()["data"]["taskId"]
    assert public.get(PREFIX + f"/tasks/{scan_id}", headers={**other, "X-PrintStudio-Allow-Cleartext": "once"}).status_code == 404
    scanned = wait_for_conversion(public, scan_id, consent, "Succeeded", "Failed")
    assert scanned["state"] == "Succeeded", scanned
    assert scanned["result"]["pageCount"] == 2
    pdf = scanned["result"]["assetId"]
    split = public.post(PREFIX + "/pdf/operations", headers=consent, json={
        "action": "split", "assetIds": [pdf], "groups": ["2", "1"],
    })
    assert split.status_code == 202, split.json()
    task = wait_for_conversion(public, split.json()["data"]["taskId"], consent, "Succeeded", "Failed")
    assert task["state"] == "Succeeded", task
    outputs = task["result"]["assets"]
    assert len(outputs) == 2 and all(item["pageCount"] == 1 for item in outputs)
    for item in outputs:
        exported = public.get(PREFIX + f"/assets/{item['assetId']}/download", headers=consent)
        with pikepdf.open(BytesIO(exported.content)) as result:
            assert len(result.pages) == 1
    assert public.post(PREFIX + "/favorites", headers=consent, json={
        "assetId": outputs[1]["assetId"], "favorite": True, "name": "练习.pdf", "category": "资料",
    }).status_code == 200
    favorites = public.get(PREFIX + "/library", headers=consent, params={"mode": "favorites", "q": "练习"})
    assert [item["assetId"] for item in favorites.json()["data"]["items"]] == [outputs[1]["assetId"]]
    assert public.get(PREFIX + "/library", headers=owner).status_code == 403


def test_batch_print_atomic_idempotent_order_and_reprint(tmp_path):
    adapter = MockPrinterAdapter()
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps(mock_capability_profile(adapter)))
    runtime = Runtime(Settings(data_dir=tmp_path / "data", profile=profile), print_adapter=adapter)
    with (
        TestClient(create_public(runtime), client=("127.0.0.1", 50000)) as public,
        TestClient(create_admin(runtime), client=("127.0.0.1", 50001)) as admin,
    ):
        auth = bearer(runtime.store.admin_token_path.read_text().strip())
        owner = bearer(pair_device(public, admin, auth)["token"])
        consent = {**owner, "X-PrintStudio-Allow-Cleartext": "once"}
        printer, = public.get(PREFIX + "/printers", headers=owner).json()["data"]["printers"]
        source = (FIXTURES / "p0-print-a4.pdf").read_bytes()
        ids = []
        for name in ("first.pdf", "second.pdf"):
            uploaded = public.post(PREFIX + "/assets", headers=owner, files={"file": (name, source)})
            assert uploaded.status_code == 201
            ids.append(uploaded.json()["data"]["assetId"])
        exported = public.post(PREFIX + "/print-batches/previews", headers=consent, json={"assetIds": ids, "spec": {}})
        assert exported.status_code == 200, exported.json()
        assert all(item["printerId"] is None for item in exported.json()["data"]["previews"])
        manual = public.post(PREFIX + "/print-batches/previews", headers=consent, json={
            "assetIds": ids, "spec": {"printerId": printer["id"], "paper": PHOTO_L, "tray": "manual"},
            "capVersion": printer["capVersion"],
        })
        assert manual.status_code == 422 and manual.json()["error"]["code"] == "BATCH_MANUAL_FEED"
        prepared = public.post(PREFIX + "/print-batches/previews", headers=consent, json={
            "assetIds": ids, "spec": {"printerId": printer["id"]}, "capVersion": printer["capVersion"],
        })
        assert prepared.status_code == 200, prepared.json()
        previews = prepared.json()["data"]["previews"]
        assert [item["assetId"] for item in previews] == ids
        items = [{"previewId": item["previewId"], "mediaConfirmed": False} for item in previews]
        key = {**consent, "Idempotency-Key": str(uuid4())}
        # A stale second preview must leave the first one unsubmitted.
        broken = [items[0], {"previewId": uuid4().hex, "mediaConfirmed": False}]
        assert public.post(PREFIX + "/print-batches", headers=key, json={"items": broken}).status_code == 410
        assert public.get(PREFIX + "/print-jobs", headers=consent).json()["data"]["items"] == []
        second_path = runtime.store.path(previews[1]["readyAssetId"])
        intact = second_path.read_bytes()
        second_path.write_bytes(b"%PDF-corrupt")
        try:
            failed = public.post(PREFIX + "/print-batches", headers=key, json={"items": items})
            assert failed.status_code == 409 and failed.json()["error"]["code"] == "PREVIEW_CHANGED"
            assert list(runtime.printing.spool_dir.iterdir()) == []
            assert public.get(PREFIX + "/print-jobs", headers=consent).json()["data"]["items"] == []
        finally:
            second_path.write_bytes(intact)
        accepted = public.post(PREFIX + "/print-batches", headers=key, json={"items": items})
        assert accepted.status_code == 202, accepted.json()
        first, second = [item["jobId"] for item in accepted.json()["data"]["jobs"]]
        repeated = public.post(PREFIX + "/print-batches", headers=key, json={"items": items})
        assert [item["jobId"] for item in repeated.json()["data"]["jobs"]] == [first, second]
        assert public.post(PREFIX + "/print-batches", headers=key, json={"items": items[::-1]}).status_code == 409
        history = public.get(PREFIX + "/print-jobs?limit=1", headers=consent).json()["data"]
        assert len(history["items"]) == 1 and history["nextCursor"]
        page = public.get(PREFIX + "/print-jobs", headers=consent, params={"cursor": history["nextCursor"]})
        assert {item["fileName"] for item in history["items"] + page.json()["data"]["items"]} == {"first.pdf", "second.pdf"}
        assert public.post(PREFIX + f"/print-jobs/{first}/reprint", headers=consent).status_code == 409
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            job = public.get(PREFIX + f"/print-jobs/{first}", headers=owner).json()["data"]
            if job["spoolId"]:
                break
            time.sleep(0.05)
        assert job["spoolId"] == "P0_Test-1"
        adapter.jobs[job["spoolId"]] = SpoolObservation("Completed")
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            fresh = public.post(PREFIX + f"/print-jobs/{first}/reprint", headers=consent)
            if fresh.status_code != 409:
                break
            time.sleep(0.05)
        assert fresh.status_code == 200, fresh.json()
        assert fresh.json()["data"]["previewId"] != items[0]["previewId"]
        assert len(public.get(PREFIX + "/print-jobs", headers=consent).json()["data"]["items"]) == 2


def test_deleting_source_during_preview_returns_asset_expired(apps, monkeypatch):
    runtime, public, admin, auth = apps
    device = pair_device(public, admin, auth)
    owner = bearer(device["token"])
    uploaded = public.post(
        PREFIX + "/assets", headers=owner,
        files={"file": ("fixture.pdf", (FIXTURES / "p0-print-a4.pdf").read_bytes())},
    )
    asset_id = uploaded.json()["data"]["assetId"]
    original_call = runtime.documents.call

    def compose_then_delete(action, *args, **kwargs):
        result = original_call(action, *args, **kwargs)
        if action == "compose_print_ready":
            runtime.library.delete(device["deviceId"], asset_id)
        return result

    monkeypatch.setattr(runtime.documents, "call", compose_then_delete)
    preview = public.post(PREFIX + "/print-previews", headers=owner, json={"assetId": asset_id, "spec": {}})
    assert preview.status_code == 410
    assert preview.json()["error"]["code"] == "ASSET_EXPIRED"
    assert list(runtime.store.assets.iterdir()) == []
