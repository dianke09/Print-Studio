"""Persistent queue for document and photo operations on owned assets."""

from collections.abc import Callable
import json
import logging
from pathlib import Path
import re
import shutil
import sqlite3
from tempfile import mkdtemp
from threading import Event
from uuid import uuid4

from .documents.conversion import conversion_available
from .documents.formats import SOURCE_MIMES
from .documents_bridge import DocumentWorker
from .errors import HubError
from .settings import Settings
from .store import CONVERSION_TEMP_PREFIX, Store, asset_expiry, now

logger = logging.getLogger(__name__)
CONVERTIBLE_MIMES = frozenset(SOURCE_MIMES.values())
QUEUE_LIMIT = 16
PHOTO_ACTIONS = {"render": "render_photo", "layout": "layout_photo", "matting": "matte_photo"}
TOOL_ACTIONS = {"scan": "scan_photos", "pdf": "pdf_operation"}
TOOL_OUTPUTS = {"pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg"}


class AssetTaskService:
    def __init__(
        self, store: Store, documents: DocumentWorker, settings: Settings, check_disk: Callable[[], None],
    ):
        self.store = store
        self.documents = documents
        self.settings = settings
        self.check_disk = check_disk

    def recover(self) -> None:
        with self.store.write() as db:
            db.execute(
                """UPDATE asset_tasks
                   SET state=CASE cancel_requested WHEN 1 THEN 'Cancelled' ELSE 'Queued' END
                   WHERE state='Running'""",
            )

    def submit(self, owner: str, asset_id: str) -> dict:
        source = self.store.asset(owner, asset_id)
        if source["kind"] != "original" or source["mime"] not in CONVERTIBLE_MIMES:
            raise HubError(422, "CONVERSION_NOT_REQUIRED", "此文件不需要转换")
        unavailable = None
        if not conversion_available(source["mime"]):
            unavailable = HubError(
                503, "CONVERTER_UNAVAILABLE",
                "Hub 未配置可安全运行的 Office 转换器，请在本机另存为 PDF 后上传",
            )
        return self.enqueue(owner, "convert", asset_id, {}, unavailable=unavailable)

    def enqueue(
        self, owner: str, operation: str, asset_id: str, options: dict, *,
        mask_id: str | None = None, unavailable: HubError | None = None, input_ids: list[str] | None = None,
    ) -> dict:
        options_json = json.dumps(options, sort_keys=True, separators=(",", ":"))
        with self.store.write() as db:
            existing = db.execute(
                """SELECT id FROM asset_tasks WHERE owner_id=? AND source_asset_id=?
                   AND operation=? AND options_json=? AND mask_asset_id IS ?
                   AND state IN ('Queued','Running','Succeeded')""",
                (owner, asset_id, operation, options_json, mask_id),
            ).fetchone()
            if existing:
                task_id = existing["id"]
            else:
                if unavailable:
                    raise unavailable
                self.check_disk()
                current = now()
                references = [*(input_ids or [asset_id]), *([mask_id] if mask_id else [])]
                for reference in set(references):
                    if not db.execute(
                        """SELECT 1 FROM assets WHERE owner_id=? AND id=? AND (expires_at>? OR
                           EXISTS (SELECT 1 FROM library_retained_assets WHERE asset_id=assets.id))""",
                        (owner, reference, current),
                    ).fetchone():
                        raise HubError(410, "ASSET_EXPIRED", "文件已过期，请重新选择")
                count = db.execute(
                    "SELECT COUNT(*) FROM asset_tasks WHERE state IN ('Queued','Running')",
                ).fetchone()[0]
                if count >= QUEUE_LIMIT:
                    code = "CONVERSION_QUEUE_FULL" if operation == "convert" else (
                        "TOOL_QUEUE_FULL" if operation in TOOL_ACTIONS else "PHOTO_QUEUE_FULL"
                    )
                    raise HubError(429, code, "文件处理队列已满，请稍后重试", retryable=True)
                task_id = uuid4().hex
                db.execute(
                    """INSERT INTO asset_tasks
                       (id, owner_id, source_asset_id, state, operation, options_json, mask_asset_id)
                       VALUES (?, ?, ?, 'Queued', ?, ?, ?)""",
                    (task_id, owner, asset_id, operation, options_json, mask_id),
                )
                if input_ids:
                    db.executemany(
                        "INSERT INTO asset_task_inputs VALUES (?, ?, ?)",
                        [(task_id, position, item) for position, item in enumerate(input_ids)],
                    )
        return self.get(owner, task_id)

    @staticmethod
    def _task(db: sqlite3.Connection, owner: str, task_id: str) -> sqlite3.Row:
        task = db.execute(
            "SELECT * FROM asset_tasks WHERE id=? AND owner_id=?", (task_id, owner),
        ).fetchone()
        if task is None:
            raise HubError(404, "TASK_NOT_FOUND", "找不到文件处理任务")
        return task

    def source(self, owner: str, task_id: str) -> sqlite3.Row:
        with self.store.connection() as db:
            task = self._task(db, owner, task_id)
        if task["operation"] != "convert":
            raise HubError(404, "TASK_NOT_FOUND", "找不到转换任务")
        return self.store.asset(owner, task["source_asset_id"])

    def get(self, owner: str, task_id: str) -> dict:
        with self.store.connection() as db:
            task = self._task(db, owner, task_id)
            remaining = {
                row["asset_id"] for row in db.execute(
                    "SELECT asset_id FROM asset_task_outputs WHERE task_id=?", (task_id,),
                )
            } if task["operation"] in TOOL_ACTIONS else set()
        result = {"taskId": task_id, "state": task["state"], "cancelRequested": bool(task["cancel_requested"])}
        if task["operation"] != "convert":
            result["operation"] = task["operation"]
        if task["result_asset_id"]:
            asset = self.store.asset(owner, task["result_asset_id"])
            if task["operation"] == "convert":
                result.update(
                    pdfAssetId=asset["id"], pageCount=asset["page_count"], warnings=json.loads(asset["warnings_json"]),
                )
            elif task["operation"] not in TOOL_ACTIONS:
                result["result"] = {"assetId": asset["id"], "bytes": asset["bytes"], **json.loads(task["result_json"])}
            else:
                output = json.loads(task["result_json"])
                output["assets"] = [item for item in output["assets"] if item["assetId"] in remaining]
                result["result"] = {**output, "assetId": asset["id"]}
        if task["error_json"]:
            result["error"] = json.loads(task["error_json"])
        return result

    def cancel(self, owner: str, task_id: str) -> dict:
        with self.store.write() as db:
            task = self._task(db, owner, task_id)
            if task["state"] in ("Queued", "Running"):
                db.execute(
                    """UPDATE asset_tasks SET cancel_requested=1,
                       state=CASE state WHEN 'Queued' THEN 'Cancelled' ELSE state END WHERE id=?""",
                    (task_id,),
                )
        return self.get(owner, task_id)

    def run(self, stop: Event) -> None:
        while not stop.is_set():
            try:
                task = self._claim()
                if task is not None:
                    self._process(task, stop)
                    continue
            except Exception:
                logger.exception("Asset task queue failed")
            stop.wait(0.25)

    def _claim(self) -> sqlite3.Row | None:
        with self.store.connection() as db:
            task = db.execute(
                """SELECT * FROM asset_tasks WHERE state IN ('Queued','Running')
                   ORDER BY state='Running' DESC, rowid LIMIT 1""",
            ).fetchone()
        if task is not None:
            if task["state"] == "Running":
                return task
            with self.store.write() as db:
                claimed = db.execute(
                    "UPDATE asset_tasks SET state='Running' WHERE id=? AND state='Queued'",
                    (task["id"],),
                ).rowcount
            if claimed:
                return task
        return None

    def _process(self, task: sqlite3.Row, stop: Event) -> None:
        task_id, owner = task["id"], task["owner_id"]
        operation = task["operation"]
        temporary = (
            Path(mkdtemp(prefix=CONVERSION_TEMP_PREFIX, dir=self.store.temporary))
            if operation in TOOL_ACTIONS else self.documents.temporary()
        )
        canonical = self.documents.temporary() if operation == "render" else None

        def cancelled() -> bool:
            if stop.is_set():
                return True
            with self.store.connection() as db:
                return bool(self._task(db, owner, task_id)["cancel_requested"])

        try:
            source = self.store.asset(owner, task["source_asset_id"])
            self.check_disk()
            source_path = self.store.path(source["id"])
            if operation == "convert":
                info = self.documents.call(
                    "convert_document", source_path, temporary, cancelled=cancelled,
                    mime=source["mime"], maxPages=self.settings.max_pages,
                )
            elif operation in TOOL_ACTIONS:
                options = json.loads(task["options_json"])
                paths = []
                for asset_id in options["assetIds"]:
                    asset = self.store.asset(owner, asset_id)
                    file_id = self.store.pdf_id(owner, asset) if asset["mime"] == "application/pdf" else asset_id
                    paths.append(str(self.store.path(file_id).resolve()))
                info = self.documents.call(
                    TOOL_ACTIONS[operation], source_path, temporary, cancelled=cancelled, sourcePaths=paths,
                    spec=options["spec"], maxPages=self.settings.max_pages, maxPixels=self.settings.max_pixels,
                )
            else:
                options = {"spec": json.loads(task["options_json"]), "maxPixels": self.settings.max_pixels}
                if task["mask_asset_id"]:
                    mask = self.store.asset(owner, task["mask_asset_id"])
                    options["maskSource"] = str(self.store.path(mask["id"]).resolve())
                if canonical is not None:
                    options["canonicalDestination"] = str(canonical.resolve())
                info = self.documents.call(
                    PHOTO_ACTIONS[operation], source_path, temporary, cancelled=cancelled, **options,
                )
            self._finish(task, stop, source=source, temporary=temporary, canonical=canonical, info=info)
        except HubError as exc:
            self._finish(task, stop, error=exc)
        except Exception:
            logger.exception("Asset worker failed")
            self._finish(
                task, stop, error=HubError(503, "WORKER_FAILED", "文件处理失败，请检查 Hub 诊断", retryable=True),
            )
        finally:
            if operation in TOOL_ACTIONS:
                shutil.rmtree(temporary)
            else:
                temporary.unlink(missing_ok=True)
            if canonical is not None:
                canonical.unlink(missing_ok=True)

    def _finish(
        self, task: sqlite3.Row, stop: Event, *,
        source: sqlite3.Row | None = None, temporary: Path | None = None, canonical: Path | None = None,
        info: dict | None = None, error: HubError | None = None,
    ) -> None:
        task_id, owner = task["id"], task["owner_id"]
        created = []
        try:
            with self.store.write() as db:
                latest = self._task(db, owner, task_id)
                state, details, result_json = "Succeeded", None, None
                if latest["cancel_requested"]:
                    state = "Cancelled"
                elif stop.is_set():
                    state = "Queued"
                elif error is not None:
                    state = "Failed"
                    details = json.dumps({
                        "code": error.code, "message": error.message,
                        "retryable": error.retryable, "details": error.details,
                    }, ensure_ascii=False)
                else:
                    assert source is not None and temporary is not None and info is not None
                    if task["operation"] in TOOL_ACTIONS:
                        output = self._save_tool_outputs(db, task, source, temporary, info, created)
                        result_json = json.dumps(output, ensure_ascii=False)
                    else:
                        self._save_result(db, task["operation"], source, temporary, canonical, info, created)
                        if task["operation"] != "convert":
                            result_json = json.dumps(info, ensure_ascii=False)
                db.execute(
                    "UPDATE asset_tasks SET state=?, result_asset_id=?, error_json=?, result_json=? WHERE id=?",
                    (state, created[0] if created else None, details, result_json, task_id),
                )
        except BaseException:
            for asset_id in created:
                self.store.path(asset_id).unlink(missing_ok=True)
            raise

    def _save_result(
        self, db: sqlite3.Connection, operation: str, source: sqlite3.Row, temporary: Path,
        canonical: Path | None, info: dict, created: list[str],
    ) -> None:
        stem = Path(source["name"]).stem[:150]
        mime = "application/pdf" if operation == "convert" else info["mime"]
        suffix, kind = {
            "convert": (".pdf", "canonical"),
            "render": ("-编辑.jpg" if mime == "image/jpeg" else "-编辑.png", "original"),
            "layout": ("-相纸.pdf", "ready"),
            "matting": ("-蒙版.png", "ready"),
        }[operation]
        owner = source["owner_id"]
        metadata = {
            "sensitive": bool(source["sensitive"]) or operation != "convert",
            "warnings": info.get("warnings", []),
            "expires": asset_expiry(source),
        }
        created.append(self.store.save_asset(
            db, owner, temporary, name=stem + suffix, mime=mime, kind=kind,
            page_count=info.get("pageCount", 0), parent=source["id"],
            library_kind="internal" if operation == "matting" else "work", **metadata,
        ))
        if canonical is not None:
            created.append(self.store.save_asset(
                db, owner, canonical, name=stem + "-编辑.pdf", mime="application/pdf",
                kind="canonical", page_count=1, parent=created[0], **metadata,
            ))

    def _save_tool_outputs(
        self, db: sqlite3.Connection, task: sqlite3.Row, source: sqlite3.Row,
        directory: Path, info: dict, created: list[str],
    ) -> dict:
        files = info["files"]
        if not 1 <= len(files) <= 20:
            raise ValueError("Invalid document tool output count")
        outputs = []
        label = "扫描" if task["operation"] == "scan" else "PDF"
        for position, file in enumerate(files, start=1):
            filename, mime = file["fileName"], file["mime"]
            match = re.fullmatch(rf"{position}\.(pdf|png|jpg)", filename)
            if match is None or TOOL_OUTPUTS[match[1]] != mime:
                raise ValueError("Invalid document tool output manifest")
            path = directory / filename
            size = path.stat().st_size
            page_count = file["pageCount"]
            asset_id = self.store.save_asset(
                db, task["owner_id"], path,
                name=f"{Path(source['name']).stem[:140]}-{label}-{filename}",
                mime=mime, kind="ready", sensitive=True, page_count=page_count if mime == "application/pdf" else 0,
                warnings=file.get("warnings", []), library_kind="work",
            )
            created.append(asset_id)
            db.execute("INSERT INTO asset_task_outputs VALUES (?, ?, ?)", (task["id"], position, asset_id))
            outputs.append({
                "assetId": asset_id, "mime": mime, "pageCount": page_count, "bytes": size,
                **{key: file[key] for key in ("widthPx", "heightPx") if key in file},
            })
        return {
            "mime": outputs[0]["mime"], "pageCount": outputs[0]["pageCount"],
            "assets": outputs, "warnings": info.get("warnings", []),
        }
