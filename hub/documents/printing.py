"""Deterministic vector layout and sheet accounting for the P0 proof."""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Mapping
from pathlib import Path

import pikepdf

from .pdf import DocumentError, PdfPage, check_pdf, open_pdf, page_cropbox

POINTS_PER_MM = 72 / 25.4

_PAPER_SIZES_MM = {
    "iso_a4_210x297mm": (210, 297),
    "iso_a5_148x210mm": (148, 210),
    "iso_a6_105x148mm": (105, 148),
    "jis_b5_182x257mm": (182, 257),
    "jis_b6_128x182mm": (128, 182),
    "na_letter_8.5x11in": (215.9, 279.4),
    "na_index-4x6_4x6in": (101.6, 152.4),
    "om_photo-4r_102x152mm": (102, 152),
    "na_5x7_5x7in": (127, 177.8),
    "oe_photo-l_3.5x5in": (88.9, 127),
}

_PAPER_ALIASES = {
    "a4": "iso_a4_210x297mm",
    "a5": "iso_a5_148x210mm",
    "a6": "iso_a6_105x148mm",
    "b5(jis)": "jis_b5_182x257mm",
    "b6(jis)": "jis_b6_128x182mm",
    "letter": "na_letter_8.5x11in",
    "4r": "na_index-4x6_4x6in",
    "5r": "na_5x7_5x7in",
    "photo-l": "oe_photo-l_3.5x5in",
}
_PAGE_RANGE_PUNCTUATION = str.maketrans({"、": ",", "；": ",", ";": ",", "–": "-", "—": "-", "−": "-"})
_PAGE_RANGE_LABELS = {"所有": "all", "全部": "all", "奇数页": "odd", "奇页": "odd", "偶数页": "even", "偶页": "even"}
_PAGE_RANGE_ITEM = re.compile(r"([0-9]{1,5})(?:\s*-\s*([0-9]{1,5}))?")


def paper_size_mm(paper: str) -> tuple[float, float]:
    key = unicodedata.normalize("NFKC", paper).strip().lower() if isinstance(paper, str) else ""
    try:
        return _PAPER_SIZES_MM[_PAPER_ALIASES.get(key, key)]
    except KeyError as exc:
        raise DocumentError("UNSUPPORTED_MEDIA", "此纸型不在当前可选范围内。") from exc


def parse_page_range(value: str, page_count: int, *, order: str = "asc") -> list[int]:
    if not isinstance(value, str) or len(value) > 3000:
        raise DocumentError("INVALID_PAGE_RANGE", "请输入页码或区间，例如 1-3,5。")
    normalized = unicodedata.normalize("NFKC", value).translate(_PAGE_RANGE_PUNCTUATION).strip().lower()
    normalized = _PAGE_RANGE_LABELS.get(normalized, normalized)
    if normalized == "all":
        selected = set(range(1, page_count + 1))
    elif normalized == "odd":
        selected = set(range(1, page_count + 1, 2))
    elif normalized == "even":
        selected = set(range(2, page_count + 1, 2))
    else:
        selected = set()
        for item in normalized.split(","):
            match = _PAGE_RANGE_ITEM.fullmatch(item.strip())
            if not match:
                raise DocumentError("INVALID_PAGE_RANGE", "请输入页码或区间，例如 1-3,5。")
            start, end = int(match[1]), int(match[2] or match[1])
            if not 1 <= start <= end <= page_count:
                raise DocumentError("INVALID_PAGE_RANGE", f"页码须按从小到大的区间填写，范围为 1–{page_count}。")
            selected.update(range(start, end + 1))
    if not selected:
        raise DocumentError("INVALID_PAGE_RANGE", "没有选中任何页面。")
    return sorted(selected, reverse=order == "desc")


def _choice(value: object, allowed: set, label: str):
    if not isinstance(value, (str, int)) or isinstance(value, bool) or value not in allowed:
        raise DocumentError("INVALID_PRINT_SPEC", f"{label}参数不受支持。")
    return value


def _finite_number(value: object) -> bool:
    return type(value) in {int, float} and -1e100 <= value <= 1e100


def _margins(value: object) -> tuple[float, ...]:
    if (
        not isinstance(value, (tuple, list))
        or len(value) != 4
        or not all(_finite_number(margin) and margin >= 0 for margin in value)
    ):
        raise DocumentError("INVALID_PRINT_SPEC", "页边距须为上、右、下、左四个非负毫米数值。")
    return tuple(margin * POINTS_PER_MM for margin in value)


def _cell(
    index: int,
    page_size: tuple[float, float],
    margins: tuple[float, ...],
    grid: tuple[int, int],
) -> pikepdf.Rectangle:
    width, height = page_size
    top, right, bottom, left = margins
    columns, rows = grid
    gap = 3 * POINTS_PER_MM
    cell_width = (width - left - right - gap * (columns - 1)) / columns
    cell_height = (height - top - bottom - gap * (rows - 1)) / rows
    if cell_width <= 0 or cell_height <= 0:
        raise DocumentError("INVALID_PRINT_SPEC", "边距占用了所有可打印区域，请缩小边距。")
    row, column = divmod(index, columns)
    x = left + column * (cell_width + gap)
    y = height - top - (row + 1) * cell_height - row * gap
    return pikepdf.Rectangle(x, y, x + cell_width, y + cell_height)


def _place(
    page: pikepdf.Page,
    source_page: pikepdf.Page,
    source_size: PdfPage,
    cell: pikepdf.Rectangle,
    position: int,
    scale_mode: str,
    scale_percent: float,
) -> bool:
    # qpdf uses TrimBox to create the Form's bounding box. The preview uses
    # the visible CropBox, so use the same region for printing.
    source_page.trimbox = page_cropbox(source_page)
    form = source_page.as_form_xobject(handle_transformations=True)
    name = page.add_resource(form, pikepdf.Name.XObject, name=pikepdf.Name(f"/Source{position + 1}"))
    target = cell
    fit = scale_mode == "fit"
    clipped = False
    if not fit:
        item_width = source_size.width_pt * scale_percent / 100
        item_height = source_size.height_pt * scale_percent / 100
        clipped = item_width > cell.width + 0.01 or item_height > cell.height + 0.01
        x = cell.llx + (cell.width - item_width) / 2
        y = cell.lly + (cell.height - item_height) / 2
        target = pikepdf.Rectangle(x, y, x + item_width, y + item_height)
    res = page.calc_form_xobject_placement(
        page.resources.XObject[name],
        name,
        target,
        allow_shrink=scale_mode != "actual",
        allow_expand=scale_mode != "actual",
    )
    clip = f"q {cell.llx:.8f} {cell.lly:.8f} {cell.width:.8f} {cell.height:.8f} re W n\n"
    page.contents_add(clip.encode("ascii") + res + b"\nQ\n")
    return clipped


def compose_print_ready(source: Path, destination: Path, spec: Mapping, *, max_pages: int = 300) -> dict:
    if source.resolve() == destination.resolve():
        raise ValueError("PrintReady PDF must have a distinct destination")
    if not isinstance(spec, Mapping):
        raise DocumentError("INVALID_PRINT_SPEC", "打印参数格式不正确。")

    copies = spec.get("copies", 1)
    collate = spec.get("collate", True)
    if type(copies) is not int or not 1 <= copies <= 99 or type(collate) is not bool:
        raise DocumentError("INVALID_PRINT_SPEC", "份数须为 1–99 的整数，并指定是否逐份打印。")
    duplex = _choice(spec.get("duplex", "simplex"), {"simplex", "long", "short"}, "单双面")
    n_up = _choice(spec.get("nUp", 1), {1, 2, 4}, "拼版")
    order = _choice(spec.get("pageOrder", "asc"), {"asc", "desc"}, "页序")
    orientation = _choice(spec.get("orientation", "auto"), {"auto", "portrait", "landscape"}, "方向")
    scale_mode = _choice(spec.get("scale", "fit"), {"fit", "actual", "custom"}, "缩放")
    scale_percent = spec.get("scalePercent", 100) if scale_mode == "custom" else 100
    if not _finite_number(scale_percent) or not 0.1 <= scale_percent <= 400:
        raise DocumentError("INVALID_PRINT_SPEC", "自定义缩放须介于 0.1% 和 400%。")
    margins = _margins(spec.get("marginMm", [5, 5, 5, 5]))
    paper_mm = paper_size_mm(spec.get("paper", "A4"))
    borderless = spec.get("borderless", False)
    if type(borderless) is not bool:
        raise DocumentError("INVALID_PRINT_SPEC", "无边距参数格式不正确。")
    media_type = spec.get("mediaType", "plain")
    if not isinstance(media_type, str) or not media_type:
        raise DocumentError("INVALID_PRINT_SPEC", "介质参数格式不正确。")
    if duplex != "simplex" and (
        paper_mm != (210, 297) or not collate or borderless or media_type not in {"plain", "recycled"}
    ):
        raise DocumentError("UNSUPPORTED_MEDIA", "双面仅支持 A4 普通纸或再生纸，须有边距并逐份打印。")

    with open_pdf(source) as pdf, pikepdf.Pdf.new() as output:
        info = check_pdf(pdf, max_pages)
        selected = parse_page_range(spec.get("pageRange", "all"), info.page_count, order=order)
        first = info.pages[selected[0] - 1]
        landscape = orientation == "landscape" or (orientation == "auto" and first.width_pt > first.height_pt)
        portrait_sheet = tuple(dimension * POINTS_PER_MM for dimension in paper_mm)
        sheet = portrait_sheet[::-1] if landscape else portrait_sheet
        individual_orientation = orientation == "auto" and n_up == 1 and duplex == "simplex"
        grid = {1: (1, 1), 2: (2, 1) if landscape else (1, 2), 4: (2, 2)}[n_up]
        cells = [_cell(index, sheet, margins, grid) for index in range(n_up)]

        # Include printable annotation appearances, including filled forms,
        # without carrying active page annotations into the final PDF.
        pdf.generate_appearance_streams()
        pdf.flatten_annotations("print")

        clipped = False
        for start in range(0, len(selected), n_up):
            face_sheet, face_cells = sheet, cells
            if individual_orientation:
                item = info.pages[selected[start] - 1]
                face_sheet = portrait_sheet[::-1] if item.width_pt > item.height_pt else portrait_sheet
                face_cells = [_cell(0, face_sheet, margins, grid)]
            face = output.add_blank_page(page_size=face_sheet)
            face.cropbox = face.mediabox
            for index, number in enumerate(selected[start : start + n_up]):
                original = pdf.pages[number - 1]
                cropped = _place(
                    face, original, info.pages[number - 1], face_cells[index], index, scale_mode, scale_percent
                )
                clipped = clipped or cropped

        sides = len(output.pages)
        printable = list(output.pages)
        double = duplex != "simplex"
        separator = double and sides % 2 == 1 and copies > 1
        blank_sides = 0
        if collate and copies > 1:
            for copy_number in range(copies):
                if copy_number:
                    output.pages.extend(printable)
                if separator:
                    blank = output.add_blank_page(page_size=sheet)
                    blank.cropbox = blank.mediabox
                    blank_sides += 1
        elif copies > 1:
            # The output is already materialized. Force a single spooler copy
            # and order duplicates by side for simplex non-collated printing.
            del output.pages[:]
            for face in printable:
                output.pages.extend([face] * copies)

        output.save(destination, min_version=pdf.pdf_version, deterministic_id=True)

    warnings = list(info.warnings)
    if clipped:
        warnings.append("CONTENT_CLIPPED_TO_PRINTABLE_AREA")
    if borderless:
        warnings.append("BORDERLESS_DRIVER_EXPANSION")
    if blank_sides:
        warnings.append("DUPLEX_COPY_SEPARATOR")
    sheets = math.ceil(sides / 2) if double else sides
    return {
        "contentPages": len(selected),
        "selectedPages": selected,
        "outputSides": sides,
        "readyPageCount": sides * copies + blank_sides,
        "blankSides": blank_sides,
        "sheetsPerCopy": sheets,
        "totalSheets": sheets * copies,
        "submissionCopies": 1,
        "warnings": warnings,
    }
