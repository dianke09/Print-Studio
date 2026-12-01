"""Canonical PDF metadata, lossless image import, and bounded page rendering."""

from __future__ import annotations

import errno
import math
import shutil
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from threading import Lock

import pikepdf
import pypdfium2
from PIL import Image, ImageCms, ImageOps
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

_PDFIUM_LOCK = Lock()
_MAX_PAGE_UNITS = 14_400


class DocumentError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class PdfPage:
    width_pt: float
    height_pt: float
    rotation: int

    def payload(self) -> dict:
        return {
            "widthPt": self.width_pt,
            "heightPt": self.height_pt,
            "rotation": self.rotation,
        }


@dataclass(frozen=True)
class PdfInfo:
    pages: tuple[PdfPage, ...]
    encrypted: bool
    warnings: tuple[str, ...] = ()

    @property
    def page_count(self) -> int:
        return len(self.pages)

    def payload(self) -> dict:
        return {
            "pageCount": self.page_count,
            "pages": [page.payload() for page in self.pages],
            "encrypted": self.encrypted,
            "warnings": list(self.warnings),
        }


def open_pdf(source: Path, password: str = "") -> pikepdf.Pdf:
    with source.open("rb") as handle:
        if not handle.read(8).startswith(b"%PDF-"):
            raise DocumentError("INVALID_FILE", "文件缺少有效的 PDF 文件头。")
    try:
        return pikepdf.Pdf.open(source, password=password, attempt_recovery=False)
    except pikepdf.PasswordError as exc:
        if password:
            raise DocumentError("PDF_PASSWORD_INVALID", "PDF 密码不正确，请重新输入。") from exc
        raise DocumentError("PDF_PASSWORD_REQUIRED", "此 PDF 已加密，请输入本次转换密码。") from exc
    except pikepdf.PdfError as exc:
        raise DocumentError("INVALID_FILE", "无法读取 PDF，请重新导出文件后再试。") from exc


def page_cropbox(page: pikepdf.Page) -> pikepdf.Rectangle:
    """Follow the PDF spec's intersection of the media and crop boxes."""
    try:
        media = pikepdf.Rectangle(page.mediabox)
        crop = pikepdf.Rectangle(page.cropbox)
        box = pikepdf.Rectangle(
            max(media.llx, crop.llx),
            max(media.lly, crop.lly),
            min(media.urx, crop.urx),
            min(media.ury, crop.ury),
        )
        if not all(math.isfinite(value) for value in (box.llx, box.lly, box.urx, box.ury)):
            raise ValueError("nonfinite page bounds")
        if min(box.width, box.height) <= 0 or max(box.width, box.height) > _MAX_PAGE_UNITS:
            raise ValueError("invalid page bounds")
        return box
    except (ValueError, TypeError, RuntimeError, pikepdf.PdfError) as exc:
        raise DocumentError("INVALID_FILE", "PDF 包含无效或超出范围的页面尺寸。") from exc


def page_info(page: pikepdf.Page) -> PdfPage:
    crop = page_cropbox(page)
    try:
        rotation = int(page.obj.get("/Rotate", 0)) % 360
        user_unit = float(page.obj.get("/UserUnit", 1))
        if rotation % 90 or not math.isfinite(user_unit) or not 0 < user_unit <= 75_000:
            raise ValueError("invalid page transform")
        width = crop.width * user_unit
        height = crop.height * user_unit
        if max(width, height) > _MAX_PAGE_UNITS:
            raise ValueError("oversized page")
        if rotation in {90, 270}:
            width, height = height, width
        return PdfPage(width, height, rotation)
    except (ValueError, TypeError, OverflowError) as exc:
        raise DocumentError("INVALID_FILE", "PDF 包含无效或超出范围的页面变换。") from exc


def _has_signature(pdf: pikepdf.Pdf) -> bool:
    if pdf.Root.get("/Perms") is not None:
        return True
    form = pdf.Root.get("/AcroForm")
    if not isinstance(form, pikepdf.Dictionary):
        return False
    if isinstance(form.get("/SigFlags"), int) and form.SigFlags & 1:
        return True
    fields = form.get("/Fields")
    if not isinstance(fields, pikepdf.Array):
        return False
    pending = list(fields)
    visited = set()
    while pending and len(visited) < 10_000:
        field = pending.pop()
        if not isinstance(field, pikepdf.Dictionary):
            continue
        if field.is_indirect:
            if field.objgen in visited:
                continue
            visited.add(field.objgen)
        if field.get("/FT") == pikepdf.Name.Sig:
            return True
        children = field.get("/Kids")
        if isinstance(children, pikepdf.Array):
            pending.extend(children)
    return False


def check_pdf(pdf: pikepdf.Pdf, max_pages: int = 300) -> PdfInfo:
    count = len(pdf.pages)
    if count < 1:
        raise DocumentError("INVALID_FILE", "PDF 没有可打印页面。")
    if count > max_pages:
        raise DocumentError("PDF_PAGE_LIMIT", f"PDF 超过 {max_pages} 页，请拆分后重新选择。")
    warnings = ("PDF_SIGNATURE_MAY_CHANGE",) if _has_signature(pdf) else ()
    return PdfInfo(tuple(page_info(page) for page in pdf.pages), pdf.is_encrypted, warnings)


def inspect_pdf(source: Path, *, password: str = "", max_pages: int = 300) -> PdfInfo:
    with open_pdf(source, password) as pdf:
        return check_pdf(pdf, max_pages)


def canonicalize_pdf(
    source: Path, destination: Path, *, password: str = "", max_pages: int = 300
) -> PdfInfo:
    """Preserve a plain PDF byte-for-byte. Decrypt only the derived copy."""
    if source.resolve() == destination.resolve():
        raise ValueError("Canonical PDF must have a distinct destination")
    with open_pdf(source, password) as pdf:
        info = check_pdf(pdf, max_pages)
        if info.encrypted:
            pdf.save(destination, encryption=False)
        else:
            shutil.copyfile(source, destination)
    return info


def _dpi(image: Image.Image) -> tuple[float, float]:
    value = image.info.get("dpi", ())
    if isinstance(value, tuple) and len(value) == 2:
        try:
            horizontal, vertical = (float(dpi) for dpi in value)
            if all(math.isfinite(dpi) and 36 <= dpi <= 2400 for dpi in (horizontal, vertical)):
                # An unequal-axis declaration can appear in file metadata. Use
                # one density to retain the source's pixel aspect ratio.
                return max(horizontal, vertical), max(horizontal, vertical)
        except (TypeError, ValueError):
            pass
    return 300, 300


def _srgb_image(source: Image.Image) -> Image.Image:
    alpha = "A" in source.getbands() or "transparency" in source.info
    opacity = source.convert("RGBA").getchannel("A") if alpha else None
    color = source if source.mode in {"RGB", "CMYK", "L", "LAB"} else source.convert("RGB")
    icc_profile = source.info.get("icc_profile")
    if icc_profile:
        try:
            color = ImageCms.profileToProfile(
                color,
                ImageCms.getOpenProfile(BytesIO(icc_profile)),
                ImageCms.createProfile("sRGB"),
                outputMode="RGB",
            )
        except (ImageCms.PyCMSError, OSError, ValueError):
            color = color.convert("RGB")
    elif color.mode != "RGB":
        color = color.convert("RGB")
    if opacity is not None:
        color.putalpha(opacity)
    return color


def canonicalize_image(
    source: Path, destination: Path, *, max_pixels: int = 40_000_000,
    physical_size_mm: tuple[float, float] | None = None,
) -> PdfInfo:
    if source.resolve() == destination.resolve():
        raise ValueError("Canonical PDF must have a distinct destination")
    try:
        with Image.open(source, formats=("JPEG", "PNG", "WEBP")) as image:
            if image.width * image.height > max_pixels:
                raise DocumentError("IMAGE_PIXEL_LIMIT", "图片像素过多，请缩小尺寸后再试。")
            if getattr(image, "n_frames", 1) != 1:
                raise DocumentError("INVALID_FILE", "请选择 JPG、PNG 或 WebP 静态图片。")
            dpi_x, dpi_y = _dpi(image)
            upright = ImageOps.exif_transpose(image)
            size = (upright.width * 72 / dpi_x, upright.height * 72 / dpi_y)
            if physical_size_mm is not None:
                size = tuple(dimension * 72 / 25.4 for dimension in physical_size_mm)
            if max(size) > _MAX_PAGE_UNITS:
                raise DocumentError("IMAGE_PIXEL_LIMIT", "图片边长超出范围，请缩小尺寸后再试。")
            rgb = _srgb_image(upright)
            document = canvas.Canvas(str(destination), pagesize=size)
            document.setTitle("Print Studio · Photo")
            document.drawImage(ImageReader(rgb), 0, 0, *size, mask="auto")
            document.showPage()
            document.save()
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise DocumentError("IMAGE_PIXEL_LIMIT", "图片像素过多，请缩小尺寸后再试。") from exc
    except OSError as exc:
        if exc.errno in {errno.EFBIG, errno.ENOSPC}:
            raise
        raise DocumentError("INVALID_FILE", "图片损坏或格式不受支持，请重新导出后再试。") from exc
    except (SyntaxError, ValueError) as exc:
        raise DocumentError("INVALID_FILE", "图片损坏或格式不受支持，请重新导出后再试。") from exc
    return inspect_pdf(destination)


def render_pdf_page(source: Path, page_number: int, *, max_edge: int = 360) -> bytes:
    if type(max_edge) is not int or not 1 <= max_edge <= 1600:
        raise DocumentError("INVALID_PREVIEW_SIZE", "预览尺寸必须介于 1 和 1600 像素。")
    if type(page_number) is not int or page_number < 1:
        raise DocumentError("INVALID_PAGE_RANGE", "PDF 页码从 1 开始。")
    try:
        # PDFium is not thread-safe, including across independent handles.
        with _PDFIUM_LOCK, pypdfium2.PdfDocument(source) as document:
            if page_number > len(document):
                raise DocumentError("INVALID_PAGE_RANGE", "页码超出 PDF 的页面范围。")
            page = document[page_number - 1]
            try:
                width, height = page.get_size()
                if min(width, height) <= 0:
                    raise DocumentError("INVALID_FILE", "PDF 包含无效页面尺寸。")
                # PDFium rounds page pixel sizes up. Prevent a one-pixel
                # overflow caused by dividing then multiplying a float.
                scale = math.nextafter(max_edge / max(width, height), 0)
                # The bitmap's lifetime must include the PNG encode.
                bitmap = page.render(scale=scale, limit_image_cache=True)
                try:
                    output = BytesIO()
                    bitmap.to_pil().save(output, format="PNG")
                    return output.getvalue()
                finally:
                    bitmap.close()
            finally:
                page.close()
    except pypdfium2.PdfiumError as exc:
        raise DocumentError("INVALID_FILE", "无法生成此 PDF 的页面预览。") from exc
