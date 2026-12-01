"""Device API contracts for Hub status, privacy, and revocation."""

from typing import Annotated, Literal

from pydantic import BaseModel, Field

from .schemas import Id, Input

Count = Annotated[int, Field(ge=0)]


class WorkerStatus(BaseModel):
    print: bool
    documents: bool
    maintenance: bool


class HubStatusResult(BaseModel):
    version: str
    transport: Literal["http", "https"]
    freeBytes: Count
    storageLow: bool
    workers: WorkerStatus
    printQueues: Count
    mattingAvailable: bool
    deviceScanningAvailable: bool


class PrivacySummaryResult(BaseModel):
    temporaryFiles: Count
    temporaryBytes: Count
    photoFiles: Count
    photoBytes: Count
    historyItems: Count


class PrivacyCleanupRequest(Input):
    scope: Literal["temporary", "photos", "history"]
    dryRun: bool = Field(strict=True)
    confirm: Literal["DELETE"] | None = Field(
        default=None, description="Required to apply cleanup. Omit when previewing the effect.",
    )


class PrivacyCleanupResult(BaseModel):
    files: Count
    bytes: Count
    historyItems: Count
    skipped: Count
    dryRun: bool


class RevokeCurrentDeviceResult(BaseModel):
    deviceId: Id
    revoked: Literal[True]
