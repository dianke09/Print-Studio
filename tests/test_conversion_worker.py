from pathlib import Path
from zipfile import ZipFile

import pypdfium2
import pytest

from hub.documents import conversion
from hub.documents.formats import SOURCE_MIMES, TXT_MIME, inspect_source
from hub.documents.pdf import DocumentError


def _pdf_text(path: Path) -> str:
    with pypdfium2.PdfDocument(path) as pdf:
        return "\n".join(page.get_textpage().get_text_range() for page in pdf)


def test_text_conversion_wraps_and_paginates_unicode(tmp_path):
    source = tmp_path / "upload"
    destination = tmp_path / "converted.pdf"
    first_line = "轻印 简体中文测试 Print Studio"
    last_line = "最后一行 Áccent"
    source.write_text(
        first_line + "\n" + "汉字" * 80 + "\n" + "row\n" * 90 + last_line, encoding="utf-16",
    )
    original = source.read_bytes()

    result = conversion.convert_document(source, destination, TXT_MIME)

    assert result.page_count == 3
    assert source.read_bytes() == original
    text = _pdf_text(destination)
    assert first_line in text and last_line in text
    assert text.count("汉") == text.count("字") == 80
    assert text.count("row") == 90


def test_text_conversion_enforces_page_limit_without_publishing_output(tmp_path):
    source = tmp_path / "source"
    source.write_text("print\n" * 100, encoding="utf-8")
    destination = tmp_path / "converted.pdf"

    with pytest.raises(DocumentError) as rejected:
        conversion.convert_document(source, destination, TXT_MIME, max_pages=1)

    assert rejected.value.code == "PDF_PAGE_LIMIT"
    assert not destination.exists()


def test_office_conversion_has_no_fallback_without_isolation(tmp_path, monkeypatch):
    monkeypatch.setattr(conversion, "_office_sandbox", lambda: None)
    office = SOURCE_MIMES[".docx"]

    assert conversion.conversion_available(TXT_MIME)
    assert not conversion.conversion_available(office)
    with pytest.raises(DocumentError) as rejected:
        conversion.convert_document(tmp_path / "upload", tmp_path / "result.pdf", office)

    assert rejected.value.code == "CONVERTER_UNAVAILABLE"


def test_office_conversion_renders_docx_when_isolation_is_available(tmp_path):
    office = SOURCE_MIMES[".docx"]
    if not conversion.conversion_available(office):
        pytest.skip("isolated LibreOffice is unavailable")
    source = tmp_path / "upload"
    with ZipFile(source, "w") as archive:
        archive.writestr("[Content_Types].xml", f"""
            <Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
              <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
              <Override PartName="/word/document.xml" ContentType="{office}.main+xml"/>
            </Types>
        """.strip())
        archive.writestr("_rels/.rels", """
            <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
              <Relationship Id="rId1" Target="word/document.xml"
                Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"/>
            </Relationships>
        """.strip())
        archive.writestr("word/document.xml", """
            <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
              <w:body><w:p><w:r><w:t>Office isolated conversion</w:t></w:r></w:p></w:body>
            </w:document>
        """.strip())
    assert inspect_source(source, "test.docx") == office
    destination = tmp_path / "result.pdf"

    result = conversion.convert_document(source, destination, office)

    assert result.page_count == 1
    assert "Office isolated conversion" in _pdf_text(destination)
    assert "OFFICE_LAYOUT_MAY_CHANGE" in result.warnings
