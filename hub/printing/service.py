from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from uuid import UUID, uuid4, uuid5

from .cups import CUPSAdapter
from .device_capabilities import read_device_attributes
from .profile import (
    PHOTO_L,
    PHOTO_MEDIA,
    apply_conservative_rules,
    automatic_a4_combinations,
    combine_spec,
    read_verified_profile,
)
from .types import DeliveryUnavailable, OutcomeUnknown, PrintError, PrinterAdapter, PrinterQueue


LOG = logging.getLogger(__name__)
ACTIVE_STATES = ("Submitted", "Printing", "NeedsAttention")
TERMINAL_STATES = ("Completed", "Cancelled", "Failed", "Unknown")
MISSING_JOB_GRACE_SECONDS = 15
STATE_MESSAGES = {
    "Queued": "等待提交到系统队列。",
    "Dispatching": "正在提交到系统队列。",
    "Submitted": "系统队列已接受，等待打印结果。",
    "Printing": "设备正在打印。",
    "Completed": "队列已完成（出纸未验证）。",
    "Cancelled": "任务已取消，请检查是否已有纸张输出。",
    "Failed": "任务失败，请查看设备或导出 PDF。",
    "NeedsAttention": "请检查队列、纸张、卡纸或设备连接。",
    "Unknown": "打印结果未知，请先检查系统队列和纸张。",
}
ATTENTION_CODES = {
    "media-jam": ("PRINTER_PAPER_JAM", "打印机报卡纸，请清理后查看原任务状态。"),
    "media-empty": ("PRINTER_NO_PAPER", "打印机报缺纸，请装纸后查看原任务状态。"),
    "media-needed": ("PRINTER_NO_PAPER", "打印机要求装纸，请确认纸型及进纸来源。"),
    "offline": ("PRINTER_OFFLINE", "打印机处于离线状态，请检查连接及原任务。"),
    "unable-to-connect": ("PRINTER_OFFLINE", "系统队列无法连接打印机，请检查网络及原任务。"),
}
ATTENTION_MESSAGES = {code: message for code, message in ATTENTION_CODES.values()}
SCHEMA = """
CREATE TABLE IF NOT EXISTS print_jobs (
    id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL,
    key TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    preview_id TEXT NOT NULL,
    printer_id TEXT NOT NULL,
    queue_name TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    options_json TEXT NOT NULL,
    cap_version TEXT NOT NULL,
    ready_sha256 TEXT NOT NULL,
    media_confirmed INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL,
    code TEXT,
    spool_id TEXT,
    attempt_id TEXT,
    attempt_started_at REAL,
    last_observed_at REAL,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    cancel_sent INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (device_id, key)
);
CREATE INDEX IF NOT EXISTS print_jobs_state_created ON print_jobs(state, created_at);
CREATE INDEX IF NOT EXISTS print_history_device ON print_jobs(device_id, created_at, id);
CREATE TABLE IF NOT EXISTS print_job_sources (
    job_id TEXT PRIMARY KEY REFERENCES print_jobs(id) ON DELETE CASCADE,
    asset_id TEXT NOT NULL,
    name TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS print_job_sources_asset ON print_job_sources(asset_id);
CREATE TABLE IF NOT EXISTS hidden_print_jobs (
    job_id TEXT PRIMARY KEY REFERENCES print_jobs(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS print_batches (
    device_id TEXT NOT NULL,
    key TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    job_ids_json TEXT NOT NULL,
    PRIMARY KEY (device_id, key)
);
CREATE TABLE IF NOT EXISTS job_events (
    id INTEGER PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES print_jobs(id) ON DELETE CASCADE,
    from_state TEXT,
    to_state TEXT NOT NULL,
    code TEXT,
    timestamp TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _key(value: str) -> str:
    try:
        return str(UUID(value))
    except (AttributeError, TypeError, ValueError) as error:
        raise PrintError(400, "INVALID_IDEMPOTENCY_KEY", "确认打印需要有效的 UUID 幂等键。") from error


def _payload_hash(preview_id: str, media_confirmed: bool) -> str:
    payload = json.dumps([preview_id, media_confirmed], ensure_ascii=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def needs_media_confirmation(spec: dict) -> bool:
    normalized = combine_spec(spec)
    return (
        normalized["tray"] == "manual" or normalized["paper"] in PHOTO_MEDIA
        or normalized["mediaType"] in {"photo", "glossy"}
    )


def require_batch_media(spec: dict) -> None:
    if spec.get("printerId") and combine_spec(spec)["paper"] == PHOTO_L:
        raise PrintError(422, "BATCH_MANUAL_FEED", "Photo-L 手动进纸需要逐张确认，请单独打印。")


def _job(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "jobId": row["id"],
        "previewId": row["preview_id"],
        "printerId": row["printer_id"],
        "capVersion": row["cap_version"],
        "state": row["state"],
        "spoolId": row["spool_id"],
        "code": row["code"],
        "message": ATTENTION_MESSAGES.get(row["code"], STATE_MESSAGES[row["state"]]),
        "cancelRequested": bool(row["cancel_requested"]),
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


class PrintService:
    def __init__(
        self, database_path: Path, profile_path: Path | None = None, *,
        adapter: PrinterAdapter | None = None,
    ) -> None:
        self.database_path = Path(database_path)
        self.profile_path = Path(profile_path) if profile_path is not None else None
        self.adapter = adapter if adapter is not None else CUPSAdapter()
        self._device_capabilities: dict[str, tuple[str, float, dict[str, list[str]]]] = {}
        self.spool_dir = self.database_path.parent / "print-spool"
        self.spool_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(SCHEMA)

    @contextmanager
    def _connection(self):
        connection = sqlite3.connect(self.database_path, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _details(self, queue: PrinterQueue) -> dict:
        airprint = isinstance(self.adapter, CUPSAdapter)
        version, combinations, verified_at = read_verified_profile(
            self.profile_path, queue, require_airprint=airprint,
        )
        reported = automatic_a4_combinations(queue) if airprint else []
        modes = {item["spec"]["duplex"] for item in reported}
        if airprint and not {"long", "short"}.issubset(modes):
            device = self._read_device_capabilities(queue)
            if device:
                reported = automatic_a4_combinations(replace(queue, device_attributes=device))
        automatic = [
            item for item in reported
            if not any(item["spec"] == verified["spec"] for verified in combinations)
        ]
        # Verified profile versions already bind the settings to this queue
        # fingerprint. Retain them for existing previews and queued jobs.
        if automatic and not combinations:
            snapshot = json.dumps([queue.fingerprint, automatic], sort_keys=True, separators=(",", ":"))
            version = hashlib.sha256(snapshot.encode("utf-8")).hexdigest()
        reasons = queue.ipp_attributes.get("printer-state-reasons", [])
        offline = queue.queue_state == "stopped" or any(
            isinstance(reason, str) and reason.startswith(("offline", "unable-to-connect"))
            for reason in reasons
        )
        names = queue.ipp_attributes.get("printer-info", [])
        label = names[0] if names and isinstance(names[0], str) else ""
        display_name = "".join(character for character in label[:160] if character.isprintable()).strip()
        return {
            "id": queue.id,
            "printerId": queue.id,
            "displayName": display_name or queue.name,
            "queueName": queue.name,
            "default": queue.default,
            "adapter": self.adapter.name,
            "status": "offline" if offline else "unknown",
            "queueStatus": queue.queue_state,
            "acceptingJobs": queue.accepting_jobs,
            "capVersion": version,
            "verifiedAt": verified_at,
            "capabilityState": "verified" if combinations else "automatic" if automatic else "discovered",
            "verifiedCombinations": combinations,
            "automaticCombinations": automatic,
            "rawOptions": queue.raw_options,
            "printerStateReasons": reasons,
        }

    def _read_device_capabilities(self, queue: PrinterQueue) -> dict[str, list[str]]:
        cached = self._device_capabilities.get(queue.name)
        if cached is not None and cached[0] == queue.uri and cached[1] > time.monotonic():
            return cached[2]
        attributes = read_device_attributes(queue.uri)
        self._device_capabilities[queue.name] = (queue.uri, time.monotonic() + (20 if attributes else 4), attributes)
        return attributes

    def list_printers(self) -> list[dict]:
        return self.printer_inventory()["printers"]

    def printer_inventory(self) -> dict:
        if isinstance(self.adapter, CUPSAdapter):
            queues, state = self.adapter.discover_status()
        else:
            queues = self.adapter.discover()
            state = "ready" if queues else "empty"
        code = {"empty": "CUPS_NO_QUEUES", "unavailable": "CUPS_NOT_MACOS", "error": "CUPS_QUERY_FAILED"}.get(state)
        return {
            "printers": [self._details(queue) for queue in sorted(queues, key=lambda queue: (not queue.default, queue.name))],
            "discovery": {"state": state, "code": code},
        }

    def capabilities(self, printer_id: str) -> dict:
        for queue in self.adapter.discover():
            if queue.id == printer_id:
                return self._details(queue)
        raise PrintError(404, "PRINTER_NOT_FOUND", "未找到该 macOS 打印队列。")

    def prepare_options(self, printer_id: str, spec: dict, cap_version: str) -> dict[str, str]:
        caps = self.capabilities(printer_id)
        return self._print_options(caps, spec, cap_version)

    @staticmethod
    def _print_options(caps: dict, spec: dict, cap_version: str) -> dict[str, str]:
        if caps["capVersion"] != cap_version:
            raise PrintError(409, "CAPABILITY_CHANGED", "队列能力已变化，请重新预览。")
        if cap_version == "unverified":
            raise PrintError(422, "PRINT_CAPABILITY_UNVERIFIED", "此队列未提供可用的打印设置，可先导出 PDF。")
        normalized = combine_spec(spec)
        apply_conservative_rules(normalized)
        for combination in (*caps["verifiedCombinations"], *caps["automaticCombinations"]):
            if combination["spec"] == normalized:
                return combination["options"]
        raise PrintError(422, "UNVERIFIED_PRINT_COMBINATION", "当前队列没有提供这组打印设置，请重新选择或导出 PDF。")

    @staticmethod
    def _check_existing(row: sqlite3.Row | None, payload_hash: str) -> dict | None:
        if row is None:
            return None
        if row["payload_hash"] != payload_hash:
            raise PrintError(409, "IDEMPOTENCY_CONFLICT", "幂等键已用于另一份预览或确认。")
        return _job(row)

    def existing(
        self, owner_id: str, idempotency_key: str, *, preview_id: str,
        media_confirmed: bool = False,
    ) -> dict | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM print_jobs WHERE device_id = ? AND key = ?",
                (owner_id, _key(idempotency_key)),
            ).fetchone()
        return self._check_existing(row, _payload_hash(preview_id, media_confirmed))

    def submit(
        self, owner_id: str, idempotency_key: str, *, preview_id: str, printer_id: str,
        cap_version: str, spec: dict, ready_path: Path, ready_sha256: str,
        media_confirmed: bool = False, source_asset_id: str | None = None, file_name: str | None = None,
    ) -> dict:
        pending = self.existing(owner_id, idempotency_key, preview_id=preview_id,
                                media_confirmed=media_confirmed)
        if pending is not None:
            return pending
        caps = self.capabilities(printer_id)
        options = self._submission_options(caps, spec, cap_version, media_confirmed)
        key = _key(idempotency_key)
        payload_hash = _payload_hash(preview_id, media_confirmed)
        job_id = uuid4().hex
        frozen_path = self._path(job_id)
        try:
            self._freeze(Path(ready_path), frozen_path, ready_sha256)
            timestamp = _now()
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT * FROM print_jobs WHERE device_id = ? AND key = ?",
                    (owner_id, key),
                ).fetchone()
                duplicate = self._check_existing(row, payload_hash)
                if duplicate is not None:
                    self._remove_file(job_id)
                    return duplicate
                job = self._insert_job(
                    connection, job_id, owner_id, key, preview_id=preview_id, printer_id=printer_id,
                    queue_name=caps["queueName"], spec=spec, options=options, cap_version=cap_version,
                    ready_sha256=ready_sha256, media_confirmed=media_confirmed, timestamp=timestamp,
                    source_asset_id=source_asset_id, file_name=file_name,
                )
        except Exception:
            self._remove_file(job_id)
            raise
        return _job(job)

    def _submission_options(self, caps: dict, spec: dict, cap_version: str, media_confirmed: bool) -> dict:
        if needs_media_confirmation(spec) and not media_confirmed:
            raise PrintError(422, "MEDIA_CONFIRM_REQUIRED", "请确认已装入相纸或手动进纸纸张。")
        if combine_spec(spec)["paper"] == PHOTO_L and (spec.get("copies", 1) != 1 or spec.get("outputSides") != 1):
            raise PrintError(422, "MEDIA_CONFIRM_REQUIRED", "Photo-L 手动进纸需逐张确认。")
        options = self._print_options(caps, spec, cap_version)
        if not caps["acceptingJobs"] or caps["status"] == "offline":
            raise PrintError(503, "PRINTER_OFFLINE", "系统队列当前不接受任务，请在 Mac 上检查打印机。", True)
        return options

    def _insert_job(
        self, connection, job_id: str, owner_id: str, key: str, *, preview_id: str,
        printer_id: str, queue_name: str, spec: dict, options: dict, cap_version: str,
        ready_sha256: str, media_confirmed: bool, timestamp: str, source_asset_id: str | None, file_name: str | None,
    ) -> sqlite3.Row:
        connection.execute(
            """
            INSERT INTO print_jobs (
                id, device_id, key, payload_hash, preview_id, printer_id, queue_name,
                spec_json, options_json, cap_version, ready_sha256, media_confirmed,
                state, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Queued', ?, ?)
            """,
            (job_id, owner_id, key, _payload_hash(preview_id, media_confirmed), preview_id, printer_id, queue_name,
             json.dumps(spec, sort_keys=True), json.dumps(options, sort_keys=True),
             cap_version, ready_sha256, int(media_confirmed), timestamp, timestamp),
        )
        if source_asset_id is not None and file_name is not None:
            connection.execute("INSERT INTO print_job_sources VALUES (?, ?, ?)", (job_id, source_asset_id, file_name))
        self._add_event(connection, job_id, None, "Queued")
        return self._select(connection, job_id)

    @staticmethod
    def _batch_digest(items: list[dict]) -> str:
        payload = [(item["previewId"], item["mediaConfirmed"]) for item in items]
        return hashlib.sha256(json.dumps(payload).encode("utf-8")).hexdigest()

    def _lookup_batch(self, connection, owner_id: str, key: str, digest: str) -> list[dict] | None:
        saved = connection.execute(
            "SELECT payload_hash, job_ids_json FROM print_batches WHERE device_id=? AND key=?", (owner_id, key),
        ).fetchone()
        if saved is None:
            return None
        if saved["payload_hash"] != digest:
            raise PrintError(409, "IDEMPOTENCY_CONFLICT", "批量幂等键已用于另一组打印预览。")
        return [_job(self._get_owned(connection, owner_id, job_id)) for job_id in json.loads(saved["job_ids_json"])]

    def existing_batch(self, owner_id: str, key: str, items: list[dict]) -> list[dict] | None:
        with self._connection() as connection:
            return self._lookup_batch(connection, owner_id, _key(key), self._batch_digest(items))

    def submit_batch(self, owner_id: str, idempotency_key: str, items: list[dict], orders: list[dict]) -> list[dict]:
        key = _key(idempotency_key)
        digest = self._batch_digest(items)
        for order in orders:
            require_batch_media(order["spec"])
        printer_id = orders[0]["printer_id"]
        caps = self.capabilities(printer_id)
        staged = []
        committed = False
        try:
            for position, order in enumerate(orders):
                order = dict(order)
                ready_path = order.pop("ready_path")
                options = self._submission_options(caps, order["spec"], order["cap_version"], order["media_confirmed"])
                job_id = uuid4().hex
                staged.append((job_id, str(uuid5(UUID(key), f"print-studio-batch:{position}")), options, order))
                self._freeze(ready_path, self._path(job_id), order["ready_sha256"])
            with self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                existing = self._lookup_batch(connection, owner_id, key, digest)
                if existing is not None:
                    return existing
                job_ids, jobs = [], []
                timestamp = _now()
                for job_id, child_key, options, order in staged:
                    if connection.execute(
                        "SELECT 1 FROM print_jobs WHERE device_id=? AND key=?", (owner_id, child_key),
                    ).fetchone():
                        raise PrintError(409, "IDEMPOTENCY_CONFLICT", "批量打印中存在已使用的任务键。")
                    job_ids.append(job_id)
                    jobs.append(_job(self._insert_job(
                        connection, job_id, owner_id, child_key, queue_name=caps["queueName"],
                        options=options, timestamp=timestamp, **order,
                    )))
                connection.execute("INSERT INTO print_batches VALUES (?, ?, ?, ?)", (owner_id, key, digest, json.dumps(job_ids)))
            committed = True
            return jobs
        finally:
            if not committed:
                for job_id, *_ in staged:
                    self._remove_file(job_id)

    def history(self, owner_id: str, limit: int, cursor: str | None = None) -> dict:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        with self._connection() as connection:
            params = [owner_id, cutoff]
            where = ""
            if cursor:
                anchor = self._get_owned(connection, owner_id, cursor)
                where = " AND (job.created_at, job.id) < (?, ?)"
                params.extend((anchor["created_at"], anchor["id"]))
            rows = connection.execute(
                "SELECT job.*, source.name AS file_name FROM print_jobs AS job "
                "LEFT JOIN print_job_sources AS source ON source.job_id=job.id "
                "WHERE job.device_id=? AND job.created_at>=? "
                "AND NOT EXISTS (SELECT 1 FROM hidden_print_jobs WHERE job_id=job.id)" + where
                + " ORDER BY job.created_at DESC, job.id DESC LIMIT ?",
                (*params, limit + 1),
            ).fetchall()
        return {
            "items": [{**_job(row), "fileName": row["file_name"]} for row in rows[:limit]],
            "nextCursor": rows[limit - 1]["id"] if len(rows) > limit else None,
        }

    def reprint_source(self, owner_id: str, job_id: str) -> tuple[str, dict]:
        with self._connection() as connection:
            row = self._get_owned(connection, owner_id, job_id)
            if connection.execute("SELECT 1 FROM hidden_print_jobs WHERE job_id=?", (job_id,)).fetchone():
                raise PrintError(404, "PRINT_JOB_NOT_FOUND", "未找到历史打印任务。")
            if row["state"] not in TERMINAL_STATES:
                raise PrintError(409, "PRINT_JOB_ACTIVE", "请等待原任务结束，再重新生成预览。")
            source = connection.execute("SELECT asset_id FROM print_job_sources WHERE job_id=?", (job_id,)).fetchone()
            if source is None:
                source = connection.execute(
                    "SELECT asset_id FROM print_previews WHERE id=? AND owner_id=?", (row["preview_id"], owner_id),
                ).fetchone()
            if source is None:
                raise PrintError(410, "ASSET_EXPIRED", "原文件已不可用，请重新选择。")
            spec = json.loads(row["spec_json"])
            spec.pop("outputSides", None)
            return source["asset_id"], spec

    def cleanup_history(self) -> None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        with self._connection() as connection:
            connection.execute(
                "DELETE FROM print_job_sources WHERE job_id IN (SELECT id FROM print_jobs "
                "WHERE state IN ('Completed','Cancelled','Failed','Unknown') AND created_at<?)", (cutoff,),
            )

    def get(self, owner_id: str, job_id: str) -> dict:
        with self._connection() as connection:
            return _job(self._get_owned(connection, owner_id, job_id))

    def cancel(self, owner_id: str, job_id: str) -> dict:
        remove_file = False
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._get_owned(connection, owner_id, job_id)
            state = row["state"]
            if state == "Queued" or (state == "NeedsAttention" and row["attempt_id"] is None):
                self._record_transition(connection, row, "Cancelled")
                remove_file = True
            elif state not in TERMINAL_STATES:
                connection.execute(
                    "UPDATE print_jobs SET cancel_requested = 1, updated_at = ? WHERE id = ?",
                    (_now(), job_id),
                )
            updated = self._select(connection, job_id)
        if remove_file:
            self._remove_file(job_id)
        return _job(updated)

    def _path(self, job_id: str) -> Path:
        return self.spool_dir / f"{job_id}.pdf"

    @staticmethod
    def _freeze(source: Path, target: Path, expected_sha256: str) -> None:
        digest = hashlib.sha256()
        try:
            with source.open("rb") as original:
                descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "wb") as frozen:
                    for chunk in iter(lambda: original.read(1024 * 1024), b""):
                        digest.update(chunk)
                        frozen.write(chunk)
                    frozen.flush()
                    os.fsync(frozen.fileno())
        except FileNotFoundError as error:
            raise PrintError(410, "ASSET_EXPIRED", "预览 PDF 已不可用，请重新预览。") from error
        except OSError as error:
            raise PrintError(503, "PRINT_STORAGE_UNAVAILABLE", "无法保存待打印 PDF，请检查 Hub 磁盘。", True) from error
        if digest.hexdigest() != expected_sha256:
            raise PrintError(409, "PREVIEW_CHANGED", "预览 PDF 的校验值已变化，请重新预览。")

    def _remove_file(self, job_id: str) -> None:
        try:
            self._path(job_id).unlink(missing_ok=True)
        except OSError:
            LOG.warning("Could not clean a frozen print file")

    @staticmethod
    def _select(connection: sqlite3.Connection, job_id: str) -> sqlite3.Row:
        row = connection.execute("SELECT * FROM print_jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise PrintError(404, "PRINT_JOB_NOT_FOUND", "未找到打印任务。")
        return row

    @staticmethod
    def _get_owned(connection: sqlite3.Connection, owner_id: str, job_id: str) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM print_jobs WHERE device_id = ? AND id = ?", (owner_id, job_id),
        ).fetchone()
        if row is None:
            raise PrintError(404, "PRINT_JOB_NOT_FOUND", "未找到打印任务。")
        return row

    @staticmethod
    def _add_event(
        connection: sqlite3.Connection, job_id: str, before: str | None, after: str,
        code: str | None = None,
    ) -> None:
        connection.execute(
            "INSERT INTO job_events (job_id, from_state, to_state, code, timestamp) VALUES (?, ?, ?, ?, ?)",
            (job_id, before, after, code, _now()),
        )

    def _record_transition(
        self, connection: sqlite3.Connection, row: sqlite3.Row, state: str, *,
        code: str | None = None, spool_id: str | None = None,
        observed_at: float | None = None,
    ) -> None:
        connection.execute(
            """
            UPDATE print_jobs SET state = ?, code = ?, spool_id = COALESCE(?, spool_id),
                last_observed_at = COALESCE(?, last_observed_at), updated_at = ?, version = version + 1
            WHERE id = ?
            """,
            (state, code, spool_id, observed_at, _now(), row["id"]),
        )
        if state != row["state"] or code != row["code"]:
            self._add_event(connection, row["id"], row["state"], state, code)

    def _transition(
        self, row: sqlite3.Row, state: str, *, code: str | None = None,
        spool_id: str | None = None, observed_at: float | None = None,
    ) -> None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = self._select(connection, row["id"])
            if current["state"] != row["state"]:
                return
            self._record_transition(connection, current, state, code=code,
                                    spool_id=spool_id, observed_at=observed_at)
        if spool_id is not None or state in TERMINAL_STATES:
            self._remove_file(row["id"])

    def _claim_next(self) -> sqlite3.Row | None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT pending.* FROM print_jobs AS pending
                WHERE pending.state = 'Queued' AND NOT EXISTS (
                    SELECT 1 FROM print_jobs AS active
                    WHERE active.printer_id = pending.printer_id AND (
                        active.state IN ('Dispatching', 'Submitted', 'Printing')
                        OR (active.state = 'NeedsAttention' AND active.spool_id IS NOT NULL)
                    )
                )
                ORDER BY pending.created_at, pending.rowid LIMIT 1
                """,
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                "UPDATE print_jobs SET attempt_id = ?, attempt_started_at = ? WHERE id = ?",
                (uuid4().hex, time.time(), row["id"]),
            )
            self._record_transition(connection, row, "Dispatching")
            return self._select(connection, row["id"])

    def process_next(self) -> bool:
        row = self._claim_next()
        if row is None:
            return False
        try:
            caps = self.capabilities(row["printer_id"])
            options = self._print_options(caps, json.loads(row["spec_json"]), row["cap_version"])
            if options != json.loads(row["options_json"]):
                raise PrintError(409, "CAPABILITY_CHANGED", "队列能力已变化，请重新预览。")
            if not caps["acceptingJobs"] or caps["status"] == "offline":
                raise DeliveryUnavailable("CUPS queue stopped or does not accept jobs")
            with self._path(row["id"]).open("rb") as frozen:
                if hashlib.file_digest(frozen, "sha256").hexdigest() != row["ready_sha256"]:
                    raise PrintError(409, "PREVIEW_CHANGED", "预览 PDF 的校验值已变化，请重新预览。")
            with self._connection() as connection:
                latest = self._select(connection, row["id"])
            if latest["cancel_requested"]:
                self._transition(row, "Cancelled")
                return True
        except PrintError as error:
            self._transition(row, "Failed", code=error.code)
            return True
        except (OSError, DeliveryUnavailable):
            self._transition(row, "Failed", code="PRINT_PRECHECK_FAILED")
            return True
        title = f"PrintStudio-{row['attempt_id']}"
        try:
            spool_id = self.adapter.submit(row["queue_name"], title, self._path(row["id"]), options)
        except DeliveryUnavailable:
            self._transition(row, "Failed", code="PRINTER_OFFLINE")
        except (OutcomeUnknown, OSError):
            self._reconcile(row)
        else:
            self._transition(row, "Submitted", spool_id=spool_id, observed_at=time.time())
        return True

    def _reconcile(self, row: sqlite3.Row) -> None:
        title = f"PrintStudio-{row['attempt_id']}"
        try:
            spool_id = self.adapter.find_attempt(row["queue_name"], title, row["attempt_started_at"])
        except (OutcomeUnknown, DeliveryUnavailable, OSError, ValueError):
            spool_id = None
        if spool_id is not None:
            self._transition(row, "Submitted", spool_id=spool_id, observed_at=time.time())
        else:
            self._transition(row, "Unknown", code="PRINT_OUTCOME_UNKNOWN")

    def recover(self) -> None:
        with self._connection() as connection:
            dispatching = connection.execute(
                "SELECT * FROM print_jobs WHERE state = 'Dispatching'",
            ).fetchall()
        for row in dispatching:
            self._reconcile(row)
        for file in self.spool_dir.glob("*.pdf"):
            with self._connection() as connection:
                row = connection.execute(
                    "SELECT state FROM print_jobs WHERE id = ?", (file.stem,),
                ).fetchone()
            try:
                old_orphan = row is None and time.time() - file.stat().st_mtime > 3600
            except FileNotFoundError:
                continue
            if old_orphan or (row is not None and row["state"] != "Queued"):
                self._remove_file(file.stem)

    def refresh(self) -> None:
        with self._connection() as connection:
            jobs = connection.execute(
                """
                SELECT * FROM print_jobs
                WHERE state IN ('Submitted', 'Printing', 'NeedsAttention') AND spool_id IS NOT NULL
                """,
            ).fetchall()
        for row in jobs:
            if row["cancel_requested"] and not row["cancel_sent"]:
                self._send_cancel(row)
            try:
                observation = self.adapter.query(
                    row["queue_name"], row["spool_id"], expected_title=f"PrintStudio-{row['attempt_id']}",
                )
            except (OutcomeUnknown, DeliveryUnavailable, OSError, ValueError):
                observation = None
            if observation is None:
                if time.time() - row["last_observed_at"] >= MISSING_JOB_GRACE_SECONDS:
                    self._transition(row, "Unknown", code="PRINT_OUTCOME_UNKNOWN")
            elif observation.state in (*ACTIVE_STATES, "Completed", "Cancelled", "Failed"):
                code = None
                if observation.state == "NeedsAttention":
                    code = next(
                        (response[0] for reason, response in ATTENTION_CODES.items()
                         if any(observed.startswith(reason) for observed in observation.reasons)),
                        None,
                    )
                self._transition(row, observation.state, code=code, observed_at=time.time())

    def _send_cancel(self, row: sqlite3.Row) -> None:
        with self._connection() as connection:
            changed = connection.execute(
                "UPDATE print_jobs SET cancel_sent = 1 WHERE id = ? AND cancel_sent = 0",
                (row["id"],),
            ).rowcount
        if not changed:
            return
        try:
            self.adapter.cancel(
                row["queue_name"], row["spool_id"], expected_title=f"PrintStudio-{row['attempt_id']}",
            )
        except (OutcomeUnknown, DeliveryUnavailable, OSError, ValueError):
            return

    def run(self, stop_event: Event) -> None:
        recover_attempts = True
        while not stop_event.is_set():
            try:
                if recover_attempts:
                    self.recover()
                    recover_attempts = False
                self.refresh()
                if not stop_event.is_set():
                    self.process_next()
            except Exception:
                LOG.error("Print worker encountered an unexpected error; reconciling attempts")
                recover_attempts = True
            stop_event.wait(1)
