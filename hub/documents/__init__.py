"""PDF ingest, rendering, and print-ready composition."""

from .pdf import (
    DocumentError,
    PdfInfo,
    canonicalize_image,
    canonicalize_pdf,
    inspect_pdf,
    render_pdf_page,
)
from .printing import compose_print_ready


def generate_fixture(destination):
    from .fixtures import generate_fixture as generate

    return generate(destination)


def generate_calibration(destination, paper="A4"):
    from .fixtures import generate_calibration as generate

    return generate(destination, paper)


__all__ = [
    "DocumentError",
    "PdfInfo",
    "canonicalize_image",
    "canonicalize_pdf",
    "compose_print_ready",
    "generate_calibration",
    "generate_fixture",
    "inspect_pdf",
    "render_pdf_page",
]
