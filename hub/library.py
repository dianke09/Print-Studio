"""Device-owned library catalog, explicit retention, and reference-aware deletion."""

import logging
import re
import sqlite3

from .errors import HubError
from .printing.service import TERMINAL_STATES
from .store import Store, now, timestamp

logger = logging.getLogger(__name__)
_CURSOR = re.compile(r"1\.([0-9a-f]{1,16})\.([0-9a-f]{32})")
_CATALOG = """
SELECT a.*, COALESCE(entry.favorite, 0) AS favorite, entry.category,
       retained.asset_id IS NOT NULL AS retained
FROM assets AS a
LEFT JOIN asset_library AS entry ON entry.asset_id=a.id
LEFT JOIN library_retained_assets AS retained ON retained.asset_id=a.id
WHERE a.owner_id=? AND a.library_kind!='internal'
"""
_DELETE_FAMILY = """
WITH RECURSIVE selected(id) AS (
    SELECT id FROM assets WHERE id=? AND owner_id=?
    UNION
    SELECT child.id FROM assets AS child JOIN selected ON selected.id=child.parent_id
    WHERE child.owner_id=? AND child.library_kind='internal'
      AND child.kind IN ('canonical', 'ready')
)
"""


def _metadata(value: str, limit: int) -> str:
    if not isinstance(value, str):
        raise HubError(422, "INVALID_LIBRARY_METADATA", "文件库名称或分类无效")
    value = value.strip()
    if len(value) > limit or any(not character.isprintable() for character in value):
        raise HubError(422, "INVALID_LIBRARY_METADATA", "文件库名称或分类无效")
    return value


def _position(cursor: str) -> tuple[int, str]:
    match = _CURSOR.fullmatch(cursor)
    if match:
        created_at = int(match[1], 16)
        if created_at <= 2 ** 63 - 1:
            return created_at, match[2]
    raise HubError(400, "INVALID_LIBRARY_CURSOR", "分页标记无效，请从第一页重新加载")


def _item(row: sqlite3.Row) -> dict:
    return {
        "assetId": row["id"], "name": row["name"], "mime": row["mime"],
        "pageCount": row["page_count"] or 0, "bytes": row["bytes"],
        "sensitive": bool(row["sensitive"]), "favorite": bool(row["favorite"]), "category": row["category"],
        "expiresAt": None if row["retained"] else timestamp(row["expires_at"]), "kind": row["library_kind"],
    }


def _in_use(reason: str, message: str) -> HubError:
    return HubError(409, "ASSET_IN_USE", message, details={"reason": reason})


class LibraryService:
    def __init__(self, store: Store):
        self.store = store

    def list(
        self, owner: str, *, mode: str = "recent", q: str | None = None, category: str | None = None,
        limit: int = 30, cursor: str | None = None,
    ) -> dict:
        if mode not in {"recent", "favorites", "works"} or type(limit) is not int or not 1 <= limit <= 100:
            raise HubError(422, "INVALID_LIBRARY_METADATA", "文件库视图或分页大小无效")
        query = _metadata(q, 120).casefold() if q is not None else ""
        selected_category = _metadata(category, 40).casefold() if category is not None else ""
        filters = ["(a.expires_at>? OR retained.asset_id IS NOT NULL)"]
        values = [owner, now()]
        if mode == "favorites":
            filters.append("entry.favorite=1")
        elif mode == "works":
            filters.append("a.library_kind='work'")
        if query:
            filters.append("(INSTR(casefold(a.name), ?) > 0 OR INSTR(casefold(entry.category), ?) > 0)")
            values.extend((query, query))
        if selected_category:
            filters.append("casefold(entry.category)=?")
            values.append(selected_category)
        if cursor is not None:
            filters.append("(a.created_at, a.id) < (?, ?)")
            values.extend(_position(cursor))

        sql = _CATALOG + " AND " + " AND ".join(filters) + " ORDER BY a.created_at DESC, a.id DESC LIMIT ?"
        with self.store.connection() as db:
            db.create_function("casefold", 1, lambda value: value.casefold() if value else "", deterministic=True)
            rows = db.execute(sql, (*values, limit + 1)).fetchall()
        page = rows[:limit]
        next_cursor = f"1.{page[-1]['created_at']:x}.{page[-1]['id']}" if len(rows) > limit else None
        return {"items": [_item(row) for row in page], "nextCursor": next_cursor}

    def favorite(
        self, owner: str, asset_id: str, favorite: bool, name: str | None = None, category: str | None = None,
    ) -> dict:
        return self._update(owner, asset_id, name, category, favorite)

    def update(self, owner: str, asset_id: str, name: str | None = None, category: str | None = None) -> dict:
        return self._update(owner, asset_id, name, category)

    def _row(self, db: sqlite3.Connection, owner: str, asset_id: str, *, require_available: bool) -> sqlite3.Row:
        row = db.execute(_CATALOG + " AND a.id=?", (owner, asset_id)).fetchone()
        if row is None:
            raise HubError(404, "ASSET_NOT_FOUND", "找不到文件")
        if require_available and (
            (not row["retained"] and row["expires_at"] <= now()) or not self.store.path(asset_id).is_file()
        ):
            raise HubError(410, "ASSET_EXPIRED", "文件已过期或不再可用，请重新选择")
        return row

    def _update(
        self, owner: str, asset_id: str, name: str | None, category: str | None, favorite: bool | None = None,
    ) -> dict:
        with self.store.write() as db:
            asset = self._row(db, owner, asset_id, require_available=True)
            if name is not None:
                name = _metadata(name, 200)
                if not name or name in {".", ".."} or "/" in name or "\\" in name:
                    raise HubError(422, "INVALID_LIBRARY_METADATA", "请填写有效文件名")
                db.execute("UPDATE assets SET name=? WHERE id=?", (name, asset_id))
            category = (_metadata(category, 40) or None) if category is not None else asset["category"]
            favorite_value = asset["favorite"] if favorite is None else int(favorite)
            if favorite_value or category:
                db.execute(
                    """INSERT INTO asset_library(asset_id, favorite, category) VALUES (?, ?, ?)
                       ON CONFLICT(asset_id) DO UPDATE SET favorite=excluded.favorite, category=excluded.category""",
                    (asset_id, favorite_value, category),
                )
            else:
                db.execute("DELETE FROM asset_library WHERE asset_id=?", (asset_id,))
            return _item(self._row(db, owner, asset_id, require_available=False))

    def delete(self, owner: str, asset_id: str) -> dict:
        family = (asset_id, owner, owner)
        with self.store.write() as db:
            self._row(db, owner, asset_id, require_available=False)
            self._guard_deletion(db, family)
            removed = db.execute(
                _DELETE_FAMILY + " DELETE FROM assets WHERE id IN (SELECT id FROM selected) RETURNING id", family,
            ).fetchall()
        for row in removed:
            try:
                self.store.path(row["id"]).unlink(missing_ok=True)
            except OSError:
                logger.warning("Library file cleanup deferred to storage maintenance")
        return {"assetId": asset_id, "deleted": True}

    @staticmethod
    def _guard_deletion(db: sqlite3.Connection, family: tuple[str, str, str]) -> None:
        if db.execute(_DELETE_FAMILY + """
            SELECT 1 FROM assets
            WHERE parent_id IN (SELECT id FROM selected) AND id NOT IN (SELECT id FROM selected) LIMIT 1
        """, family).fetchone():
            raise _in_use("derived", "此文件有独立的派生作品，请先处理这些作品")

        if db.execute(_DELETE_FAMILY + """
            SELECT 1 FROM asset_tasks AS task
            WHERE (
                task.state IN ('Queued', 'Running') AND (
                    task.source_asset_id IN (SELECT id FROM selected)
                    OR task.mask_asset_id IN (SELECT id FROM selected)
                    OR task.result_asset_id IN (SELECT id FROM selected)
                    OR EXISTS (
                        SELECT 1 FROM asset_task_outputs AS output
                        WHERE output.task_id=task.id AND output.asset_id IN (SELECT id FROM selected)
                    )
                )
            ) OR (
                (task.state IN ('Queued', 'Running') OR (
                    task.state='Succeeded' AND EXISTS (
                        SELECT 1 FROM asset_task_outputs AS output
                        WHERE output.task_id=task.id AND output.asset_id NOT IN (SELECT id FROM selected)
                    )
                )) AND EXISTS (
                    SELECT 1 FROM asset_task_inputs AS input
                    WHERE input.task_id=task.id AND input.asset_id IN (SELECT id FROM selected)
                )
            ) LIMIT 1
        """, family).fetchone():
            raise _in_use("task", "此文件被处理任务或其派生作品引用")

        if db.execute(_DELETE_FAMILY + """
            SELECT 1 FROM print_previews WHERE expires_at>? AND (
                asset_id IN (SELECT id FROM selected) OR ready_asset_id IN (SELECT id FROM selected)
            ) LIMIT 1
        """, (*family, now())).fetchone():
            raise _in_use("preview", "此文件正在用于打印预览，请在预览过期后重试")

        # The print service lazily creates its journal after the Store initializes.
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='print_jobs'").fetchone():
            statuses = ", ".join("?" for _ in TERMINAL_STATES)
            if db.execute(_DELETE_FAMILY + f"""
                SELECT 1 FROM print_jobs JOIN print_previews ON print_previews.id=print_jobs.preview_id
                WHERE print_jobs.state NOT IN ({statuses}) AND (
                    print_previews.asset_id IN (SELECT id FROM selected)
                    OR print_previews.ready_asset_id IN (SELECT id FROM selected)
                ) LIMIT 1
            """, (*family, *TERMINAL_STATES)).fetchone():
                raise _in_use("print", "有未结束的打印任务引用此文件")
