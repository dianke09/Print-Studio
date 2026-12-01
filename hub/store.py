from contextlib import contextmanager
from datetime import UTC, datetime
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import time
from uuid import uuid4

from .errors import HubError

UUID_HEX = re.compile(r"[0-9a-f]{32}")
ASSET_LIFETIME = 24 * 60 * 60
SCHEMA_VERSION = 6
CONVERSION_TEMP_PREFIX = "conversion-"


def now() -> int:
    return int(time.time())


def timestamp(value: int) -> str:
    return datetime.fromtimestamp(value, UTC).isoformat()


def asset_expiry(asset: sqlite3.Row) -> int:
    return now() + ASSET_LIFETIME if asset["retained"] else asset["expires_at"]


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def digest_file(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


class Store:
    def __init__(self, directory: Path):
        self.directory = directory
        self.database = directory / "hub.sqlite3"
        self.assets = directory / "assets"
        self.temporary = directory / "tmp"
        self.admin_token_path = directory / "admin-token"

    def initialize(self, *, cleanup: bool = True) -> None:
        for path in (self.directory, self.assets, self.temporary):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.chmod(0o700)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode = WAL")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise RuntimeError("数据库来自更高版本，请用对应版本启动")
            for next_version in range(version + 1, SCHEMA_VERSION + 1):
                migration = Path(__file__).with_name("migrations") / f"{next_version:03}.sql"
                db.executescript("BEGIN IMMEDIATE;\n" + migration.read_text() + "\nCOMMIT;")
        self.database.chmod(0o600)
        with self.write() as db:
            db.execute(
                "INSERT OR IGNORE INTO settings VALUES ('hub_id', ?)", (uuid4().hex,),
            )
        if not self.admin_token_path.exists():
            with open(self.admin_token_path, "x", opener=opener_private) as fd:
                fd.write(secrets.token_urlsafe(32) + "\n")
        self.admin_token_path.chmod(0o600)
        if cleanup:
            self.cleanup(startup=True)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.database, timeout=8, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def write(self):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.rollback()
                raise
            else:
                db.commit()

    @property
    def hub_id(self) -> str:
        with self.connection() as db:
            return db.execute("SELECT value FROM settings WHERE key='hub_id'").fetchone()[0]

    def admin_matches(self, token: str) -> bool:
        expected = self.admin_token_path.read_text().strip()
        return hmac.compare_digest(digest(token), digest(expected))

    def issue_code(self) -> tuple[str, int]:
        code = f"{secrets.randbelow(100_000_000):08d}"
        expires = now() + 120
        with self.write() as db:
            db.execute("DELETE FROM pair_codes")
            db.execute("INSERT INTO pair_codes VALUES (?, ?, NULL)", (digest(code), expires))
        return code, expires

    def pair(self, code: str, name: str, peer: str) -> dict:
        session = uuid4().hex
        poll_token = secrets.token_urlsafe(32)
        current = now()
        expires = current + 120
        with self.write() as db:
            result = db.execute(
                "UPDATE pair_codes SET used_at=? WHERE code_hash=? AND used_at IS NULL AND expires_at>?",
                (current, digest(code), current),
            )
            if result.rowcount != 1:
                raise HubError(410, "PAIR_EXPIRED", "配对码无效、已使用或已过期，请在 Mac 上重新生成")
            db.execute(
                """INSERT INTO pair_sessions (id, poll_hash, name, peer, state, expires_at)
                   VALUES (?, ?, ?, ?, 'pending', ?)""",
                (session, digest(poll_token), name, peer, expires),
            )
        return {"sessionId": session, "pollToken": poll_token, "expiresAt": timestamp(expires)}

    def pending(self) -> list[dict]:
        with self.connection() as db:
            rows = db.execute(
                "SELECT id,name,peer,expires_at FROM pair_sessions WHERE state='pending' AND expires_at>?",
                (now(),),
            ).fetchall()
        return [
            {"sessionId": row["id"], "id": row["id"], "deviceName": row["name"],
             "peer": row["peer"], "expiresAt": timestamp(row["expires_at"])}
            for row in rows
        ]

    def confirm(self, id_: str, approve: bool, *, recover_device_id: str | None = None) -> str:
        state = "approved" if approve else "rejected"
        with self.write() as db:
            if recover_device_id is not None:
                if not approve or not db.execute(
                    "SELECT 1 FROM paired_devices WHERE id=? AND revoked_at IS NOT NULL", (recover_device_id,),
                ).fetchone():
                    raise HubError(409, "RECOVERY_DEVICE_UNAVAILABLE", "请先选择一个已撤销的旧设备，再确认接回其文件")
            result = db.execute(
                """UPDATE pair_sessions SET state=?, recover_device_id=?
                   WHERE id=? AND state='pending' AND expires_at>?""",
                (state, recover_device_id, id_, now()),
            )
            if result.rowcount != 1:
                raise HubError(410, "PAIR_EXPIRED", "配对请求已处理或已过期")
        return state

    def claim(self, id_: str, poll_token: str) -> dict:
        with self.write() as db:
            row = db.execute("SELECT * FROM pair_sessions WHERE id=?", (id_,)).fetchone()
            if row is None or not hmac.compare_digest(digest(poll_token), row["poll_hash"]):
                raise HubError(404, "PAIR_NOT_FOUND", "找不到配对请求")
            if row["expires_at"] <= now() or row["state"] == "claimed":
                raise HubError(410, "PAIR_EXPIRED", "配对请求已过期或凭证已领取")
            if row["state"] != "approved":
                return {"state": row["state"]}
            token = secrets.token_urlsafe(32)
            device_id = row["recover_device_id"] or uuid4().hex
            current = now()
            if row["recover_device_id"]:
                updated = db.execute(
                    """UPDATE paired_devices SET token_hash=?, name=?, last_seen=?, revoked_at=NULL
                       WHERE id=? AND revoked_at IS NOT NULL""",
                    (digest(token), row["name"], current, device_id),
                )
                if not updated.rowcount:
                    raise HubError(409, "RECOVERY_DEVICE_UNAVAILABLE", "旧设备已经接回，请让 Mac 上的管理员重新配对")
            else:
                db.execute(
                    "INSERT INTO paired_devices VALUES (?, ?, ?, ?, ?, NULL)",
                    (device_id, digest(token), row["name"], current, current),
                )
            db.execute("UPDATE pair_sessions SET state='claimed' WHERE id=?", (id_,))
        return {"state": "approved", "token": token, "deviceId": device_id, "hubId": self.hub_id}

    def authenticate(self, token: str) -> str:
        token_hash = digest(token)
        with self.connection() as db:
            row = db.execute(
                "SELECT id,last_seen FROM paired_devices WHERE token_hash=? AND revoked_at IS NULL",
                (token_hash,),
            ).fetchone()
            if row is None:
                raise HubError(401, "DEVICE_UNAUTHORIZED", "设备授权无效，请重新配对")
            if row["last_seen"] < now() - 60:
                db.execute("UPDATE paired_devices SET last_seen=? WHERE id=?", (now(), row["id"]))
        return row["id"]

    def devices(self) -> list[dict]:
        with self.connection() as db:
            rows = db.execute("SELECT * FROM paired_devices ORDER BY created_at DESC").fetchall()
        return [{
            "deviceId": row["id"], "id": row["id"], "deviceName": row["name"],
            "lastSeen": timestamp(row["last_seen"]),
            "revokedAt": timestamp(row["revoked_at"]) if row["revoked_at"] is not None else None,
        } for row in rows]

    def revoke(self, device_id: str) -> None:
        with self.write() as db:
            result = db.execute(
                "UPDATE paired_devices SET revoked_at=COALESCE(revoked_at,?) WHERE id=?",
                (now(), device_id),
            )
            if result.rowcount != 1:
                raise HubError(404, "DEVICE_NOT_FOUND", "找不到设备")

    def path(self, asset_id: str) -> Path:
        if not UUID_HEX.fullmatch(asset_id):
            raise HubError(404, "ASSET_NOT_FOUND", "找不到文件")
        return self.assets / asset_id

    def save_asset(
        self, db, owner: str, source: Path, *, name: str, mime: str, kind: str,
        sensitive: bool, page_count: int | None, warnings: list[str],
        parent: str | None = None, expires: int | None = None, sha256: str | None = None,
        library_kind: str | None = None,
    ) -> str:
        asset_id = uuid4().hex
        sha256 = sha256 or digest_file(source)
        size = source.stat().st_size
        destination = self.path(asset_id)
        source.replace(destination)
        try:
            db.execute(
                """INSERT INTO assets
                   (id, owner_id, parent_id, sha256, name, mime, bytes, kind, sensitive,
                    page_count, warnings_json, expires_at, created_at, library_kind)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (asset_id, owner, parent, sha256, name, mime, size, kind, int(sensitive),
                 page_count, json.dumps(warnings, ensure_ascii=False), expires or now() + ASSET_LIFETIME, now(),
                 library_kind or ("internal" if kind != "original" else "work" if parent else "original")),
            )
        except BaseException:
            destination.unlink(missing_ok=True)
            raise
        return asset_id

    def asset(self, owner: str, asset_id: str) -> sqlite3.Row:
        with self.connection() as db:
            row = db.execute(
                """SELECT assets.*, EXISTS (SELECT 1 FROM library_retained_assets WHERE asset_id=assets.id) AS retained
                   FROM assets WHERE owner_id=? AND id=?""",
                (owner, asset_id),
            ).fetchone()
        if row is None:
            raise HubError(404, "ASSET_NOT_FOUND", "找不到文件")
        if asset_expiry(row) <= now() or not self.path(asset_id).is_file():
            raise HubError(410, "ASSET_EXPIRED", "文件已过期或不再可用，请重新选择")
        return row

    def pdf_id(self, owner: str, asset: sqlite3.Row) -> str:
        if asset["kind"] != "original":
            return asset["id"]
        with self.connection() as db:
            row = db.execute(
                "SELECT id FROM assets WHERE owner_id=? AND parent_id=? AND kind='canonical'",
                (owner, asset["id"]),
            ).fetchone()
        if row is None:
            raise HubError(410, "ASSET_EXPIRED", "转换件不再可用，请重新选择")
        return self.asset(owner, row["id"])["id"]

    def cleanup(self, *, startup: bool = False) -> None:
        if startup:
            for path in self.temporary.iterdir():
                if path.is_symlink() or path.is_file():
                    path.unlink(missing_ok=True)
                elif path.is_dir() and path.name.startswith(CONVERSION_TEMP_PREFIX):
                    shutil.rmtree(path)
        current = now()
        with self.write() as db:
            db.execute("DELETE FROM pair_codes WHERE expires_at<=?", (current,))
            db.execute("DELETE FROM pair_sessions WHERE expires_at<=?", (current,))
            active_prints = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='print_jobs'",
            ).fetchone()
            if active_prints:
                db.execute(
                    """DELETE FROM print_previews WHERE expires_at<=? AND NOT EXISTS (
                        SELECT 1 FROM print_jobs WHERE preview_id=print_previews.id
                        AND state NOT IN ('Completed','Cancelled','Failed','Unknown')
                    )""",
                    (current,),
                )
            else:
                db.execute("DELETE FROM print_previews WHERE expires_at<=?", (current,))
            for kind in ("ready", "canonical", "original"):
                db.execute(
                    """DELETE FROM assets WHERE kind=? AND expires_at<=?
                    AND NOT EXISTS (SELECT 1 FROM library_retained_assets WHERE asset_id=assets.id)
                    AND NOT EXISTS (SELECT 1 FROM assets AS child WHERE child.parent_id=assets.id)
                    AND NOT EXISTS (SELECT 1 FROM print_previews WHERE asset_id=assets.id OR ready_asset_id=assets.id)
                    AND NOT EXISTS (SELECT 1 FROM asset_tasks
                                    WHERE state IN ('Queued','Running') AND (
                                        source_asset_id=assets.id OR mask_asset_id=assets.id
                                        OR (assets.kind='canonical' AND source_asset_id=assets.parent_id)
                                    ))
                    AND NOT EXISTS (
                        SELECT 1 FROM asset_task_inputs JOIN asset_tasks ON asset_tasks.id=task_id
                        WHERE state IN ('Queued','Running') AND (
                            asset_id=assets.id OR (assets.kind='canonical' AND asset_id=assets.parent_id)
                        )
                    )""",
                    (kind, current),
                )
            # Runs under the same write lock as rename + insert.
            for path in self.assets.iterdir():
                if UUID_HEX.fullmatch(path.name) and path.is_file():
                    if db.execute("SELECT 1 FROM assets WHERE id=?", (path.name,)).fetchone() is None:
                        path.unlink(missing_ok=True)


def opener_private(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)
