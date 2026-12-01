"""JSON stdio entry point for the Hub's isolated document operations."""

from __future__ import annotations

import errno
import json
import os
import resource
import signal
import sys
from pathlib import Path

import pikepdf

from . import (
    DocumentError,
    canonicalize_image,
    canonicalize_pdf,
    compose_print_ready,
    generate_calibration,
    generate_fixture,
    inspect_pdf,
    render_pdf_page,
)
from .conversion import convert_document
from .formats import inspect_source


_MAX_OUTPUT_BYTES = 256 * 1024 * 1024
_MAX_ADDRESS_SPACE_BYTES = 1536 * 1024 * 1024


def _set_resource_limit(limit: int, soft: int, hard: int) -> None:
    inherited_soft, inherited_hard = resource.getrlimit(limit)
    if inherited_soft != resource.RLIM_INFINITY:
        soft = min(soft, inherited_soft)
    if inherited_hard != resource.RLIM_INFINITY:
        hard = min(hard, inherited_hard)
    resource.setrlimit(limit, (min(soft, hard), hard))


def _cpu_limit_reached(_signal, _frame) -> None:
    raise DocumentError("CONVERT_TIMEOUT", "文件处理超时，请精简文件后再试。")


def _apply_resource_limits() -> None:
    os.umask(0o077)
    signal.signal(signal.SIGXCPU, _cpu_limit_reached)
    _set_resource_limit(resource.RLIMIT_CPU, 90, 95)
    _set_resource_limit(resource.RLIMIT_FSIZE, _MAX_OUTPUT_BYTES, _MAX_OUTPUT_BYTES)
    _set_resource_limit(resource.RLIMIT_CORE, 0, 0)
    address_space = getattr(resource, "RLIMIT_AS", None)
    if address_space is not None:
        try:
            _set_resource_limit(address_space, _MAX_ADDRESS_SPACE_BYTES, _MAX_ADDRESS_SPACE_BYTES)
        except (OSError, ValueError):
            if sys.platform != "darwin":
                raise


def _process(request: dict) -> dict:
    action = request["action"]
    source = Path(request["source"]) if "source" in request else None
    destination = Path(request["destination"]) if "destination" in request else None
    password = request.get("password", "")
    max_pages = request.get("maxPages", 300)
    if action == "inspect_pdf":
        return inspect_pdf(source, password=password, max_pages=max_pages).payload()
    if action == "canonicalize_pdf":
        return canonicalize_pdf(source, destination, password=password, max_pages=max_pages).payload()
    if action == "canonicalize_image":
        return canonicalize_image(source, destination, max_pixels=request.get("maxPixels", 40_000_000)).payload()
    if action == "inspect_source":
        return {"mime": inspect_source(source, request["filename"])}
    if action == "convert_document":
        return convert_document(
            source, destination, request["mime"], max_pages=max_pages,
        ).payload()
    if action == "render_photo":
        from ..photo.render import render_photo

        max_pixels = request["maxPixels"]
        mask = Path(request["maskSource"]) if "maskSource" in request else None
        info = render_photo(source, destination, request["spec"], mask=mask, max_pixels=max_pixels)
        canonicalize_image(
            destination, Path(request["canonicalDestination"]), max_pixels=max_pixels,
            physical_size_mm=(info["widthMm"], info["heightMm"]),
        )
        return {**info, "pageCount": 1}
    if action == "layout_photo":
        from ..photo.layout import layout_photo

        return layout_photo(source, destination, request["spec"], max_pixels=request["maxPixels"])
    if action == "matte_photo":
        from ..photo.matting import matte_photo

        return matte_photo(source, destination, max_pixels=request["maxPixels"])
    if action == "detect_scan_edges":
        from .scanning import detect_scan_edges

        return detect_scan_edges(source, max_pixels=request["maxPixels"])
    if action in {"scan_photos", "pdf_operation"}:
        from .operations import pdf_operation
        from .scanning import scan_photos

        operation = scan_photos if action == "scan_photos" else pdf_operation
        return operation(
            [Path(name) for name in request["sourcePaths"]], destination, request["spec"],
            max_pages=max_pages, max_pixels=request["maxPixels"],
        )
    if action == "render_pdf_page":
        destination.write_bytes(render_pdf_page(source, request["page"], max_edge=request.get("maxEdge", 360)))
        return {}
    if action == "compose_print_ready":
        return compose_print_ready(source, destination, request["spec"], max_pages=max_pages)
    if action == "generate_fixture":
        generate_fixture(destination)
        return {}
    if action == "generate_calibration":
        generate_calibration(destination, request.get("paper", "A4"))
        return {}
    raise DocumentError("DOCUMENT_OPERATION_UNKNOWN", "不支持此文档操作。")


def main() -> None:
    try:
        _apply_resource_limits()
        request = json.load(sys.stdin)
        response = {"data": _process(request)}
    except DocumentError as exc:
        response = {"error": {"code": exc.code, "message": exc.message}}
    except MemoryError:
        response = {"error": {"code": "DOCUMENT_MEMORY_LIMIT", "message": "文件超过处理内存上限，请拆分后再试。"}}
    except OSError as exc:
        if exc.errno == errno.EFBIG:
            response = {"error": {"code": "DOCUMENT_OUTPUT_LIMIT", "message": "生成结果过大，请拆分文件后再试。"}}
        else:
            response = {"error": {"code": "DOCUMENT_PROCESSING_FAILED", "message": "读写文件失败，请检查文件及剩余磁盘空间。"}}
    except (AttributeError, ValueError, TypeError, KeyError, pikepdf.PdfError):
        response = {"error": {"code": "DOCUMENT_PROCESSING_FAILED", "message": "处理文件失败，请重新选择文件后再试。"}}
    print(json.dumps(response, ensure_ascii=False))


if __name__ == "__main__":
    main()
