"""Bounded subprocess calls for untrusted document input."""

from collections.abc import Callable
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore
import time
from uuid import uuid4

from .errors import HubError
from .store import CONVERSION_TEMP_PREFIX


class DocumentWorker:
    def __init__(self, directory: Path):
        self.directory = directory
        self.slot = BoundedSemaphore(1)

    def call(
        self, action: str, source: Path, destination: Path | None = None, *,
        cancelled: Callable[[], bool] | None = None, **options,
    ) -> dict:
        data = {"action": action, "source": str(source.resolve()), **options}
        if destination:
            data["destination"] = str(destination.resolve())
        command = [sys.executable, "-m", "hub.documents.worker"]
        environment = {**os.environ, "TMPDIR": str(self.directory.resolve())}
        payload = json.dumps(data).encode()
        if cancelled is None:
            if not self.slot.acquire(blocking=False):
                raise HubError(503, "DOCUMENT_BUSY", "Hub 正在处理另一文件，请稍后重试", retryable=True)
        else:
            while not self.slot.acquire(timeout=0.25):
                self._check_cancelled(cancelled)
        try:
            if cancelled is None:
                worker = subprocess.run(
                    command, input=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    timeout=120, check=False, env=environment,
                )
                stdout, returncode = worker.stdout, worker.returncode
            else:
                with TemporaryDirectory(prefix=CONVERSION_TEMP_PREFIX, dir=self.directory) as work:
                    environment["TMPDIR"] = work
                    stdout, returncode = self._run_cancellable(command, payload, environment, cancelled)
        except subprocess.TimeoutExpired as exc:
            raise HubError(503, "CONVERT_TIMEOUT", "文件处理超时，可稍后重试", retryable=True) from exc
        finally:
            self.slot.release()
        try:
            response = json.loads(stdout)
            if "error" in response:
                error = response["error"]
                code = error["code"]
                status = {
                    "PAGE_OUT_OF_RANGE": 404, "PAGE_NOT_FOUND": 404,
                    "PDF_PAGE_LIMIT": 413, "IMAGE_PIXEL_LIMIT": 413,
                    "OFFICE_ARCHIVE_LIMIT": 413, "TEXT_FILE_LIMIT": 413, "CONVERTER_UNAVAILABLE": 503,
                    "MATTING_UNAVAILABLE": 503,
                }.get(code, 422)
                raise HubError(status, code, error["message"])
            if returncode == 0 and isinstance(response["data"], dict):
                return response["data"]
        except (ValueError, KeyError, TypeError):
            pass
        raise HubError(503, "WORKER_FAILED", "文件处理程序异常结束，请检查 Hub 诊断", retryable=True)

    @staticmethod
    def _check_cancelled(cancelled: Callable[[], bool]) -> None:
        if cancelled():
            raise HubError(409, "CONVERSION_CANCELLED", "已停止文件转换")

    def _run_cancellable(self, command, payload, environment, cancelled) -> tuple[bytes, int]:
        self._check_cancelled(cancelled)
        deadline = time.monotonic() + 120
        with subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=environment, start_new_session=True,
        ) as worker:
            try:
                while True:
                    self._check_cancelled(cancelled)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(command, 120)
                    try:
                        stdout, _ = worker.communicate(payload, timeout=min(remaining, 0.25))
                    except subprocess.TimeoutExpired:
                        payload = None
                    else:
                        return stdout, worker.returncode
            except BaseException:
                try:
                    os.killpg(worker.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise

    def temporary(self) -> Path:
        return self.directory / uuid4().hex
