from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol


QUEUE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,126}")
ATTEMPT_TITLE = re.compile(r"PrintStudio-[0-9a-f]{32}")


class PrintError(Exception):
    def __init__(
        self, status: int, code: str, message: str, retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.status_code = status
        self.code = code
        self.message = message
        self.retryable = retryable


class OutcomeUnknown(Exception):
    """The spooler might have accepted this attempt."""


class DeliveryUnavailable(Exception):
    """Delivery failed before a request could reach the spooler."""


@dataclass(frozen=True)
class PrinterQueue:
    name: str
    uri: str
    system_version: str
    raw_options: dict[str, list[str]]
    accepting_jobs: bool | None
    queue_state: str
    default: bool = False
    ipp_attributes: dict[str, list[str | int | bool]] = field(default_factory=dict)
    device_attributes: dict[str, list[str]] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return f"cups-{self.name}"

    @property
    def fingerprint(self) -> str:
        descriptor = {
            "queueName": self.name,
            "queueUri": self.uri,
            "macOS": self.system_version,
            "rawOptions": self.raw_options,
            "ippCapabilities": {
                key: values for key, values in self.ipp_attributes.items()
                if key.endswith("-supported") or key.startswith("printer-firmware-")
                or key == "printer-make-and-model"
            },
        }
        payload = json.dumps(descriptor, sort_keys=True, ensure_ascii=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SpoolObservation:
    state: str
    reasons: tuple[str, ...] = ()


class PrinterAdapter(Protocol):
    name: str

    def discover(self) -> list[PrinterQueue]: ...

    def submit(
        self, queue: str, title: str, file_path: Path, options: dict[str, str],
    ) -> str: ...

    def find_attempt(self, queue: str, title: str, started_at: float) -> str | None: ...

    def query(
        self, queue: str, spool_id: str, *, expected_title: str | None = None,
    ) -> SpoolObservation | None: ...

    def cancel(self, queue: str, spool_id: str, *, expected_title: str | None = None) -> None: ...
