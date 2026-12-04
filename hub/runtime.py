"""Shared local runtime for the separate device and administration listeners."""

from collections import deque
import fcntl
import logging
from pathlib import Path
import platform
import shutil
from threading import Event, Lock, Thread
import time

from .asset_tasks import CONVERTIBLE_MIMES, AssetTaskService
from .documents.conversion import conversion_available
from .documents_bridge import DocumentWorker
from .errors import HubError
from .library import LibraryService
from .photo.service import PhotoService
from .photo.matting import matting_available
from .print_workflow import preview_batch, reprint, submit_batch, submit_print
from .printing import PrintService
from .privacy import PrivacyService
from .settings import Settings
from .store import Store
from .tools import ToolService

logger = logging.getLogger(__name__)


class AttemptLimiter:
    def __init__(self):
        self.lock = Lock()
        self.events: dict[str, deque[float]] = {}

    def check(self, peer: str, action: str, limit: int) -> None:
        now = time.monotonic()
        with self.lock:
            for key, queue in list(self.events.items()):
                while queue and queue[0] <= now - 60:
                    queue.popleft()
                if not queue:
                    self.events.pop(key)
            shared = self.events.setdefault(f"{action}:all", deque())
            source = self.events.setdefault(f"{action}:{peer}", deque())
            if len(source) >= limit or len(shared) >= 5 * limit:
                raise HubError(429, "PAIR_RATE_LIMIT", "配对尝试过多，请一分钟后重试", retryable=True)
            source.append(now)
            shared.append(now)


class Runtime:
    def __init__(self, settings: Settings, print_adapter=None):
        self.settings = settings
        self.store = Store(settings.data_dir)
        self.documents = DocumentWorker(self.store.temporary)
        self.conversions = AssetTaskService(self.store, self.documents, settings, self.check_disk)
        self.photos = PhotoService(self.conversions)
        self.tools = ToolService(self.conversions)
        self.library = LibraryService(self.store)
        self.privacy = PrivacyService(self.store)
        self.print_adapter = print_adapter
        self.limiter = AttemptLimiter()
        self.stop = Event()
        self.threads: list[Thread] = []
        self.instance_lock = None
        self.hub_id = ""

    def start(self) -> None:
        self.store.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.instance_lock = (self.store.directory / "hub.lock").open("a")
        locked = False
        try:
            fcntl.flock(self.instance_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
            self.store.initialize(cleanup=not self.maintenance_mode())
            self.conversions.recover()
            self.hub_id = self.store.hub_id
            profile = self.settings.profile or self.store.directory / "capability-profile.json"
            self.printing = PrintService(self.store.database, profile, adapter=self.print_adapter)
            self.stop.clear()
            self.threads = [
                Thread(target=self._run_when_ready, args=(self.printing.run, self.stop),
                       name="print-dispatch", daemon=True),
                Thread(target=self._run_when_ready, args=(self._maintenance,), name="asset-cleanup", daemon=True),
                Thread(target=self._run_when_ready, args=(self.conversions.run, self.stop),
                       name="document-conversion", daemon=True),
            ]
            for thread in self.threads:
                thread.start()
        except BaseException:
            if locked:
                self.shutdown()
            else:
                self.instance_lock.close()
                self.instance_lock = None
            raise

    def shutdown(self) -> None:
        self.stop.set()
        deadline = time.monotonic() + 25
        for thread in self.threads:
            if thread.ident is not None:
                thread.join(timeout=max(0, deadline - time.monotonic()))
        if any(thread.is_alive() for thread in self.threads):
            logger.warning("Hub process is exiting while a worker is still stopping")
            return
        self.threads = []
        if self.instance_lock:
            self.instance_lock.close()
            self.instance_lock = None

    def _maintenance(self) -> None:
        while not self.stop.wait(60):
            try:
                self.store.cleanup()
                self.printing.cleanup_history()
            except Exception:
                logger.exception("Storage maintenance failed")

    def maintenance_mode(self) -> bool:
        return (self.store.directory / "upgrade.pending").exists()

    def _run_when_ready(self, target, *args) -> None:
        while self.maintenance_mode():
            if self.stop.wait(0.1):
                return
        if not self.stop.is_set():
            target(*args)

    def check_disk(self) -> None:
        if shutil.disk_usage(self.store.directory).free < self.settings.min_free_bytes:
            raise HubError(503, "DISK_SPACE_LOW", "Hub 剩余空间不足，请在 Mac 上清理磁盘", retryable=True)

    preview_batch = preview_batch
    reprint = reprint
    submit_batch = submit_batch
    submit_print = submit_print

    def status(self) -> dict:
        from . import __version__

        free_bytes = shutil.disk_usage(self.store.directory).free
        alive = {thread.name for thread in self.threads if thread.is_alive()}
        return {
            "version": __version__,
            "transport": self.settings.transport,
            "freeBytes": free_bytes,
            "storageLow": free_bytes < self.settings.min_free_bytes,
            "workers": {
                "print": "print-dispatch" in alive,
                "documents": "document-conversion" in alive,
                "maintenance": "asset-cleanup" in alive,
            },
            "printQueues": len(self.printing.list_printers()),
            "mattingAvailable": matting_available(),
            "deviceScanningAvailable": False,
        }

    def diagnostics(self) -> dict:
        inventory = self.printing.printer_inventory()
        return {
            "hubId": self.hub_id,
            "platform": platform.system(),
            "architecture": platform.machine(),
            "osVersion": platform.mac_ver()[0] or platform.release(),
            "baseUrl": self.settings.base_url,
            "lanCidr": self.settings.lan_cidr,
            "transport": self.settings.transport,
            "freeBytes": shutil.disk_usage(self.store.directory).free,
            "printWorker": self.threads[0].is_alive(),
            "maintenanceMode": self.maintenance_mode(),
            "printers": inventory["printers"],
            "printerDiscovery": inventory["discovery"],
            "libreOfficePresent": bool(shutil.which("soffice") or Path(
                "/Applications/LibreOffice.app/Contents/MacOS/soffice",
            ).is_file()),
            "conversionMimeTypes": sorted(mime for mime in CONVERTIBLE_MIMES if conversion_available(mime)),
            "model": "AVAILABLE" if matting_available() else "NOT_CONFIGURED",
            "scanner": "P0_S_NOT_VERIFIED",
        }
