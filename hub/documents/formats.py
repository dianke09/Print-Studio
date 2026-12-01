"""Validate document sources before handing them to a converter."""

from __future__ import annotations

from codecs import BOM_UTF16_BE, BOM_UTF16_LE, BOM_UTF32_BE, BOM_UTF32_LE
from pathlib import Path
import re
import stat
import struct
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo
from zlib import error as ZlibError

from .pdf import DocumentError


TXT_MIME = "text/plain"
_OOXML_MIMES = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}
_LEGACY_MIMES = {
    ".doc": "application/msword",
    ".xls": "application/vnd.ms-excel",
    ".ppt": "application/vnd.ms-powerpoint",
}
SOURCE_MIMES = {".txt": TXT_MIME, **_OOXML_MIMES, **_LEGACY_MIMES}

_MAX_TEXT_BYTES = 8 * 1024 * 1024
_TEXT_CONTROL = re.compile(r"[\x00-\x08\x0b\x0e-\x1f\x7f-\x9f]")

_OOXML_MAIN_PARTS = {
    ".docx": "word/document.xml",
    ".xlsx": "xl/workbook.xml",
    ".pptx": "ppt/presentation.xml",
}
_CONTENT_TYPES = "{http://schemas.openxmlformats.org/package/2006/content-types}"
_RELATIONSHIPS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_MAIN_REL_TYPES = {
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument",
    "http://purl.oclc.org/ooxml/officeDocument/relationships/officeDocument",
}
_UNSAFE_OOXML_PARTS = {"activex", "embeddings", "externallinks", "macrosheets", "querytables"}
_UNSAFE_OOXML_TYPES = ("macroenabled", "vbaproject", "activex", "oleobject", "externallink")
_UNSAFE_REL_TYPES = {
    "attachedtemplate", "connections", "control", "externallink", "oleobject", "package", "vbaproject",
}
_MAX_ARCHIVE_MEMBERS = 4096
_MAX_ARCHIVE_BYTES = 200 * 1024 * 1024
_MAX_MEMBER_BYTES = 100 * 1024 * 1024
_MAX_XML_BYTES = 1024 * 1024
_MAX_OFFICE_METADATA_BYTES = 8 * _MAX_XML_BYTES

_CFB_MAGIC = bytes.fromhex("D0CF11E0A1B11AE1")
_CFB_END = 0xFFFFFFFE
_CFB_FREE = 0xFFFFFFFF
_MAX_CFB_DIRECTORY_BYTES = 4 * 1024 * 1024
_LEGACY_STREAM_NAMES = {
    ".doc": {"worddocument"},
    ".xls": {"workbook", "book"},
    ".ppt": {"powerpoint document"},
}
_UNSAFE_CFB_NAMES = {
    "vba", "macros", "_vba_project", "_vba_project_cur", "objectpool",
    "encryptedpackage", "encryptioninfo",
}


def read_text_source(source: Path) -> str:
    """Read bounded Unicode text without guessing a legacy encoding."""
    with source.open("rb") as handle:
        data = handle.read(_MAX_TEXT_BYTES + 1)
    if len(data) > _MAX_TEXT_BYTES:
        raise DocumentError("TEXT_FILE_LIMIT", "TXT 文件超过 8 MiB，请拆分后重新选择。")
    try:
        if data.startswith((BOM_UTF32_BE, BOM_UTF32_LE, b"%PDF-")):
            raise ValueError("unsupported text signature")
        encoding = "utf-16" if data.startswith((BOM_UTF16_BE, BOM_UTF16_LE)) else "utf-8-sig"
        text = data.decode(encoding)
    except ValueError as exc:
        raise DocumentError("UNSUPPORTED_FILE", "请选择 UTF-8 或带字节顺序标记的 UTF-16 文本。") from exc
    if not text.strip() or _TEXT_CONTROL.search(text):
        raise DocumentError("INVALID_FILE", "TXT 文件为空或包含二进制数据。")
    return text


def _archive_limit() -> DocumentError:
    return DocumentError("OFFICE_ARCHIVE_LIMIT", "Office 文件的解包大小或文件数超过限制，请精简后重试。")


def _unsafe_office() -> DocumentError:
    return DocumentError(
        "UNSAFE_OFFICE_DOCUMENT",
        "Office 文件包含宏、嵌入对象、外部资源或不安全的包结构，请去除后重试或另存为 PDF。",
    )


def _invalid_office() -> DocumentError:
    return DocumentError("UNSUPPORTED_FILE", "Office 文件内容与扩展名不匹配，或文件已损坏。")


def _archive_parts(archive: ZipFile) -> dict[str, ZipInfo]:
    entries = archive.infolist()
    if len(entries) > _MAX_ARCHIVE_MEMBERS:
        raise _archive_limit()
    parts: dict[str, ZipInfo] = {}
    seen: set[str] = set()
    total = 0
    for entry in entries:
        path = unquote(entry.orig_filename)
        components = path.removesuffix("/").split("/")
        if (
            any(part in {"", ".", ".."} for part in components)
            or not path.isprintable()
            or ":" in path or "\\" in path
            or path.count("/") != entry.orig_filename.count("/")
            or path.casefold() in seen
        ):
            raise _unsafe_office()
        seen.add(path.casefold())
        mode = stat.S_IFMT(entry.external_attr >> 16) if entry.create_system == 3 else 0
        if mode not in {0, stat.S_IFDIR if entry.is_dir() else stat.S_IFREG} or entry.flag_bits & 1:
            raise _unsafe_office()
        if entry.compress_type not in {ZIP_STORED, ZIP_DEFLATED}:
            raise _invalid_office()
        total += entry.file_size
        if total > _MAX_ARCHIVE_BYTES or entry.file_size > _MAX_MEMBER_BYTES:
            raise _archive_limit()
        parts_lower = {part.casefold() for part in components}
        if parts_lower & _UNSAFE_OOXML_PARTS or any(
            part.startswith("vbaproject") or part == "connections.xml" for part in parts_lower
        ):
            raise _unsafe_office()
        if not entry.is_dir():
            parts[entry.filename] = entry
    return parts


def _read_metadata(archive: ZipFile, member: ZipInfo) -> ElementTree.Element:
    with archive.open(member) as handle:
        data = handle.read(_MAX_XML_BYTES + 1)
    if len(data) > _MAX_XML_BYTES:
        raise _archive_limit()
    # Reject DTDs before parsing, including NUL-interleaved UTF-16 declarations.
    declaration = data.replace(b"\x00", b"").upper()
    if b"<!DOCTYPE" in declaration or b"<!ENTITY" in declaration:
        raise _unsafe_office()
    return ElementTree.fromstring(data)


def _inspect_ooxml(source: Path, suffix: str) -> None:
    main = _OOXML_MAIN_PARTS[suffix]
    expected_type = _OOXML_MIMES[suffix] + ".main+xml"
    try:
        with source.open("rb") as handle:
            if handle.read(4) != b"PK\x03\x04":
                raise _invalid_office()
        with ZipFile(source) as archive:
            parts = _archive_parts(archive)
            if main not in parts or "[Content_Types].xml" not in parts or "_rels/.rels" not in parts:
                raise _invalid_office()
            relationships = [member for name, member in parts.items() if name.casefold().endswith(".rels")]
            metadata = [parts["[Content_Types].xml"], *relationships]
            if any(member.file_size > _MAX_XML_BYTES for member in metadata) or (
                sum(member.file_size for member in metadata) > _MAX_OFFICE_METADATA_BYTES
            ):
                raise _archive_limit()
            types = _read_metadata(archive, parts["[Content_Types].xml"])
            if types.tag != _CONTENT_TYPES + "Types":
                raise _invalid_office()
            for content in types:
                declared = content.get("ContentType", "").casefold()
                if any(marker in declared for marker in _UNSAFE_OOXML_TYPES):
                    raise _unsafe_office()
            main_types = [
                element.get("ContentType") for element in types.findall(_CONTENT_TYPES + "Override")
                if element.get("PartName") == "/" + main
            ]
            if main_types != [expected_type]:
                raise _invalid_office()
            main_targets = []
            for member in relationships:
                tree = _read_metadata(archive, member)
                if tree.tag != _RELATIONSHIPS + "Relationships":
                    raise _invalid_office()
                for relation in tree:
                    if relation.tag != _RELATIONSHIPS + "Relationship":
                        raise _invalid_office()
                    target = unquote(relation.get("Target", "")).strip()
                    mode = relation.get("TargetMode", "Internal").strip().casefold()
                    relation_type = relation.get("Type", "")
                    uri = urlsplit(target)
                    if (
                        mode != "internal" or uri.scheme or uri.netloc
                        or "\\" in target or target.startswith("//")
                        or relation_type.rsplit("/", 1)[-1].casefold() in _UNSAFE_REL_TYPES
                    ):
                        raise _unsafe_office()
                    if member.filename == "_rels/.rels" and relation_type in _MAIN_REL_TYPES:
                        main_targets.append(target.removeprefix("/"))
            if main_targets != [main]:
                raise _invalid_office()
    except (BadZipFile, ElementTree.ParseError, EOFError, LookupError, RuntimeError, ValueError, ZlibError) as exc:
        raise _invalid_office() from exc


def _sector(handle, index: int, sector_size: int, sector_count: int) -> bytes:
    if not 0 <= index < sector_count:
        raise _invalid_office()
    handle.seek((index + 1) * sector_size)
    sector = handle.read(sector_size)
    if len(sector) != sector_size:
        raise _invalid_office()
    return sector


def _legacy_directory_names(source: Path) -> tuple[set[str], set[str]]:
    with source.open("rb") as handle:
        header = handle.read(512)
        if len(header) != 512 or not header.startswith(_CFB_MAGIC):
            raise _invalid_office()
        version, order, sector_shift, mini_shift = struct.unpack_from("<4H", header, 26)
        if (version, sector_shift) not in {(3, 9), (4, 12)} or order != 0xFFFE or mini_shift != 6:
            raise _invalid_office()
        sector_size = 1 << sector_shift
        size = handle.seek(0, 2)
        sector_count = size // sector_size - 1
        fat_count, directory_start = struct.unpack_from("<2I", header, 44)
        difat_start, difat_count = struct.unpack_from("<2I", header, 68)
        slots = sector_size // 4
        needed_fat = (sector_count + slots - 1) // slots
        needed_difat = (max(0, fat_count - 109) + slots - 2) // (slots - 1)
        if size % sector_size or not needed_fat <= fat_count < sector_count or difat_count != needed_difat:
            raise _invalid_office()
        fat_indexes = list(struct.unpack_from("<109I", header, 76))
        for _ in range(difat_count):
            sector = _sector(handle, difat_start, sector_size, sector_count)
            *indexes, difat_start = struct.unpack(f"<{slots}I", sector)
            fat_indexes.extend(indexes)
        fat_indexes = [index for index in fat_indexes if index != _CFB_FREE]
        if len(fat_indexes) != fat_count or len(set(fat_indexes)) != fat_count or difat_start not in {
            _CFB_END, _CFB_FREE,
        }:
            raise _invalid_office()
        if any(index >= sector_count for index in fat_indexes):
            raise _invalid_office()

        entries: set[str] = set()
        streams: set[str] = set()
        seen: set[int] = set()
        index = directory_start
        while index != _CFB_END:
            if index in seen or len(seen) * sector_size >= _MAX_CFB_DIRECTORY_BYTES:
                raise _invalid_office()
            seen.add(index)
            directory = _sector(handle, index, sector_size, sector_count)
            for offset in range(0, sector_size, 128):
                length, kind = struct.unpack_from("<HB", directory, offset + 64)
                if kind == 0:
                    continue
                if kind not in {1, 2, 5} or length % 2 or not 2 <= length <= 64:
                    raise _invalid_office()
                if directory[offset + length - 2:offset + length] != b"\x00\x00":
                    raise _invalid_office()
                name = directory[offset:offset + length - 2].decode("utf-16-le").casefold()
                if (kind == 5) != (index == directory_start and offset == 0):
                    raise _invalid_office()
                entries.add(name)
                if kind == 2:
                    streams.add(name)
            fat_sector_index, offset = divmod(index, slots)
            fat = _sector(handle, fat_indexes[fat_sector_index], sector_size, sector_count)
            index, = struct.unpack_from("<I", fat, offset * 4)
    return entries, streams


def _inspect_legacy(source: Path, suffix: str) -> None:
    try:
        entries, streams = _legacy_directory_names(source)
    except (struct.error, UnicodeError) as exc:
        raise _invalid_office() from exc
    if entries & _UNSAFE_CFB_NAMES:
        raise _unsafe_office()
    families = [ext for ext, names in _LEGACY_STREAM_NAMES.items() if streams & names]
    if "root entry" not in entries or families != [suffix]:
        raise _invalid_office()


def inspect_source(source: Path, filename: str) -> str | None:
    """Return a validated source MIME, or None for a suffix handled elsewhere."""
    suffix = Path(filename).suffix.lower()
    mime = SOURCE_MIMES.get(suffix)
    if mime == TXT_MIME:
        read_text_source(source)
    elif suffix in _OOXML_MIMES:
        _inspect_ooxml(source, suffix)
    elif suffix in _LEGACY_MIMES:
        _inspect_legacy(source, suffix)
    return mime
