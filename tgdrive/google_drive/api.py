"""Owner API for Google Drive; only the OAuth callback is state-guarded."""

from __future__ import annotations

import hashlib
import mimetypes
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import Depends, Query, Request
from fastapi.responses import (
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from pydantic import BaseModel, Field

from tgdrive.google_drive.service import (
    GoogleDriveError,
    GoogleDriveService,
    public_item,
)
from tgdrive.media.ranges import MalformedRange, RangeNotSatisfiable, parse_byte_range
from tgdrive.media.streaming import _content_disposition
from tgdrive.web.share_links import token_factory


class CredentialsRequest(BaseModel):
    client_id: str = Field(min_length=1, max_length=512)
    client_secret: str = Field(default="", max_length=512)


class ImportRequest(BaseModel):
    file_id: str = Field(min_length=1, max_length=256)
    destination: str = Field(default="/", max_length=4096)


class FolderRequest(BaseModel):
    parent_id: str = Field(default="root", min_length=1, max_length=256)
    name: str = Field(min_length=1, max_length=255)
    reuse_existing: bool = False


class RenameRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)


class ItemsRequest(BaseModel):
    file_ids: list[str] = Field(min_length=1, max_length=1000)
    allow_public_exposure: bool = False


class StarRequest(ItemsRequest):
    starred: bool


class MoveRequest(ItemsRequest):
    destination_id: str = Field(min_length=1, max_length=256)
    conflict: Literal["keep_both", "skip"] = "keep_both"


class CopyRequest(ItemsRequest):
    destination_id: str | None = Field(default=None, max_length=256)


class ShareRequest(BaseModel):
    file_id: str = Field(min_length=1, max_length=256)
    expires_in_days: int | None = Field(default=7, ge=1, le=3650)
    expires_at: datetime | None = None
    label: str = Field(default="", max_length=80)


class DownloadLinkRequest(BaseModel):
    file_id: str = Field(min_length=1, max_length=256)


def _error(exc: GoogleDriveError) -> JSONResponse:
    return JSONResponse(
        {"detail": exc.detail, "code": exc.code},
        status_code=exc.status,
        headers={"Cache-Control": "no-store"},
    )


def _no_store(value: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        value, status_code=status_code, headers={"Cache-Control": "no-store"}
    )


def _etag(item: dict[str, Any]) -> str:
    identity = "|".join(
        str(item.get(key) or "")
        for key in ("id", "modified_time", "size", "export_mime_type")
    )
    return 'W/"' + hashlib.sha256(identity.encode()).hexdigest() + '"'


async def google_content_response(
    service: GoogleDriveService,
    file_id: str,
    request: Request,
    *,
    download: bool = False,
    preview: bool = False,
    authorize: Any = None,
) -> Response:
    """Stream a Google file with the regular /file range and HEAD semantics."""
    if authorize is not None:
        await authorize()
    _raw, item = await service._resolve_with_raw(file_id)
    if item.get("trashed"):
        raise GoogleDriveError(
            "That Google Drive item was not found.",
            code="GOOGLE_DRIVE_NOT_FOUND",
            status=404,
        )
    if item.get("is_folder") or not item.get("downloadable"):
        raise GoogleDriveError(
            "That Google Drive item type cannot be downloaded or exported.",
            code="GOOGLE_DRIVE_UNSUPPORTED",
            status=400,
        )
    filename = str(item.get("export_name") or item.get("name") or "download")
    mime = str(
        item.get("export_mime_type")
        or item.get("effective_mime_type")
        or mimetypes.guess_type(filename)[0]
        or "application/octet-stream"
    )
    size = item.get("size") if not item.get("export_mime_type") else None
    if not isinstance(size, int):
        size = None
    tag = _etag(item)
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, no-store, no-transform",
        "Content-Disposition": _content_disposition(
            filename, mime, download=download, preview=preview
        ),
        "Content-Encoding": "identity",
        "ETag": tag,
        "X-Content-Type-Options": "nosniff",
    }
    if not download:
        headers["Content-Security-Policy"] = "sandbox"
    range_header = request.headers.get("range")
    if_range = request.headers.get("if-range")
    if if_range and if_range.strip() != tag:
        range_header = None
    selected = None
    if size is not None:
        try:
            selected = parse_byte_range(range_header, size)
        except MalformedRange:
            return Response(status_code=400, headers=headers)
        except RangeNotSatisfiable as exc:
            return Response(
                status_code=416,
                headers=headers | {"Content-Range": exc.content_range},
            )
    elif range_header and not re.fullmatch(
        r"bytes=(?:\d+-\d*|-\d+)", range_header.strip(), re.IGNORECASE
    ):
        return Response(status_code=400, headers=headers)

    if request.method == "HEAD":
        if selected is not None:
            headers["Content-Length"] = str(selected.length)
            if selected.content_range:
                headers["Content-Range"] = selected.content_range
            return Response(
                status_code=206 if selected.is_partial else 200,
                headers=headers,
                media_type=mime,
            )
        return Response(status_code=200, headers=headers, media_type=mime)

    forwarded_range = None
    if selected is not None and selected.is_partial:
        forwarded_range = f"bytes={selected.start}-{selected.end}"
    elif size is None and range_header:
        forwarded_range = range_header.strip()
    context = service.open_download(
        str(item["id"]), preview=preview, range_header=forwarded_range
    )
    response, response_name, response_mime, _item = await context.__aenter__()
    if response.status == 416:
        content_range = response.headers.get("Content-Range")
        if content_range:
            headers["Content-Range"] = content_range
        elif size is not None:
            headers["Content-Range"] = f"bytes */{size}"
        await context.__aexit__(None, None, None)
        return Response(status_code=416, headers=headers)
    filename = response_name or filename
    mime = response_mime or mime
    headers["Content-Disposition"] = _content_disposition(
        filename, mime, download=download, preview=preview
    )
    status_code = 200
    skip = 0
    remaining: int | None = None
    if selected is not None and selected.is_partial:
        status_code = 206
        headers["Content-Range"] = str(selected.content_range)
        headers["Content-Length"] = str(selected.length)
        remaining = selected.length
        if response.status == 200:
            skip = selected.start
    elif response.status == 206:
        status_code = 206
        content_range = response.headers.get("Content-Range")
        if content_range:
            headers["Content-Range"] = content_range
        length = response.headers.get("Content-Length")
        if length is not None:
            headers["Content-Length"] = str(length)
            try:
                remaining = int(length)
            except ValueError:
                remaining = None
    elif size is not None:
        headers["Content-Length"] = str(size)
    else:
        length = response.headers.get("Content-Length")
        if length is not None and not item.get("export_mime_type"):
            headers["Content-Length"] = str(length)

    async def body():
        nonlocal skip, remaining
        last_authorize = time.monotonic()
        try:
            async for chunk in response.iter_chunks():
                if authorize is not None and time.monotonic() - last_authorize >= 5:
                    await authorize()
                    last_authorize = time.monotonic()
                if skip:
                    if len(chunk) <= skip:
                        skip -= len(chunk)
                        continue
                    chunk = chunk[skip:]
                    skip = 0
                if remaining is not None:
                    if remaining <= 0:
                        break
                    chunk = chunk[:remaining]
                    remaining -= len(chunk)
                if chunk:
                    yield chunk
                if remaining == 0:
                    break
        finally:
            await context.__aexit__(None, None, None)

    return StreamingResponse(
        body(), status_code=status_code, media_type=mime, headers=headers
    )


def register_google_drive_routes(
    app: Any,
    service: GoogleDriveService,
    *,
    require_admin: Any,
) -> None:
    admin = [Depends(require_admin)]
    app.state.google_drive = service

    @app.exception_handler(GoogleDriveError)
    async def google_drive_error(_request: Request, exc: GoogleDriveError):
        return _error(exc)

    @app.get("/api/v1/google-drive/status", dependencies=admin)
    async def status(request: Request):
        return _no_store(await service.status(request))

    @app.put("/api/v1/google-drive/credentials", dependencies=admin)
    async def save_credentials(payload: CredentialsRequest, request: Request):
        result = await service.save_credentials(
            payload.client_id, payload.client_secret
        )
        result["redirect_uri"] = service.redirect_uri(request)
        return _no_store(result)

    @app.delete("/api/v1/google-drive/credentials", dependencies=admin)
    async def remove_credentials(request: Request):
        result = await service.remove_credentials()
        result["redirect_uri"] = service.redirect_uri(request)
        return _no_store(result)

    @app.post("/api/v1/google-drive/connect", dependencies=admin)
    async def connect(request: Request):
        return _no_store(await service.begin_connect(request))

    @app.get("/api/v1/google-drive/callback")
    async def callback(
        code: str = Query(default="", max_length=4096),
        state: str = Query(default="", max_length=512),
        error: str = Query(default="", max_length=128),
    ):
        if error:
            return RedirectResponse("/?view=google-drive&google=error", status_code=303)
        try:
            await service.complete_connect(code=code, state=state)
        except GoogleDriveError:
            return RedirectResponse("/?view=google-drive&google=error", status_code=303)
        return RedirectResponse("/?view=google-drive&google=connected", status_code=303)

    @app.post("/api/v1/google-drive/disconnect", dependencies=admin)
    async def disconnect(request: Request):
        result = await service.disconnect()
        result["redirect_uri"] = service.redirect_uri(request)
        return _no_store(result)

    @app.get("/api/v1/google-drive/files", dependencies=admin)
    async def files(
        folder_id: str = Query(default="root", max_length=256),
        page_token: str | None = Query(default=None, max_length=4096),
        page_size: int = Query(default=100, ge=1, le=100),
        q: str = Query(default="", max_length=255),
        view: Literal["files", "starred", "trash"] = "files",
        all_items: bool = False,
    ):
        if all_items:
            items = await service.list_all_files(
                folder_id=folder_id, query=q, view=view
            )
            return _no_store(
                {
                    "folder_id": folder_id,
                    "view": view,
                    "query": q,
                    "items": [public_item(item) for item in items],
                    "next_page_token": None,
                }
            )
        page = await service.list_files(
            folder_id=folder_id,
            page_token=page_token,
            page_size=page_size,
            query=q,
            view=view,
        )
        page["items"] = [public_item(item) for item in page["items"]]
        return _no_store(page)

    @app.get("/api/v1/google-drive/files/{file_id}", dependencies=admin)
    async def metadata(file_id: str):
        return _no_store(public_item(await service.metadata(file_id)))

    @app.api_route(
        "/api/v1/google-drive/files/{file_id}/content",
        methods=["GET", "HEAD"],
        dependencies=admin,
    )
    async def content(
        file_id: str,
        request: Request,
        download: bool = False,
        preview: bool = False,
    ):
        return await google_content_response(
            service, file_id, request, download=download, preview=preview
        )

    @app.get("/api/v1/google-drive/files/{file_id}/download", dependencies=admin)
    async def download(file_id: str, request: Request):
        return await google_content_response(service, file_id, request, download=True)

    @app.get("/api/v1/google-drive/files/{file_id}/preview", dependencies=admin)
    async def preview(file_id: str, request: Request):
        return await google_content_response(service, file_id, request, preview=True)

    @app.get(
        "/api/v1/google-drive/files/{file_id}/preview-descriptor",
        dependencies=admin,
    )
    async def preview_descriptor(file_id: str):
        _raw, item = await service._resolve_with_raw(file_id)
        if item.get("trashed"):
            raise GoogleDriveError(
                "That Google Drive item was not found.",
                code="GOOGLE_DRIVE_NOT_FOUND",
                status=404,
            )
        return _no_store(
            await service.preview_descriptor(
                item, path="/" + str(item["id"]), owner=True
            )
        )

    @app.get("/api/v1/google-drive/files/{file_id}/media", dependencies=admin)
    async def media(file_id: str):
        _raw, item = await service._resolve_with_raw(file_id)
        return _no_store(
            {
                "original": {
                    "id": "original",
                    "label": "Original",
                    "is_original": True,
                    "size": item.get("size"),
                    "mime_type": item.get("export_mime_type")
                    or item.get("effective_mime_type"),
                },
                "variants": [],
            }
        )

    @app.get("/api/v1/google-drive/files/{file_id}/thumbnail", dependencies=admin)
    @app.get("/api/v1/google-drive/files/{file_id}/poster", dependencies=admin)
    async def thumbnail(file_id: str):
        _raw, item = await service._resolve_with_raw(file_id)
        result = await service.thumbnail_bytes(item)
        headers = {"Cache-Control": "private, no-cache", "Vary": "Cookie"}
        if result is None:
            return Response(status_code=204, headers=headers)
        content, mime = result
        headers["ETag"] = '"' + hashlib.sha256(content).hexdigest() + '"'
        return Response(content, media_type=mime, headers=headers)

    @app.get("/api/v1/google-drive/files/{file_id}/books", dependencies=admin)
    async def books(
        file_id: str,
        entry: str | None = Query(default=None, min_length=1, max_length=1024),
    ):
        from tgdrive.media.books import parse_book

        _raw, item = await service._resolve_with_raw(file_id)
        data = {
            "name": item.get("export_name") or item.get("name"),
            "size": int(item.get("size") or 0),
        }

        async def fetch(start: int, count: int) -> bytes:
            return await service.read_range(str(item["id"]), start, count)

        result = await parse_book(data, fetch, entry, raw_images=True)
        if result.get("kind") == "image":
            return Response(
                result["content"],
                media_type=result["mime"],
                headers={
                    "Cache-Control": "private, no-cache",
                    "X-Content-Type-Options": "nosniff",
                },
            )
        return _no_store(result)

    @app.post("/api/v1/google-drive/folders", dependencies=admin, status_code=201)
    async def create_folder(payload: FolderRequest):
        item = await service.create_folder(
            parent_id=payload.parent_id,
            name=payload.name,
            reuse_existing=payload.reuse_existing,
        )
        return _no_store({"item": public_item(item)}, status_code=201)

    @app.patch("/api/v1/google-drive/files/{file_id}/rename", dependencies=admin)
    async def rename(file_id: str, payload: RenameRequest):
        item = await service.rename(file_id, payload.name)
        return _no_store({"item": public_item(item)})

    @app.post("/api/v1/google-drive/items/star", dependencies=admin)
    async def star(payload: StarRequest):
        return _no_store(
            {"results": await service.star(payload.file_ids, payload.starred)}
        )

    @app.post("/api/v1/google-drive/items/move", dependencies=admin)
    async def move(payload: MoveRequest):
        return _no_store(
            {
                "results": await service.move(
                    payload.file_ids,
                    payload.destination_id,
                    conflict=payload.conflict,
                    allow_public_exposure=payload.allow_public_exposure,
                )
            }
        )

    @app.post("/api/v1/google-drive/items/copy", dependencies=admin)
    async def copy(payload: CopyRequest):
        return _no_store(
            {
                "results": await service.copy(
                    payload.file_ids,
                    payload.destination_id,
                    allow_public_exposure=payload.allow_public_exposure,
                )
            }
        )

    @app.post("/api/v1/google-drive/items/trash", dependencies=admin)
    async def trash(payload: ItemsRequest):
        return _no_store({"results": await service.trash(payload.file_ids)})

    @app.post("/api/v1/google-drive/items/restore", dependencies=admin)
    async def restore(payload: ItemsRequest):
        return _no_store(
            {
                "results": await service.restore(
                    payload.file_ids,
                    allow_public_exposure=payload.allow_public_exposure,
                )
            }
        )

    @app.post("/api/v1/google-drive/items/delete", dependencies=admin)
    async def delete(payload: ItemsRequest):
        return _no_store(
            {"results": await service.delete_permanently(payload.file_ids)}
        )

    @app.post("/api/v1/google-drive/uploads", dependencies=admin, status_code=201)
    async def upload(
        request: Request,
        folder_id: str = Query(default="root", max_length=256),
        name: str = Query(min_length=1, max_length=255),
        mime_type: str = Query(default="application/octet-stream", max_length=255),
        allow_public_exposure: bool = False,
    ):
        length = request.headers.get("content-length")
        try:
            size = int(length) if length is not None else -1
        except ValueError:
            size = -1
        if size < 0:
            raise GoogleDriveError(
                "The Google Drive upload size is invalid.",
                code="GOOGLE_DRIVE_INVALID_OPERATION",
                status=400,
            )
        item = await service.upload_stream(
            folder_id=folder_id,
            name=name,
            mime_type=mime_type,
            size=size,
            chunks=request.stream(),
            allow_public_exposure=allow_public_exposure,
        )
        return _no_store({"item": public_item(item)}, status_code=201)

    @app.post("/api/v1/google-drive/shares", dependencies=admin, status_code=201)
    async def create_share(payload: ShareRequest):
        expires = (
            payload.expires_at.isoformat()
            if payload.expires_at
            else (
                datetime.now(UTC) + timedelta(days=payload.expires_in_days)
            ).isoformat()
            if payload.expires_in_days
            else None
        )
        result = await service.create_share(
            payload.file_id,
            expires_at=expires,
            label=payload.label,
            token_factory=token_factory(service.settings),
        )
        return _no_store(result, status_code=201)

    @app.post("/api/v1/google-drive/download-links", dependencies=admin)
    async def download_link(payload: DownloadLinkRequest, request: Request):
        result = await service.download_link(
            payload.file_id,
            token_factory=token_factory(service.settings),
            base_url=str(request.base_url),
        )
        return _no_store(result)

    @app.post("/api/v1/google-drive/import", dependencies=admin)
    async def import_item(payload: ImportRequest):
        record = await service.start_import(
            file_id=payload.file_id, destination=payload.destination
        )
        return _no_store({"id": record.id, "job": record.as_dict()}, status_code=202)
