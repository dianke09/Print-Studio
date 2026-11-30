"""Bounded subprocess calls for untrusted PDF and image input."""

import json
import os
from pathlib import Path
import subprocess
import sys
from threading import BoundedSemaphore
from uuid import uuid4

from .errors import HubError


class DocumentWorker:
    def __init__(self, directory: Path):
        self.directory = directory
        self.slot = BoundedSemaphore(1)

    def call(self, action: str, source: Path, destination: Path | None = None, **options) -> dict:
        data = {"action": action, "source": str(source.resolve()), **options}
        if destination:
            data["destination"] = str(destination.resolve())
        if not self.slot.acquire(blocking=False):
            raise HubError(503, "DOCUMENT_BUSY", "Hub 正在处理另一文件，请稍后重试", retryable=True)
        try:
            worker = subprocess.run(
                [sys.executable, "-m", "hub.documents.worker"],
                input=json.dumps(data).encode(),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=120,
                check=False,
                env={**os.environ, "TMPDIR": str(self.directory.resolve())},
            )
        except subprocess.TimeoutExpired as exc:
            raise HubError(503, "CONVERT_TIMEOUT", "文件处理超时，可稍后重试", retryable=True) from exc
        finally:
            self.slot.release()
        try:
            response = json.loads(worker.stdout)
            if "error" in response:
                error = response["error"]
                code = error["code"]
                status = {
                    "PAGE_OUT_OF_RANGE": 404, "PAGE_NOT_FOUND": 404,
                    "PDF_PAGE_LIMIT": 413, "IMAGE_PIXEL_LIMIT": 413,
                }.get(code, 422)
                raise HubError(status, code, error["message"])
            if worker.returncode == 0 and isinstance(response["data"], dict):
                return response["data"]
        except (ValueError, KeyError, TypeError):
            pass
        raise HubError(503, "WORKER_FAILED", "文件处理程序异常结束，请检查 Hub 诊断", retryable=True)

    def temporary(self) -> Path:
        return self.directory / uuid4().hex
