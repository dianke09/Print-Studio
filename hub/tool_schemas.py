"""Device API contracts for scan, PDF, and file management workflows."""

from typing import Annotated, Literal

from pydantic import BaseModel, Field

from .schemas import ErrorDetail, Id, Input, PreviewResult, PrintJobResult, PrintSpec, SubmitRequest

PointCoordinate = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False, strict=True)]
Point = tuple[PointCoordinate, PointCoordinate]
ScanCorners = tuple[Point, Point, Point, Point]
QuarterTurn = Literal[0, 90, 180, 270]
ToolPaper = Literal["auto", "a4", "letter"]
PageRange = Annotated[str, Field(min_length=1, max_length=2048)]
Margin = Annotated[float, Field(ge=0, le=50, allow_inf_nan=False, strict=True)]


class ScanEdgesRequest(Input):
    assetId: Id


class ScanEdgesResult(BaseModel):
    corners: ScanCorners
    detected: bool
    warnings: list[str]


class ScanPage(Input):
    assetId: Id
    corners: ScanCorners | None = Field(
        default=None, description="Normalized points ordered top-left, top-right, bottom-right, bottom-left.",
    )
    rotation: QuarterTurn = 0
    filter: Literal["color", "gray", "bw", "shadow"] = "color"


class ScanPhotosRequest(Input):
    pages: list[ScanPage] = Field(min_length=1, max_length=20)
    paper: ToolPaper = "auto"
    dpi: Literal[150, 200, 300] = 200


class PdfPageOrder(Input):
    page: int = Field(ge=1, strict=True)
    rotation: QuarterTurn = 0


class PdfOperationRequest(Input):
    action: Literal["merge", "extract", "split", "organize", "images-to-pdf", "pdf-to-image", "compress"]
    assetIds: list[Id] = Field(min_length=1, max_length=20)
    pages: PageRange | None = None
    groups: list[PageRange] | None = Field(default=None, min_length=1, max_length=20)
    pageOrder: list[PdfPageOrder] | None = Field(default=None, min_length=1, max_length=300)
    paper: ToolPaper | None = None
    resizeMode: Literal["fit", "fill"] | None = None
    marginMm: Margin | tuple[Margin, Margin, Margin, Margin] | None = None
    dpi: int | None = Field(default=None, ge=36, le=600, strict=True)
    quality: int | None = Field(default=None, ge=1, le=95, strict=True)
    format: Literal["png", "jpeg"] | None = None


class ToolAssetResult(BaseModel):
    assetId: Id
    mime: Literal["application/pdf", "image/png", "image/jpeg"]
    pageCount: int
    bytes: int = Field(gt=0)
    widthPx: int | None = None
    heightPx: int | None = None


class ToolOutputResult(BaseModel):
    assetId: Id
    mime: Literal["application/pdf", "image/png", "image/jpeg"]
    pageCount: int
    warnings: list[str]
    assets: list[ToolAssetResult]


class ToolTaskResult(BaseModel):
    taskId: Id
    state: Literal["Queued", "Running", "Succeeded", "Failed", "Cancelled"]
    operation: Literal["scan", "pdf"]
    cancelRequested: bool
    result: ToolOutputResult | None = None
    error: ErrorDetail | None = None


class LibraryMetadataRequest(Input):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    category: str | None = Field(default=None, max_length=40)


class FavoriteRequest(LibraryMetadataRequest):
    assetId: Id
    favorite: bool = Field(strict=True)


class LibraryItem(BaseModel):
    assetId: Id
    name: str
    mime: str
    pageCount: int
    bytes: int = Field(gt=0)
    sensitive: bool
    favorite: bool
    category: str | None
    expiresAt: str | None
    kind: Literal["original", "work"]


class LibraryResult(BaseModel):
    items: list[LibraryItem]
    nextCursor: str | None = None


class DeletedAssetResult(BaseModel):
    assetId: Id
    deleted: Literal[True]


class PrintHistoryItem(PrintJobResult):
    fileName: str | None = None


class PrintHistoryResult(BaseModel):
    items: list[PrintHistoryItem]
    nextCursor: str | None = None


class ReprintResult(PreviewResult):
    printerId: str
    mediaConfirmationRequired: bool


class BatchPreviewRequest(Input):
    assetIds: list[Id] = Field(min_length=2, max_length=10)
    spec: PrintSpec
    capVersion: str | None = Field(default=None, min_length=1, max_length=128)


class BatchPreviewItem(ReprintResult):
    printerId: str | None
    assetId: Id
    name: str


class BatchPreviewResult(BaseModel):
    previews: list[BatchPreviewItem]


class BatchSubmitRequest(Input):
    items: list[SubmitRequest] = Field(min_length=2, max_length=10)


class BatchSubmitResult(BaseModel):
    jobs: list[PrintJobResult]
