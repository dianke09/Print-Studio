"""Persistent, single-worker queue for source-to-PDF conversions."""

from collections.abc import Callable
import json
import logging
from pathlib import Path
import sqlite3
from threading import Event
from uuid import uuid4

from .documents.conversion import conversion_available
from .documents.formats import SOURCE_MIMES
from .documents_bridge import DocumentWorker
from .errors import HubError
from .settings import Settings
from .store import Store, now

logger = logging.getLogger(__name__)
CONVERTIBLE_MIMES = frozenset(SOURCE_MIMES.values())
QUEUE_LIMIT = 16


class ConversionService:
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
                """UPDATE conversion_tasks
                   SET state=CASE cancel_requested WHEN 1 THEN 'Cancelled' ELSE 'Queued' END
                   WHERE state='Running'""",
            )

    def submit(self, owner: str, asset_id: str) -> dict:
        source = self.store.asset(owner, asset_id)
        if source["kind"] != "original" or source["mime"] not in CONVERTIBLE_MIMES:
            raise HubError(422, "CONVERSION_NOT_REQUIRED", "此文件不需要转换")
        available = conversion_available(source["mime"])
        with self.store.write() as db:
            existing = db.execute(
                """SELECT id FROM conversion_tasks WHERE source_asset_id=?
                   AND state IN ('Queued','Running','Succeeded')""",
                (asset_id,),
            ).fetchone()
            if existing:
                task_id = existing["id"]
            else:
                if not available:
                    raise HubError(
                        503, "CONVERTER_UNAVAILABLE",
                        "Hub 未配置可安全运行的 Office 转换器，请在本机另存为 PDF 后上传",
                    )
                self.check_disk()
                if not db.execute("SELECT 1 FROM assets WHERE id=? AND expires_at>?", (asset_id, now())).fetchone():
                    raise HubError(410, "ASSET_EXPIRED", "文件已过期，请重新选择")
                count = db.execute(
                    "SELECT COUNT(*) FROM conversion_tasks WHERE state IN ('Queued','Running')",
                ).fetchone()[0]
                if count >= QUEUE_LIMIT:
                    raise HubError(429, "CONVERSION_QUEUE_FULL", "转换队列已满，请稍后重试", retryable=True)
                task_id = uuid4().hex
                db.execute(
                    """INSERT INTO conversion_tasks (id, owner_id, source_asset_id, state)
                       VALUES (?, ?, ?, 'Queued')""",
                    (task_id, owner, asset_id),
                )
        return self.get(owner, task_id)

    @staticmethod
    def _task(db: sqlite3.Connection, owner: str, task_id: str) -> sqlite3.Row:
        task = db.execute(
            "SELECT * FROM conversion_tasks WHERE id=? AND owner_id=?", (task_id, owner),
        ).fetchone()
        if task is None:
            raise HubError(404, "TASK_NOT_FOUND", "找不到转换任务")
        return task

    def source(self, owner: str, task_id: str) -> sqlite3.Row:
        with self.store.connection() as db:
            asset_id = self._task(db, owner, task_id)["source_asset_id"]
        return self.store.asset(owner, asset_id)

    def get(self, owner: str, task_id: str) -> dict:
        with self.store.connection() as db:
            task = self._task(db, owner, task_id)
        result = {"taskId": task_id, "state": task["state"], "cancelRequested": bool(task["cancel_requested"])}
        if task["pdf_asset_id"]:
            pdf = self.store.asset(owner, task["pdf_asset_id"])
            result.update(pdfAssetId=pdf["id"], pageCount=pdf["page_count"], warnings=json.loads(pdf["warnings_json"]))
        if task["error_json"]:
            result["error"] = json.loads(task["error_json"])
        return result

    def cancel(self, owner: str, task_id: str) -> dict:
        with self.store.write() as db:
            task = self._task(db, owner, task_id)
            if task["state"] in ("Queued", "Running"):
                db.execute(
                    """UPDATE conversion_tasks SET cancel_requested=1,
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
                logger.exception("Conversion queue failed")
            stop.wait(0.25)

    def _claim(self) -> sqlite3.Row | None:
        with self.store.connection() as db:
            task = db.execute(
                """SELECT conversion_tasks.* FROM conversion_tasks
                   JOIN assets ON assets.id=source_asset_id
                   WHERE state='Running' OR (state='Queued' AND assets.expires_at>?)
                   ORDER BY state='Running' DESC, conversion_tasks.rowid LIMIT 1""",
                (now(),),
            ).fetchone()
        if task is not None:
            if task["state"] == "Running":
                return task
            with self.store.write() as db:
                claimed = db.execute(
                    "UPDATE conversion_tasks SET state='Running' WHERE id=? AND state='Queued'",
                    (task["id"],),
                ).rowcount
            if claimed:
                return task
        return None

    def _process(self, task: sqlite3.Row, stop: Event) -> None:
        task_id, owner = task["id"], task["owner_id"]
        temporary = self.documents.temporary()

        def cancelled() -> bool:
            if stop.is_set():
                return True
            with self.store.connection() as db:
                return bool(self._task(db, owner, task_id)["cancel_requested"])

        try:
            source = self.store.asset(owner, task["source_asset_id"])
            self.check_disk()
            info = self.documents.call(
                "convert_document", self.store.path(source["id"]), temporary, cancelled=cancelled,
                mime=source["mime"], maxPages=self.settings.max_pages,
            )
            self._finish(task, stop, source=source, temporary=temporary, info=info)
        except HubError as exc:
            self._finish(task, stop, error=exc)
        except Exception:
            logger.exception("Conversion worker failed")
            self._finish(
                task, stop, error=HubError(503, "WORKER_FAILED", "文件转换失败，请检查 Hub 诊断", retryable=True),
            )
        finally:
            temporary.unlink(missing_ok=True)

    def _finish(
        self, task: sqlite3.Row, stop: Event, *,
        source: sqlite3.Row | None = None, temporary: Path | None = None,
        info: dict | None = None, error: HubError | None = None,
    ) -> None:
        task_id, owner = task["id"], task["owner_id"]
        pdf_asset = None
        try:
            with self.store.write() as db:
                latest = self._task(db, owner, task_id)
                state, details = "Succeeded", None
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
                    pdf_asset = self.store.save_asset(
                        db, owner, temporary, name=Path(source["name"]).stem + ".pdf", mime="application/pdf",
                        kind="canonical", sensitive=bool(source["sensitive"]), page_count=info["pageCount"],
                        warnings=info.get("warnings", []), parent=source["id"], expires=source["expires_at"],
                    )
                db.execute(
                    "UPDATE conversion_tasks SET state=?, pdf_asset_id=?, error_json=? WHERE id=?",
                    (state, pdf_asset, details, task_id),
                )
        except BaseException:
            if pdf_asset is not None:
                self.store.path(pdf_asset).unlink(missing_ok=True)
            raise
