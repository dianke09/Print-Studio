"""Convert source-only documents into printable PDFs."""

from __future__ import annotations

from dataclasses import replace
from functools import lru_cache
from itertools import groupby
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unicodedata

import reportlab
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfbase.ttfonts import TTFont, TTFError
from reportlab.pdfgen import canvas

from .formats import SOURCE_MIMES, TXT_MIME, read_text_source
from .pdf import DocumentError, PdfInfo, inspect_pdf

_FONT_SIZE = 11
_LINE_HEIGHT = 16
_MARGIN = 18 * mm
_CJK_FONT = "STSong-Light"
_SYSTEM_FONTS = (
    Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    Path(reportlab.__file__).parent / "fonts" / "Vera.ttf",
)
_OFFICE_SUFFIXES = {mime: suffix for suffix, mime in SOURCE_MIMES.items() if mime != TXT_MIME}
_OFFICE_PROFILE = b"""<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry">
 <item oor:path="/org.openoffice.Office.Common/Security/Scripting">
  <prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop>
  <prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop>
  <prop oor:name="DisableActiveContent" oor:op="fuse"><value>true</value></prop>
  <prop oor:name="BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value></prop>
 </item>
 <item oor:path="/org.openoffice.Office.Writer/Content/Update">
  <prop oor:name="Link" oor:op="fuse"><value>0</value></prop>
 </item>
 <item oor:path="/org.openoffice.Office.Calc/Content/Update">
  <prop oor:name="Link" oor:op="fuse"><value>1</value></prop>
 </item>
</oor:items>
"""
# Only the generated PDF crosses the sandbox boundary. LibreOffice's stdout
# may contain paths and conversion messages, so send it to discarded stderr.
_OFFICE_CONVERT = """set -eu
"$1" -env:UserInstallation=file:///tmp/profile --headless --nologo --norestore \
  --convert-to pdf --outdir /tmp/output "$2" >&2
exec /usr/bin/cat -- /tmp/output/source.pdf
"""


@lru_cache(maxsize=1)
def _text_font() -> TTFont:
    for path in _SYSTEM_FONTS:
        try:
            font = TTFont("PrintStudioText", str(path))
        except (OSError, TTFError):
            continue
        pdfmetrics.registerFont(font)
        return font
    raise DocumentError("CONVERTER_UNAVAILABLE", "Hub 缺少可用的文本字体，请检查字体安装。")


def _convert_text(source: Path, destination: Path, max_pages: int) -> PdfInfo:
    text = read_text_source(source)
    text_font = _text_font()
    document = canvas.Canvas(str(destination), pagesize=A4, invariant=True, pageCompression=1)
    document.setTitle("Print Studio 文本")
    width, height = A4
    baseline = height - _MARGIN - _FONT_SIZE
    pages = 1
    used_cjk = False

    @lru_cache(maxsize=4096)
    def measure(character: str) -> tuple[str, float]:
        if ord(character) in text_font.face.charToGlyph:
            font = text_font.fontName
        else:
            try:
                character.encode("gbk")
            except UnicodeEncodeError as exc:
                raise DocumentError("TXT_UNSUPPORTED_GLYPH", "文本包含字体无法显示的字符，请先转为 PDF。") from exc
            font = _CJK_FONT
            if font not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(UnicodeCIDFont(font))
        return font, pdfmetrics.stringWidth(character, font, _FONT_SIZE)

    def draw_line(line: list[tuple[str, str]]) -> None:
        nonlocal baseline, pages, used_cjk
        if baseline < _MARGIN:
            pages += 1
            if pages > max_pages:
                raise DocumentError("PDF_PAGE_LIMIT", f"转换后的 PDF 超过 {max_pages} 页，请拆分后再试。")
            document.showPage()
            baseline = height - _MARGIN - _FONT_SIZE
        position = document.beginText(_MARGIN, baseline)
        for font, run in groupby(line, key=lambda entry: entry[0]):
            used_cjk |= font == _CJK_FONT
            position.setFont(font, _FONT_SIZE)
            position.textOut("".join(character for _, character in run))
        document.drawText(position)
        baseline -= _LINE_HEIGHT

    available_width = width - 2 * _MARGIN
    for logical_line in text.splitlines():
        line: list[tuple[str, str]] = []
        line_width = 0.0
        for character in unicodedata.normalize("NFC", logical_line.expandtabs(4)):
            font, glyph_width = measure(character)
            if line_width + glyph_width > available_width:
                draw_line(line)
                line.clear()
                line_width = 0.0
            line.append((font, character))
            line_width += glyph_width
        draw_line(line)
    document.save()
    info = inspect_pdf(destination, max_pages=max_pages)
    if used_cjk:
        return replace(info, warnings=(*info.warnings, "TXT_CJK_FONT_SUBSTITUTION"))
    return info


def conversion_available(mime: str) -> bool:
    return mime == TXT_MIME or (mime in _OFFICE_SUFFIXES and _office_sandbox() is not None)


def _office_installation() -> Path | None:
    configured = os.environ.get("PRINT_STUDIO_SOFFICE")
    if configured:
        candidates = [Path(configured)]
    else:
        candidates = [Path("/usr/bin/soffice")]
        discovered = shutil.which("soffice")
        if discovered:
            path = Path(discovered)
            candidates.append(path)
            if path.parent.name == "override" and path.parent.parent.name == "bin":
                candidates.append(
                    path.parents[2] / "native/libreoffice-headless/libreoffice/program/soffice"
                )
    for candidate in candidates:
        path = candidate.resolve()
        if (
            path.name == "soffice" and path.parent.name == "program"
            and os.access(path, os.X_OK) and path.with_name("soffice.bin").is_file()
            and (path.parents[1] / "share").is_dir()
        ):
            return path.parents[1]
    return None


@lru_cache(maxsize=1)
def _office_sandbox() -> tuple[str, ...] | None:
    if sys.platform != "linux" or not Path("/usr/bin/bwrap").is_file():
        return None
    installation = _office_installation()
    if installation is None:
        return None
    # Inherit no user configuration, credentials, or network access. The
    # profile and all generated files live in a bounded, private tmpfs.
    args = [
        "/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--disable-userns", "--cap-drop", "ALL",
        "--die-with-parent", "--new-session", "--clearenv",
        "--dev", "/dev", "--proc", "/proc",
        "--size", str(512 * 1024 * 1024), "--tmpfs", "/tmp",
        "--dir", "/tmp/home", "--dir", "/tmp/output", "--chdir", "/tmp",
        "--setenv", "HOME", "/tmp/home", "--setenv", "TMPDIR", "/tmp",
        "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "LANG", "C.UTF-8",
        "--setenv", "XDG_CACHE_HOME", "/tmp/cache",
        "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib64", "/lib64",
        "--ro-bind", "/usr/bin", "/usr/bin", "--ro-bind", "/usr/lib", "/usr/lib",
        "--ro-bind-try", "/usr/lib64", "/usr/lib64",
        "--ro-bind-try", "/etc/fonts", "/etc/fonts",
        "--ro-bind-try", "/usr/share/fontconfig", "/usr/share/fontconfig",
        "--ro-bind-try", "/usr/share/fonts", "/usr/share/fonts",
        "--ro-bind-try", "/usr/local/share/fonts", "/usr/local/share/fonts",
        "--ro-bind", str(installation), "/opt/libreoffice",
        "--file", "0", "/tmp/profile/user/registrymodifications.xcu",
    ]
    try:
        probe = subprocess.run(
            [*args, "--remount-ro", "/", "--", "/opt/libreoffice/program/soffice", "--version"],
            input=_OFFICE_PROFILE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return tuple(args) if probe.returncode == 0 else None


def convert_document(
    source: Path, destination: Path, mime: str, *, max_pages: int = 300, timeout: float = 110
) -> PdfInfo:
    if source.resolve() == destination.resolve():
        raise ValueError("Converted PDF must have a distinct destination")
    if mime == TXT_MIME:
        return _convert_text(source, destination, max_pages)
    suffix = _OFFICE_SUFFIXES.get(mime)
    sandbox = _office_sandbox() if suffix else None
    if sandbox is None:
        raise DocumentError("CONVERTER_UNAVAILABLE", "Hub 未启用隔离的 Office 转换，请先在本机另存为 PDF。")
    input_path = f"/input/source{suffix}"
    with destination.open("xb") as output:
        try:
            converted = subprocess.run(
                [*sandbox, "--ro-bind", str(source.resolve()), input_path, "--remount-ro", "/", "--",
                 "/usr/bin/sh", "-c", _OFFICE_CONVERT, "convert",
                 "/opt/libreoffice/program/soffice", input_path],
                input=_OFFICE_PROFILE, stdout=output, stderr=subprocess.DEVNULL,
                timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise DocumentError("CONVERT_TIMEOUT", "Office 文件转换超时，请精简文件后再试。") from exc
    if converted.returncode != 0:
        raise DocumentError("OFFICE_CONVERSION_FAILED", "无法转换 Office 文件，请检查格式或先另存为 PDF。")
    info = inspect_pdf(destination, max_pages=max_pages)
    return replace(info, warnings=(*info.warnings, "OFFICE_LAYOUT_MAY_CHANGE"))
