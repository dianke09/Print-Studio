from pathlib import Path

import pikepdf
import pytest
from PIL import Image, ImageDraw

from hub.documents import scanning
from hub.documents.pdf import DocumentError
from hub.documents.printing import POINTS_PER_MM
from hub.documents.scanning import detect_scan_edges, scan_photos


_FULL = [[0, 0], [1, 0], [1, 1], [0, 1]]
_CORNERS = [(105, 76), (549, 101), (462, 409), (73, 367)]


def _test_photo(path: Path, *, dark: bool = False) -> Path:
    with Image.new("RGB", (640, 480), "#e8e8e8" if dark else "#262626") as image:
        draw = ImageDraw.Draw(image)
        draw.polygon(_CORNERS, fill="#262626" if dark else "#e8e8e8")
        draw.rectangle((190, 180, 440, 210), fill="#b02050")
        image.save(path)
    return path


@pytest.mark.parametrize("dark", [False, True])
def test_detects_quadrilateral_against_light_or_dark_surroundings(tmp_path, dark):
    source = _test_photo(tmp_path / "photo.png", dark=dark)
    result = detect_scan_edges(source)
    assert result["detected"] is True
    assert result["warnings"] == []
    for found, (x, y) in zip(result["corners"], _CORNERS, strict=True):
        assert found == pytest.approx((x / 639, y / 479), abs=0.02)


def test_detection_uses_exif_upright_orientation(tmp_path):
    source = _test_photo(tmp_path / "upright.png")
    rotated = tmp_path / "oriented.jpg"
    with Image.open(source) as photo:
        exif = Image.Exif()
        exif[274] = 6
        photo.save(rotated, quality=96, exif=exif)
    result = detect_scan_edges(rotated)
    assert result["detected"] is True
    for found, (x, y) in zip(result["corners"], [_CORNERS[-1], *_CORNERS[:-1]], strict=True):
        assert found == pytest.approx((1 - y / 479, x / 639), abs=0.025)


def test_uncertain_edges_fall_back_to_the_full_photo(tmp_path):
    source = tmp_path / "ambiguous.png"
    with Image.new("RGB", (640, 480), "#424242") as image:
        draw = ImageDraw.Draw(image)
        draw.rectangle((30, 85, 265, 390), fill="#ebebeb")
        draw.rectangle((375, 85, 610, 390), fill="#ebebeb")
        image.save(source)
    assert detect_scan_edges(source) == {
        "corners": _FULL, "detected": False, "warnings": ["SCAN_EDGES_NOT_FOUND"],
    }
    result = scan_photos([source], tmp_path, {"pages": [{}]})
    assert result["warnings"] == ["SCAN_EDGES_NOT_FOUND"]


def _pixels(page: pikepdf.Page) -> Image.Image:
    image, = page.Resources.XObject.values()
    return pikepdf.PdfImage(image).as_pil_image()


def test_multi_page_scan_warps_rotates_and_preserves_source_order_and_color(tmp_path):
    first = _test_photo(tmp_path / "first.png")
    second = tmp_path / "second.png"
    with Image.new("RGB", (300, 450), (30, 200, 80)) as image:
        image.save(second)
    original = [path.read_bytes() for path in (first, second)]
    result = scan_photos([first, second], tmp_path, {
        "pages": [
            {"corners": [[x / 640, y / 480] for x, y in _CORNERS], "rotation": 90},
            {"corners": _FULL},
        ],
        "dpi": 200,
    })
    assert result == {
        "files": [{"fileName": "1.pdf", "mime": "application/pdf", "pageCount": 2, "warnings": []}],
        "warnings": [],
    }
    assert [path.read_bytes() for path in (first, second)] == original
    with pikepdf.open(tmp_path / "1.pdf") as pdf:
        assert len(pdf.pages) == 2
        corrected, solid = map(_pixels, pdf.pages)
        assert corrected.width < corrected.height
        assert corrected.getpixel((corrected.width // 2, corrected.height // 2))[0] > 140
        assert all(value > 190 for value in corrected.getpixel((8, 8)))
        assert solid.getpixel((150, 225)) == pytest.approx((30, 200, 80), abs=4)
        for page, photo in zip(pdf.pages, (corrected, solid), strict=True):
            assert tuple(map(float, page.MediaBox)) == pytest.approx(
                (0, 0, photo.width * 72 / 200, photo.height * 72 / 200), abs=0.001,
            )


@pytest.mark.parametrize(("paper", "size"), [("a4", (297, 210)), ("letter", (279.4, 215.9))])
def test_fixed_sheet_uses_exact_landscape_stock_without_upsampling(tmp_path, paper, size):
    photo = _test_photo(tmp_path / "photo.png")
    result = scan_photos(
        [photo], tmp_path, {"pages": [{"corners": _FULL, "filter": "gray"}], "paper": paper, "dpi": 300},
    )
    assert result["warnings"] == ["SCAN_LOW_RESOLUTION"]
    with pikepdf.open(tmp_path / "1.pdf") as pdf:
        page, = pdf.pages
        assert tuple(map(float, page.MediaBox)) == pytest.approx(
            (0, 0, *(dimension * POINTS_PER_MM for dimension in size)), abs=0.001,
        )
        assert _pixels(page).size == (640, 480)
        assert _pixels(page).mode == "L"


def test_shadow_filter_reduces_background_variation_and_bw_is_binary(tmp_path):
    source = tmp_path / "shadow.png"
    with Image.new("RGB", (320, 240)) as image:
        draw = ImageDraw.Draw(image)
        for x in range(image.width):
            level = 110 + x * 120 // image.width
            draw.line((x, 0, x, image.height), fill=(level,) * 3)
        draw.rectangle((140, 100, 190, 134), fill=(20, 45, 75))
        image.save(source)
    scan_photos([source, source], tmp_path, {
        "pages": [{"corners": _FULL, "filter": "shadow"}, {"corners": _FULL, "filter": "bw"}],
    })
    with pikepdf.open(tmp_path / "1.pdf") as pdf:
        shadow, binary = map(_pixels, pdf.pages)
        assert abs(shadow.getpixel((30, 40))[0] - shadow.getpixel((290, 40))[0]) < 15
        r, g, b = shadow.getpixel((164, 119))
        assert 0 <= r < g < b < 200
        assert binary.mode == "L"
        assert binary.getpixel((164, 119)) == 0
        assert binary.getpixel((30, 40)) == binary.getpixel((290, 40)) == 255


@pytest.mark.parametrize("corners", [
    [[0, 0], [1, 1], [1, 0], [0, 1]],
    [[0, 0], [1, 0], [1, 0], [0, 1]],
    [[0, 0], [0, 1], [1, 1], [1, 0]],
    [[0, 0], [1, 0], [1, 1], [float("nan"), 1]],
])
def test_rejects_invalid_corner_order_and_shapes(tmp_path, corners):
    source = _test_photo(tmp_path / "photo.png")
    with pytest.raises(DocumentError) as failure:
        scan_photos([source], tmp_path, {"pages": [{"corners": corners}]})
    assert failure.value.code == "INVALID_SCAN_CORNERS"
    assert not (tmp_path / "1.pdf").exists()


def test_scan_enforces_per_job_pixel_limit_and_leaves_no_partial_pdf(tmp_path, monkeypatch):
    source = _test_photo(tmp_path / "photo.png")
    monkeypatch.setattr(scanning, "_MAX_SOURCE_PIXELS", 400_000)
    with pytest.raises(DocumentError) as failure:
        scan_photos([source, source], tmp_path, {"pages": [{"corners": _FULL}, {"corners": _FULL}]})
    assert failure.value.code == "SCAN_PIXEL_LIMIT"
    assert not (tmp_path / "1.pdf").exists()
