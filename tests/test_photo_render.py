import random

import pytest
from PIL import Image, ImageCms

from hub.documents.pdf import DocumentError
from hub.photo.presets import get_presets
from hub.photo.render import open_photo, render_photo


def recipe(width, height, *, unit="px", format_="png", max_kb=None, **edits):
    return {
        "recipeVersion": 1,
        "outputSpec": {"unit": unit, "width": width, "height": height, "dpi": 300,
                       "format": format_, "maxKB": max_kb},
        **edits,
    }


def test_id_photo_preset_geometry_and_immutable_source(tmp_path):
    assert [(preset["pixelWidth"], preset["pixelHeight"]) for preset in get_presets()] == [
        (260, 378), (295, 413), (390, 567), (413, 531), (413, 626),
    ]
    source, output = tmp_path / "source.png", tmp_path / "result.png"
    Image.new("RGB", (500, 700), "green").save(source)
    original = source.read_bytes()
    metadata = render_photo(source, output, recipe(25, 35, unit="mm", background="#FFFFFF"))
    assert (metadata["widthPx"], metadata["heightPx"]) == (295, 413)
    assert (metadata["widthMm"], metadata["heightMm"], metadata["dpi"]) == (25, 35, 300)
    assert metadata["warnings"] == []
    assert source.read_bytes() == original
    with Image.open(output) as image:
        assert image.size == (295, 413)
        assert image.info["dpi"] == pytest.approx((300, 300), abs=0.01)


def test_exif_orientation_color_profile_and_metadata_are_applied_then_removed(tmp_path):
    source, output = tmp_path / "source.jpg", tmp_path / "result.png"
    exif = Image.Exif()
    exif[0x0112] = 6
    exif[0x013B] = "Private metadata"
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    Image.new("RGB", (40, 20), "red").save(source, exif=exif, icc_profile=profile)

    with open_photo(source) as decoded:
        assert decoded.size == (20, 40)
        assert not decoded.info
    first = render_photo(source, output, recipe(20, 40))
    assert first["effectiveDpi"] == 300
    with Image.open(output) as image:
        assert image.size == (20, 40)
        assert "exif" not in image.info and "icc_profile" not in image.info
        assert image.getpixel((10, 10))[0] >= 250
    repeat = tmp_path / "repeat.png"
    assert render_photo(source, repeat, recipe(20, 40)) == first
    assert repeat.read_bytes() == output.read_bytes()


def test_crop_rotation_flip_and_blue_background(tmp_path):
    source, output = tmp_path / "source.png", tmp_path / "result.png"
    image = Image.new("RGB", (3, 2))
    image.putdata([(255, 0, 0), (0, 255, 0), (255, 0, 255),
                   (255, 255, 0), (0, 255, 255), (255, 255, 255)])
    image.save(source)
    render_photo(source, output, recipe(4, 2, cropNormalized=[0, 0, 2 / 3, 1],
                                       rotation=90, flip=True, background="#0000FF"))
    with Image.open(output) as rendered:
        assert list(rendered.get_flattened_data()) == [
            (0, 0, 255), (255, 0, 0), (255, 255, 0), (0, 0, 255),
            (0, 0, 255), (0, 255, 0), (0, 255, 255), (0, 0, 255),
        ]


def test_mask_and_color_adjustments_preserve_semtransparent_source_alpha(tmp_path):
    source, mask, output = (tmp_path / name for name in ("source.png", "mask.png", "result.png"))
    Image.new("RGBA", (2, 1), (160, 80, 40, 128)).save(source)
    matte = Image.new("L", (2, 1))
    matte.putdata([128, 0])
    matte.save(mask)
    render_photo(source, output, recipe(2, 1, adjustments={"brightness": 0.5}), mask)
    with Image.open(output) as rendered:
        assert rendered.getpixel((0, 0)) == (80, 40, 20, 128)
        assert rendered.getpixel((1, 0)) == (0, 0, 0, 0)


@pytest.mark.parametrize(("mode", "corner_alpha", "effective"), [
    ("fit", 0, 300),
    ("fill", 255, 150),
    ("stretch", 255, 150),
])
def test_resize_modes_and_effective_dpi(tmp_path, mode, corner_alpha, effective):
    source, output = tmp_path / "source.png", tmp_path / "result.png"
    Image.new("RGB", (100, 50), "red").save(source)
    result = render_photo(source, output, recipe(100, 100, resizeMode=mode))
    assert result["effectiveDpi"] == effective
    assert result["warnings"] == (["LOW_EFFECTIVE_DPI"] if effective < 300 else [])
    with Image.open(output) as rendered:
        assert rendered.convert("RGBA").getpixel((0, 0))[3] == corner_alpha


def test_constrained_jpeg_preserves_pixels_or_explains_failure(tmp_path):
    source, output = tmp_path / "source.png", tmp_path / "result.jpg"
    pixels = random.Random(7).randbytes(128 * 128 * 3)
    Image.frombytes("RGB", (128, 128), pixels).save(source)
    render_photo(source, output, recipe(128, 128, format_="jpeg", max_kb=14))
    assert output.stat().st_size <= 14 * 1024
    with Image.open(output) as rendered:
        assert rendered.size == (128, 128)
        assert rendered.info["dpi"] == (300, 300)
    impossible = tmp_path / "impossible.jpg"
    with pytest.raises(DocumentError) as rejected:
        render_photo(source, impossible, recipe(128, 128, format_="jpeg", max_kb=1))
    assert rejected.value.code == "PHOTO_FILE_LIMIT_UNREACHABLE"
    assert not impossible.exists()


def test_rejects_invalid_recipe_wrong_mask_and_over_limit_output(tmp_path):
    source, mask, output = (tmp_path / name for name in ("source.png", "mask.png", "result.png"))
    Image.new("RGB", (20, 20), "red").save(source)
    Image.new("L", (19, 19), 128).save(mask)
    with pytest.raises(DocumentError, match="裁剪范围"):
        render_photo(source, output, recipe(20, 20, cropNormalized=[0.9, 0, 0.4, 1]))
    with pytest.raises(DocumentError, match="蒙版"):
        render_photo(source, output, recipe(20, 20), mask)
    with pytest.raises(DocumentError) as rejected:
        render_photo(source, output, recipe(100, 100), max_pixels=500)
    assert rejected.value.code == "IMAGE_PIXEL_LIMIT"
