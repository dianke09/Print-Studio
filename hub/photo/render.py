"""Non-destructive rendering from an oriented original and optional matte."""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import math
from pathlib import Path
import re

from PIL import Image, ImageChops, ImageEnhance, ImageOps

from ..documents.pdf import DocumentError, _srgb_image
from .presets import mm_to_pixels


_MAX_EDGE = 16_000
_MAX_KB = 51_200
_JPEG_QUALITY = 95
_PHOTO_FORMATS = ("JPEG", "PNG", "WEBP")
_BACKGROUND = re.compile(r"#[0-9a-fA-F]{6}\Z")
_ADJUSTMENTS = (
    ("brightness", ImageEnhance.Brightness),
    ("contrast", ImageEnhance.Contrast),
    ("saturation", ImageEnhance.Color),
    ("sharpness", ImageEnhance.Sharpness),
)
_ROTATIONS = {
    90: Image.Transpose.ROTATE_270,
    180: Image.Transpose.ROTATE_180,
    270: Image.Transpose.ROTATE_90,
}


@dataclass(frozen=True)
class Output:
    width: int
    height: int
    width_mm: float
    height_mm: float
    dpi: int
    format: str
    max_kb: int | None

    @property
    def size(self) -> tuple[int, int]:
        return self.width, self.height


def _invalid(message: str) -> DocumentError:
    return DocumentError("INVALID_PHOTO_RECIPE", message)


def _check_pixels(width: int, height: int, max_pixels: int) -> None:
    if max(width, height) > _MAX_EDGE or width * height > max_pixels:
        raise DocumentError("IMAGE_PIXEL_LIMIT", "图片边长或总像素超过限制，请减小尺寸后再试。")


def open_photo(source: Path, *, max_pixels: int = 40_000_000) -> Image.Image:
    """Return detached RGB(A) pixels in upright orientation and sRGB."""
    try:
        with Image.open(source, formats=_PHOTO_FORMATS) as image:
            _check_pixels(*image.size, max_pixels)
            if getattr(image, "n_frames", 1) != 1:
                raise DocumentError("INVALID_FILE", "请选择 JPG、PNG 或 WebP 静态图片。")
            upright = _srgb_image(ImageOps.exif_transpose(image))
            upright.load()
            upright.info.clear()
            return upright
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise DocumentError("IMAGE_PIXEL_LIMIT", "图片像素过多，请缩小尺寸后再试。") from exc
    except (OSError, SyntaxError, ValueError) as exc:
        raise DocumentError("INVALID_FILE", "图片损坏或格式不受支持，请重新选择。") from exc


def _read_mask(mask: Path, expected_size: tuple[int, int]) -> Image.Image:
    try:
        with Image.open(mask, formats=("PNG",)) as image:
            if image.size != expected_size or image.n_frames != 1 or image.mode not in {"1", "L"}:
                raise _invalid("蒙版须为与正向原图同尺寸的静态灰度 PNG。")
            return image.convert("L")
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise _invalid("无法读取蒙版，请重新生成。") from exc


def _number(value, minimum: float, maximum: float, name: str) -> float:
    if type(value) not in (int, float) or not minimum <= value <= maximum:
        raise _invalid(f"{name}超出允许范围。")
    return float(value)


def _output(spec, max_pixels: int) -> Output:
    if not isinstance(spec, dict):
        raise _invalid("请选择照片的输出尺寸。")
    dpi = _number(spec.get("dpi"), 36, 1200, "DPI")
    format_ = spec.get("format")
    if not dpi.is_integer() or format_ not in ("jpeg", "png"):
        raise _invalid("输出需指定整数 DPI 和 JPG 或 PNG 格式。")
    dpi = int(dpi)
    unit = spec.get("unit")
    if unit == "mm":
        width_mm = _number(spec.get("width"), 0, 1000, "照片宽度")
        height_mm = _number(spec.get("height"), 0, 1000, "照片高度")
        width = mm_to_pixels(width_mm, dpi)
        height = mm_to_pixels(height_mm, dpi)
    elif unit == "px":
        width_value = _number(spec.get("width"), 1, _MAX_EDGE, "照片宽度")
        height_value = _number(spec.get("height"), 1, _MAX_EDGE, "照片高度")
        if not width_value.is_integer() or not height_value.is_integer():
            raise _invalid("像素宽度和高度必须为整数。")
        width, height = int(width_value), int(height_value)
        width_mm, height_mm = width * 25.4 / dpi, height * 25.4 / dpi
    else:
        raise _invalid("尺寸单位须为毫米或像素。")
    if min(width, height) < 1:
        raise _invalid("输出尺寸小于一个像素。")
    _check_pixels(width, height, max_pixels)
    max_kb = spec.get("maxKB")
    if max_kb is not None:
        limit = _number(max_kb, 1, _MAX_KB, "文件大小上限")
        if format_ != "jpeg" or not limit.is_integer():
            raise _invalid("文件大小上限仅支持 JPG，须为整数 KB。")
        max_kb = int(limit)
    return Output(width, height, width_mm, height_mm, dpi, format_, max_kb)


def _crop(photo: Image.Image, bounds) -> Image.Image:
    if bounds is None:
        return photo
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 4:
        raise _invalid("裁剪区域须包含位置、宽度和高度。")
    x, y, width, height = (_number(value, 0, 1, "裁剪范围") for value in bounds)
    if not width or not height or x + width > 1 + 1e-9 or y + height > 1 + 1e-9:
        raise _invalid("裁剪范围须位于原图内。")
    edges = (
        math.floor(x * photo.width + 0.5),
        math.floor(y * photo.height + 0.5),
        math.floor(min(1, x + width) * photo.width + 0.5),
        math.floor(min(1, y + height) * photo.height + 0.5),
    )
    if edges[0] >= edges[2] or edges[1] >= edges[3]:
        raise _invalid("裁剪范围小于一个像素。")
    return photo.crop(edges)


def _rotate(photo: Image.Image, degrees: float, max_pixels: int) -> Image.Image:
    clockwise = degrees % 360
    if clockwise == 0:
        return photo
    if clockwise in _ROTATIONS:
        return photo.transpose(_ROTATIONS[clockwise])
    angle = math.radians(clockwise)
    x, y = abs(math.cos(angle)), abs(math.sin(angle))
    # Pillow rounds outward around the rotated center, so leave room for rounding.
    width = math.ceil(photo.width * x + photo.height * y) + 1
    height = math.ceil(photo.width * y + photo.height * x) + 1
    _check_pixels(width, height, max_pixels)
    return photo.convert("RGBA").rotate(-clockwise, Image.Resampling.BICUBIC, expand=True)


def _adjust(photo: Image.Image, parameters) -> Image.Image:
    if parameters is None:
        return photo
    if not isinstance(parameters, dict):
        raise _invalid("照片调整参数格式有误。")
    factors = [
        (_number(parameters.get(name, 1), 0, 2, name), enhance) for name, enhance in _ADJUSTMENTS
    ]
    if all(factor == 1 for factor, _ in factors):
        return photo
    alpha = photo.getchannel("A") if photo.mode == "RGBA" else None
    color = photo.convert("RGB")
    for factor, enhance in factors:
        if factor != 1:
            color = enhance(color).enhance(factor)
    if alpha is not None:
        color.putalpha(alpha)
    return color


def _size_photo(photo: Image.Image, target: tuple[int, int], mode: str) -> tuple[Image.Image, float]:
    width, height = target
    horizontal, vertical = width / photo.width, height / photo.height
    resample = Image.Resampling.LANCZOS
    if mode == "fill":
        return ImageOps.fit(photo, target, method=resample), max(horizontal, vertical)
    if mode == "stretch":
        return photo.resize(target, resample), max(horizontal, vertical)
    scale = min(horizontal, vertical)
    resized = (
        max(1, math.floor(photo.width * scale + 0.5)),
        max(1, math.floor(photo.height * scale + 0.5)),
    )
    return photo.resize(resized, resample), scale


def _compose(photo: Image.Image, output: Output, background: str | None) -> Image.Image:
    opaque = background is not None or output.format == "jpeg"
    if photo.size == output.size and photo.mode == "RGB":
        return photo
    color = background or ("#FFFFFF" if opaque else (0, 0, 0, 0))
    canvas = Image.new("RGBA", output.size, color)
    offset = (output.width - photo.width) // 2, (output.height - photo.height) // 2
    foreground = photo if photo.mode == "RGBA" else photo.convert("RGBA")
    canvas.alpha_composite(foreground, offset)
    return canvas.convert("RGB") if opaque else canvas


def _save(photo: Image.Image, destination: Path, output: Output) -> None:
    dpi = (output.dpi, output.dpi)
    if output.format == "png":
        photo.save(destination, format="PNG", dpi=dpi)
        return
    if output.max_kb is None:
        photo.save(destination, format="JPEG", dpi=dpi, quality=_JPEG_QUALITY, subsampling=0)
        return

    limit = output.max_kb * 1024
    low, high = 1, _JPEG_QUALITY
    best = None
    while low <= high:
        quality = (low + high) // 2
        with BytesIO() as encoded:
            photo.save(encoded, format="JPEG", dpi=dpi, quality=quality, subsampling=0)
            if encoded.tell() <= limit:
                best = encoded.getvalue()
                low = quality + 1
            else:
                high = quality - 1
    if best is None:
        raise DocumentError(
            "PHOTO_FILE_LIMIT_UNREACHABLE",
            "在指定像素下无法满足 JPG 大小上限，请提高上限后重试。",
        )
    destination.write_bytes(best)


def _same_file(first: Path, second: Path) -> bool:
    return first.resolve() == second.resolve() or (
        first.exists() and second.exists() and first.samefile(second)
    )


def render_photo(
    source: Path, destination: Path, recipe: dict,
    mask: Path | None = None, max_pixels: int = 40_000_000,
) -> dict:
    if _same_file(source, destination) or (mask is not None and _same_file(mask, destination)):
        raise ValueError("The photo and mask must have a distinct output path")
    if not isinstance(recipe, dict) or type(recipe.get("recipeVersion")) is not int or recipe["recipeVersion"] != 1:
        raise _invalid("不支持此照片编辑方案的版本。")
    output = _output(recipe.get("outputSpec"), max_pixels)
    background = recipe.get("background")
    if background is not None and (not isinstance(background, str) or not _BACKGROUND.fullmatch(background)):
        raise _invalid("背景颜色须为 #RRGGBB。")
    mode = recipe.get("resizeMode", "fit")
    if mode not in ("fit", "fill", "stretch"):
        raise _invalid("请选择留边、裁切填充或拉伸。")
    degrees = _number(recipe.get("rotation", 0), -360, 360, "旋转角度")
    flip = recipe.get("flip", False)
    if type(flip) is not bool:
        raise _invalid("镜像参数格式有误。")

    photo = open_photo(source, max_pixels=max_pixels)
    if mask is not None:
        alpha = _read_mask(mask, photo.size)
        if photo.mode == "RGBA":
            alpha = ImageChops.darker(photo.getchannel("A"), alpha)
        photo.putalpha(alpha)
    photo = _crop(photo, recipe.get("cropNormalized"))
    photo = _rotate(photo, degrees, max_pixels)
    if flip:
        photo = ImageOps.mirror(photo)
    photo = _adjust(photo, recipe.get("adjustments"))
    photo, scale = _size_photo(photo, output.size, mode)
    photo = _compose(photo, output, background)
    _save(photo, destination, output)

    return {
        "mime": f"image/{output.format}",
        "widthPx": output.width, "heightPx": output.height,
        "dpi": output.dpi,
        "widthMm": output.width_mm, "heightMm": output.height_mm,
        "effectiveDpi": round(output.dpi / scale, 2),
        "warnings": ["LOW_EFFECTIVE_DPI"] if scale > 1 else [],
    }
