"""Versioned, verified snapshots for the local Hub data directory."""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
from tempfile import TemporaryDirectory
import time
from urllib.parse import parse_qsl, urlsplit
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo
import zipfile
import zlib

from hub.printing.service import SCHEMA as PRINT_SCHEMA
from hub.store import SCHEMA_VERSION


class BackupError(Exception):
    """The data could not be backed up or restored safely."""


_FORMAT = "PrintStudioBackup"
_VERSION = 1
_DATABASE = "data/hub.sqlite3"
_PROFILE = "data/capability-profile.json"
_MANIFEST = "manifest.json"
_ASSET_PATH = re.compile(r"data/assets/([0-9a-f]{32})")
_SPOOL_PATH = re.compile(r"data/print-spool/([0-9a-f]{32})\.pdf")
_ASSET_ID = re.compile(r"[0-9a-f]{32}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_MAX_FILES = 20_000
_MAX_CENTRAL_DIRECTORY_BYTES = 8 * 1024 * 1024
_MAX_TOTAL_BYTES = 8 * 1024**3
_MAX_DATABASE_BYTES = 512 * 1024**2
_MAX_PAYLOAD_BYTES = 256 * 1024**2
_MAX_PROFILE_BYTES = 2 * 1024**2
_MAX_MANIFEST_BYTES = 4 * 1024**2
_TERMINAL_PRINT = ("Completed", "Cancelled", "Failed", "Unknown")
_ACTIVE_PRINT = ("Queued", "Dispatching", "Submitted", "Printing", "NeedsAttention")
_PRINT_BASE_OBJECTS = {"print_jobs", "print_jobs_state_created", "job_events"}
_MIGRATIONS = Path(__file__).resolve().parents[1] / "hub" / "migrations"
_CREDENTIAL_FIELD = re.compile(r"password|token|secret|credential|privatekey|apikey|authorization", re.I)


def _member_limit(name: str) -> int:
    if name == _DATABASE:
        return _MAX_DATABASE_BYTES
    if name == _MANIFEST:
        return _MAX_MANIFEST_BYTES
    if name == _PROFILE:
        return _MAX_PROFILE_BYTES
    if _ASSET_PATH.fullmatch(name) or _SPOOL_PATH.fullmatch(name):
        return _MAX_PAYLOAD_BYTES
    raise BackupError("备份含有路径或文件类型不受支持的条目。")


def _json_object(pairs: list[tuple]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise BackupError("备份含有重复的 JSON 字段。")
        result[key] = value
    return result


def _read_json(stream, limit: int) -> dict:
    contents = stream.read(limit + 1)
    if len(contents) > limit:
        raise BackupError("备份配置文件超过大小限制。")
    value = json.loads(contents, object_pairs_hook=_json_object)
    if not isinstance(value, dict):
        raise BackupError("备份配置应为 JSON 对象。")
    return value


def _credential_field(name: str) -> bool:
    return _CREDENTIAL_FIELD.search(re.sub(r"[^a-zA-Z]", "", name)) is not None


def _validate_profile(profile: Path) -> None:
    with _read_regular(profile) as stream:
        document = _read_json(stream, _MAX_PROFILE_BYTES)
    pending = [document]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if any(_credential_field(name) for name in value):
                raise BackupError("打印配置包含凭据字段，请移除凭据后再备份或还原。")
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str) and "://" in value:
            uri = urlsplit(value)
            if uri.username is not None or uri.password is not None or any(
                _credential_field(name) for name, _ in parse_qsl(uri.query, max_num_fields=64)
            ):
                raise BackupError("打印配置包含连接凭据，请移除凭据后再备份或还原。")


def _read_regular(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise BackupError("备份数据或归档应为普通本地文件。")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _copy_and_hash(source, target, limit: int) -> dict:
    size = 0
    digest = sha256()
    while chunk := source.read(1024 * 1024):
        size += len(chunk)
        if size > limit:
            raise BackupError("备份文件超过允许的大小。")
        digest.update(chunk)
        target.write(chunk)
    return {"bytes": size, "sha256": digest.hexdigest()}


def _schema(db: sqlite3.Connection) -> dict:
    return {
        name: (kind, table, sql.strip())
        for kind, name, table, sql in db.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE sql IS NOT NULL",
        )
    }


def _check_database(db: sqlite3.Connection) -> tuple[int, dict, dict, set]:
    db.execute("PRAGMA trusted_schema=OFF")
    version, = db.execute("PRAGMA user_version").fetchone()
    if not 1 <= version <= SCHEMA_VERSION:
        raise BackupError("SQLite 数据版本不受支持，请使用对应版本的 Print Studio。")
    with closing(sqlite3.connect(":memory:")) as expected:
        for number in range(1, version + 1):
            expected.executescript((_MIGRATIONS / f"{number:03}.sql").read_text(encoding="utf-8"))
        required = set(_schema(expected))
        expected.executescript(PRINT_SCHEMA)
        supported = _schema(expected)
    objects = _schema(db)
    if (
        not required.issubset(objects)
        or any(supported.get(name) != value for name, value in objects.items())
        or (any(name not in required for name in objects) and not _PRINT_BASE_OBJECTS.issubset(objects))
    ):
        raise BackupError("SQLite 数据结构与 Print Studio 版本不匹配。")
    if db.execute("PRAGMA integrity_check(1)").fetchall() != [("ok",)] or db.execute(
        "PRAGMA foreign_key_check",
    ).fetchone() is not None:
        raise BackupError("备份 SQLite 未通过完整性检查。")
    hub_id = db.execute("SELECT value FROM settings WHERE key='hub_id'").fetchone()
    if hub_id is None or not isinstance(hub_id[0], str) or not _ASSET_ID.fullmatch(hub_id[0]):
        raise BackupError("备份中缺少有效的 Hub 标识。")

    assets = {}
    for asset_id, size, digest in db.execute("SELECT id,bytes,sha256 FROM assets LIMIT ?", (_MAX_FILES + 1,)):
        if (
            not isinstance(asset_id, str) or not _ASSET_ID.fullmatch(asset_id)
            or not isinstance(digest, str) or not _SHA256.fullmatch(digest)
            or type(size) is not int or not 0 < size <= _MAX_PAYLOAD_BYTES
        ):
            raise BackupError("备份中有无效的文件标识、大小或校验值。")
        assets[f"data/assets/{asset_id}"] = {"bytes": size, "sha256": digest}
    if len(assets) > _MAX_FILES:
        raise BackupError("备份的文件数超过允许的上限。")

    spool = {}
    if "print_jobs" in objects:
        for job_id, digest, state in db.execute("SELECT id,ready_sha256,state FROM print_jobs"):
            if (
                not isinstance(job_id, str) or not _ASSET_ID.fullmatch(job_id)
                or not isinstance(digest, str) or not _SHA256.fullmatch(digest)
                or state not in (*_ACTIVE_PRINT, *_TERMINAL_PRINT)
            ):
                raise BackupError("备份中有无效的打印任务记录。")
            spool[f"data/print-spool/{job_id}.pdf"] = digest
    return version, assets, spool, set(objects)


def _strip_credentials(db: sqlite3.Connection) -> None:
    db.execute("PRAGMA secure_delete=ON")
    db.execute("DELETE FROM pair_codes")
    db.execute("DELETE FROM pair_sessions")
    db.execute("DELETE FROM settings WHERE key != 'hub_id'")
    # Keep device and file ownership IDs. Original token hashes have no role
    # in an archive and cannot be used to recover a device.
    db.execute("UPDATE paired_devices SET token_hash=lower(hex(randomblob(32)))")


def _snapshot(source: Path, target: Path) -> tuple[int, dict, dict]:
    if source.is_symlink() or not source.is_file():
        raise BackupError("数据目录中没有可用的 Hub 数据库。")
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as origin:
        with closing(sqlite3.connect(target)) as copy:
            page_size, = origin.execute("PRAGMA page_size").fetchone()
            page_count, = origin.execute("PRAGMA page_count").fetchone()
            if page_size * page_count > _MAX_DATABASE_BYTES:
                raise BackupError("Hub 数据库超过备份大小上限。")
            deadline = time.monotonic() + 60

            def progress(_status, _remaining, _total):
                if time.monotonic() > deadline:
                    raise BackupError("无法及时复制 SQLite，请停止其他 Hub 进程后重试。")

            origin.backup(copy, pages=256, progress=progress)
            version, assets, spool, _ = _check_database(copy)
            copy.execute("PRAGMA journal_mode=DELETE")
            with copy:
                _strip_credentials(copy)
            copy.execute("VACUUM")
    return version, assets, spool


def _check_members(inventory: dict, assets: dict, spool: dict) -> None:
    if {name: info for name, info in inventory.items() if _ASSET_PATH.fullmatch(name)} != assets:
        raise BackupError("归档文件与 SQLite 中的资产清单或校验值不一致。")
    if any(
        spool.get(name) != info["sha256"]
        for name, info in inventory.items() if _SPOOL_PATH.fullmatch(name)
    ):
        raise BackupError("打印缓存文件与打印任务的校验值不一致。")


def _existing_spool(data: Path, spool: dict) -> dict:
    directory = data / "print-spool"
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise BackupError("打印缓存目录无法安全读取。")
    if not directory.exists():
        return {}
    files = {}
    for path in directory.iterdir():
        name = f"data/print-spool/{path.name}"
        if name in spool:
            files[name] = path
    return files


def _write_private(path: Path, *, allow_empty: bool = False):
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    if not allow_empty:
        flags |= os.O_EXCL
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size or info.st_nlink != 1:
            raise BackupError("备份目标必须是私有的空文件。")
        os.fchmod(fd, 0o600)
        return os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        raise


def _zip_entry(name: str) -> ZipInfo:
    info = ZipInfo(name)
    info.create_system = 3
    info.external_attr = (stat.S_IFREG | 0o600) << 16
    info.compress_type = ZIP_DEFLATED
    return info


def write_backup(data: Path, destination: Path) -> dict:
    """Write a verified archive while the caller holds the stopped-data lock."""
    if data.is_symlink() or not data.is_dir():
        raise BackupError("没有可备份的 Hub 数据目录。")
    data = data.resolve()
    try:
        with TemporaryDirectory(prefix=".printstudio-snapshot-", dir=destination.parent) as temporary:
            snapshot = Path(temporary) / "hub.sqlite3"
            version, assets, spool = _snapshot(data / "hub.sqlite3", snapshot)
            assets_dir = data / "assets"
            if assets_dir.is_symlink() or (assets_dir.exists() and not assets_dir.is_dir()):
                raise BackupError("资产目录无法安全读取。")
            paths = {_DATABASE: snapshot, **{name: data / name.removeprefix("data/") for name in assets}}
            paths.update(_existing_spool(data, spool))
            profile = data / "capability-profile.json"
            if profile.exists() or profile.is_symlink():
                _validate_profile(profile)
                paths[_PROFILE] = profile
            if len(paths) >= _MAX_FILES:
                raise BackupError("备份的文件数超过允许的上限。")
            inventory = {}
            total = 0
            with _write_private(destination, allow_empty=True) as output:
                try:
                    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
                        for name, path in paths.items():
                            limit = min(_member_limit(name), _MAX_TOTAL_BYTES - total)
                            with _read_regular(path) as original, archive.open(_zip_entry(name), "w") as entry:
                                info = _copy_and_hash(original, entry, limit)
                            total += info["bytes"]
                            inventory[name] = info
                        _check_members(inventory, assets, spool)
                        manifest = json.dumps({
                            "format": _FORMAT, "version": _VERSION,
                            "databaseVersion": version, "files": inventory,
                        }, separators=(",", ":")).encode()
                        if len(manifest) > _MAX_MANIFEST_BYTES:
                            raise BackupError("备份清单超过允许的大小。")
                        archive.writestr(_zip_entry(_MANIFEST), manifest)
                except BaseException:
                    output.seek(0)
                    output.truncate()
                    raise
            return {"formatVersion": _VERSION, "databaseVersion": version, "assets": len(assets)}
    except (OSError, sqlite3.Error, ValueError, RecursionError) as exc:
        raise BackupError("无法创建完整备份，请检查数据、权限及可用磁盘空间。") from exc


def _zip_members(archive: ZipFile) -> dict[str, ZipInfo]:
    members = {}
    total = 0
    for entry in archive.infolist():
        name = entry.orig_filename
        mode = stat.S_IFMT(entry.external_attr >> 16) if entry.create_system == 3 else 0
        if (
            name != entry.filename or name in members
            or entry.is_dir() or mode not in (0, stat.S_IFREG)
            or entry.flag_bits & 1 or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
            or not 0 < entry.file_size <= _member_limit(name)
        ):
            raise BackupError("归档包含不安全、重复或超出大小限制的条目。")
        members[name] = entry
        if name != _MANIFEST:
            total += entry.file_size
    if len(members) > _MAX_FILES or total > _MAX_TOTAL_BYTES or _DATABASE not in members:
        raise BackupError("归档缺少 Hub 数据库，或超出文件数及总大小限制。")
    return members


def _unpack(source: Path, directory: Path) -> tuple[dict, int | None]:
    with _read_regular(source) as source_file:
        # Bound metadata before ZipFile eagerly loads the central directory.
        # This uses the same ZIP64-aware footer parser as Python 3.12's ZipFile.
        footer = zipfile._EndRecData(source_file)
        if (
            footer is None or footer[zipfile._ECD_SIZE] > _MAX_CENTRAL_DIRECTORY_BYTES
            or footer[zipfile._ECD_ENTRIES_TOTAL] > _MAX_FILES
            or os.fstat(source_file.fileno()).st_size > _MAX_TOTAL_BYTES + 64 * 1024**2
        ):
            raise BackupError("归档的 ZIP 元数据无效或超出大小限制。")
        source_file.seek(0)
        with ZipFile(source_file) as archive:
            members = _zip_members(archive)
            manifest = members.pop(_MANIFEST, None)
            inventory = {}
            version = None
            if manifest is not None:
                with archive.open(manifest) as entry:
                    description = _read_json(entry, _MAX_MANIFEST_BYTES)
                version = description.get("databaseVersion")
                inventory = description.get("files")
                if (
                    description.get("format") != _FORMAT
                    or type(description.get("version")) is not int or description["version"] != _VERSION
                    or type(version) is not int or not 1 <= version <= SCHEMA_VERSION
                    or not isinstance(inventory, dict) or set(inventory) != set(members)
                ):
                    raise BackupError("备份清单和归档内容或版本不一致。")
                for name, info in inventory.items():
                    if (
                        not isinstance(info, dict) or set(info) != {"bytes", "sha256"}
                        or type(info["bytes"]) is not int or info["bytes"] != members[name].file_size
                        or not isinstance(info["sha256"], str) or not _SHA256.fullmatch(info["sha256"])
                    ):
                        raise BackupError("备份清单包含无效的文件大小或校验值。")
            result = {}
            for name, metadata in members.items():
                path = directory / name.removeprefix("data/")
                path.parent.mkdir(mode=0o700, exist_ok=True)
                with archive.open(metadata) as entry, _write_private(path) as target:
                    actual = _copy_and_hash(entry, target, metadata.file_size)
                if actual["bytes"] != metadata.file_size or (manifest is not None and actual != inventory[name]):
                    raise BackupError("归档文件未通过大小或 SHA-256 校验。")
                result[name] = actual
            return result, version


def _terminate_queue(db: sqlite3.Connection, objects: set) -> dict[str, int]:
    current = datetime.now(UTC)
    revoked = db.execute(
        "UPDATE paired_devices SET revoked_at=? WHERE revoked_at IS NULL", (int(current.timestamp()),),
    ).rowcount
    result = {
        "revokedDevices": revoked, "cancelledPrintJobs": 0, "unknownPrintJobs": 0, "cancelledAssetTasks": 0,
    }
    if "print_jobs" in objects:
        rows = db.execute(
            "SELECT id,state,attempt_id,attempt_started_at,spool_id FROM print_jobs "
            "WHERE state NOT IN ('Completed','Cancelled','Failed','Unknown')",
        ).fetchall()
        for job_id, old_state, attempt, started, spool in rows:
            safe = old_state in ("Queued", "NeedsAttention") and attempt is None and started is None and spool is None
            state, code = ("Cancelled", "PRINT_CANCELLED_ON_RESTORE") if safe else ("Unknown", "PRINT_OUTCOME_UNKNOWN")
            timestamp = current.isoformat()
            db.execute(
                "UPDATE print_jobs SET state=?,code=?,cancel_requested=0,cancel_sent=0,"
                "updated_at=?,version=version+1 WHERE id=?", (state, code, timestamp, job_id),
            )
            db.execute(
                "INSERT INTO job_events(job_id,from_state,to_state,code,timestamp) VALUES (?,?,?,?,?)",
                (job_id, old_state, state, code, timestamp),
            )
            result["cancelledPrintJobs" if safe else "unknownPrintJobs"] += 1
    if "asset_tasks" in objects:
        result["cancelledAssetTasks"] = db.execute(
            "UPDATE asset_tasks SET state='Cancelled',cancel_requested=1,"
            "result_asset_id=NULL,result_json=NULL,error_json=NULL WHERE state IN ('Queued','Running')",
        ).rowcount
    elif "conversion_tasks" in objects:
        result["cancelledAssetTasks"] = db.execute(
            "UPDATE conversion_tasks SET state='Cancelled',cancel_requested=1,"
            "pdf_asset_id=NULL,error_json=NULL WHERE state IN ('Queued','Running')",
        ).rowcount
    return result


@contextmanager
def _verified_directory(source: Path, destination: Path):
    with TemporaryDirectory(prefix=".restore-content-", dir=destination) as temporary:
        directory = Path(temporary)
        inventory, declared = _unpack(source, directory)
        database = directory / "hub.sqlite3"
        with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as db:
            # Open without any journal sidecars supplied by the archive.
            db.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)
            deadline = time.monotonic() + 60
            version, assets, spool, objects = _check_database(db)
            if declared is not None and declared != version:
                raise BackupError("清单记录的数据库版本与实际 SQLite 文件不符。")
            _check_members(inventory, assets, spool)
            if _PROFILE in inventory:
                _validate_profile(directory / "capability-profile.json")
            metadata = {"formatVersion": 0 if declared is None else _VERSION, "databaseVersion": version,
                        "assets": len(assets)}
            yield directory, db, objects, metadata


def validate_backup(archive: Path) -> dict:
    """Verify all archive content without leaving a restored data directory."""
    try:
        with TemporaryDirectory(prefix=".printstudio-verify-") as temporary:
            with _verified_directory(archive, Path(temporary)) as (_, _, _, metadata):
                return metadata
    except (OSError, sqlite3.Error, BadZipFile, EOFError, ValueError, RecursionError, zlib.error) as exc:
        raise BackupError("归档无法读取，或未通过 ZIP、SQLite 和文件完整性检查。") from exc


def stage_restore(archive: Path, destination: Path) -> dict:
    """Fully verify the archive and neutralize deferred work in a private stage."""
    if (
        destination.is_symlink() or not destination.is_dir()
        or stat.S_IMODE(destination.stat().st_mode) & 0o077 or any(destination.iterdir())
    ):
        raise BackupError("恢复需要空的私有暂存目录。")
    destination = destination.resolve()
    moved = []
    completed = False
    try:
        with _verified_directory(archive, destination) as (directory, db, objects, metadata):
            db.execute("PRAGMA journal_mode=DELETE")
            with db:
                _strip_credentials(db)
                metadata.update(_terminate_queue(db, objects))
            db.execute("VACUUM")
            spool = directory / "print-spool"
            if spool.exists():
                shutil.rmtree(spool)
            for name in ("assets", "print-spool"):
                (directory / name).mkdir(mode=0o700, exist_ok=True)
            _write_private(directory / "hub.lock").close()
            # SQLite is in DELETE mode, so only the verified database and
            # explicitly allowed files move into the final staging directory.
            for child in directory.iterdir():
                target = destination / child.name
                child.rename(target)
                moved.append(target)
            completed = True
            return metadata
    except (OSError, sqlite3.Error, BadZipFile, EOFError, ValueError, RecursionError, zlib.error) as exc:
        raise BackupError("归档无法读取，或未通过 ZIP、SQLite 和文件完整性检查。") from exc
    finally:
        if not completed:
            for path in moved:
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
