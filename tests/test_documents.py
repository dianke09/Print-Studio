from __future__ import annotations

import json
import subprocess
import sys
from io import BytesIO
from pathlib import Path

import pikepdf
import pytest
from PIL import Image, ImageChops
from reportlab.pdfgen import canvas

from hub.documents import (
    DocumentError,
    canonicalize_image,
    canonicalize_pdf,
    compose_print_ready,
    generate_calibration,
    generate_fixture,
    inspect_pdf,
    render_pdf_page,
)
from hub.documents.printing import POINTS_PER_MM, parse_page_range

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
SAMPLE = FIXTURES / "p0-print-a4.pdf"


def test_page_ranges_use_original_page_numbers_and_normalize_punctuation():
    assert parse_page_range(" １－３，５、３ ", 6) == [1, 2, 3, 5]
    assert parse_page_range("奇数页", 6, order="desc") == [5, 3, 1]
    assert parse_page_range("偶数页", 5) == [2, 4]
    assert parse_page_range("all", 3) == [1, 2, 3]


@pytest.mark.parametrize("value", ["", "1,", "0", "2-1", "2-99", "1--5", "片段"])
def test_invalid_page_ranges(value):
    with pytest.raises(DocumentError, match="页码") as error:
        parse_page_range(value, 6)
    assert error.value.code == "INVALID_PAGE_RANGE"


def test_empty_page_filter_is_rejected():
    with pytest.raises(DocumentError) as error:
        parse_page_range("even", 1)
    assert error.value.code == "INVALID_PAGE_RANGE"


def test_fixture_generation_and_plain_canonicalization_preserve_bytes(tmp_path):
    original = tmp_path / "sample.pdf"
    canonical = tmp_path / "canonical.pdf"
    generate_fixture(original)
    original_data = original.read_bytes()
    assert original_data == SAMPLE.read_bytes()
    info = canonicalize_pdf(original, canonical)
    assert info.page_count == 6
    assert canonical.read_bytes() == original_data
    assert original.read_bytes() == original_data
    assert info.pages[0].width_pt == pytest.approx(210 * POINTS_PER_MM, abs=1e-3)


def test_pdf_password_is_required_and_only_the_derived_file_is_decrypted(tmp_path):
    encrypted = tmp_path / "encrypted.pdf"
    canonical = tmp_path / "canonical.pdf"
    with pikepdf.open(SAMPLE) as pdf:
        pdf.save(encrypted, encryption=pikepdf.Encryption(owner="owner-test", user="demo-password"))
    password_file = encrypted.read_bytes()
    with pytest.raises(DocumentError) as missing:
        canonicalize_pdf(encrypted, canonical)
    assert missing.value.code == "PDF_PASSWORD_REQUIRED"
    with pytest.raises(DocumentError) as wrong:
        canonicalize_pdf(encrypted, canonical, password="wrong")
    assert wrong.value.code == "PDF_PASSWORD_INVALID"
    assert not canonical.exists()
    assert canonicalize_pdf(encrypted, canonical, password="demo-password").encrypted
    assert not inspect_pdf(canonical).encrypted
    assert encrypted.read_bytes() == password_file


def test_reject_non_pdf_magic_and_source_page_limit(tmp_path):
    invalid = tmp_path / "spoof.pdf"
    invalid.write_text("not a pdf", encoding="utf-8")
    with pytest.raises(DocumentError) as error:
        inspect_pdf(invalid)
    assert error.value.code == "INVALID_FILE"
    with pytest.raises(DocumentError) as limit:
        inspect_pdf(SAMPLE, max_pages=5)
    assert limit.value.code == "PDF_PAGE_LIMIT"


def _face_sources(page):
    forms = page.resources.get("/XObject", {})
    return [stream.read_bytes() for _, stream in sorted(forms.items())]


def test_duplex_two_up_expands_collated_copies_and_inserts_blank_faces(tmp_path):
    ready = tmp_path / "print-ready.pdf"
    counts = compose_print_ready(
        SAMPLE,
        ready,
        {"pageRange": "1-3, 5-6", "duplex": "long", "nUp": 2, "copies": 2},
    )
    assert counts == {
        "contentPages": 5,
        "selectedPages": [1, 2, 3, 5, 6],
        "outputSides": 3,
        "readyPageCount": 8,
        "blankSides": 2,
        "sheetsPerCopy": 2,
        "totalSheets": 4,
        "submissionCopies": 1,
        "warnings": ["DUPLEX_COPY_SEPARATOR"],
    }
    expected = [[1, 2], [3, 5], [6], []] * 2
    with pikepdf.open(ready) as pdf:
        assert len(pdf.pages) == len(expected)
        for face, originals in zip(pdf.pages, expected, strict=True):
            contents = _face_sources(face)
            assert len(contents) == len(originals)
            assert all(
                f"(Source page {original})".encode() in content
                for original, content in zip(originals, contents, strict=True)
            )
        assert not pdf.pages[3].obj.Contents.read_bytes()
        assert not pdf.pages[-1].obj.Contents.read_bytes()

    with Image.open(BytesIO(render_pdf_page(ready, 1))) as preview:
        assert max(preview.size) == 360
        assert preview.getextrema() != ((255, 255),) * 3
    with Image.open(BytesIO(render_pdf_page(ready, 4))) as blank:
        assert ImageChops.difference(blank, Image.new("RGB", blank.size, "white")).getbbox() is None


def test_four_up_explicit_reverse_order_and_landscape_render(tmp_path):
    ready = tmp_path / "print-ready.pdf"
    counts = compose_print_ready(
        SAMPLE,
        ready,
        {"pageRange": "1-3,5", "pageOrder": "desc", "nUp": 4, "orientation": "landscape"},
    )
    assert counts["selectedPages"] == [5, 3, 2, 1]
    assert counts["outputSides"] == 1
    assert counts["totalSheets"] == 1
    size = inspect_pdf(ready).pages[0]
    assert size.width_pt == pytest.approx(297 * POINTS_PER_MM, abs=1e-3)
    assert size.height_pt == pytest.approx(210 * POINTS_PER_MM, abs=1e-3)
    with pikepdf.open(ready) as pdf:
        contents = _face_sources(pdf.pages[0])
        assert b"(Source page 5)" in contents[0]
        assert b"(Source page 1)" in contents[3]
    with Image.open(BytesIO(render_pdf_page(ready, 1, max_edge=1600))) as preview:
        assert preview.width == 1600
        assert preview.width > preview.height
    with pytest.raises(DocumentError) as error:
        render_pdf_page(ready, 2)
    assert error.value.code == "INVALID_PAGE_RANGE"


def test_non_collated_simplex_materializes_requested_order(tmp_path):
    ready = tmp_path / "print-ready.pdf"
    counts = compose_print_ready(SAMPLE, ready, {"pageRange": "1,3", "copies": 2, "collate": False})
    assert counts["totalSheets"] == 4
    with pikepdf.open(ready) as pdf:
        assert len(pdf.pages) == 4
        assert [part in _face_sources(page)[0] for page, part in zip(
            pdf.pages, [b"(Source page 1)"] * 2 + [b"(Source page 3)"] * 2, strict=True
        )] == [True] * 4


@pytest.mark.parametrize(
    "spec",
    [
        {"paper": "A3"},
        {"paper": "4R", "duplex": "long"},
        {"duplex": "short", "mediaType": "glossy"},
        {"duplex": "long", "collate": False},
        {"duplex": "long", "borderless": True},
    ],
)
def test_unsupported_media_spec_is_rejected(tmp_path, spec):
    with pytest.raises(DocumentError) as error:
        compose_print_ready(SAMPLE, tmp_path / "ready.pdf", spec)
    assert error.value.code == "UNSUPPORTED_MEDIA"


@pytest.mark.parametrize(
    ("paper", "expected_stock", "reference"),
    [
        ("A4", (210, 297), (100, 50)),
        ("4R", (101.6, 152.4), (60, 40)),
        ("om_photo-4r_102x152mm", (102, 152), (60, 40)),
    ],
)
def test_calibration_page_has_exact_media_box_and_rectangle(tmp_path, paper, expected_stock, reference):
    calibration = tmp_path / "calibration.pdf"
    ready = tmp_path / "ready.pdf"
    generate_calibration(calibration, paper)
    page = inspect_pdf(calibration).pages[0]
    assert (page.width_pt, page.height_pt) == pytest.approx(
        tuple(mm * POINTS_PER_MM for mm in expected_stock), abs=1e-3
    )
    with pikepdf.open(calibration) as pdf:
        rectangle = next(
            operands for operands, operator in pikepdf.parse_content_stream(pdf.pages[0]) if str(operator) == "re"
        )
        assert tuple(float(v) for v in rectangle[2:]) == pytest.approx(
            tuple(mm * POINTS_PER_MM for mm in reference), abs=1e-3
        )
    compose_print_ready(calibration, ready, {"paper": paper, "scale": "actual", "marginMm": [0, 0, 0, 0]})
    with pikepdf.open(ready) as pdf:
        transform = next(
            operands for operands, operator in pikepdf.parse_content_stream(pdf.pages[0]) if str(operator) == "cm"
        )
        assert tuple(float(v) for v in transform[:4]) == pytest.approx((1, 0, 0, 1), abs=1e-5)


def test_crop_box_and_rotated_pages_respect_geometry(tmp_path):
    source = tmp_path / "source.pdf"
    updated = tmp_path / "rotate.pdf"
    ready = tmp_path / "ready.pdf"
    doc = canvas.Canvas(str(source), pagesize=(200, 300))
    doc.drawString(35, 40, "Test rotation")
    doc.showPage()
    doc.drawString(35, 40, "Test landscape")
    doc.showPage()
    doc.save()
    with pikepdf.open(source) as pdf:
        pdf.pages[0].cropbox = pikepdf.Rectangle(20, 30, 180, 270)
        pdf.pages[0].trimbox = pikepdf.Rectangle(40, 45, 160, 255)
        pdf.pages[0].rotate(90, relative=False)
        pdf.save(updated)
    source_size = inspect_pdf(updated).pages
    assert (source_size[0].width_pt, source_size[0].height_pt, source_size[0].rotation) == (240, 160, 90)
    compose_print_ready(updated, ready, {"scale": "actual"})
    ready_size = inspect_pdf(ready).pages
    assert ready_size[0].width_pt > ready_size[0].height_pt
    assert ready_size[1].width_pt < ready_size[1].height_pt
    with pikepdf.open(ready) as pdf:
        form = pdf.pages[0].resources.XObject.Source1
        assert list(form.BBox) == [20, 30, 180, 270]


def test_image_conversion_keeps_pixels_and_upright_geometry(tmp_path):
    image = tmp_path / "camera.jpg"
    canonical = tmp_path / "canonical.pdf"
    pixels = Image.new("RGB", (120, 80), "blue")
    exif = pixels.getexif()
    exif[274] = 6
    pixels.save(image, exif=exif, dpi=(300, 300))
    info = canonicalize_image(image, canonical)
    assert (info.pages[0].width_pt, info.pages[0].height_pt) == pytest.approx((19.2, 28.8))
    with pikepdf.open(canonical) as pdf:
        [embedded] = pdf.pages[0].images.values()
        assert (embedded.Width, embedded.Height) == (80, 120)
    with pytest.raises(DocumentError) as error:
        canonicalize_image(image, canonical, max_pixels=5)
    assert error.value.code == "IMAGE_PIXEL_LIMIT"


def test_document_worker_protocol_reports_validation_errors(tmp_path):
    invalid = tmp_path / "bad.pdf"
    invalid.write_text("not a pdf", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "hub.documents.worker"],
        input=json.dumps({"action": "inspect_pdf", "source": str(invalid)}),
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    assert json.loads(result.stdout)["error"]["code"] == "INVALID_FILE"
    assert result.stderr == ""


def test_document_worker_respects_a_lower_inherited_output_limit(tmp_path):
    destination = tmp_path / "limited.pdf"
    entrypoint = """\
import resource
import runpy
resource.setrlimit(resource.RLIMIT_FSIZE, (1024, 1024))
runpy.run_module("hub.documents.worker", run_name="__main__")
"""
    result = subprocess.run(
        [sys.executable, "-c", entrypoint],
        input=json.dumps({
            "action": "canonicalize_pdf",
            "source": str(SAMPLE),
            "destination": str(destination),
        }),
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    assert json.loads(result.stdout)["error"]["code"] == "DOCUMENT_OUTPUT_LIMIT"
    assert destination.stat().st_size <= 1024
