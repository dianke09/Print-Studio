"""Owned inputs for photo scanning and PDF tasks."""

from .asset_tasks import AssetTaskService
from .errors import HubError
from .photo.service import PHOTO_MIMES


class ToolService:
    def __init__(self, tasks: AssetTaskService):
        self.tasks = tasks
        self.store = tasks.store

    def edges(self, owner: str, asset_id: str) -> dict:
        source = self.store.asset(owner, asset_id)
        if source["mime"] not in PHOTO_MIMES:
            raise HubError(422, "SCAN_IMAGE_REQUIRED", "请选择 JPG、PNG 或 WebP 照片")
        return self.tasks.documents.call(
            "detect_scan_edges", self.store.path(asset_id), maxPixels=self.tasks.settings.max_pixels,
        )

    def submit(self, owner: str, operation: str, asset_ids: list[str], options: dict) -> dict:
        images = operation == "scan" or options["action"] == "images-to-pdf"
        for asset_id in asset_ids:
            asset = self.store.asset(owner, asset_id)
            if images and asset["mime"] not in PHOTO_MIMES:
                raise HubError(422, "IMAGE_REQUIRED", "请选择 JPG、PNG 或 WebP 图片")
            if not images and asset["mime"] != "application/pdf":
                raise HubError(422, "PDF_REQUIRED", "请选择 PDF 或先将文件转换为 PDF")
        return self.tasks.enqueue(
            owner, operation, asset_ids[0], {"assetIds": asset_ids, "spec": options}, input_ids=asset_ids,
        )

    def owns_task(self, owner: str, task_id: str) -> bool:
        with self.store.connection() as db:
            return db.execute(
                "SELECT 1 FROM asset_tasks WHERE id=? AND owner_id=? AND operation IN ('scan','pdf')",
                (task_id, owner),
            ).fetchone() is not None

    def get(self, owner: str, task_id: str) -> dict:
        return self.tasks.get(owner, task_id)

    def cancel(self, owner: str, task_id: str) -> dict:
        return self.tasks.cancel(owner, task_id)
