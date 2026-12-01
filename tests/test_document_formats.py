from pathlib import Path
import struct
from zipfile import ZipFile

import pytest

from hub.documents import formats
from hub.documents.formats import SOURCE_MIMES, TXT_MIME, inspect_source, read_text_source
from hub.documents.pdf import DocumentError


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16"])
def test_recognizes_unicode_text(tmp_path, encoding):
    source = tmp_path / "upload"
    text = "轻印 · Document\n"
    source.write_bytes(text.encode(encoding))
    assert inspect_source(source, "document.TXT") == TXT_MIME
    assert read_text_source(source) == text
    assert inspect_source(source, "document.pdf") is None


@pytest.mark.parametrize("payload", [b"\x00data", b"%PDF-1.7\n", b"   \n", b"\xff"])
def test_rejects_invalid_text(tmp_path, payload):
    source = tmp_path / "upload"
    source.write_bytes(payload)
    with pytest.raises(DocumentError):
        inspect_source(source, "document.txt")


def write_ooxml(source: Path, extension: str, part: str, extra: tuple[str, str] | None = None):
    with ZipFile(source, "w") as archive:
        archive.writestr("[Content_Types].xml", f"""
            <Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
              <Override PartName="/{part}" ContentType="{SOURCE_MIMES[extension]}.main+xml"/>
            </Types>
        """.strip())
        archive.writestr("_rels/.rels", f"""
            <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
              <Relationship Id="rId1" Target="{part}"
                Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"/>
            </Relationships>
        """.strip())
        archive.writestr(part, "<document/>")
        if extra:
            archive.writestr(*extra)


@pytest.mark.parametrize(("extension", "part"), [
    (".docx", "word/document.xml"),
    (".xlsx", "xl/workbook.xml"),
    (".pptx", "ppt/presentation.xml"),
])
def test_recognizes_ooxml_by_main_part_and_content_type(tmp_path, extension, part):
    source = tmp_path / "upload"
    write_ooxml(source, extension, part)
    assert inspect_source(source, "document" + extension) == SOURCE_MIMES[extension]
    other = ".xlsx" if extension == ".docx" else ".docx"
    with pytest.raises(DocumentError) as rejected:
        inspect_source(source, "document" + other)
    assert rejected.value.code == "UNSUPPORTED_FILE"


@pytest.mark.parametrize("extra", [
    ("word/vbaProject.bin", "macro part"),
    ("word/embeddings/image.xml", "<object/>"),
    ("word/%2e%2e/other.xml", "<document/>"),
    ("word/_rels/document.xml.rels", """
        <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
          <Relationship Id="rId9" TargetMode="External" Target="https://example.invalid"/>
        </Relationships>
    """.strip()),
])
def test_rejects_unsafe_ooxml_package_parts(tmp_path, extra):
    source = tmp_path / "upload"
    write_ooxml(source, ".docx", "word/document.xml", extra)
    with pytest.raises(DocumentError) as rejected:
        inspect_source(source, "document.docx")
    assert rejected.value.code == "UNSAFE_OFFICE_DOCUMENT"


def test_archive_and_text_limits(tmp_path, monkeypatch):
    source = tmp_path / "upload"
    write_ooxml(source, ".docx", "word/document.xml")
    monkeypatch.setattr(formats, "_MAX_ARCHIVE_BYTES", 32)
    with pytest.raises(DocumentError) as archived:
        inspect_source(source, "document.docx")
    assert archived.value.code == "OFFICE_ARCHIVE_LIMIT"

    monkeypatch.setattr(formats, "_MAX_TEXT_BYTES", 8)
    source.write_text("long text", encoding="utf-8")
    with pytest.raises(DocumentError) as text:
        inspect_source(source, "document.txt")
    assert text.value.code == "TEXT_FILE_LIMIT"


def write_compound(source: Path, names: tuple[tuple[str, int], ...]):
    header = bytearray(512)
    header[:8] = bytes.fromhex("D0CF11E0A1B11AE1")
    struct.pack_into("<4H", header, 26, 3, 0xFFFE, 9, 6)
    struct.pack_into("<2I", header, 44, 1, 0)
    struct.pack_into("<2I", header, 68, 0xFFFFFFFE, 0)
    struct.pack_into("<109I", header, 76, 1, *([0xFFFFFFFF] * 108))
    directory = bytearray(512)
    for offset, (name, kind) in enumerate((("Root Entry", 5), *names)):
        encoded = (name + "\0").encode("utf-16-le")
        start = offset * 128
        directory[start:start + len(encoded)] = encoded
        struct.pack_into("<HB", directory, start + 64, len(encoded), kind)
    fat = struct.pack("<128I", 0xFFFFFFFE, 0xFFFFFFFD, *([0xFFFFFFFF] * 126))
    source.write_bytes(header + directory + fat)


def test_legacy_office_requires_matching_stream_and_rejects_macros(tmp_path):
    source = tmp_path / "upload"
    write_compound(source, (("WordDocument", 2),))
    assert inspect_source(source, "document.doc") == SOURCE_MIMES[".doc"]
    with pytest.raises(DocumentError) as mismatched:
        inspect_source(source, "document.xls")
    assert mismatched.value.code == "UNSUPPORTED_FILE"

    write_compound(source, (("WordDocument", 2), ("VBA", 1)))
    with pytest.raises(DocumentError) as active:
        inspect_source(source, "document.doc")
    assert active.value.code == "UNSAFE_OFFICE_DOCUMENT"
