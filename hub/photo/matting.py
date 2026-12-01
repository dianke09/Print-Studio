"""Produce portrait alpha masks with a locally configured ONNX model."""

from functools import lru_cache
from hashlib import sha256
from importlib.util import find_spec
import os
from pathlib import Path
import re
import stat

from PIL import Image

from ..documents.pdf import DocumentError
from .render import open_photo


_MODEL_EDGE = 512
_MAX_MODEL_BYTES = 64 * 1024 * 1024


def _model_configuration() -> tuple[Path, str] | None:
    name = os.environ.get("PRINT_STUDIO_MATTING_MODEL")
    digest = os.environ.get("PRINT_STUDIO_MATTING_SHA256", "").lower()
    if not name or not re.fullmatch(r"[a-f0-9]{64}", digest):
        return None
    path = Path(name)
    if not path.is_absolute() or path.suffix.lower() != ".onnx":
        return None
    return path, digest


def _verified_model(path: Path, digest: str) -> bytes | None:
    try:
        if not path.is_file():
            return None
        with path.open("rb") as model_file:
            size = os.fstat(model_file.fileno()).st_size
            if not 0 < size <= _MAX_MODEL_BYTES:
                return None
            model = model_file.read(size + 1)
    except OSError:
        return None
    if len(model) != size or sha256(model).hexdigest() != digest:
        return None
    return model


@lru_cache(maxsize=4)
def _has_verified_model(path: Path, digest: str, _identity: tuple[int, ...]) -> bool:
    return _verified_model(path, digest) is not None


def matting_available() -> bool:
    """Report whether local inference dependencies and model integrity are ready."""
    config = _model_configuration()
    if config is None or any(find_spec(name) is None for name in ("numpy", "onnxruntime")):
        return False
    path, digest = config
    try:
        info = path.stat()
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= _MAX_MODEL_BYTES:
        return False
    identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return _has_verified_model(path, digest, identity)


def _compatible_shape(shape: list, expected: tuple[int, ...]) -> bool:
    return len(shape) == len(expected) and all(
        actual is None or isinstance(actual, str) or actual == configured
        for actual, configured in zip(shape, expected)
    )


def _infer_mask(image: Image.Image) -> tuple[Image.Image, list[str]]:
    config = _model_configuration()
    model = _verified_model(*config) if config else None
    if model is None:
        raise DocumentError("MATTING_UNAVAILABLE", "Hub 未配置通过校验的人像抠图模型。")
    try:
        import numpy as np
        import onnxruntime as ort
    except (ImportError, OSError) as exc:
        raise DocumentError("MATTING_UNAVAILABLE", "Hub 缺少可用的本地抠图推理环境。") from exc

    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    options.enable_cpu_mem_arena = False
    try:
        session = ort.InferenceSession(model, sess_options=options, providers=["CPUExecutionProvider"])
        inputs, outputs = session.get_inputs(), session.get_outputs()
        input_shape, output_shape = (1, 3, _MODEL_EDGE, _MODEL_EDGE), (1, 1, _MODEL_EDGE, _MODEL_EDGE)
        if (
            len(inputs) != 1 or len(outputs) != 1
            or inputs[0].type != "tensor(float)" or outputs[0].type != "tensor(float)"
            or not _compatible_shape(inputs[0].shape, input_shape)
            or not _compatible_shape(outputs[0].shape, output_shape)
        ):
            raise ValueError("Unexpected MODNet tensor type or dimensions")
        resized = image.convert("RGB").resize((_MODEL_EDGE, _MODEL_EDGE), Image.Resampling.BOX)
        tensor = np.asarray(resized, dtype=np.float32) / np.float32(127.5) - np.float32(1.0)
        tensor = np.ascontiguousarray(tensor.transpose(2, 0, 1)[None, ...])
        matte, = session.run([outputs[0].name], {inputs[0].name: tensor})
        if matte.shape != output_shape or not np.isfinite(matte).all():
            raise ValueError("Invalid MODNet alpha output")
        if np.min(matte) < -0.001 or np.max(matte) > 1.001:
            raise ValueError("MODNet alpha output is outside the expected range")
    except MemoryError:
        raise
    except Exception as exc:
        raise DocumentError("MATTING_MODEL_FAILED", "本地抠图模型无法处理照片，请检查模型配置。") from exc

    coverage = float(np.mean(matte >= 0.5))
    if coverage < 0.001:
        raise DocumentError("MATTING_NO_SUBJECT", "未找到清晰的前景，请更换照片或手动裁剪。")
    warnings = ["MATTING_LOW_SEPARATION"] if coverage < 0.01 or coverage > 0.99 else []
    alpha = np.rint(np.clip(matte[0, 0], 0, 1) * 255).astype(np.uint8)
    return Image.fromarray(alpha).resize(image.size, Image.Resampling.BILINEAR), warnings


def matte_photo(
    source: Path, destination: Path, max_pixels: int = 40_000_000,
) -> dict:
    """Write a grayscale mask in the upright source coordinate system."""
    if source.resolve() == destination.resolve():
        raise ValueError("Photo mask must have a distinct destination")
    image = open_photo(source, max_pixels=max_pixels)
    source_alpha = image.getchannel("A") if image.mode == "RGBA" else None
    minimum, maximum = source_alpha.getextrema() if source_alpha is not None else (255, 255)
    if minimum < 255:
        if maximum == 0:
            raise DocumentError("MATTING_NO_SUBJECT", "原图完全透明，请更换照片。")
        mask = source_alpha
        warnings = []
    else:
        mask, warnings = _infer_mask(image)
    with destination.open("xb") as output:
        mask.save(output, format="PNG")
    return {
        "mime": "image/png", "widthPx": image.width, "heightPx": image.height,
        "warnings": warnings,
    }
