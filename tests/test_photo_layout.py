from pathlib import Path

import pikepdf
import pytest
from PIL import Image

from hub.documents.pdf import DocumentError
from hub.documents.printing import POINTS_PER_MM
from hub.photo.layout import layout_photo


def _source(path: Path, size: tuple[int, int] = (295, 413)) -> Path:
    with Image.new("RGB", size, "#224466") as image:
        image.save(path, format="PNG")
    return path


def _spec(**overrides) -> dict:
    return {
        "paper": "4r-inch", "photoWidthMm": 25, "photoHeightMm": 35, "count": 1,
        "orientation": "portrait", "rotatePhotos": False, "cutMarks": False,
    } | overrides


def _placements(page: pikepdf.Page | pikepdf.Object) -> list[tuple[float, ...]]:
    placements = []
    for operands, op in pikepdf.parse_content_stream(page, "cm Do"):
        if str(op) == "cm":
            matrix = tuple(map(float, operands))
        else:
            placements.append(matrix)
    return placements


@pytest.mark.parametrize(
    ("paper", "millimetres"),
    [("a4", (210, 297)), ("4r-inch", (101.6, 152.4)), ("4r-metric", (102, 152)), ("5r", (127, 177.8))],
)
def test_precise_stock_and_native_image_samples(tmp_path, paper, millimetres):
    source = _source(tmp_path / "photo.png")
    destination = tmp_path / "sheet.pdf"
    result = layout_photo(source, destination, _spec(paper=paper))

    assert (result["paperWidthMm"], result["paperHeightMm"]) == millimetres
    assert (result["mime"], result["pageCount"], result["placedCount"]) == ("application/pdf", 1, 1)
    assert result["effectiveDpi"] == pytest.approx(299.7, abs=0.2)
    assert result["warnings"] == []
    with pikepdf.open(destination) as document:
        page, = document.pages
        assert tuple(map(float, page.MediaBox)) == pytest.approx(
            (0, 0, *(value * POINTS_PER_MM for value in millimetres)), abs=0.001,
        )
        form, = page.Resources.XObject.values()
        assert tuple(map(float, form.BBox)) == pytest.approx(
            (0, 0, 25 * POINTS_PER_MM, 35 * POINTS_PER_MM), abs=0.001,
        )
        image, = form.Resources.XObject.values()
        assert (image.Width, image.Height) == (295, 413)


def test_incomplete_row_is_centered_with_asymmetric_margins(tmp_path):
    source = _source(tmp_path / "photo.png")
    destination = tmp_path / "sheet.pdf"
    result = layout_photo(source, destination, _spec(count=5, marginMm=[3, 5, 7, 9]))

    assert (result["rows"], result["columns"], result["capacity"]) == (2, 3, 9)
    with pikepdf.open(destination) as document:
        page, = document.pages
        assert len(page.Resources.XObject) == 1
        positions = [(a / POINTS_PER_MM, b / POINTS_PER_MM) for *_, a, b in _placements(page)]
    for position, expected in zip(
        positions, [(13.3, 79.2), (40.3, 79.2), (67.3, 79.2), (26.8, 42.2), (53.8, 42.2)], strict=True,
    ):
        assert position == pytest.approx(expected, abs=0.001)


def test_rotate_repeated_photos_only_when_allowed(tmp_path):
    source = _source(tmp_path / "photo.png", size=(413, 295))
    destination = tmp_path / "sheet.pdf"
    specification = _spec(photoWidthMm=35, photoHeightMm=25, count=11)
    with pytest.raises(DocumentError) as error:
        layout_photo(source, destination, specification)
    assert error.value.code == "PHOTO_LAYOUT_NO_FIT"

    result = layout_photo(source, destination, specification | {"rotatePhotos": True})
    assert (result["capacity"], result["placedCount"], result["rotatedPhotos"]) == (12, 11, True)
    with pikepdf.open(destination) as document:
        placements = _placements(document.pages[0])
        assert len(placements) == 11
        assert all(matrix[:4] == pytest.approx((0, 1, -1, 0)) for matrix in placements)


def test_rounding_is_contained_without_stretching_or_resampling(tmp_path):
    source = _source(tmp_path / "photo.png", size=(260, 378))
    destination = tmp_path / "sheet.pdf"
    layout_photo(source, destination, _spec(photoWidthMm=22, photoHeightMm=32))
    with pikepdf.open(destination) as document:
        form, = document.pages[0].Resources.XObject.values()
        image, = form.Resources.XObject.values()
        matrix, = _placements(form)
        draw_width, _, _, draw_height, _, _ = matrix
        assert draw_width / draw_height == pytest.approx(260 / 378, abs=1e-5)
        assert draw_width == pytest.approx(22 * POINTS_PER_MM, abs=0.001)
        assert draw_height <= 32 * POINTS_PER_MM
        assert (image.Width, image.Height) == (260, 378)

    square = _source(tmp_path / "square.png", size=(300, 300))
    with pytest.raises(DocumentError) as error:
        layout_photo(square, tmp_path / "invalid.pdf", _spec())
    assert error.value.code == "PHOTO_ASPECT_MISMATCH"


def test_cut_marks_are_outside_the_trim_rect_and_within_printable_area(tmp_path):
    source = _source(tmp_path / "photo.png")
    destination = tmp_path / "sheet.pdf"
    result = layout_photo(source, destination, _spec(count=2, cutMarks=True))
    assert result["cutMarks"] is True
    with pikepdf.open(destination) as document:
        page, = document.pages
        trim_positions = [(x / POINTS_PER_MM, y / POINTS_PER_MM) for *_, x, y in _placements(page)]
        points = [tuple(map(float, instruction.operands)) for instruction in pikepdf.parse_content_stream(page, "m l")]
    assert len(points) == 32
    for (x1, y1), (x2, y2) in zip(points[::2], points[1::2], strict=True):
        assert 3 <= min(x1, x2) <= max(x1, x2) <= 101.6 - 3
        assert 3 <= min(y1, y2) <= max(y1, y2) <= 152.4 - 3
        for x, y in trim_positions:
            assert (
                max(x1, x2) < x or min(x1, x2) > x + 25
                or max(y1, y2) < y or min(y1, y2) > y + 35
            )

    close = layout_photo(source, destination, _spec(count=2, gapMm=0, cutMarks=True))
    assert close["cutMarks"] is False
    assert close["warnings"] == ["PHOTO_CUT_MARKS_TOO_CLOSE"]


def test_bad_options_and_insufficient_pixels(tmp_path):
    source = _source(tmp_path / "photo.png", size=(50, 70))
    destination = tmp_path / "sheet.pdf"
    for options in ({"count": True}, {"marginMm": [1, 3]}, {"gapMm": float("nan")}, {"paper": "4r"}):
        with pytest.raises(DocumentError) as error:
            layout_photo(source, destination, _spec(**options))
        assert error.value.code == "INVALID_PHOTO_LAYOUT"

    result = layout_photo(source, destination, _spec())
    assert result["warnings"] == ["PHOTO_LOW_DPI"]
    with pytest.raises(DocumentError) as error:
        layout_photo(source, destination, _spec(), max_pixels=3499)
    assert error.value.code == "IMAGE_PIXEL_LIMIT"
