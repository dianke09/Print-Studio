"""Public device API and separately bound local administration API."""

from contextlib import asynccontextmanager
from hashlib import sha256
import json
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, Query, Request, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.datastructures import Headers, UploadFile
from starlette.exceptions import HTTPException
from starlette.concurrency import run_in_threadpool

from . import __version__
from .documents.formats import SOURCE_MIMES
from .errors import HubError
from .photo.schemas import (
    PhotoLayoutRequest, PhotoMattingRequest, PhotoPresetsResult, PhotoRenderRequest, PhotoTaskResult,
)
from .print_workflow import build_print_preview
from .printing import PrintError
from .runtime import Runtime
from .schemas import (
    AssetResult, ClaimRequest, ClaimResult, ConfirmRequest, ConversionRequest, ConversionTaskResult,
    ErrorResult, HealthResult, Id, PairRequest, PairResult, PreviewRequest, PreviewResult,
    PrinterInventoryResult, PrintJobResult, Result, SubmitRequest,
)
from .settings import Settings
from .stability_schemas import (
    HubStatusResult, PrivacyCleanupRequest, PrivacyCleanupResult, PrivacySummaryResult, RevokeCurrentDeviceResult,
)
from .store import ASSET_LIFETIME, now, timestamp
from .tool_schemas import (
    BatchPreviewRequest, BatchPreviewResult, BatchSubmitRequest, BatchSubmitResult,
    DeletedAssetResult, FavoriteRequest, LibraryItem, LibraryMetadataRequest, LibraryResult,
    PdfOperationRequest, PrintHistoryResult, ReprintResult, ScanEdgesRequest, ScanEdgesResult,
    ScanPhotosRequest, ToolTaskResult,
)

API = "/api/v1"
AUTH = HTTPBearer(auto_error=False)
PDF = "application/pdf"
UPLOAD_MIMES = {
    ".pdf": PDF, ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".png": "image/png", ".webp": "image/webp",
}
LOCAL_HEADER_SIZE = 1024 * 1024
AssetTaskResult = ToolTaskResult | PhotoTaskResult | ConversionTaskResult


def ok(request: Request, data: dict) -> dict:
    return {"requestId": request.state.request_id, "data": data}


def error_response(request_id: str, error: HubError) -> JSONResponse:
    return JSONResponse({
        "requestId": request_id,
        "error": {"code": error.code, "message": error.message,
                  "retryable": error.retryable, "details": error.details},
    }, status_code=error.status, headers={"Cache-Control": "no-store"})


def errors(*statuses: int) -> dict:
    return {status: {"model": ErrorResult} for status in statuses}


def forbid_cleartext(request: Request, sensitive: bool) -> None:
    if sensitive and request.url.scheme == "http":
        if request.headers.get("X-PrintStudio-Allow-Cleartext") != "once":
            raise HubError(
                403, "INSECURE_TRANSPORT",
                "敏感文件需要可信 HTTPS，或由用户明确授权本次家庭网络明文传输",
            )


def require_previewable(mime: str) -> None:
    if mime in SOURCE_MIMES.values():
        raise HubError(409, "CONVERSION_REQUIRED", "请先将文档转换为 PDF，再预览或打印转换件")


def peer_ip(request: Request) -> str:
    return request.client.host if request.client else ""


class RequestBoundary:
    def __init__(self, app, runtime: Runtime, admin: bool):
        self.app = app
        self.runtime = runtime
        self.admin = admin

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        source = scope.get("client")
        if self.admin:
            allowed = bool(source and source[0] == "127.0.0.1")
        else:
            allowed = bool(source and self.runtime.settings.allows_peer(source[0]))
        if not allowed:
            response = error_response(request_id, HubError(403, "NETWORK_DENIED", "地址不在受信任网络"))
            await response(scope, receive, send)
            return
        if (not self.admin or scope["method"] not in {"GET", "HEAD", "OPTIONS"}) and self.runtime.maintenance_mode():
            response = error_response(request_id, HubError(
                503, "HUB_MAINTENANCE", "Hub 正在进行维护，请稍后重试", retryable=True,
            ))
            await response(scope, receive, send)
            return
        headers = Headers(scope=scope)
        limit = 64 * 1024
        if not self.admin and scope["method"] == "POST" and scope["path"] == API + "/assets":
            limit = self.runtime.settings.max_file_bytes + LOCAL_HEADER_SIZE
        too_large = HubError(413, "FILE_TOO_LARGE", "上传文件或请求超过大小限制")
        declared = headers.get("content-length")
        if declared is not None:
            if not declared.isascii() or not declared.isdecimal() or len(declared) > 14:
                response = error_response(request_id, HubError(400, "INVALID_LENGTH", "无效的请求大小"))
                await response(scope, receive, send)
                return
            if int(declared) > limit:
                await error_response(request_id, too_large)(scope, receive, send)
                return
        size = 0

        async def bounded_receive():
            nonlocal size
            message = await receive()
            if message.get("type") == "http.request":
                size += len(message.get("body", b""))
                if size > limit:
                    raise too_large
            return message

        async def secure_send(message):
            if message["type"] == "http.response.start":
                response_headers = message.setdefault("headers", [])
                response_headers.append((b"x-request-id", request_id.encode()))
                response_headers.append((b"x-content-type-options", b"nosniff"))
                if not any(name.lower() == b"cache-control" for name, _ in response_headers):
                    response_headers.append((b"cache-control", b"no-store"))
            await send(message)

        await self.app(scope, bounded_receive, secure_send)


def build_app(runtime: Runtime, *, admin: bool) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await run_in_threadpool(runtime.start)
        try:
            yield
        finally:
            await run_in_threadpool(runtime.shutdown)

    app = FastAPI(
        title=f"Print Studio Hub {'Local Admin' if admin else 'Device'} API",
        version=__version__, docs_url=None, redoc_url=None, openapi_url=None,
        lifespan=None if admin else lifespan,
    )
    app.add_middleware(RequestBoundary, runtime=runtime, admin=admin)

    @app.exception_handler(HubError)
    async def handled(request: Request, exc: HubError):
        return error_response(request.state.request_id, exc)

    @app.exception_handler(PrintError)
    async def print_error(request: Request, exc: PrintError):
        return error_response(
            request.state.request_id, HubError(exc.status, exc.code, exc.message, retryable=exc.retryable),
        )

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError):
        fields = [".".join(str(part) for part in item["loc"]) for item in exc.errors()]
        return error_response(
            request.state.request_id, HubError(422, "INVALID_REQUEST", "参数不符合接口要求",
                                               details={"fields": fields}),
        )

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        messages = {400: "请求格式错误", 404: "接口不存在", 405: "接口不支持此方法"}
        return error_response(
            request.state.request_id, HubError(exc.status_code, "HTTP_ERROR",
                                               messages.get(exc.status_code, "请求失败")),
        )

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception):
        return error_response(
            request.state.request_id, HubError(500, "INTERNAL", "Hub 处理请求时发生内部错误"),
        )

    return app


def file_name(value: str) -> str:
    name = value.replace("\\", "/").rsplit("/", 1)[-1].strip()
    return "".join(ch for ch in name if ch.isprintable())[-200:]


def file_magic(header: bytes) -> str | None:
    if header.startswith(b"%PDF-"):
        return PDF
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return "image/webp"
    return None


def upload(runtime: Runtime, owner: str, file: UploadFile, name: str, sensitive: bool, password: str) -> dict:
    store = runtime.store
    documents = runtime.documents
    suffix = Path(name).suffix.lower()
    source_only = suffix in SOURCE_MIMES
    source = documents.temporary()
    canonical = documents.temporary()
    size = 0
    hash_ = sha256()
    created: list[str] = []
    try:
        runtime.check_disk()
        with source.open("xb") as destination:
            while chunk := file.file.read(1024 * 1024):
                size += len(chunk)
                if size > runtime.settings.max_file_bytes:
                    raise HubError(413, "FILE_TOO_LARGE", "文件超过 50 MiB 限制")
                hash_.update(chunk)
                destination.write(chunk)
        if source_only:
            mime = documents.call("inspect_source", source, filename=name)["mime"]
            page_count = 0
            warnings = []
        else:
            with source.open("rb") as original:
                mime = file_magic(original.read(16))
            if not mime or UPLOAD_MIMES.get(suffix) != mime:
                raise HubError(422, "UNSUPPORTED_FILE", "请选择有效的 PDF、JPG、PNG、WebP、Office 或 TXT 文件")
            if mime == PDF:
                info = documents.call(
                    "canonicalize_pdf", source, canonical, password=password, maxPages=runtime.settings.max_pages,
                )
            else:
                info = documents.call(
                    "canonicalize_image", source, canonical, maxPixels=runtime.settings.max_pixels,
                )
            page_count = info["pageCount"]
            warnings = info.get("warnings", [])
        expires = now() + ASSET_LIFETIME
        with store.write() as db:
            asset_id = store.save_asset(
                db, owner, source, name=name, mime=mime, kind="original", sensitive=sensitive,
                page_count=page_count, warnings=warnings, expires=expires, sha256=hash_.hexdigest(),
            )
            created.append(asset_id)
            if not source_only:
                created.append(store.save_asset(
                    db, owner, canonical, name=Path(name).stem + ".pdf", mime=PDF, kind="canonical",
                    sensitive=sensitive, page_count=page_count, warnings=warnings, parent=asset_id,
                    expires=expires,
                ))
        return {
            "assetId": asset_id, "name": name, "sha256": hash_.hexdigest(), "size": size, "mime": mime,
            "pageCount": page_count, "warnings": warnings,
        }
    except BaseException:
        for asset_id in created:
            store.path(asset_id).unlink(missing_ok=True)
        raise
    finally:
        source.unlink(missing_ok=True)
        canonical.unlink(missing_ok=True)


def create_public(runtime: Runtime) -> FastAPI:
    settings, store = runtime.settings, runtime.store
    app = build_app(runtime, admin=False)

    def device(credentials: Annotated[HTTPAuthorizationCredentials | None, Security(AUTH)]) -> str:
        if credentials is None or len(credentials.credentials) > 128:
            raise HubError(401, "DEVICE_UNAUTHORIZED", "请先配对设备")
        return store.authenticate(credentials.credentials)

    @app.get(API + "/health", response_model=Result[HealthResult], responses=errors(403))
    def health(request: Request):
        return ok(request, {"hubId": runtime.hub_id, "version": __version__, "transport": settings.transport})

    @app.get(API + "/status", response_model=Result[HubStatusResult], responses=errors(401, 403))
    def status(request: Request, _: Annotated[str, Depends(device)]):
        """Report Hub readiness and available capabilities without file or device details."""
        return ok(request, runtime.status())

    @app.post(API + "/pair", status_code=201, response_model=Result[PairResult],
              responses=errors(403, 410, 422, 429))
    def pair(request: Request, body: PairRequest):
        peer = peer_ip(request)
        runtime.limiter.check(peer, "pair", 12)
        return ok(request, store.pair(body.code, body.deviceName, peer))

    @app.post(API + "/pair/{session_id}/claim", response_model=Result[ClaimResult],
              response_model_exclude_none=True, responses=errors(403, 404, 409, 410, 422, 429))
    def claim(request: Request, session_id: Id, body: ClaimRequest):
        runtime.limiter.check(peer_ip(request), "claim", 90)
        return ok(request, store.claim(session_id, body.pollToken))

    @app.post(API + "/devices/current/revoke", response_model=Result[RevokeCurrentDeviceResult],
              responses=errors(401, 403, 404))
    def revoke_current_device(request: Request, owner: Annotated[str, Depends(device)]):
        """Revoke the pairing associated with the caller's credential."""
        forbid_cleartext(request, True)
        store.revoke(owner)
        return ok(request, {"deviceId": owner, "revoked": True})

    @app.get(API + "/printers", response_model=Result[PrinterInventoryResult], responses=errors(401, 403))
    def printers(request: Request, _: Annotated[str, Depends(device)]):
        return ok(request, runtime.printing.printer_inventory())

    @app.get(API + "/printers/{printer_id}/capabilities", response_model=Result[dict],
             responses=errors(401, 403, 404))
    def capabilities(request: Request, printer_id: str, _: Annotated[str, Depends(device)]):
        return ok(request, runtime.printing.capabilities(printer_id))

    @app.post(
        API + "/assets", status_code=201, response_model=Result[AssetResult],
        responses=errors(400, 401, 403, 413, 422, 503),
        openapi_extra={"requestBody": {"required": True, "content": {"multipart/form-data": {
            "schema": {"type": "object", "required": ["file"], "properties": {
                "file": {"type": "string", "format": "binary"}, "name": {"type": "string"},
                "password": {"type": "string", "maxLength": 256},
            }},
        }}}},
    )
    async def assets(request: Request, owner: Annotated[str, Depends(device)]):
        if not request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
            raise HubError(400, "INVALID_UPLOAD", "请使用 multipart/form-data 上传")
        sensitive = request.headers.get("X-PrintStudio-Sensitive", "").lower() == "true"
        forbid_cleartext(request, sensitive)
        async with request.form(max_files=1, max_fields=2, max_part_size=1024) as form:
            file = form.get("file")
            if not isinstance(file, UploadFile):
                raise HubError(400, "INVALID_UPLOAD", "请选择一个文件")
            name = form.get("name", file.filename)
            password = form.get("password", "")
            if not isinstance(name, str) or not isinstance(password, str) or len(password) > 256:
                raise HubError(422, "INVALID_UPLOAD", "文件名或 PDF 密码有误")
            name = file_name(name)
            if password:
                if Path(name).suffix.lower() in SOURCE_MIMES:
                    raise HubError(422, "INVALID_UPLOAD", "仅 PDF 文件支持提交打开密码")
                forbid_cleartext(request, True)
                sensitive = True
            data = await run_in_threadpool(upload, runtime, owner, file, name, sensitive, password)
            return ok(request, data)

    @app.post(API + "/conversions", status_code=202, response_model=Result[ConversionTaskResult],
              response_model_exclude_none=True, responses=errors(401, 403, 404, 409, 410, 422, 429, 503))
    def convert(request: Request, body: ConversionRequest, owner: Annotated[str, Depends(device)]):
        """Queue a source document for conversion to a PDF asset."""
        asset = store.asset(owner, body.assetId)
        forbid_cleartext(request, bool(asset["sensitive"]))
        return ok(request, runtime.conversions.submit(owner, body.assetId))

    @app.get(API + "/photo/presets", response_model=Result[PhotoPresetsResult],
             response_model_exclude_none=True, responses=errors(401, 403))
    def photo_presets(request: Request, _: Annotated[str, Depends(device)]):
        """List reference photo presets, paper sizes, and local matting availability."""
        return ok(request, runtime.photos.presets())

    @app.post(API + "/photo/render", status_code=202, response_model=Result[PhotoTaskResult],
              response_model_exclude_none=True, responses=errors(401, 403, 404, 409, 410, 422, 429, 503))
    def photo_render(request: Request, body: PhotoRenderRequest, owner: Annotated[str, Depends(device)]):
        """Queue a non-destructive edit of the original photo."""
        forbid_cleartext(request, True)
        return ok(request, runtime.photos.submit(
            owner, "render", body.sourceAssetId, body.recipe.model_dump(mode="json", exclude_none=True),
            mask_id=body.maskAssetId,
        ))

    @app.post(API + "/photo/matting", status_code=202, response_model=Result[PhotoTaskResult],
              response_model_exclude_none=True, responses=errors(401, 403, 404, 409, 410, 422, 429, 503))
    def photo_matting(request: Request, body: PhotoMattingRequest, owner: Annotated[str, Depends(device)]):
        """Queue extraction of a local photo's foreground mask."""
        forbid_cleartext(request, True)
        return ok(request, runtime.photos.submit(owner, "matting", body.sourceAssetId, {}))

    @app.post(API + "/photo/layout", status_code=202, response_model=Result[PhotoTaskResult],
              response_model_exclude_none=True, responses=errors(401, 403, 404, 409, 410, 422, 429, 503))
    def photo_layout(request: Request, body: PhotoLayoutRequest, owner: Annotated[str, Depends(device)]):
        """Queue a photo sheet PDF with specified physical dimensions."""
        forbid_cleartext(request, True)
        return ok(request, runtime.photos.submit(
            owner, "layout", body.assetId, body.model_dump(mode="json", exclude={"assetId"}),
        ))

    @app.post(API + "/scan/edges", response_model=Result[ScanEdgesResult],
              responses=errors(401, 403, 404, 410, 413, 422, 503))
    def scan_edges(request: Request, body: ScanEdgesRequest, owner: Annotated[str, Depends(device)]):
        """Find the photo's normalized page corners."""
        forbid_cleartext(request, True)
        return ok(request, runtime.tools.edges(owner, body.assetId))

    @app.post(API + "/scan/photos", status_code=202, response_model=Result[ToolTaskResult],
              response_model_exclude_none=True, responses=errors(401, 403, 404, 409, 410, 422, 429, 503))
    def scan_photos(request: Request, body: ScanPhotosRequest, owner: Annotated[str, Depends(device)]):
        """Queue a document scan PDF from cropped page photos."""
        forbid_cleartext(request, True)
        asset_ids = [page.assetId for page in body.pages]
        options = {
            "pages": [page.model_dump(mode="json", exclude={"assetId"}, exclude_none=True) for page in body.pages],
            "paper": body.paper,
            "dpi": body.dpi,
        }
        return ok(request, runtime.tools.submit(owner, "scan", asset_ids, options))

    @app.post(API + "/pdf/operations", status_code=202, response_model=Result[ToolTaskResult],
              response_model_exclude_none=True, responses=errors(401, 403, 404, 409, 410, 422, 429, 503))
    def pdf_operation(request: Request, body: PdfOperationRequest, owner: Annotated[str, Depends(device)]):
        """Queue a PDF operation on a device's existing assets."""
        forbid_cleartext(request, True)
        options = body.model_dump(mode="json", exclude={"assetIds"}, exclude_none=True)
        return ok(request, runtime.tools.submit(owner, "pdf", body.assetIds, options))

    @app.get(API + "/tasks/{task_id}", response_model=Result[AssetTaskResult],
             response_model_exclude_none=True, responses=errors(401, 403, 404, 410, 422))
    def task(request: Request, task_id: Id, owner: Annotated[str, Depends(device)]):
        """Fetch progress or outputs for a file processing task."""
        if runtime.photos.owns_task(owner, task_id):
            forbid_cleartext(request, True)
            return ok(request, runtime.photos.get(owner, task_id))
        if runtime.tools.owns_task(owner, task_id):
            forbid_cleartext(request, True)
            return ok(request, runtime.tools.get(owner, task_id))
        asset = runtime.conversions.source(owner, task_id)
        forbid_cleartext(request, bool(asset["sensitive"]))
        return ok(request, runtime.conversions.get(owner, task_id))

    @app.post(API + "/tasks/{task_id}/cancel", response_model=Result[AssetTaskResult],
              response_model_exclude_none=True, responses=errors(401, 403, 404, 409, 410, 422))
    def cancel_task(request: Request, task_id: Id, owner: Annotated[str, Depends(device)]):
        """Request cancellation and return the current task state."""
        if runtime.photos.owns_task(owner, task_id):
            forbid_cleartext(request, True)
            return ok(request, runtime.photos.cancel(owner, task_id))
        if runtime.tools.owns_task(owner, task_id):
            forbid_cleartext(request, True)
            return ok(request, runtime.tools.cancel(owner, task_id))
        asset = runtime.conversions.source(owner, task_id)
        forbid_cleartext(request, bool(asset["sensitive"]))
        return ok(request, runtime.conversions.cancel(owner, task_id))

    @app.get(API + "/library", response_model=Result[LibraryResult], responses=errors(400, 401, 403, 422))
    def library(
        request: Request, owner: Annotated[str, Depends(device)], mode: Literal["recent", "favorites", "works"] = "recent",
        q: Annotated[str | None, Query(max_length=120)] = None,
        category: Annotated[str | None, Query(max_length=40)] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 30,
        cursor: Annotated[str | None, Query(max_length=512)] = None,
    ):
        """List, filter, or search files owned by the current device."""
        forbid_cleartext(request, True)
        return ok(request, runtime.library.list(owner, mode=mode, q=q, category=category, limit=limit, cursor=cursor))

    @app.post(API + "/favorites", response_model=Result[LibraryItem], responses=errors(401, 403, 404, 410, 422))
    def favorite(request: Request, body: FavoriteRequest, owner: Annotated[str, Depends(device)]):
        """Set a library item's favorite status and optional display metadata."""
        forbid_cleartext(request, True)
        return ok(request, runtime.library.favorite(
            owner, body.assetId, body.favorite, name=body.name, category=body.category,
        ))

    @app.patch(API + "/assets/{asset_id}", response_model=Result[LibraryItem], responses=errors(401, 403, 404, 410, 422))
    @app.put(API + "/assets/{asset_id}", response_model=Result[LibraryItem], responses=errors(401, 403, 404, 410, 422))
    def update_asset(
        request: Request, asset_id: Id, body: LibraryMetadataRequest, owner: Annotated[str, Depends(device)],
    ):
        """Change the display name or category of a library item."""
        forbid_cleartext(request, True)
        return ok(request, runtime.library.update(owner, asset_id, name=body.name, category=body.category))

    @app.delete(API + "/assets/{asset_id}", response_model=Result[DeletedAssetResult],
                responses=errors(401, 403, 404, 409, 410, 422))
    def delete_asset(request: Request, asset_id: Id, owner: Annotated[str, Depends(device)]):
        """Delete an owned item unless a current workflow still references it."""
        forbid_cleartext(request, True)
        return ok(request, runtime.library.delete(owner, asset_id))

    @app.get(API + "/privacy", response_model=Result[PrivacySummaryResult], responses=errors(401, 403))
    def privacy_summary(request: Request, owner: Annotated[str, Depends(device)]):
        """Count the device's temporary files, photos, and print history."""
        forbid_cleartext(request, True)
        return ok(request, runtime.privacy.summary(owner))

    @app.post(API + "/privacy/cleanup", response_model=Result[PrivacyCleanupResult], responses=errors(401, 403, 422))
    def privacy_cleanup(request: Request, body: PrivacyCleanupRequest, owner: Annotated[str, Depends(device)]):
        """Preview or apply cleanup to a single device-owned category."""
        forbid_cleartext(request, True)
        if not body.dryRun and body.confirm != "DELETE":
            raise HubError(422, "PRIVACY_CONFIRM_REQUIRED", "请先确认清理范围，再删除所选文件或记录")
        return ok(request, runtime.privacy.cleanup(owner, body.scope, body.dryRun))

    @app.get(API + "/assets/{asset_id}/download", response_class=FileResponse, responses={
        200: {"description": "Original or derived file", "content": {
            mime: {"schema": {"type": "string", "format": "binary"}}
            for mime in sorted(set(UPLOAD_MIMES.values()) | set(SOURCE_MIMES.values()))
        }},
        **errors(401, 403, 404, 410, 422),
    })
    def download(request: Request, asset_id: Id, owner: Annotated[str, Depends(device)]):
        asset = store.asset(owner, asset_id)
        forbid_cleartext(request, bool(asset["sensitive"]))
        return FileResponse(store.path(asset_id), media_type=asset["mime"], filename=asset["name"])

    @app.get(API + "/assets/{asset_id}/pages/{page}", responses={
        200: {"content": {"image/png": {"schema": {"type": "string", "format": "binary"}}},
              "description": "PNG"},
        **errors(401, 403, 404, 409, 410, 422, 503),
    }, response_class=Response)
    def render(
        request: Request, asset_id: Id, page: int, owner: Annotated[str, Depends(device)],
        size: Literal["thumbnail", "preview"] = "thumbnail",
    ):
        asset = store.asset(owner, asset_id)
        forbid_cleartext(request, bool(asset["sensitive"]))
        require_previewable(asset["mime"])
        if page < 1 or page > asset["page_count"]:
            raise HubError(404, "PAGE_OUT_OF_RANGE", "页码超出文件范围")
        pdf_id = store.pdf_id(owner, asset)
        temporary = runtime.documents.temporary()
        try:
            runtime.documents.call(
                "render_pdf_page", store.path(pdf_id), temporary, page=page,
                maxEdge=360 if size == "thumbnail" else 1440,
            )
            return Response(temporary.read_bytes(), media_type="image/png")
        finally:
            temporary.unlink(missing_ok=True)

    @app.post(API + "/print-previews", status_code=201, response_model=Result[PreviewResult],
              responses=errors(401, 403, 404, 409, 410, 422, 503))
    def preview(request: Request, body: PreviewRequest, owner: Annotated[str, Depends(device)]):
        asset = store.asset(owner, body.assetId)
        forbid_cleartext(request, bool(asset["sensitive"]))
        require_previewable(asset["mime"])
        spec = body.spec.model_dump(mode="json")
        return ok(request, build_print_preview(runtime, owner, asset, spec, body.capVersion))

    @app.post(API + "/print-jobs", status_code=202, response_model=Result[PrintJobResult],
              responses=errors(400, 401, 403, 409, 410, 422, 503))
    def submit(
        request: Request, body: SubmitRequest, owner: Annotated[str, Depends(device)],
        key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
    ):
        return ok(request, runtime.submit_print(owner, key, body.previewId, body.mediaConfirmed))

    @app.get(API + "/print-jobs", response_model=Result[PrintHistoryResult], responses=errors(400, 401, 403, 404, 422))
    def print_history(
        request: Request, owner: Annotated[str, Depends(device)],
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
        cursor: Annotated[str | None, Query(max_length=512)] = None,
    ):
        """List the device's recent print jobs and their reported state."""
        forbid_cleartext(request, True)
        return ok(request, runtime.printing.history(owner, limit, cursor))

    @app.post(API + "/print-jobs/{job_id}/reprint", response_model=Result[ReprintResult],
              responses=errors(401, 403, 404, 409, 410, 422, 503))
    def reprint(request: Request, job_id: Id, owner: Annotated[str, Depends(device)]):
        """Prepare a new preview for review before a separate print confirmation."""
        forbid_cleartext(request, True)
        return ok(request, runtime.reprint(owner, job_id))

    @app.post(API + "/print-batches/previews", response_model=Result[BatchPreviewResult],
              responses=errors(401, 403, 404, 409, 410, 422, 503))
    def batch_previews(request: Request, body: BatchPreviewRequest, owner: Annotated[str, Depends(device)]):
        """Prepare one preview per ordered asset using a shared print configuration."""
        forbid_cleartext(request, True)
        return ok(request, runtime.preview_batch(owner, body.assetIds, body.spec.model_dump(mode="json"), body.capVersion))

    @app.post(API + "/print-batches", status_code=202, response_model=Result[BatchSubmitResult],
              responses=errors(400, 401, 403, 404, 409, 410, 422, 503))
    def submit_batch(
        request: Request, body: BatchSubmitRequest, owner: Annotated[str, Depends(device)],
        key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
    ):
        """Submit the confirmed previews as ordered print jobs."""
        forbid_cleartext(request, True)
        return ok(request, runtime.submit_batch(owner, key, [item.model_dump() for item in body.items]))

    @app.get(API + "/print-jobs/{job_id}", response_model=Result[PrintJobResult],
             responses=errors(401, 403, 404))
    def job(request: Request, job_id: str, owner: Annotated[str, Depends(device)]):
        return ok(request, runtime.printing.get(owner, job_id))

    @app.post(API + "/print-jobs/{job_id}/cancel", response_model=Result[PrintJobResult],
              responses=errors(401, 403, 404, 409))
    def cancel(request: Request, job_id: str, owner: Annotated[str, Depends(device)]):
        return ok(request, runtime.printing.cancel(owner, job_id))

    return app


def create_admin(runtime: Runtime) -> FastAPI:
    store = runtime.store
    app = build_app(runtime, admin=True)
    prefix = API + "/admin"

    def admin(credentials: Annotated[HTTPAuthorizationCredentials | None, Security(AUTH)]) -> None:
        if credentials is None or len(credentials.credentials) > 128 or not store.admin_matches(credentials.credentials):
            raise HubError(401, "ADMIN_UNAUTHORIZED", "需要 Hub 本机管理员凭证")

    authorized = [Depends(admin)]

    @app.post(prefix + "/pair-codes", status_code=201, dependencies=authorized)
    def pair_code(request: Request):
        code, expiry = store.issue_code()
        payload = json.dumps(
            {"v": 1, "baseUrl": runtime.settings.base_url, "hubId": runtime.hub_id, "code": code},
            separators=(",", ":"),
        )
        return ok(request, {"code": code, "expiresAt": timestamp(expiry), "qrPayload": payload})

    @app.get(prefix + "/pair", dependencies=authorized)
    def pending(request: Request):
        return ok(request, {"sessions": store.pending()})

    @app.post(prefix + "/pair/{session_id}/confirm", dependencies=authorized,
              responses=errors(401, 403, 404, 409, 410, 422, 503))
    def confirm(request: Request, session_id: Id, body: ConfirmRequest):
        if body.recoverDeviceId is not None and not body.approve:
            raise HubError(422, "INVALID_PAIR_RECOVERY", "请批准配对后再恢复设备文件库")
        return ok(request, {"state": store.confirm(
            session_id, body.approve, recover_device_id=body.recoverDeviceId,
        )})

    @app.get(prefix + "/devices", dependencies=authorized)
    def devices(request: Request):
        return ok(request, {"devices": store.devices()})

    @app.post(prefix + "/devices/{device_id}/revoke", dependencies=authorized)
    def revoke(request: Request, device_id: Id):
        store.revoke(device_id)
        return ok(request, {"deviceId": device_id, "revoked": True})

    @app.get(prefix + "/diagnostics", dependencies=authorized)
    def diagnose(request: Request):
        return ok(request, runtime.diagnostics())

    return app


app = create_public(Runtime(Settings()))
