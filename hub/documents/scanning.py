"""Detect document corners and assemble corrected photos as a single PDF."""

from __future__ import annotations

from io import BytesIO
import math
from pathlib import Path
from statistics import median
from typing import Iterator

from PIL import Image, ImageFilter, ImageMath, ImageOps
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from ..photo.render import open_photo
from .pdf import DocumentError
from .printing import POINTS_PER_MM, paper_size_mm


Point = tuple[float, float]
_FULL_IMAGE = ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0))
_DETECTION_EDGE = 360
_MAX_SOURCE_PIXELS = 160_000_000
_MAX_RESULT_PIXELS = 100_000_000
_ROTATIONS = {
    90: Image.Transpose.ROTATE_270,
    180: Image.Transpose.ROTATE_180,
    270: Image.Transpose.ROTATE_90,
}


def _cross(a: Point, b: Point, c: Point) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _area(points: list[Point]) -> float:
    return abs(sum(
        x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1], strict=True)
    )) / 2


def _convex_hull(points: list[Point]) -> list[Point]:
    def chain(ordered) -> list[Point]:
        edges = []
        for point in ordered:
            while len(edges) >= 2 and _cross(edges[-2], edges[-1], point) <= 0:
                edges.pop()
            edges.append(point)
        return edges

    ordered = sorted(set(points))
    return chain(ordered)[:-1] + chain(reversed(ordered))[:-1]


def _threshold(histogram: list[int]) -> int:
    """Find the luminance split with the largest between-class variance."""
    total = sum(histogram)
    weighted = sum(level * count for level, count in enumerate(histogram))
    best_level, best_variance = 127, 0.0
    left_count = left_sum = 0
    for level, count in enumerate(histogram):
        left_count += count
        left_sum += level * count
        right_count = total - left_count
        if left_count == 0 or right_count == 0:
            continue
        variance = (left_sum * total - left_count * weighted) ** 2 / (left_count * right_count)
        if variance > best_variance:
            best_level, best_variance = level, variance
    return best_level


def _regions(mask: Image.Image) -> Iterator[tuple[int, list[Point]]]:
    """Trace large interior components, retaining only each row's extremes."""
    width, height = mask.size
    remaining = bytearray(mask.tobytes())
    min_area = len(remaining) * 0.15
    max_area = len(remaining) * 0.94
    for seed, active in enumerate(remaining):
        if not active:
            continue
        pending = [seed]
        remaining[seed] = count = 0
        spans = {}
        touches_boundary = False
        while pending:
            offset = pending.pop()
            y, x = divmod(offset, width)
            count += 1
            left, right = spans.get(y, (x, x))
            spans[y] = min(left, x), max(right, x)
            touches_boundary |= x == 0 or x == width - 1 or y == 0 or y == height - 1
            for inside, neighbor in (
                (x > 0, offset - 1), (x < width - 1, offset + 1),
                (y > 0, offset - width), (y < height - 1, offset + width),
            ):
                if inside and remaining[neighbor]:
                    remaining[neighbor] = 0
                    pending.append(neighbor)
        if min_area <= count <= max_area and not touches_boundary:
            yield count, [(x, y) for y, span in spans.items() for x in span]


def _four_corners(hull: list[Point]) -> list[Point]:
    quad = list(hull)
    while len(quad) > 4:
        def distance(index: int) -> float:
            previous, following = quad[index - 1], quad[(index + 1) % len(quad)]
            return abs(_cross(previous, following, quad[index])) / math.dist(previous, following)

        quad.pop(min(range(len(quad)), key=distance))
    if not quad:
        return quad
    first = min(range(len(quad)), key=lambda index: (sum(quad[index]), quad[index][1]))
    return quad[first:] + quad[:first]


def _edge_contrast(photo: Image.Image, corners: list[Point], polarity: int) -> float:
    width, height = photo.size
    offset = max(2, min(6, min(width, height) * 0.018))
    luminance = photo.load()

    def sample(x: float, y: float) -> int:
        return luminance[min(width - 1, max(0, round(x))), min(height - 1, max(0, round(y)))]

    strengths = []
    for ((x1, y1), (x2, y2)) in zip(corners, corners[1:] + corners[:1], strict=True):
        dx, dy = x2 - x1, y2 - y1
        length = math.hypot(dx, dy)
        if length < min(width, height) * 0.16:
            return 0
        nx, ny = -dy * offset / length, dx * offset / length
        differences = []
        for fraction in (0.12, 0.25, 0.38, 0.5, 0.62, 0.75, 0.88):
            x, y = x1 + fraction * dx, y1 + fraction * dy
            differences.append(polarity * (sample(x + nx, y + ny) - sample(x - nx, y - ny)))
        strengths.append(median(differences))
    return min(strengths)


def _rgb(photo: Image.Image) -> Image.Image:
    if photo.mode == "RGB":
        return photo
    background = Image.new("RGB", photo.size, "white")
    background.paste(photo, mask=photo.getchannel("A"))
    return background


def _detect(photo: Image.Image) -> tuple[list[Point], bool]:
    # Downsample the upright photo before luminance conversion and contour tracing.
    scale = min(1.0, _DETECTION_EDGE / max(photo.size))
    size = tuple(max(1, round(dimension * scale)) for dimension in photo.size)
    small = ImageOps.grayscale(_rgb(photo.resize(size, Image.Resampling.BILINEAR)))
    width, height = small.size
    if min(width, height) < 30:
        return list(_FULL_IMAGE), False
    gray = small.filter(ImageFilter.GaussianBlur(1.0))
    threshold = _threshold(gray.histogram())
    candidates = []
    for polarity in (1, -1):
        mask = gray.point(lambda value: 255 if ((value > threshold) == (polarity == 1)) else 0)
        mask = mask.filter(ImageFilter.MaxFilter(3)).filter(ImageFilter.MinFilter(3))
        for pixels, boundary in _regions(mask):
            hull = _convex_hull(boundary)
            corners = _four_corners(hull)
            if len(corners) != 4:
                continue
            area = _area(corners)
            if area < 0.9 * _area(hull) or pixels < 0.68 * area:
                continue
            contrast = _edge_contrast(gray, corners, polarity)
            if contrast >= 18:
                candidates.append((math.sqrt(area) * contrast, corners))
    candidates.sort(key=lambda candidate: candidate[0], reverse=True)
    if not candidates or (len(candidates) > 1 and candidates[1][0] >= 0.8 * candidates[0][0]):
        return list(_FULL_IMAGE), False
    corners = candidates[0][1]
    return [(round(x / (width - 1), 5), round(y / (height - 1), 5)) for x, y in corners], True


def detect_scan_edges(source: Path, *, max_pixels: int = 40_000_000) -> dict:
    with open_photo(source, max_pixels=max_pixels) as photo:
        corners, detected = _detect(photo)
    return {
        "corners": [list(point) for point in corners], "detected": detected,
        "warnings": [] if detected else ["SCAN_EDGES_NOT_FOUND"],
    }


def _corners(value) -> list[Point] | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or len(value) != 4 or not all(
        isinstance(point, (list, tuple)) and len(point) == 2
        and all(type(number) in (int, float) and 0 <= number <= 1 for number in point)
        for point in value
    ):
        raise DocumentError("INVALID_SCAN_CORNERS", "扫描区域须包含从左上开始、顺时针排列的四个有效角点。")
    corners = [(float(x), float(y)) for x, y in value]
    if min(_cross(corners[i - 2], corners[i - 1], corners[i]) for i in range(4)) <= 1e-8:
        raise DocumentError("INVALID_SCAN_CORNERS", "四个角点不能交叉、重合或位于同一直线上。")
    return corners


def _perspective(points: list[Point], width: int, height: int) -> tuple[float, ...]:
    """Map the output rectangle back to the source quadrilateral."""
    (x0, y0), (x1, y1), (x2, y2), (x3, y3) = points
    dx1, dy1 = x1 - x2, y1 - y2
    dx2, dy2 = x3 - x2, y3 - y2
    sx, sy = x0 - x1 + x2 - x3, y0 - y1 + y2 - y3
    determinant = dx1 * dy2 - dx2 * dy1
    if abs(determinant) < 1e-9:
        raise DocumentError("INVALID_SCAN_CORNERS", "扫描区域太窄，无法进行透视校正。")
    g = (sx * dy2 - dx2 * sy) / determinant
    h = (dx1 * sy - sx * dy1) / determinant
    if min(1 + g, 1 + h, 1 + g + h) < 1e-4:
        raise DocumentError("INVALID_SCAN_CORNERS", "扫描区域形变过大，请调整角点。")
    return (
        (x1 - x0 + g * x1) / width, (x3 - x0 + h * x3) / height, x0,
        (y1 - y0 + g * y1) / width, (y3 - y0 + h * y3) / height, y0,
        g / width, h / height,
    )


def _background(photo: Image.Image) -> Image.Image:
    estimate = ImageOps.grayscale(photo)
    estimate.thumbnail((144, 144), Image.Resampling.BILINEAR)
    # Close over printed content before estimating illumination. A scale-
    # relative window suppresses solid blocks as well as thin text strokes.
    window = 2 * max(1, round(max(estimate.size) * 0.09)) + 1
    estimate = estimate.filter(ImageFilter.MaxFilter(window)).filter(ImageFilter.MinFilter(window))
    estimate = estimate.filter(ImageFilter.GaussianBlur(1.5)).point(lambda value: max(112, value))
    return estimate.resize(photo.size, Image.Resampling.BILINEAR)


def _remove_shadow(channel: Image.Image, background: Image.Image) -> Image.Image:
    width, height = channel.size
    band_height = max(1, 1_000_000 // width)
    corrected = Image.new("L", channel.size)
    # ImageMath uses 32-bit intermediate samples. Process bands to bound
    # memory even for all-color scans at the maximum image dimensions.
    for top in range(0, height, band_height):
        box = (0, top, width, min(height, top + band_height))
        band = ImageMath.lambda_eval(
            lambda args: args["convert"](args["channel"] * 245 / args["background"], "L"),
            channel=channel.crop(box), background=background.crop(box),
        )
        corrected.paste(band, box[:2])
    return corrected


def _apply_filter(photo: Image.Image, name: str) -> Image.Image:
    if name == "gray":
        return ImageOps.grayscale(photo)
    if name not in ("bw", "shadow"):
        return photo
    background = _background(photo)
    if name == "shadow":
        return Image.merge("RGB", tuple(_remove_shadow(channel, background) for channel in photo.split()))
    gray = _remove_shadow(ImageOps.grayscale(photo), background)
    threshold = min(180, max(80, _threshold(gray.histogram())))
    return gray.point(lambda value: 0 if value <= threshold else 255)


def _reader(photo: Image.Image, *, binary: bool) -> ImageReader:
    if binary:
        return ImageReader(photo)
    buffer = BytesIO()
    photo.save(buffer, "JPEG", quality=92, subsampling=0)
    buffer.seek(0)
    return ImageReader(buffer)


def _page_options(page) -> tuple[list[Point] | None, int, str]:
    if not isinstance(page, dict):
        raise DocumentError("INVALID_SCAN_SPEC", "每页扫描需要独立的设置。")
    rotation = page.get("rotation", 0)
    effect = page.get("filter", "color")
    if type(rotation) is not int or rotation not in (0, 90, 180, 270) or effect not in (
        "color", "gray", "bw", "shadow",
    ):
        raise DocumentError("INVALID_SCAN_SPEC", "扫描旋转角度或滤镜不受支持。")
    return _corners(page.get("corners")), rotation, effect


def scan_photos(
    sources: list[Path], destination: Path, spec: dict, *,
    max_pages: int = 300, max_pixels: int = 40_000_000,
) -> dict:
    if not isinstance(spec, dict):
        raise DocumentError("INVALID_SCAN_SPEC", "扫描设置须包含每页的选项。")
    pages = spec.get("pages")
    paper = spec.get("paper", "auto")
    dpi = spec.get("dpi", 200)
    if (
        not sources or not isinstance(pages, list) or len(pages) != len(sources)
        or paper not in ("auto", "a4", "letter") or type(dpi) is not int or dpi not in (150, 200, 300)
    ):
        raise DocumentError("INVALID_SCAN_SPEC", "请为每张照片选择扫描设置、受支持的纸型及 DPI。")
    if len(sources) > max_pages:
        raise DocumentError("PDF_PAGE_LIMIT", f"扫描输出最多支持 {max_pages} 页，请分批处理。")
    options = [_page_options(page) for page in pages]
    filename = "1.pdf"
    output = destination / filename
    if output.exists() or output.is_symlink():
        raise FileExistsError("Scan output is already present")
    document = canvas.Canvas(str(output), pageCompression=1, invariant=True)
    document.setTitle("Print Studio · Scan")
    warnings = []
    source_pixels = result_pixels = 0

    for source, (corners, rotation, effect) in zip(sources, options, strict=True):
        with open_photo(source, max_pixels=max_pixels) as source_photo:
            source_pixels += source_photo.width * source_photo.height
            if source_pixels > _MAX_SOURCE_PIXELS:
                raise DocumentError("SCAN_PIXEL_LIMIT", "整批扫描照片像素过多，请分批处理。")
            if corners is None:
                corners, found = _detect(source_photo)
                if not found:
                    warnings.append("SCAN_EDGES_NOT_FOUND")
            points = [(x * source_photo.width, y * source_photo.height) for x, y in corners]
            width = max(math.dist(points[0], points[1]), math.dist(points[3], points[2]))
            height = max(math.dist(points[0], points[3]), math.dist(points[1], points[2]))
            if min(width, height) < 2:
                raise DocumentError("INVALID_SCAN_CORNERS", "扫描区域小于两个像素，请调整角点。")
            rotate = rotation in (90, 270)
            upright_width, upright_height = (height, width) if rotate else (width, height)
            scale = min(1.0, math.sqrt(max_pixels / (width * height)), 16_000 / max(width, height))
            if paper != "auto":
                sheet_width, sheet_height = (size * POINTS_PER_MM for size in paper_size_mm(paper))
                if upright_width > upright_height:
                    sheet_width, sheet_height = sheet_height, sheet_width
                ideal_scale = min(sheet_width / upright_width, sheet_height / upright_height) * dpi / 72
                scale = min(scale, ideal_scale)
                if scale + 0.005 < ideal_scale:
                    warnings.append("SCAN_LOW_RESOLUTION")
            out_width, out_height = max(1, math.floor(width * scale)), max(1, math.floor(height * scale))
            result_pixels += out_width * out_height
            if result_pixels > _MAX_RESULT_PIXELS:
                raise DocumentError("SCAN_PIXEL_LIMIT", "扫描 PDF 的总像素过多，请降低 DPI 或分批处理。")

            rgb = _rgb(source_photo)
            if corners == list(_FULL_IMAGE):
                corrected = rgb.resize((out_width, out_height), Image.Resampling.LANCZOS) if (
                    rgb.size != (out_width, out_height)
                ) else rgb
            else:
                corrected = rgb.transform(
                    (out_width, out_height), Image.Transform.PERSPECTIVE,
                    _perspective(points, out_width, out_height), Image.Resampling.BICUBIC, fillcolor="white",
                )
            if rotation:
                corrected = corrected.transpose(_ROTATIONS[rotation])
            filtered = _apply_filter(corrected, effect)
            width, height = filtered.size
            if paper == "auto":
                sheet_width, sheet_height = width * 72 / dpi, height * 72 / dpi
            fit = min(sheet_width / width, sheet_height / height)
            print_width, print_height = width * fit, height * fit
            document.setPageSize((sheet_width, sheet_height))
            document.drawImage(
                _reader(filtered, binary=effect == "bw"), (sheet_width - print_width) / 2,
                (sheet_height - print_height) / 2, print_width, print_height,
            )
            document.showPage()
    document.save()
    warnings = list(dict.fromkeys(warnings))
    return {
        "files": [{"fileName": filename, "mime": "application/pdf", "pageCount": len(sources), "warnings": warnings}],
        "warnings": warnings,
    }
