"""Device API contracts for photo recipes and processing tasks."""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, Field, field_validator, model_validator

from ..schemas import ErrorDetail, Id, Input

PhotoOperation = Literal["render", "layout", "matting"]
PaperSize = Literal["a4", "4r-inch", "4r-metric", "5r"]
PaperOrientation = Literal["auto", "portrait", "landscape"]
PhotoFormat = Literal["jpeg", "png"]

CropOrigin = Annotated[float, Field(ge=0, lt=1, allow_inf_nan=False, strict=True)]
CropLength = Annotated[float, Field(gt=0, le=1, allow_inf_nan=False, strict=True)]
PhysicalLength = Annotated[float, Field(gt=0, le=1000, allow_inf_nan=False, strict=True)]
PixelLength = Annotated[int, Field(gt=0, le=16000, strict=True)]
EnhancementFactor = Annotated[float, Field(ge=0, le=2, allow_inf_nan=False, strict=True)]
LayoutPhotoLength = Annotated[float, Field(gt=0, le=400, allow_inf_nan=False, strict=True)]
LayoutSpacing = Annotated[float, Field(ge=0, le=297, allow_inf_nan=False, strict=True)]


class PhotoAdjustments(Input):
    brightness: EnhancementFactor = 1.0
    contrast: EnhancementFactor = 1.0
    saturation: EnhancementFactor = 1.0
    sharpness: EnhancementFactor = 1.0


class PhotoOutputSpec(Input):
    dpi: int = Field(ge=36, le=1200, strict=True)
    format: PhotoFormat
    maxKB: int | None = Field(default=None, ge=1, le=51200, strict=True)

    @model_validator(mode="after")
    def jpeg_size_target(self) -> Self:
        if self.maxKB is not None and self.format != "jpeg":
            raise ValueError("maxKB requires JPEG output")
        return self


class PhotoPhysicalOutputSpec(PhotoOutputSpec):
    unit: Literal["mm"]
    width: PhysicalLength
    height: PhysicalLength


class PhotoPixelOutputSpec(PhotoOutputSpec):
    unit: Literal["px"]
    width: PixelLength
    height: PixelLength

    @field_validator("width", "height", mode="before")
    @classmethod
    def whole_number(cls, value: object) -> object:
        if isinstance(value, float) and value.is_integer():
            return int(value)
        return value


class PhotoRecipe(Input):
    recipeVersion: Literal[1]
    cropNormalized: tuple[CropOrigin, CropOrigin, CropLength, CropLength] | None = Field(
        default=None, description="Normalized x, y, width, and height in the original photo before rotation.",
    )
    rotation: float = Field(default=0.0, ge=-360, le=360, allow_inf_nan=False, strict=True)
    flip: bool = Field(default=False, strict=True)
    resizeMode: Literal["fit", "fill", "stretch"] = "fit"
    background: str | None = Field(default=None, pattern=r"^#[0-9A-Fa-f]{6}$")
    adjustments: PhotoAdjustments | None = None
    outputSpec: Annotated[PhotoPhysicalOutputSpec | PhotoPixelOutputSpec, Field(discriminator="unit")]

    @field_validator("recipeVersion", mode="before")
    @classmethod
    def integer_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("recipeVersion requires an integer")
        return value

    @field_validator("cropNormalized")
    @classmethod
    def crop_inside_image(cls, crop: tuple[float, float, float, float] | None):
        if crop is not None:
            x, y, width, height = crop
            if x + width > 1 + 1e-9 or y + height > 1 + 1e-9:
                raise ValueError("cropNormalized extends outside the image")
        return crop


class PhotoMattingRequest(Input):
    sourceAssetId: Id


class PhotoRenderRequest(PhotoMattingRequest):
    maskAssetId: Id | None = None
    recipe: PhotoRecipe


class PhotoLayoutRequest(Input):
    assetId: Id
    paper: PaperSize
    photoWidthMm: LayoutPhotoLength
    photoHeightMm: LayoutPhotoLength
    count: int = Field(ge=1, le=99, strict=True)
    marginMm: tuple[LayoutSpacing, LayoutSpacing, LayoutSpacing, LayoutSpacing] = Field(
        default=(3.0, 3.0, 3.0, 3.0), description="Top, right, bottom, and left margins in millimeters.",
    )
    gapMm: LayoutSpacing = 2.0
    orientation: PaperOrientation = "auto"
    rotatePhotos: bool = Field(default=True, strict=True)
    cutMarks: bool = Field(default=True, strict=True)


class PhotoPreset(BaseModel):
    id: str
    version: int
    label: str
    widthMm: float
    heightMm: float
    dpi: int
    pixelWidth: int
    pixelHeight: int
    background: str | None = None
    formats: list[PhotoFormat] | None = None
    referenceOnly: bool | None = None


class PhotoPaperSize(BaseModel):
    id: PaperSize
    label: str
    widthMm: float
    heightMm: float


class PhotoPresetsResult(BaseModel):
    presets: list[PhotoPreset]
    paperSizes: list[PhotoPaperSize]
    mattingAvailable: bool


class PhotoOutputResult(BaseModel):
    assetId: Id
    mime: Literal["image/jpeg", "image/png", "application/pdf"]
    bytes: int = Field(gt=0)
    widthPx: int | None = None
    heightPx: int | None = None
    widthMm: float | None = None
    heightMm: float | None = None
    dpi: int | None = None
    pageCount: int | None = None
    placedCount: int | None = None
    paperWidthMm: float | None = None
    paperHeightMm: float | None = None
    effectiveDpi: float | None = None
    capacity: int | None = None
    orientation: Literal["portrait", "landscape"] | None = None
    rotatedPhotos: bool | None = None
    columns: int | None = None
    rows: int | None = None
    cutMarks: bool | None = None
    warnings: list[str]


class PhotoTaskResult(BaseModel):
    taskId: Id
    state: Literal["Queued", "Running", "Succeeded", "Failed", "Cancelled"]
    operation: PhotoOperation
    cancelRequested: bool
    result: PhotoOutputResult | None = None
    error: ErrorDetail | None = None
