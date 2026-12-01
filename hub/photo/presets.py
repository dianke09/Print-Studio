"""Reference sizes for common ID photos."""

from decimal import Decimal, ROUND_HALF_UP


_PRESET_SIZES = (
    ("small-1-inch", "小一寸", 22, 32),
    ("1-inch", "一寸", 25, 35),
    ("large-1-inch", "大一寸", 33, 48),
    ("small-2-inch", "小二寸", 35, 45),
    ("2-inch", "二寸", 35, 53),
)
_REFERENCE_DPI = 300
_MM_PER_INCH = Decimal("25.4")


def mm_to_pixels(mm: float, dpi: int) -> int:
    pixels = Decimal(str(mm)) * dpi / _MM_PER_INCH
    return int(pixels.to_integral_value(rounding=ROUND_HALF_UP))


def get_presets() -> list[dict]:
    return [
        {
            "id": name,
            "version": 1,
            "label": label,
            "widthMm": width,
            "heightMm": height,
            "pixelWidth": mm_to_pixels(width, _REFERENCE_DPI),
            "pixelHeight": mm_to_pixels(height, _REFERENCE_DPI),
            "dpi": _REFERENCE_DPI,
            "background": "#FFFFFF",
            "formats": ["jpeg", "png"],
            "referenceOnly": True,
        }
        for name, label, width, height in _PRESET_SIZES
    ]
