from hashlib import sha256
from pathlib import Path

from PIL import Image
import pytest

from hub.documents.pdf import DocumentError
from hub.documents_bridge import DocumentWorker
from hub.photo.matting import matte_photo, matting_available


def test_transparent_photo_mask_uses_upright_source_alpha(tmp_path, monkeypatch):
    monkeypatch.delenv("PRINT_STUDIO_MATTING_MODEL", raising=False)
    monkeypatch.delenv("PRINT_STUDIO_MATTING_SHA256", raising=False)
    source, output = tmp_path / "source.png", tmp_path / "mask"
    image = Image.new("RGBA", (3, 2), (255, 0, 0, 255))
    image.putpixel((0, 0), (255, 0, 0, 0))
    image.putpixel((2, 1), (255, 0, 0, 64))
    orientation = Image.Exif()
    orientation[274] = 6
    image.save(source, exif=orientation)
    original = source.read_bytes()

    result = matte_photo(source, output)

    assert result == {"mime": "image/png", "widthPx": 2, "heightPx": 3, "warnings": []}
    assert source.read_bytes() == original
    with Image.open(output) as mask:
        assert mask.mode == "L" and mask.size == (2, 3)
        assert mask.getexif().get(274) is None
        assert mask.tobytes() == image.getchannel("A").transpose(Image.Transpose.ROTATE_270).tobytes()


def test_opaque_source_fails_closed_without_configured_model(tmp_path, monkeypatch):
    monkeypatch.delenv("PRINT_STUDIO_MATTING_MODEL", raising=False)
    monkeypatch.delenv("PRINT_STUDIO_MATTING_SHA256", raising=False)
    source, output = tmp_path / "source.jpg", tmp_path / "mask"
    Image.new("RGB", (12, 8), "red").save(source)

    assert not matting_available()
    with pytest.raises(DocumentError) as failure:
        matte_photo(source, output)
    assert failure.value.code == "MATTING_UNAVAILABLE"
    assert not output.exists()


def test_wrong_model_digest_is_rejected(tmp_path, monkeypatch):
    model = tmp_path / "local.onnx"
    model.write_bytes(b"different artifact than the configured model")
    monkeypatch.setenv("PRINT_STUDIO_MATTING_MODEL", str(model))
    monkeypatch.setenv("PRINT_STUDIO_MATTING_SHA256", "0" * 64)
    source, output = tmp_path / "source.jpg", tmp_path / "mask"
    Image.new("RGB", (12, 8), "red").save(source)

    assert not matting_available()
    with pytest.raises(DocumentError) as failure:
        matte_photo(source, output)
    assert failure.value.code == "MATTING_UNAVAILABLE"
    assert not output.exists()


def test_local_onnx_float_mask_round_trip(tmp_path, monkeypatch):
    pytest.importorskip("numpy")
    pytest.importorskip("onnxruntime")

    # This 181-byte MODNet-shaped test graph has one 1x1 convolution.
    # Its kernel (0.5, 0, 0) and bias 0.5 map normalized red to alpha.
    model_path = Path(__file__).resolve().parent / "fixtures" / "matting-red-alpha.onnx"
    monkeypatch.setenv("PRINT_STUDIO_MATTING_MODEL", str(model_path))
    monkeypatch.setenv("PRINT_STUDIO_MATTING_SHA256", sha256(model_path.read_bytes()).hexdigest())
    source, output = tmp_path / "source.png", tmp_path / "mask"
    image = Image.new("RGB", (32, 16), "blue")
    image.paste("red", (16, 0, 32, 16))
    image.save(source)

    assert matting_available()
    result = DocumentWorker(tmp_path).call("matte_photo", source, output, maxPixels=40_000_000)
    assert result["warnings"] == []
    with Image.open(output) as mask:
        assert mask.mode == "L" and mask.size == (32, 16)
        assert mask.getpixel((0, 0)) == 0
        assert mask.getpixel((31, 15)) == 255
