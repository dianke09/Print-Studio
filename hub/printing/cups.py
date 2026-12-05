from __future__ import annotations

import getpass
import http.client
import os
import platform
import re
import subprocess
import time
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlsplit

from . import ipp
from .types import (
    ATTEMPT_TITLE,
    QUEUE_NAME,
    DeliveryUnavailable,
    OutcomeUnknown,
    PrinterQueue,
    SpoolObservation,
)


SYSTEM_CUPS_PATHS = {
    "lp": "/usr/bin/lp",
    "lpstat": "/usr/bin/lpstat",
    "lpoptions": "/usr/bin/lpoptions",
    "cancel": "/usr/bin/cancel",
}
OPTION_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
OPTION_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@+/,-]{0,127}")
BLOCKED_PROBE_OPTIONS = {"number-up", "page-ranges", "copies", "job-name", "outputorder"}
STATE_MAP = {
    3: "Submitted",
    4: "NeedsAttention",
    5: "Submitted",
    6: "NeedsAttention",
    7: "Cancelled",
    8: "Failed",
    9: "Completed",
}
NEEDS_ATTENTION_REASONS = (
    "media-empty", "media-jam", "media-needed", "offline", "unable-to-connect", "door-open",
)
DiscoveryState = Literal["ready", "empty", "unavailable", "error"]
DISCOVERY_BUDGET = 4.0


def _first_attribute(attributes: ipp.Decoded, key: str) -> str | int | bool | None:
    values = attributes.get(key)
    return values[0] if values else None


def validate_option(key: str, value: str) -> None:
    if not OPTION_KEY.fullmatch(key) or not OPTION_VALUE.fullmatch(value):
        raise ValueError("Unsupported CUPS option syntax")
    if key.casefold() in BLOCKED_PROBE_OPTIONS:
        raise ValueError("This CUPS option is controlled by Print Studio")


def validate_queue(name: str) -> None:
    if not QUEUE_NAME.fullmatch(name):
        raise ValueError("Invalid CUPS queue name")


def spool_job_number(queue: str, spool_id: str) -> int:
    validate_queue(queue)
    match = re.fullmatch(re.escape(queue) + r"-([1-9][0-9]{0,9})", spool_id)
    if not match:
        raise ValueError("Invalid CUPS job ID for this queue")
    job_id = int(match.group(1))
    if job_id > 2_147_483_647:
        raise ValueError("Invalid CUPS job ID for this queue")
    return job_id


class CUPSAdapter:
    name = "macos-airprint"

    @property
    def available(self) -> bool:
        return platform.system() == "Darwin"

    def _run(
        self, command: str, args: list[str], *, timeout: float = 5,
    ) -> subprocess.CompletedProcess[str]:
        executable = SYSTEM_CUPS_PATHS[command]
        if not self.available or not Path(executable).is_file() or not os.access(executable, os.X_OK):
            raise DeliveryUnavailable("macOS system CUPS is unavailable")
        environment = os.environ.copy()
        for setting in ("CUPS_SERVER", "IPP_PORT", "CUPS_ENCRYPTION", "LPDEST", "PRINTER"):
            environment.pop(setting, None)
        environment["LC_ALL"] = "C"
        # Apple's CUPS can use the system language even with LC_ALL set.
        # With SOFTWARE present it takes the language from LANG.
        environment["SOFTWARE"] = "PrintStudio"
        environment["LANG"] = "en_US.UTF-8"
        return subprocess.run(
            [executable, "-h", "/var/run/cupsd", *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False,
            input="", text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=environment, check=False,
        )

    def discover(self) -> list[PrinterQueue]:
        return self.discover_status()[0]

    def discover_status(self) -> tuple[list[PrinterQueue], DiscoveryState]:
        if not self.available:
            return [], "unavailable"

        deadline = time.monotonic() + DISCOVERY_BUDGET

        def remaining() -> float:
            return min(1.2, max(0.0, deadline - time.monotonic()))

        uris = self._read_listing(["-v"], timeout=remaining())
        devices: dict[str, str] = {}
        for line in uris.stdout.splitlines() if uris is not None else ():
            match = re.fullmatch(r"device for (\S+):\s+(.+)", line.strip())
            if match and QUEUE_NAME.fullmatch(match[1]):
                devices[match[1]] = match[2]

        listings: list[ipp.Decoded] | None = None
        if not devices and (timeout := remaining()) > 0:
            try:
                listings = ipp.read_printers(getpass.getuser(), timeout=timeout)
            except (OSError, http.client.HTTPException, ValueError, KeyError):
                pass
        listed: dict[str, ipp.Decoded] = {}
        for attributes in listings or ():
            name = _first_attribute(attributes, "printer-name")
            if isinstance(name, str) and QUEUE_NAME.fullmatch(name):
                uri = _first_attribute(attributes, "device-uri")
                devices[name] = uri if isinstance(uri, str) else ""
                listed[name] = attributes

        statuses = self._read_listing(["-p", "-d"], timeout=remaining())
        queue_states: dict[str, str] = {}
        default_queue = None
        for line in statuses.stdout.splitlines() if statuses is not None else ():
            default_match = re.fullmatch(r"system default destination:\s+(\S+)", line.strip())
            status_match = re.fullmatch(r"printer (\S+)\s+(.+)", line.strip())
            if default_match:
                default_queue = default_match[1].split("/", 1)[0]
            if status_match and QUEUE_NAME.fullmatch(status_match[1]):
                name, status = status_match.groups()
                if status.startswith("disabled"):
                    queue_states[name] = "stopped"
                elif status.startswith("now printing"):
                    queue_states[name] = "processing"
                elif status.startswith("is idle"):
                    queue_states[name] = "idle"
                else:
                    queue_states[name] = "unknown"

        job_admission = self._read_listing(["-a"], timeout=remaining())
        admission: dict[str, bool] = {}
        for line in job_admission.stdout.splitlines() if job_admission is not None else ():
            match = re.match(r"(\S+) (not accepting|accepting) requests\b", line.strip())
            if match and QUEUE_NAME.fullmatch(match[1]):
                admission[match[1]] = match[2] == "accepting"

        for name in (*queue_states, *admission):
            devices.setdefault(name, "")
        if not devices:
            empty = listings == [] or (
                uris is not None and (
                    (uris.returncode == 0 and not uris.stdout.strip())
                    or re.fullmatch(r"(?:lpstat:\s*)?No destinations added\.?", uris.stderr.strip(), re.IGNORECASE)
                )
            )
            return [], "empty" if empty else "error"

        queues = []
        system_version = platform.mac_ver()[0]
        for name, uri in devices.items():
            summary = listed.get(name, {})
            attributes = {
                **{key: summary[key] for key in ("printer-info", "printer-state", "printer-is-accepting-jobs")
                   if key in summary},
                **self._read_printer(name, timeout=remaining()),
            }
            ipp_admission = _first_attribute(attributes, "printer-is-accepting-jobs")
            ipp_state = _first_attribute(attributes, "printer-state")
            queues.append(PrinterQueue(
                name=name, uri=uri, system_version=system_version,
                raw_options=self._get_options(name, timeout=remaining()),
                accepting_jobs=ipp_admission if type(ipp_admission) is bool else admission.get(name),
                queue_state={3: "idle", 4: "processing", 5: "stopped"}.get(
                    ipp_state, queue_states.get(name, "unknown"),
                ),
                default=name == default_queue, ipp_attributes=attributes,
            ))
        return queues, "ready"

    def _read_listing(self, args: list[str], *, timeout: float) -> subprocess.CompletedProcess[str] | None:
        if timeout <= 0:
            return None
        try:
            return self._run("lpstat", args, timeout=timeout)
        except (OSError, subprocess.SubprocessError, DeliveryUnavailable):
            return None

    @staticmethod
    def _read_printer(queue: str, *, timeout: float = 3) -> ipp.Decoded:
        if timeout <= 0:
            return {}
        try:
            return ipp.read_printer(queue, timeout=timeout)
        except (OSError, http.client.HTTPException, ValueError):
            return {}

    def _get_options(self, queue: str, *, timeout: float = 5) -> dict[str, list[str]]:
        if timeout <= 0:
            return {}
        try:
            result = self._run("lpoptions", ["-p", queue, "-l"], timeout=timeout)
        except (OSError, subprocess.SubprocessError, DeliveryUnavailable):
            return {}
        if result.returncode:
            return {}
        options = {}
        for line in result.stdout.splitlines():
            label, _, values = line.partition(":")
            key = label.split("/", 1)[0]
            if values and OPTION_KEY.fullmatch(key):
                options[key] = values.split()
        return options

    def submit(
        self, queue: str, title: str, file_path: Path, options: dict[str, str],
    ) -> str:
        validate_queue(queue)
        if not ATTEMPT_TITLE.fullmatch(title):
            raise ValueError("Invalid Print Studio attempt title")
        args = ["-d", queue, "-n", "1", "-t", title, "-o", "number-up=1",
                "-o", "outputorder=normal"]
        for key, value in sorted(options.items()):
            validate_option(key, value)
            args.extend(["-o", f"{key}={value}"])
        args.extend(["--", str(file_path.resolve())])
        try:
            result = self._run("lp", args, timeout=20)
        except subprocess.TimeoutExpired as error:
            raise OutcomeUnknown("Mac 打印服务在 20 秒内没有返回确认。") from error
        except OSError as error:
            raise DeliveryUnavailable("Could not start system lp") from error
        if result.returncode:
            detail = " ".join(result.stderr.split())[:300]
            raise OutcomeUnknown(f"Mac 打印服务命令退出状态 {result.returncode}。{detail}")
        # The acknowledgement is localized, but the queue name and job number
        # have the same form in every locale. Require exactly one matching ID.
        ids = re.findall(rf"(?<![\w.-]){re.escape(queue)}-\d+(?![\w.-])", result.stdout, re.ASCII)
        if len(ids) != 1:
            raise OutcomeUnknown("Mac 打印服务没有返回唯一的队列任务编号。")
        spool_id = ids[0]
        try:
            spool_job_number(queue, spool_id)
        except ValueError as error:
            raise OutcomeUnknown("Mac 打印服务返回的队列任务编号无效。") from error
        return spool_id

    def find_attempt(self, queue: str, title: str, started_at: float) -> str | None:
        validate_queue(queue)
        if not self.available or not ATTEMPT_TITLE.fullmatch(title):
            return None
        # An exact, persisted random title distinguishes a crashed attempt from all
        # prior attempts even when a spooler omits the submission timestamp.
        matching_ids: set[int] = set()
        try:
            for which in ("not-completed", "completed"):
                for job in ipp.read_jobs(queue, getpass.getuser(), which_jobs=which):
                    job_id = job.get("job-id", [None])[0]
                    if job.get("job-name") == [title] and isinstance(job_id, int):
                        if _job_matches_queue(job, queue):
                            matching_ids.add(job_id)
        except (OSError, http.client.HTTPException, ValueError):
            return None
        if len(matching_ids) == 1:
            return f"{queue}-{matching_ids.pop()}"
        return None

    def query(
        self, queue: str, spool_id: str, *, expected_title: str | None = None,
    ) -> SpoolObservation | None:
        job_id = spool_job_number(queue, spool_id)
        if not self.available:
            return None
        try:
            jobs = ipp.read_jobs(queue, getpass.getuser(), job_id=job_id)
        except (OSError, http.client.HTTPException, ValueError):
            jobs = []
        for job in jobs:
            if job.get("job-id") != [job_id] or not _job_matches_queue(job, queue):
                continue
            if expected_title is not None and job.get("job-name") != [expected_title]:
                continue
            state = STATE_MAP.get(job.get("job-state", [None])[0])
            reasons = tuple(
                reason for reason in job.get("job-state-reasons", [])
                if isinstance(reason, str) and OPTION_VALUE.fullmatch(reason)
            )
            if state == "Completed" and "job-completed-with-errors" in reasons:
                state = "Failed"
            if state in {"Submitted", "NeedsAttention"}:
                printer_reasons = self._read_printer(queue).get("printer-state-reasons", [])
                reported_reasons = [
                    reason for reason in (*reasons, *printer_reasons)
                    if isinstance(reason, str) and reason.startswith(NEEDS_ATTENTION_REASONS)
                ]
                if reported_reasons:
                    return SpoolObservation("NeedsAttention", tuple(reported_reasons))
            if state is not None:
                return SpoolObservation(state, reasons)
        if expected_title is not None:
            # lpstat exposes the ID, but cannot prove it still belongs to the
            # same attempt after a CUPS reset.
            return None
        try:
            active = self._run("lpstat", ["-W", "not-completed", "-o", queue])
        except (OSError, subprocess.SubprocessError, DeliveryUnavailable):
            return None
        if not active.returncode and any(
            line.split(maxsplit=1)[:1] == [spool_id] for line in active.stdout.splitlines()
        ):
            return SpoolObservation("Submitted")
        return None

    def cancel(self, queue: str, spool_id: str, *, expected_title: str | None = None) -> None:
        spool_job_number(queue, spool_id)
        if expected_title is not None:
            observation = self.query(queue, spool_id, expected_title=expected_title)
            if observation is None:
                raise OutcomeUnknown("CUPS could not match this cancellation to the original attempt")
            if observation.state in {"Completed", "Cancelled", "Failed"}:
                return
        try:
            result = self._run("cancel", [spool_id])
        except (OSError, subprocess.SubprocessError) as error:
            raise OutcomeUnknown("CUPS did not confirm the cancellation request") from error
        if result.returncode:
            raise OutcomeUnknown("CUPS did not accept the cancellation request")


def _job_matches_queue(job: ipp.Decoded, queue: str) -> bool:
    uris = job.get("job-printer-uri", [])
    if len(uris) != 1 or not isinstance(uris[0], str):
        return False
    return unquote(urlsplit(uris[0]).path) == f"/printers/{queue}"
