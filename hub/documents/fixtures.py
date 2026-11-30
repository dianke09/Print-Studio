"""Reproduce the non-personal, vector-only P0 acceptance PDFs."""

from __future__ import annotations

import argparse
from pathlib import Path

from reportlab.lib import colors
from reportlab.pdfgen import canvas

from .pdf import render_pdf_page
from .printing import POINTS_PER_MM as MM
from .printing import paper_size_mm


def _canvas(destination: Path, paper: str, title: str) -> tuple[canvas.Canvas, float, float]:
    width, height = (dimension * MM for dimension in paper_size_mm(paper))
    document = canvas.Canvas(str(destination), pagesize=(width, height), invariant=True)
    document.setTitle(title)
    document.setAuthor("Print Studio P0")
    return document, width, height


def _arrow(document: canvas.Canvas, x: float, y: float) -> None:
    document.setLineWidth(1.5)
    document.line(x, y, x, y + 26)
    document.line(x, y + 26, x - 9, y + 17)
    document.line(x, y + 26, x + 9, y + 17)
    document.setFont("Helvetica-Bold", 12)
    document.drawCentredString(x, y + 33, "TOP")


def _ruler(document: canvas.Canvas, x: float, y: float, length_mm: int, *, vertical: bool = False) -> None:
    document.saveState()
    document.translate(x, y)
    if vertical:
        document.rotate(90)
    document.setLineWidth(0.5)
    document.line(0, 0, length_mm * MM, 0)
    for offset in range(length_mm + 1):
        tick = 3 if offset % 10 == 0 else 2 if offset % 5 == 0 else 1
        document.line(offset * MM, 0, offset * MM, -tick * MM)
    document.setFont("Helvetica", 7)
    document.drawString(0, -6 * MM, "0")
    document.drawRightString(length_mm * MM, -6 * MM, f"{length_mm} mm")
    document.restoreState()


def generate_fixture(destination: Path) -> None:
    document, width, height = _canvas(destination, "A4", "P0 A4 print and orientation check")
    color_samples = [
        ("R", colors.red),
        ("G", colors.green),
        ("B", colors.blue),
        ("K", colors.black),
    ]
    for number in range(1, 7):
        document.setFont("Helvetica-Bold", 14)
        document.drawString(18 * MM, height - 20 * MM, "PRINT STUDIO  /  A4 P0")
        document.setFont("Helvetica", 10)
        document.drawRightString(width - 18 * MM, height - 20 * MM, f"A4  /  {number} of 6")
        _arrow(document, width / 2, height - 48 * MM)
        document.setFont("Helvetica-Bold", 144)
        document.drawCentredString(width / 2, height / 2 + 16 * MM, str(number))
        document.setFont("Helvetica", 12)
        document.drawCentredString(width / 2, height / 2 - 2 * MM, f"Source page {number}")
        block_gap = 26 * MM
        for index, (label, color) in enumerate(color_samples):
            center = width / 2 + (index - 1.5) * block_gap
            document.setFillColor(color)
            document.rect(center - 8 * MM, height / 2 - 27 * MM, 16 * MM, 16 * MM, fill=1, stroke=0)
            document.setFillColor(colors.black)
            document.drawCentredString(center, height / 2 - 33 * MM, label)

        _ruler(document, 22 * MM, 33 * MM, 100)
        _ruler(document, width - 29 * MM, 29 * MM, 50, vertical=True)
        document.drawString(18 * MM, 15 * MM, "A4 portrait  |  page order, duplex edge, color and scale")
        document.showPage()
    document.save()


def generate_calibration(destination: Path, paper: str = "A4") -> None:
    paper_width, paper_height = paper_size_mm(paper)
    if (paper_width, paper_height) == (210, 297):
        reference_width, reference_height = 100, 50
    else:
        reference_width, reference_height = 60, 40
    document, width, height = _canvas(destination, paper, "P0 physical size calibration")
    x = (width - reference_width * MM) / 2
    y = (height - reference_height * MM) / 2
    document.setLineWidth(0.35)
    document.rect(x, y, reference_width * MM, reference_height * MM, fill=0, stroke=1)
    _ruler(document, x, y - 3 * MM, reference_width)
    _ruler(document, x + reference_width * MM + 3 * MM, y, reference_height, vertical=True)
    document.setFont("Helvetica-Bold", 11)
    document.drawCentredString(width / 2, y + (reference_height + 9) * MM, "PRINT STUDIO  /  CALIBRATION")
    document.setFont("Helvetica", 8)
    document.drawCentredString(width / 2, y + (reference_height + 4) * MM, f"Reference: {reference_width} x {reference_height} mm")
    document.drawCentredString(width / 2, y - 17 * MM, f"Stock: {paper_width:g} x {paper_height:g} mm")
    document.drawCentredString(width / 2, y - 22 * MM, "Print at actual size, then measure between line centers.")
    document.showPage()
    document.save()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    args.directory.mkdir(parents=True, exist_ok=True)
    sample = args.directory / "p0-print-a4.pdf"
    generate_fixture(sample)
    (args.directory / "p0-album.png").write_bytes(render_pdf_page(sample, 1, max_edge=1000))
    generate_calibration(args.directory / "calibration-a4.pdf", "A4")
    generate_calibration(args.directory / "calibration-4r-inch.pdf", "4R")
    generate_calibration(args.directory / "calibration-4r-metric.pdf", "om_photo-4r_102x152mm")


if __name__ == "__main__":
    main()
