"""Repeat one photo on a precisely sized PDF sheet."""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path

from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from hub.documents.pdf import DocumentError
from hub.documents.printing import POINTS_PER_MM, paper_size_mm

from .render import open_photo


_PAPERS = {
    "a4": ("A4", "iso_a4_210x297mm"),
    "4r-inch": ("4R · 4×6 英寸", "na_index-4x6_4x6in"),
    "4r-metric": ("4R · 102×152 毫米", "om_photo-4r_102x152mm"),
    "5r": ("5R · 5×7 英寸", "na_5x7_5x7in"),
}
_MARK_OFFSET = 0.35
_MARK_LENGTH = 2.0
_MIN_MARK_LENGTH = 0.35
_MARK_STROKE = 0.12


@dataclass(frozen=True)
class _Grid:
    paper_width: float
    paper_height: float
    photo_width: float
    photo_height: float
    columns: int
    rows: int
    orientation: str
    rotated: bool

    @property
    def capacity(self) -> int:
        return self.columns * self.rows


def get_paper_sizes() -> list[dict]:
    papers = []
    for identifier, (label, paper) in _PAPERS.items():
        width, height = paper_size_mm(paper)
        papers.append({"id": identifier, "label": label, "widthMm": width, "heightMm": height})
    return papers


def _millimetres(value: object, maximum: float, *, minimum: float = 0) -> bool:
    return type(value) in {int, float} and minimum <= value <= maximum


def _choose_grid(
    paper: tuple[float, float], photo: tuple[float, float], margins: tuple[float, ...],
    gap: float, orientation: str, rotate: bool, mark_clearance: float,
) -> _Grid:
    top, right, bottom, left = margins
    candidates = []
    orientations = ("portrait", "landscape") if orientation == "auto" else (orientation,)
    for direction in orientations:
        paper_width, paper_height = paper if direction == "portrait" else paper[::-1]
        width = paper_width - left - right - 2 * mark_clearance
        height = paper_height - top - bottom - 2 * mark_clearance
        for rotated in (False, True) if rotate else (False,):
            photo_width, photo_height = photo[::-1] if rotated else photo
            columns = max(0, math.floor((width + gap + 1e-9) / (photo_width + gap)))
            rows = max(0, math.floor((height + gap + 1e-9) / (photo_height + gap)))
            candidates.append(_Grid(
                paper_width, paper_height, photo_width, photo_height, columns, rows, direction, rotated,
            ))
    return max(candidates, key=lambda grid: (grid.capacity, not grid.rotated, grid.orientation == "portrait"))


def _draw_cut_marks(
    document: canvas.Canvas, x: float, y: float, width: float, height: float, length: float,
) -> None:
    """Draw outward-facing segments in the white space beside each corner."""
    for corner_x, dx in ((x, -1), (x + width, 1)):
        for corner_y, dy in ((y, -1), (y + height, 1)):
            start_x = corner_x + dx * _MARK_OFFSET
            start_y = corner_y + dy * _MARK_OFFSET
            document.line(start_x, corner_y, start_x + dx * length, corner_y)
            document.line(corner_x, start_y, corner_x, start_y + dy * length)


def layout_photo(
    source: Path, destination: Path, spec: dict, *, max_pixels: int = 40_000_000,
) -> dict:
    if source.resolve() == destination.resolve():
        raise ValueError("Photo layout must have a distinct destination")
    paper = spec.get("paper")
    width = spec.get("photoWidthMm")
    height = spec.get("photoHeightMm")
    count = spec.get("count")
    margins = spec.get("marginMm", [3, 3, 3, 3])
    gap = spec.get("gapMm", 2)
    orientation = spec.get("orientation", "auto")
    rotate = spec.get("rotatePhotos", True)
    cut_marks = spec.get("cutMarks", True)
    if (
        not isinstance(paper, str) or paper not in _PAPERS
        or not _millimetres(width, 400, minimum=1) or not _millimetres(height, 400, minimum=1)
        or type(count) is not int or not 1 <= count <= 99
        or not isinstance(margins, (tuple, list)) or len(margins) != 4
        or not all(_millimetres(value, 297) for value in margins)
        or not _millimetres(gap, 297)
        or orientation not in ("portrait", "landscape", "auto")
        or type(rotate) is not bool or type(cut_marks) is not bool
    ):
        raise DocumentError("INVALID_PHOTO_LAYOUT", "请检查纸型、照片毫米尺寸、张数、边距和间距。")

    warnings = []
    mark_length = 0.0
    if cut_marks:
        mark_length = _MARK_LENGTH
        if count > 1:
            mark_length = min(mark_length, gap / 2 - _MARK_OFFSET - _MARK_STROKE / 2)
        if mark_length < _MIN_MARK_LENGTH:
            mark_length = 0.0
            warnings.append("PHOTO_CUT_MARKS_TOO_CLOSE")
    clearance = _MARK_OFFSET + mark_length + _MARK_STROKE / 2 if mark_length else 0.0
    grid = _choose_grid(
        paper_size_mm(_PAPERS[paper][1]), (width, height), margins, gap, orientation, rotate, clearance,
    )
    if grid.capacity < count:
        raise DocumentError(
            "PHOTO_LAYOUT_NO_FIT",
            f"当前纸型和设置最多可排 {grid.capacity} 张，请调整张数、边距、间距或裁切线。",
        )

    top, right, bottom, left = margins
    usable_width = grid.paper_width - left - right
    usable_height = grid.paper_height - top - bottom
    rows = (count + grid.columns - 1) // grid.columns
    grid_height = rows * grid.photo_height + (rows - 1) * gap
    grid_top = bottom + (usable_height + grid_height) / 2
    with open_photo(source, max_pixels=max_pixels) as image:
        # Pixel sizes rounded to the nearest integers can differ from the
        # requested aspect by up to half a sample along both dimensions.
        mismatch = abs(image.width * height - image.height * width)
        if mismatch > (width + height) / 2 + 1e-9:
            raise DocumentError("PHOTO_ASPECT_MISMATCH", "请先按目标比例裁剪或留白，然后再进行相纸排版。")
        scale = min(width / image.width, height / image.height)
        image_width, image_height = image.width * scale, image.height * scale
        dpi = 25.4 / scale
        if image.width + 0.5 < width * 300 / 25.4 or image.height + 0.5 < height * 300 / 25.4:
            warnings.append("PHOTO_LOW_DPI")

        document = canvas.Canvas(
            str(destination), pagesize=(grid.paper_width * POINTS_PER_MM, grid.paper_height * POINTS_PER_MM),
            invariant=True, pageCompression=1,
        )
        document.setTitle("Print Studio · Photo Sheet")
        # Use one form and one native-resolution image for every copy.
        document.beginForm("Photo", 0, 0, width * POINTS_PER_MM, height * POINTS_PER_MM)
        document.drawImage(
            ImageReader(image), (width - image_width) / 2 * POINTS_PER_MM,
            (height - image_height) / 2 * POINTS_PER_MM,
            image_width * POINTS_PER_MM, image_height * POINTS_PER_MM, mask="auto",
        )
        document.endForm()
        for row in range(rows):
            columns = min(grid.columns, count - row * grid.columns)
            row_width = columns * grid.photo_width + (columns - 1) * gap
            row_left = left + (usable_width - row_width) / 2
            y = grid_top - grid.photo_height - row * (grid.photo_height + gap)
            for column in range(columns):
                x = row_left + column * (grid.photo_width + gap)
                document.saveState()
                document.translate((x + (grid.photo_width if grid.rotated else 0)) * POINTS_PER_MM, y * POINTS_PER_MM)
                if grid.rotated:
                    document.rotate(90)
                document.doForm("Photo")
                document.restoreState()
                if mark_length:
                    document.saveState()
                    document.scale(POINTS_PER_MM, POINTS_PER_MM)
                    document.setLineWidth(_MARK_STROKE)
                    _draw_cut_marks(document, x, y, grid.photo_width, grid.photo_height, mark_length)
                    document.restoreState()
        document.showPage()
        document.save()

    return {
        "mime": "application/pdf", "pageCount": 1, "placedCount": count, "capacity": grid.capacity,
        "paperWidthMm": grid.paper_width, "paperHeightMm": grid.paper_height,
        "orientation": grid.orientation, "rotatedPhotos": grid.rotated,
        "rows": rows, "columns": min(count, grid.columns),
        "effectiveDpi": round(dpi, 1), "cutMarks": bool(mark_length), "warnings": warnings,
    }
