from __future__ import annotations

from pathlib import Path

from .types import OutcomeUnknown, PrinterQueue, SpoolObservation


class MockPrinterAdapter:
    """Thread-compatible test adapter. It never communicates with a device."""

    name = "mock"

    def __init__(self, queue_name: str = "P0_Test") -> None:
        self.queue = PrinterQueue(
            name=queue_name,
            uri=f"ipp://test.local/printers/{queue_name}",
            system_version="test",
            raw_options={},
            accepting_jobs=True,
            queue_state="idle",
            default=True,
        )
        self.submissions: list[tuple[str, str, bytes, dict[str, str]]] = []
        self.jobs: dict[str, SpoolObservation] = {}
        self.attempts: dict[str, str] = {}
        self.lose_next_response = False
        self.lose_next_attempt = False

    def discover(self) -> list[PrinterQueue]:
        return [self.queue]

    def submit(
        self, queue: str, title: str, file_path: Path, options: dict[str, str],
    ) -> str:
        self.submissions.append((queue, title, file_path.read_bytes(), options.copy()))
        spool_id = f"{queue}-{len(self.submissions)}"
        if self.lose_next_attempt:
            self.lose_next_attempt = False
            raise OutcomeUnknown("Simulated lost acknowledgement without matching spool ID")
        self.jobs[spool_id] = SpoolObservation("Submitted")
        self.attempts[title] = spool_id
        if self.lose_next_response:
            self.lose_next_response = False
            raise OutcomeUnknown("Simulated lost acknowledgement for accepted job")
        return spool_id

    def find_attempt(self, queue: str, title: str, started_at: float) -> str | None:
        spool_id = self.attempts.get(title)
        if spool_id is not None and spool_id.startswith(f"{queue}-"):
            return spool_id
        return None

    def query(
        self, queue: str, spool_id: str, *, expected_title: str | None = None,
    ) -> SpoolObservation | None:
        if expected_title is not None and self.attempts.get(expected_title) != spool_id:
            return None
        if spool_id.startswith(f"{queue}-"):
            return self.jobs.get(spool_id)
        return None

    def cancel(self, queue: str, spool_id: str, *, expected_title: str | None = None) -> None:
        if self.query(queue, spool_id, expected_title=expected_title):
            self.jobs[spool_id] = SpoolObservation("Cancelled")


def mock_capability_profile(adapter: MockPrinterAdapter) -> dict:
    """Create a synthetic profile that can only match the mock's queue."""
    from .profile import MATCH_DEFAULTS

    queue = adapter.queue
    return {
        "model": "DCP-T735DW", "region": "CN", "adapter": "macos-airprint",
        "queueName": queue.name, "queueUri": queue.uri, "macOS": queue.system_version,
        "fingerprint": queue.fingerprint, "verifiedAt": "2026-01-01T00:00:00+00:00",
        "verifiedCombinations": [{
            "spec": MATCH_DEFAULTS.copy(),
            "options": {"media": "A4", "sides": "one-sided", "print-scaling": "none"},
            "evidence": "Synthetic mock observation",
        }],
    }
