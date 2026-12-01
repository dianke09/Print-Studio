from contextlib import closing
from pathlib import Path
from random import Random

import pikepdf
import pypdfium2
import pytest
from PIL import Image
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from hub.documents import operations
from hub.documents.operations import pdf_operation
from hub.documents.pdf import DocumentError, inspect_pdf


def _pages(path: Path, widths: list[int], *, signed=False, unit=1) -> None:
    with pikepdf.Pdf.new() as document:
        for width in widths:
            page = document.add_blank_page(page_size=(width, 144))
            if unit != 1:
                page.obj["/UserUnit"] = unit
        if signed:
            document.Root["/Perms"] = pikepdf.Dictionary()
        document.save(path)


def _output(path: Path) -> Path:
    path.mkdir()
    return path


def _page_widths(path: Path) -> list[float]:
    with pikepdf.open(path) as document:
        return [float(page.mediabox[2]) for page in document.pages]


def test_merge_respects_source_order_and_warns_about_signatures(tmp_path):
    first, second = tmp_path / "first.pdf", tmp_path / "second.pdf"
    _pages(first, [101, 102], signed=True)
    _pages(second, [201])
    snapshots = [path.read_bytes() for path in (first, second)]
    target = _output(tmp_path / "merged")

    result = pdf_operation([second, first], target, {"action": "merge"})

    assert _page_widths(target / "1.pdf") == [201, 101, 102]
    assert result["files"][0]["pageCount"] == 3
    assert result["warnings"] == ["PDF_SIGNATURE_MAY_CHANGE"]
    assert [path.read_bytes() for path in (first, second)] == snapshots


def test_extract_split_and_organize_preserve_page_objects(tmp_path):
    source = tmp_path / "source.pdf"
    _pages(source, [101, 102, 103, 104])
    extract = _output(tmp_path / "extract")
    split = _output(tmp_path / "split")
    organize = _output(tmp_path / "organize")
    assert pdf_operation([source], extract, {"action": "extract", "pages": "４、2"})["files"][0]["pageCount"] == 2
    assert _page_widths(extract / "1.pdf") == [102, 104]

    grouped = pdf_operation([source], split, {"action": "split", "groups": ["3-4", "1-2"]})
    assert [_page_widths(split / result["fileName"]) for result in grouped["files"]] == [
        [103, 104], [101, 102],
    ]

    pdf_operation([source], organize, {"action": "organize", "pageOrder": [
        {"page": 4, "rotation": 90}, {"page": 2, "rotation": 270},
    ]})
    assert _page_widths(organize / "1.pdf") == [104, 102]
    assert [page.rotation for page in inspect_pdf(organize / "1.pdf").pages] == [90, 270]


def test_rasterization_respects_physical_units_and_dpi(tmp_path):
    source = tmp_path / "source.pdf"
    _pages(source, [72, 96], unit=2)
    for format_, extension in (("png", "png"), ("jpeg", "jpg")):
        dest = _output(tmp_path / extension)
        result = pdf_operation([source], dest, {
            "action": "pdf-to-image", "pages": "1-2", "dpi": 72, "format": format_,
        })
        assert [(file["widthPx"], file["heightPx"]) for file in result["files"]] == [(144, 288), (192, 288)]
        with Image.open(dest / f"2.{extension}") as image:
            assert image.size == (192, 288)
            assert image.info["dpi"] == pytest.approx((72, 72), abs=0.01)


def test_images_to_pdf_applies_paper_margins_and_image_order(tmp_path):
    first, second = tmp_path / "first.png", tmp_path / "second.jpg"
    Image.new("RGBA", (200, 100), (255, 0, 0, 128)).save(first)
    Image.new("RGB", (100, 300), "blue").save(second)
    dest = _output(tmp_path / "paper")
    result = pdf_operation([first, second], dest, {
        "action": "images-to-pdf", "paper": "a4", "resizeMode": "fill", "marginMm": [10, 8, 6, 4],
        "quality": 88,
    })
    assert result["files"][0]["pageCount"] == 2
    page = inspect_pdf(dest / "1.pdf").pages[0]
    assert (page.width_pt, page.height_pt) == pytest.approx((210 * 72 / 25.4, 297 * 72 / 25.4), abs=0.001)
    with pypdfium2.PdfDocument(dest / "1.pdf") as document:
        colors = []
        for index in range(2):
            with closing(document[index]) as rendered, closing(rendered.render(scale=0.25)) as bitmap:
                image = bitmap.to_pil().convert("RGB")
                assert image.getpixel((0, 0)) == (255, 255, 255)
                colors.append(image.getpixel((image.width // 2, image.height // 2)))
    assert colors[0] == pytest.approx((255, 127, 127), abs=5)
    assert colors[1] == pytest.approx((0, 0, 255), abs=5)


def test_compression_reencodes_large_direct_images_without_rasterizing_text(tmp_path):
    source = tmp_path / "original.pdf"
    photo = Image.frombytes("RGB", (800, 600), Random(2).randbytes(800 * 600 * 3))
    original = canvas.Canvas(str(source), pagesize=(220, 220))
    original.drawImage(ImageReader(photo), 10, 20, 144, 108)
    original.drawString(10, 175, "Selectable vector text")
    original.save()
    original_data = source.read_bytes()
    dest = _output(tmp_path / "compressed")
    result = pdf_operation([source], dest, {"action": "compress", "dpi": 120, "quality": 80})
    assert not result["warnings"]
    compressed = dest / "1.pdf"
    assert compressed.stat().st_size < source.stat().st_size
    assert source.read_bytes() == original_data
    with pikepdf.open(compressed) as pdf:
        image, = pdf.pages[0].images.values()
        assert (image.Width, image.Height) == (240, 180)
    with pypdfium2.PdfDocument(compressed) as doc:
        with closing(doc[0]) as page, closing(page.get_textpage()) as text:
            assert "Selectable vector text" in text.get_text_range()


def test_compression_without_gain_keeps_original_bytes(tmp_path):
    source = tmp_path / "compacted.pdf"
    with pikepdf.Pdf.new() as document:
        document.add_blank_page()
        document.save(source, object_stream_mode=pikepdf.ObjectStreamMode.generate)
    dest = _output(tmp_path / "compressed")
    result = pdf_operation([source], dest, {"action": "compress"})
    assert result["warnings"] == ["PDF_COMPRESSION_NO_GAIN"]
    assert (dest / "1.pdf").read_bytes() == source.read_bytes()


def test_limits_and_invalid_selections_leave_no_output(tmp_path, monkeypatch):
    source = tmp_path / "source.pdf"
    _pages(source, [101] * 21)
    dest = _output(tmp_path / "out")
    for spec, pixels, code in (
        ({"action": "organize", "pageOrder": [{"page": 1}, {"page": 1}]}, 40_000_000, "INVALID_PDF_OPERATION"),
        ({"action": "pdf-to-image"}, 40_000_000, "PDF_OUTPUT_LIMIT"),
        ({"action": "pdf-to-image", "pages": "1", "dpi": 144}, 5_000, "PDF_OUTPUT_LIMIT"),
    ):
        with pytest.raises(DocumentError) as rejected:
            pdf_operation([source], dest, spec, max_pixels=pixels)
        assert rejected.value.code == code
        assert not list(dest.iterdir())

    probe = _output(tmp_path / "probe")
    pdf_operation([source], probe, {"action": "extract", "pages": "1"})
    monkeypatch.setattr(operations, "_MAX_OUTPUT_BYTES", (probe / "1.pdf").stat().st_size)
    with pytest.raises(DocumentError) as large:
        pdf_operation([source], dest, {"action": "split", "groups": ["1", "2"]})
    assert large.value.code == "PDF_OUTPUT_LIMIT"
    assert not list(dest.iterdir())
