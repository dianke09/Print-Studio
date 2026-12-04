from typing import Annotated, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Id = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class PairRequest(Input):
    code: str = Field(pattern=r"^\d{8}$")
    deviceName: str = Field(min_length=1, max_length=60)


class ClaimRequest(Input):
    pollToken: str = Field(min_length=32, max_length=128)


class ConfirmRequest(Input):
    approve: bool
    recoverDeviceId: Id | None = None


class PrintSpec(Input):
    printerId: str | None = Field(None, min_length=1, max_length=160)
    paper: str = Field("A4", min_length=1, max_length=64)
    mediaType: str = Field("plain", min_length=1, max_length=64)
    tray: str = Field("auto", min_length=1, max_length=64)
    colorMode: Literal["auto", "mono", "color"] = "auto"
    duplex: Literal["simplex", "long", "short"] = "simplex"
    copies: int = Field(1, ge=1, le=99, strict=True)
    collate: bool = True
    pageRange: str = Field("all", min_length=1, max_length=2048)
    pageOrder: Literal["asc", "desc"] = "asc"
    nUp: Literal[1, 2, 4] = 1
    orientation: Literal["auto", "portrait", "landscape"] = "auto"
    scale: Literal["fit", "actual", "custom"] = "fit"
    scalePercent: float = Field(100, gt=0, le=400, allow_inf_nan=False)
    quality: Literal["draft", "normal", "high"] = "normal"
    borderless: bool = False
    marginMm: tuple[
        Annotated[float, Field(ge=0, le=100, allow_inf_nan=False)],
        Annotated[float, Field(ge=0, le=100, allow_inf_nan=False)],
        Annotated[float, Field(ge=0, le=100, allow_inf_nan=False)],
        Annotated[float, Field(ge=0, le=100, allow_inf_nan=False)],
    ] = (5, 5, 5, 5)


class PreviewRequest(Input):
    assetId: Id
    capVersion: str | None = Field(None, min_length=1, max_length=128)
    spec: PrintSpec


class ConversionRequest(Input):
    assetId: Id


class SubmitRequest(Input):
    previewId: Id
    mediaConfirmed: bool = False


Data = TypeVar("Data")


class Result(BaseModel, Generic[Data]):
    requestId: Id
    data: Data


class ErrorDetail(BaseModel):
    code: str
    message: str
    retryable: bool
    details: dict


class ErrorResult(BaseModel):
    requestId: Id
    error: ErrorDetail


class HealthResult(BaseModel):
    hubId: Id
    version: str
    transport: Literal["http", "https"]


class PrinterDiscovery(BaseModel):
    state: Literal["ready", "empty", "unavailable", "error"]
    code: Literal["CUPS_NO_QUEUES", "CUPS_NOT_MACOS", "CUPS_QUERY_FAILED"] | None


class PrinterInventoryResult(BaseModel):
    printers: list[dict]
    discovery: PrinterDiscovery


class PairResult(BaseModel):
    sessionId: Id
    pollToken: str
    expiresAt: str


class ClaimResult(BaseModel):
    state: Literal["pending", "approved", "rejected"]
    token: str | None = None
    deviceId: Id | None = None
    hubId: Id | None = None


class AssetResult(BaseModel):
    assetId: Id
    name: str
    sha256: str
    size: int
    mime: str
    pageCount: int = Field(description="Zero for an original source document that requires conversion.")
    warnings: list[str]


class ConversionTaskResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    taskId: Id
    state: Literal["Queued", "Running", "Succeeded", "Failed", "Cancelled"]
    cancelRequested: bool
    pdfAssetId: Id | None = None
    pageCount: int | None = None
    warnings: list[str] | None = None
    error: ErrorDetail | None = None


class PreviewResult(BaseModel):
    previewId: Id
    readyAssetId: Id
    readySha256: str
    capVersion: str
    expiresAt: str
    contentPages: int
    selectedPages: list[int]
    outputSides: int
    readyPageCount: int
    blankSides: int
    sheetsPerCopy: int
    totalSheets: int
    submissionCopies: Literal[1]
    warnings: list[str]


class PrintJobResult(BaseModel):
    id: Id
    jobId: Id
    previewId: Id
    printerId: str
    capVersion: str
    state: Literal["Queued", "Dispatching", "Submitted", "Printing",
                   "NeedsAttention", "Completed", "Cancelled", "Failed", "Unknown"]
    spoolId: str | None
    code: str | None
    message: str
    cancelRequested: bool
    createdAt: str
    updatedAt: str
