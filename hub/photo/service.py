"""Photo catalog, input validation, and access to the shared asset queue."""

from ..asset_tasks import AssetTaskService
from ..errors import HubError
from .presets import get_presets

PHOTO_MIMES = {"image/jpeg", "image/png", "image/webp"}


class PhotoService:
    def __init__(self, tasks: AssetTaskService):
        self.tasks = tasks
        self.store = tasks.store

    def presets(self) -> dict:
        from .layout import get_paper_sizes
        from .matting import matting_available

        return {"presets": get_presets(), "paperSizes": get_paper_sizes(), "mattingAvailable": matting_available()}

    def submit(
        self, owner: str, operation: str, source_id: str, options: dict, mask_id: str | None = None,
    ) -> dict:
        source = self.store.asset(owner, source_id)
        if source["kind"] != "original" or source["mime"] not in PHOTO_MIMES:
            raise HubError(422, "PHOTO_SOURCE_REQUIRED", "请使用一张 JPG、PNG 或 WebP 照片")
        if mask_id is not None:
            mask = self.store.asset(owner, mask_id)
            if (
                operation != "render" or mask["kind"] != "ready" or mask["mime"] != "image/png"
                or mask["parent_id"] != source_id
            ):
                raise HubError(422, "PHOTO_MASK_MISMATCH", "抠图蒙版必须来自当前照片")
        unavailable = None
        if operation == "matting":
            from .matting import matting_available

            if not matting_available():
                unavailable = HubError(503, "MATTING_UNAVAILABLE", "Hub 还未配置可用的本地抠图模型")
        return self.tasks.enqueue(owner, operation, source_id, options, mask_id=mask_id, unavailable=unavailable)

    def owns_task(self, owner: str, task_id: str) -> bool:
        with self.store.connection() as db:
            return db.execute(
                "SELECT 1 FROM asset_tasks WHERE id=? AND owner_id=? AND operation IN ('render','layout','matting')",
                (task_id, owner),
            ).fetchone() is not None

    def get(self, owner: str, task_id: str) -> dict:
        return self.tasks.get(owner, task_id)

    def cancel(self, owner: str, task_id: str) -> dict:
        return self.tasks.cancel(owner, task_id)
