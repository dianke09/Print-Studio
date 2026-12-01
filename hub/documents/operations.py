"""Bounded PDF operations that write derived files and preserve their sources."""

from __future__ import annotations

from contextlib import closing, contextmanager
from io import BytesIO
import math
from pathlib import Path
import shutil

import pikepdf
import pypdfium2
from PIL import Image
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from ..photo.render import open_photo
from .pdf import DocumentError, PdfInfo, _PDFIUM_LOCK, check_pdf, open_pdf
from .printing import POINTS_PER_MM, paper_size_mm, parse_page_range


_MAX_FILES = 20
_MAX_OUTPUT_BYTES = 128 * 1024 * 1024
_MAX_IMAGE_EDGE = 16_000
_PDF = "application/pdf"
_SELECT_ACTIONS = {"extract", "split", "organize"}
_ACTIONS = {"merge", "images-to-pdf", "pdf-to-image", "compress", *_SELECT_ACTIONS}
_REENCODE_MIN_PIXELS = 250_000
_UNSUPPORTED_IMAGE_ENTRIES = {
    "/Alternates", "/Decode", "/ImageMask", "/Mask", "/Metadata", "/OC", "/OPI", "/SMask", "/SMaskInData",
}


def _invalid(message: str) -> DocumentError:
    return DocumentError("INVALID_PDF_OPERATION", message)


def _limit(message: str) -> DocumentError:
    return DocumentError("PDF_OUTPUT_LIMIT", message)


class _Outputs:
    def __init__(self, directory: Path):
        self.directory = directory
        self.created: list[Path] = []
        self.files: list[dict] = []
        self.bytes = 0

    @contextmanager
    def write(self, suffix: str, mime: str, pages: int, warnings: list[str], **metadata):
        name = f"{len(self.files) + 1}.{suffix}"
        target = self.directory / name
        with target.open("xb") as handle:
            self.created.append(target)
            yield handle
        self.bytes += target.stat().st_size
        if self.bytes > _MAX_OUTPUT_BYTES:
            raise _limit("输出文件合计超过 128 MiB，请减少页数或降低分辨率。")
        self.files.append({
            "fileName": name, "mime": mime, "pageCount": pages, "warnings": warnings, **metadata,
        })

    def result(self) -> dict:
        warnings = list(dict.fromkeys(warning for file in self.files for warning in file["warnings"]))
        return {"files": self.files, "warnings": warnings}


def _integer(spec: dict, field: str, default: int, lower: int, upper: int) -> int:
    value = spec.get(field, default)
    if type(value) is not int or not lower <= value <= upper:
        raise _invalid(f"{field} 须为 {lower}–{upper} 的整数。")
    return value


def _copy_pages(pdf: pikepdf.Pdf, picks: list[tuple[int, int]], into: pikepdf.Pdf) -> None:
    for page, rotation in picks:
        into.pages.append(pdf.pages[page - 1])
        if rotation:
            into.pages[-1].rotate(rotation, relative=True)


def _merge(sources: list[Path], outputs: _Outputs, max_pages: int) -> None:
    warnings = []
    with pikepdf.Pdf.new() as output:
        for source in sources:
            with open_pdf(source) as pdf:
                info = check_pdf(pdf, max_pages)
                if len(output.pages) + info.page_count > max_pages:
                    raise _limit(f"合并后超过 {max_pages} 页，请减少输入页数。")
                warnings.extend(info.warnings)
                output.pages.extend(pdf.pages)
        with outputs.write("pdf", _PDF, len(output.pages), list(dict.fromkeys(warnings))) as handle:
            output.save(handle)


def _page_groups(spec: dict, count: int, max_pages: int) -> list[list[tuple[int, int]]]:
    action = spec["action"]
    if action == "organize":
        items = spec.get("pageOrder")
        if not isinstance(items, list) or not 1 <= len(items) <= count:
            raise _invalid("请选择至少一页，页面数量不得超过原 PDF。")
        order = []
        pages = set()
        for item in items:
            if not isinstance(item, dict):
                raise _invalid("页序项必须包含原始页码和旋转角度。")
            number, angle = item.get("page"), item.get("rotation", 0)
            if (
                type(number) is not int or not 1 <= number <= count or number in pages
                or type(angle) is not int or angle not in (0, 90, 180, 270)
            ):
                raise _invalid("原始页码须有效且不得重复，旋转仅支持 0°、90°、180° 或 270°。")
            pages.add(number)
            order.append((number, angle))
        return [order]
    ranges = spec.get("groups") if action == "split" else [spec.get("pages", "all")]
    if not isinstance(ranges, list) or not 1 <= len(ranges) <= _MAX_FILES:
        raise _invalid(f"请输入 1–{_MAX_FILES} 组页码。")
    groups = [[(page, 0) for page in parse_page_range(value, count)] for value in ranges]
    if sum(map(len, groups)) > max_pages:
        raise _limit(f"输出文件合计超过 {max_pages} 页，请减少页数。")
    return groups


def _select(pdf: pikepdf.Pdf, info: PdfInfo, outputs: _Outputs, spec: dict, max_pages: int) -> None:
    for picks in _page_groups(spec, info.page_count, max_pages):
        with pikepdf.Pdf.new() as derived:
            _copy_pages(pdf, picks, derived)
            with outputs.write("pdf", _PDF, len(picks), list(info.warnings)) as handle:
                derived.save(handle)


def _margins(value) -> tuple[float, ...]:
    if type(value) in (int, float):
        value = [value] * 4
    if not isinstance(value, (list, tuple)) or len(value) != 4 or any(
        type(item) not in (int, float) or not 0 <= item <= 50 for item in value
    ):
        raise _invalid("页边距须为 0–50 毫米，也可按上、右、下、左指定四边。")
    return tuple(item * POINTS_PER_MM for item in value)


def _jpeg(photo: Image.Image, quality: int) -> BytesIO:
    if photo.mode == "RGBA":
        opaque = Image.new("RGB", photo.size, "white")
        opaque.paste(photo, mask=photo.getchannel("A"))
        photo = opaque
    encoded = BytesIO()
    photo.save(encoded, format="JPEG", quality=quality, subsampling=0)
    encoded.seek(0)
    return encoded


def _images_to_pdf(sources: list[Path], outputs: _Outputs, spec: dict, max_pixels: int) -> None:
    paper, mode = spec.get("paper", "auto"), spec.get("resizeMode", "fit")
    if paper not in ("auto", "a4", "letter") or mode not in ("fit", "fill"):
        raise _invalid("请选择原尺寸、A4 或 Letter 纸型，以及留边或填充。")
    quality = None if spec.get("quality") is None else _integer(spec, "quality", 90, 1, 95)
    top, right, bottom, left = _margins(spec.get("marginMm", 0))
    sheet = None if paper == "auto" else tuple(value * POINTS_PER_MM for value in paper_size_mm(paper))
    document = canvas.Canvas(invariant=1, filename="images.pdf")
    document.setTitle("Print Studio · Images")
    for source in sources:
        with open_photo(source, max_pixels=max_pixels) as photo:
            max_pixels -= photo.width * photo.height
            page_width, page_height = sheet or (
                photo.width * 72 / 300 + left + right, photo.height * 72 / 300 + top + bottom,
            )
            usable_width, usable_height = page_width - left - right, page_height - top - bottom
            if min(usable_width, usable_height) <= 0:
                raise _invalid("页边距占用了整张纸，请减小边距。")
            width_scale, height_scale = usable_width / photo.width, usable_height / photo.height
            scale = min(width_scale, height_scale) if mode == "fit" else max(width_scale, height_scale)
            width, height = photo.width * scale, photo.height * scale
            document.setPageSize((page_width, page_height))
            document.saveState()
            crop = document.beginPath()
            crop.rect(left, bottom, usable_width, usable_height)
            document.clipPath(crop, stroke=0, fill=0)
            x, y = left + (usable_width - width) / 2, bottom + (usable_height - height) / 2
            if quality is None:
                document.drawImage(ImageReader(photo), x, y, width, height, mask="auto")
            else:
                with _jpeg(photo, quality) as encoded:
                    document.drawImage(ImageReader(encoded), x, y, width, height)
            document.restoreState()
            document.showPage()
    with outputs.write("pdf", _PDF, len(sources), []) as handle:
        handle.write(document.getpdfdata())


def _raster_dimensions(pdf, pages: list[int], info: PdfInfo, dpi: int, max_pixels: int) -> list[float]:
    scales = []
    for number in pages:
        with closing(pdf[number - 1]) as page:
            raw_width, raw_height = page.get_size()
        if min(raw_width, raw_height) <= 0 or not all(map(math.isfinite, (raw_width, raw_height))):
            raise DocumentError("INVALID_FILE", "PDF 页面的尺寸无效。")
        original = info.pages[number - 1]
        # Use the visible physical width, including /UserUnit which PDFium may omit.
        scale = dpi / 72 * (original.width_pt / raw_width)
        width, height = math.ceil(raw_width * scale), math.ceil(raw_height * scale)
        max_pixels -= width * height
        if max(width, height) > _MAX_IMAGE_EDGE or max_pixels < 0:
            raise _limit("所选页的输出像素超过限制，请减少页数或降低 DPI。")
        scales.append(scale)
    return scales


def _pdf_to_images(source: Path, info: PdfInfo, outputs: _Outputs, spec: dict, max_pixels: int) -> None:
    dpi = _integer(spec, "dpi", 144, 36, 600)
    format_ = spec.get("format", "png")
    if format_ not in ("png", "jpeg"):
        raise _invalid("请选择 PNG 或 JPG。")
    quality = _integer(spec, "quality", 90, 1, 95)
    pages = parse_page_range(spec.get("pages", "all"), info.page_count)
    if len(pages) > _MAX_FILES:
        raise _limit(f"一次最多输出 {_MAX_FILES} 张图片，请缩小页码范围。")
    save_options = {"dpi": (dpi, dpi)}
    if format_ == "jpeg":
        save_options.update(quality=quality, subsampling=0)
    suffix = "jpg" if format_ == "jpeg" else "png"
    try:
        with _PDFIUM_LOCK, pypdfium2.PdfDocument(source) as pdf:
            for number, scale in zip(pages, _raster_dimensions(pdf, pages, info, dpi, max_pixels)):
                with closing(pdf[number - 1]) as page:
                    with closing(page.render(scale=scale, limit_image_cache=True)) as bitmap:
                        image = bitmap.to_pil()
                        if format_ == "jpeg" and image.mode not in ("L", "RGB"):
                            image = image.convert("RGB")
                        with outputs.write(suffix, f"image/{format_}", 1, list(info.warnings),
                                           widthPx=image.width, heightPx=image.height) as handle:
                            image.save(handle, format=format_.upper(), **save_options)
    except pypdfium2.PdfiumError as exc:
        raise DocumentError("INVALID_FILE", "无法渲染所选 PDF 页面。") from exc


def _placements(page: pikepdf.Page) -> dict[str, tuple[float, float]]:
    """Measure direct image paints, preserving the largest use on the page."""
    current = pikepdf.Matrix()
    saved = []
    sizes = {}
    unit = float(page.obj.get("/UserUnit", 1))
    try:
        for operands, operator in pikepdf.parse_content_stream(page, operators="q Q cm Do"):
            command = str(operator)
            if command == "q":
                saved.append(current)
            elif command == "Q":
                current = saved.pop()
            elif command == "cm":
                current = pikepdf.Matrix(*map(float, operands)) @ current
            elif command == "Do":
                name = str(operands[0])
                width = math.hypot(current.a, current.b) * unit
                height = math.hypot(current.c, current.d) * unit
                if not all(map(math.isfinite, (width, height))):
                    return {}
                old_width, old_height = sizes.get(name, (0, 0))
                sizes[name] = max(width, old_width), max(height, old_height)
    except (IndexError, RuntimeError, TypeError, ValueError, pikepdf.PdfError):
        return {}
    return {} if saved else sizes


def _reencode(pdf: pikepdf.Pdf, dpi: int, quality: int, max_pixels: int) -> int:
    """Try only direct opaque gray/RGB images, leaving vector content and forms untouched."""
    changed = 0
    for page in pdf.pages:
        resources = page.obj.get("/Resources")
        xobjects = resources.get("/XObject") if isinstance(resources, pikepdf.Dictionary) else None
        if not isinstance(xobjects, pikepdf.Dictionary):
            continue
        replacements = {}
        for name, (width_pt, height_pt) in _placements(page).items():
            source = xobjects.get(name)
            if (
                not isinstance(source, pikepdf.Stream) or source.get("/Subtype") != pikepdf.Name.Image
                or source.get("/ColorSpace") not in (pikepdf.Name.DeviceGray, pikepdf.Name.DeviceRGB)
                or source.get("/BitsPerComponent") != 8 or min(width_pt, height_pt) <= 0
                or any(field in source for field in _UNSUPPORTED_IMAGE_ENTRIES)
            ):
                continue
            width, height = source.get("/Width"), source.get("/Height")
            if type(width) is not int or type(height) is not int or min(width, height) <= 0:
                continue
            pixels = width * height
            if not _REENCODE_MIN_PIXELS <= pixels <= max_pixels or max(width, height) > _MAX_IMAGE_EDGE:
                continue
            max_pixels -= pixels
            target = min(width, math.ceil(width_pt * dpi / 72)), min(height, math.ceil(height_pt * dpi / 72))
            try:
                with pikepdf.PdfImage(source).as_pil_image() as image:
                    if image.mode not in ("L", "RGB"):
                        continue
                    reduced = image if target == image.size else image.resize(target, Image.Resampling.LANCZOS)
                    with _jpeg(reduced, quality) as encoded:
                        replacement = encoded.getvalue()
            except (OSError, TypeError, RuntimeError, ValueError, pikepdf.PdfError):
                continue
            if len(replacement) >= source.get("/Length", 0):
                continue
            new_image = pdf.make_stream(b"")
            new_image.write(replacement, filter=pikepdf.Name.DCTDecode)
            new_image["/Type"] = pikepdf.Name.XObject
            new_image["/Subtype"] = pikepdf.Name.Image
            new_image["/Width"], new_image["/Height"] = target
            new_image["/ColorSpace"] = source["/ColorSpace"]
            new_image["/BitsPerComponent"] = 8
            replacements[name] = new_image
        if replacements:
            # Page resources may be inherited or shared with Forms and other pages.
            copied_xobjects = pikepdf.Dictionary(xobjects)
            for name, image in replacements.items():
                copied_xobjects[name] = image
            copied_resources = pikepdf.Dictionary(resources)
            copied_resources["/XObject"] = copied_xobjects
            page.obj["/Resources"] = copied_resources
            changed += len(replacements)
    return changed


def _compress(source: Path, pdf: pikepdf.Pdf, info: PdfInfo, outputs: _Outputs,
              spec: dict, max_pixels: int) -> None:
    dpi = _integer(spec, "dpi", 150, 36, 600)
    quality = _integer(spec, "quality", 80, 1, 95)
    changed = _reencode(pdf, dpi, quality, max_pixels)
    warnings = list(info.warnings)
    with outputs.write("pdf", _PDF, info.page_count, warnings) as handle:
        pdf.save(handle, compress_streams=True, recompress_flate=True,
                 object_stream_mode=pikepdf.ObjectStreamMode.generate)
        if handle.tell() >= source.stat().st_size:
            handle.seek(0)
            handle.truncate()
            with source.open("rb") as original:
                shutil.copyfileobj(original, handle)
            warnings.append("PDF_COMPRESSION_NO_GAIN")
        elif not changed:
            warnings.append("PDF_COMPRESSION_LOSSLESS_ONLY")


def pdf_operation(
    sources: list[Path], destination: Path, spec: dict, *, max_pages: int = 300,
    max_pixels: int = 40_000_000,
) -> dict:
    action = spec.get("action") if isinstance(spec, dict) else None
    if not isinstance(action, str) or action not in _ACTIONS:
        raise _invalid("请选择有效的 PDF 操作。")
    minimum = 2 if action == "merge" else 1
    maximum = _MAX_FILES if action in ("merge", "images-to-pdf") else 1
    if not minimum <= len(sources) <= maximum:
        raise _invalid(f"此操作需要选择 {minimum}–{maximum} 个文件。")
    if len(sources) > max_pages:
        raise _limit(f"输出文件合计最多 {max_pages} 页。")
    outputs = _Outputs(destination)
    try:
        if action == "merge":
            _merge(sources, outputs, max_pages)
        elif action == "images-to-pdf":
            _images_to_pdf(sources, outputs, spec, max_pixels)
        else:
            source = sources[0]
            with open_pdf(source) as pdf:
                info = check_pdf(pdf, max_pages)
                if action in _SELECT_ACTIONS:
                    _select(pdf, info, outputs, spec, max_pages)
                elif action == "pdf-to-image":
                    _pdf_to_images(source, info, outputs, spec, max_pixels)
                else:
                    _compress(source, pdf, info, outputs, spec, max_pixels)
    except BaseException:
        for path in outputs.created:
            path.unlink(missing_ok=True)
        raise
    return outputs.result()
