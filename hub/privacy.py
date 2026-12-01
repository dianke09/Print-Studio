"""Device-scoped cleanup of temporary files and completed print history."""

from datetime import datetime, timedelta, timezone
import json
import logging
import sqlite3

from .errors import HubError
from .printing.service import TERMINAL_STATES
from .store import Store, now

logger = logging.getLogger(__name__)
_TERMINAL = ", ".join("?" for _ in TERMINAL_STATES)
_TERMINAL_NAMES = ", ".join(f":state{index}" for index in range(len(TERMINAL_STATES)))
_ACTIVE_PRINT_REFS = f"""
    UNION SELECT preview.asset_id FROM print_previews AS preview
    JOIN print_jobs AS job ON job.preview_id=preview.id AND job.device_id=preview.owner_id
    WHERE preview.owner_id=:owner AND job.state NOT IN ({_TERMINAL_NAMES})
    UNION SELECT preview.ready_asset_id FROM print_previews AS preview
    JOIN print_jobs AS job ON job.preview_id=preview.id AND job.device_id=preview.owner_id
    WHERE preview.owner_id=:owner AND job.state NOT IN ({_TERMINAL_NAMES})
    UNION SELECT source.asset_id FROM print_job_sources AS source JOIN print_jobs AS job ON job.id=source.job_id
    WHERE job.device_id=:owner AND job.state NOT IN ({_TERMINAL_NAMES})
"""
_ASSET_PLAN = """
WITH RECURSIVE
  owned AS (
    SELECT id, parent_id, kind, library_kind, mime, bytes FROM assets WHERE owner_id=:owner
  ),
  target(id) AS (
    SELECT id FROM owned WHERE :scope='temporary' OR mime IN ('image/jpeg', 'image/png', 'image/webp')
    UNION
    SELECT child.id FROM owned AS child JOIN target ON child.parent_id=target.id
    WHERE :scope='photos' AND child.library_kind='internal'
  ),
  active_tasks AS (
    SELECT * FROM asset_tasks WHERE owner_id=:owner AND state IN ('Queued','Running')
  ),
  protected(id) AS (
    SELECT id FROM owned WHERE id NOT IN (SELECT id FROM target)
    UNION SELECT asset_id FROM library_retained_assets
    UNION SELECT source_asset_id FROM active_tasks
    UNION SELECT mask_asset_id FROM active_tasks WHERE mask_asset_id IS NOT NULL
    UNION SELECT result_asset_id FROM active_tasks WHERE result_asset_id IS NOT NULL
    UNION SELECT input.asset_id FROM asset_task_inputs AS input JOIN active_tasks ON active_tasks.id=input.task_id
    UNION SELECT output.asset_id FROM asset_task_outputs AS output JOIN active_tasks ON active_tasks.id=output.task_id
    UNION SELECT asset_id FROM print_previews WHERE owner_id=:owner AND expires_at>:current
    UNION SELECT ready_asset_id FROM print_previews WHERE owner_id=:owner AND expires_at>:current
    UNION SELECT child.parent_id FROM assets AS child JOIN owned ON owned.id=child.parent_id
      WHERE child.owner_id!=:owner
    {print_refs}
  ),
  dependency(id, required_id) AS (
    SELECT id, parent_id FROM owned WHERE parent_id IS NOT NULL
    UNION ALL SELECT parent_id, id FROM owned WHERE kind='canonical' AND parent_id IS NOT NULL
    UNION ALL SELECT output.asset_id, input.asset_id
      FROM asset_task_outputs AS output JOIN asset_task_inputs AS input ON input.task_id=output.task_id
      JOIN asset_tasks AS task ON task.id=output.task_id WHERE task.owner_id=:owner AND task.state='Succeeded'
    UNION ALL SELECT result_asset_id, mask_asset_id FROM asset_tasks
      WHERE state='Succeeded' AND owner_id=:owner AND result_asset_id IS NOT NULL AND mask_asset_id IS NOT NULL
  ),
  keep(id) AS (
    SELECT owned.id FROM owned JOIN protected ON protected.id=owned.id
    UNION
    SELECT owned.id FROM keep JOIN dependency ON dependency.id=keep.id JOIN owned ON owned.id=dependency.required_id
  )
SELECT owned.id, owned.bytes, keep.id IS NOT NULL AS protected
FROM owned JOIN target ON target.id=owned.id LEFT JOIN keep ON keep.id=owned.id
"""
_VISIBLE_HISTORY = """
FROM print_jobs AS job WHERE job.device_id=? AND job.created_at>=?
AND NOT EXISTS (SELECT 1 FROM hidden_print_jobs AS hidden WHERE hidden.job_id=job.id)
"""


def _has_print_jobs(db: sqlite3.Connection) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='print_jobs'",
    ).fetchone() is not None


class PrivacyService:
    def __init__(self, store: Store):
        self.store = store

    def summary(self, owner: str) -> dict:
        with self.store.connection() as db:
            db.execute("BEGIN")
            temporary, _ = self._asset_plan(db, owner, "temporary")
            photos, _ = self._asset_plan(db, owner, "photos")
            history, active_history = self._history(db, owner, execute=False)
        return {
            "temporaryFiles": len(temporary), "temporaryBytes": sum(row["bytes"] for row in temporary),
            "photoFiles": len(photos), "photoBytes": sum(row["bytes"] for row in photos),
            "historyItems": history + active_history,
        }

    def cleanup(self, owner: str, scope: str, dry_run: bool) -> dict:
        if scope not in {"temporary", "photos", "history"}:
            raise HubError(422, "INVALID_PRIVACY_SCOPE", "不支持此清理范围")
        files: list[sqlite3.Row] = []
        history = 0
        with (self.store.connection() if dry_run else self.store.write()) as db:
            if dry_run:
                db.execute("BEGIN")
            if scope == "history":
                history, skipped = self._history(db, owner, execute=not dry_run)
            else:
                files, skipped = self._asset_plan(db, owner, scope)
                if files and not dry_run:
                    db.execute(
                        "DELETE FROM assets WHERE owner_id=? AND id IN (SELECT value FROM json_each(?))",
                        (owner, json.dumps([row["id"] for row in files])),
                    )
        if not dry_run:
            for row in files:
                try:
                    self.store.path(row["id"]).unlink(missing_ok=True)
                except OSError:
                    logger.warning("Privacy file cleanup deferred to storage maintenance")
        return {
            "files": len(files), "bytes": sum(row["bytes"] for row in files),
            "historyItems": history, "skipped": skipped, "dryRun": dry_run,
        }

    @staticmethod
    def _asset_plan(db: sqlite3.Connection, owner: str, scope: str) -> tuple[list[sqlite3.Row], int]:
        parameters = {"owner": owner, "scope": scope, "current": now()}
        parameters.update({f"state{index}": state for index, state in enumerate(TERMINAL_STATES)})
        sql = _ASSET_PLAN.format(print_refs=_ACTIVE_PRINT_REFS if _has_print_jobs(db) else "")
        rows = db.execute(sql, parameters).fetchall()
        files = [row for row in rows if not row["protected"]]
        return files, len(rows) - len(files)

    @staticmethod
    def _history(db: sqlite3.Connection, owner: str, *, execute: bool) -> tuple[int, int]:
        if not _has_print_jobs(db):
            return 0, 0
        cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        row = db.execute(
            f"SELECT COUNT(*) AS total, SUM(job.state IN ({_TERMINAL})) AS terminal " + _VISIBLE_HISTORY,
            (*TERMINAL_STATES, owner, cutoff),
        ).fetchone()
        terminal = row["terminal"] or 0
        if terminal and execute:
            db.execute(
                "INSERT INTO hidden_print_jobs (job_id) SELECT job.id "
                + _VISIBLE_HISTORY + f" AND job.state IN ({_TERMINAL})",
                (owner, cutoff, *TERMINAL_STATES),
            )
            cleared = "SELECT hidden.job_id FROM hidden_print_jobs AS hidden JOIN print_jobs AS job ON job.id=hidden.job_id WHERE job.device_id=?"
            db.execute(f"DELETE FROM print_job_sources WHERE job_id IN ({cleared})", (owner,))
            db.execute(f"DELETE FROM job_events WHERE job_id IN ({cleared})", (owner,))
        return terminal, row["total"] - terminal
