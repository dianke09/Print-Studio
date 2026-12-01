"""Prepare and confirm immutable print previews for single and batch jobs."""

import json
from pathlib import Path
from uuid import uuid4

from .errors import HubError
from .printing.service import needs_media_confirmation, require_batch_media
from .store import asset_expiry, now, timestamp


def build_print_preview(runtime, owner: str, asset, spec: dict, requested_cap_version: str | None) -> dict:
    store = runtime.store
    printer_id = spec["printerId"]
    cap_version = "pdf-export"
    if printer_id:
        caps = runtime.printing.capabilities(printer_id)
        cap_version = caps["capVersion"]
        if cap_version != requested_cap_version:
            raise HubError(409, "CAPABILITY_CHANGED", "打印机能力已变化，请重新选择并预览")
        runtime.printing.prepare_options(printer_id, spec, cap_version)
    runtime.check_disk()
    preview_id = uuid4().hex
    expiry = asset_expiry(asset)
    expires = min(now() + 30 * 60, expiry)
    temporary = runtime.documents.temporary()
    canonical = None
    ready_id = None
    try:
        if asset["kind"] == "ready" and asset["mime"].startswith("image/"):
            canonical = runtime.documents.temporary()
            runtime.documents.call(
                "canonicalize_image", store.path(asset["id"]), canonical, maxPixels=runtime.settings.max_pixels,
            )
        source = canonical or store.path(store.pdf_id(owner, asset))
        counts = runtime.documents.call(
            "compose_print_ready", source, temporary, spec=spec, maxPages=runtime.settings.max_pages,
        )
        counts["warnings"] = list(dict.fromkeys(json.loads(asset["warnings_json"]) + counts.get("warnings", [])))
        with store.write() as db:
            if not db.execute(
                """SELECT 1 FROM assets WHERE owner_id=? AND id=? AND (expires_at>? OR
                   EXISTS (SELECT 1 FROM library_retained_assets WHERE asset_id=assets.id))""",
                (owner, asset["id"], now()),
            ).fetchone():
                raise HubError(410, "ASSET_EXPIRED", "原文件已不可用，请重新选择")
            ready_id = store.save_asset(
                db, owner, temporary, name=Path(asset["name"]).stem + "-PrintReady.pdf",
                mime="application/pdf", kind="ready", sensitive=bool(asset["sensitive"]),
                page_count=counts["readyPageCount"], warnings=counts["warnings"], parent=asset["id"], expires=expiry,
            )
            digest = db.execute("SELECT sha256 FROM assets WHERE id=?", (ready_id,)).fetchone()[0]
            db.execute(
                "INSERT INTO print_previews VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (preview_id, owner, asset["id"], ready_id, json.dumps(spec), json.dumps(counts), cap_version, expires),
            )
        return {
            **counts, "previewId": preview_id, "readyAssetId": ready_id, "readySha256": digest,
            "capVersion": cap_version, "expiresAt": timestamp(expires),
        }
    except BaseException:
        if ready_id:
            store.path(ready_id).unlink(missing_ok=True)
        raise
    finally:
        temporary.unlink(missing_ok=True)
        if canonical is not None:
            canonical.unlink(missing_ok=True)


def _order(runtime, owner: str, preview_id: str, media_confirmed: bool) -> dict:
    with runtime.store.connection() as db:
        row = db.execute(
            "SELECT * FROM print_previews WHERE id=? AND owner_id=?", (preview_id, owner),
        ).fetchone()
    if row is None or row["expires_at"] <= now():
        raise HubError(410, "PREVIEW_EXPIRED", "预览不可用，请重新预览并确认")
    spec = json.loads(row["spec_json"])
    if not spec["printerId"]:
        raise HubError(409, "PRINTER_REQUIRED", "此预览仅供 PDF 导出，请选定打印机后重新预览")
    spec["outputSides"] = json.loads(row["counts_json"])["outputSides"]
    ready = runtime.store.asset(owner, row["ready_asset_id"])
    source = runtime.store.asset(owner, row["asset_id"])
    return {
        "preview_id": preview_id, "printer_id": spec["printerId"], "cap_version": row["cap_version"],
        "spec": spec, "ready_path": runtime.store.path(ready["id"]), "ready_sha256": ready["sha256"],
        "media_confirmed": media_confirmed, "source_asset_id": source["id"], "file_name": source["name"],
    }


def submit_print(runtime, owner: str, key: str, preview_id: str, media_confirmed: bool) -> dict:
    pending = runtime.printing.existing(owner, key, preview_id=preview_id, media_confirmed=media_confirmed)
    if pending is not None:
        return pending
    return runtime.printing.submit(owner, key, **_order(runtime, owner, preview_id, media_confirmed))


def submit_batch(runtime, owner: str, key: str, items: list[dict]) -> dict:
    if len({item["previewId"] for item in items}) != len(items):
        raise HubError(422, "DUPLICATE_PRINT_PREVIEW", "每个批量项目需要独立的预览")
    pending = runtime.printing.existing_batch(owner, key, items)
    if pending is not None:
        return {"jobs": pending}
    orders = [_order(runtime, owner, item["previewId"], item["mediaConfirmed"]) for item in items]
    matching_specs = {
        (order["cap_version"], json.dumps({key: value for key, value in order["spec"].items() if key != "outputSides"},
                                         sort_keys=True))
        for order in orders
    }
    if len(matching_specs) != 1:
        raise HubError(409, "BATCH_SPEC_MISMATCH", "同一批次须使用相同打印机和参数")
    return {"jobs": runtime.printing.submit_batch(owner, key, items, orders)}


def _preview_info(runtime, owner: str, asset, spec: dict, cap_version: str | None) -> dict:
    mime = asset["mime"]
    if mime not in {"application/pdf", "image/jpeg", "image/png", "image/webp"}:
        raise HubError(409, "CONVERSION_REQUIRED", "请先转换为 PDF，再生成打印预览")
    return {
        **build_print_preview(runtime, owner, asset, spec, cap_version),
        "assetId": asset["id"], "name": asset["name"], "printerId": spec["printerId"],
        "mediaConfirmationRequired": bool(spec["printerId"] and needs_media_confirmation(spec)),
    }


def preview_batch(runtime, owner: str, asset_ids: list[str], spec: dict, cap_version: str | None) -> dict:
    require_batch_media(spec)
    assets = [runtime.store.asset(owner, asset_id) for asset_id in asset_ids]
    previews = []
    try:
        for asset in assets:
            previews.append(_preview_info(runtime, owner, asset, spec, cap_version))
    except BaseException:
        # No partial batch is returned. Discard only private previews from this request.
        with runtime.store.write() as db:
            db.executemany("DELETE FROM print_previews WHERE id=? AND owner_id=?",
                           [(item["previewId"], owner) for item in previews])
            db.executemany("DELETE FROM assets WHERE id=? AND owner_id=?",
                           [(item["readyAssetId"], owner) for item in previews])
        for item in previews:
            runtime.store.path(item["readyAssetId"]).unlink(missing_ok=True)
        raise
    return {"previews": previews}


def reprint(runtime, owner: str, job_id: str) -> dict:
    asset_id, spec = runtime.printing.reprint_source(owner, job_id)
    asset = runtime.store.asset(owner, asset_id)
    capability = runtime.printing.capabilities(spec["printerId"])
    return _preview_info(runtime, owner, asset, spec, capability["capVersion"])
