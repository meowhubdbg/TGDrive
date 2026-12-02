"""Owner API for Google Drive; only the OAuth callback is state-guarded."""

from __future__ import annotations

import mimetypes
from typing import Any
from urllib.parse import quote

from fastapi import Depends, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from tgdrive.google_drive.service import GoogleDriveError, GoogleDriveService


class CredentialsRequest(BaseModel):
    client_id: str = Field(min_length=1, max_length=512)
    client_secret: str | None = Field(default=None, max_length=512)


class ImportRequest(BaseModel):
    file_id: str = Field(min_length=1, max_length=256)
    destination: str = Field(default="/", max_length=4096)


def _error(exc: GoogleDriveError) -> JSONResponse:
    return JSONResponse(
        {"detail": exc.detail, "code": exc.code},
        status_code=exc.status,
        headers={"Cache-Control": "no-store"},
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
        return JSONResponse(
            await service.status(request), headers={"Cache-Control": "no-store"}
        )

    @app.put("/api/v1/google-drive/credentials", dependencies=admin)
    async def save_credentials(payload: CredentialsRequest, request: Request):
        result = await service.save_credentials(
            payload.client_id, payload.client_secret
        )
        result["redirect_uri"] = service.redirect_uri(request)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.delete("/api/v1/google-drive/credentials", dependencies=admin)
    async def remove_credentials(request: Request):
        result = await service.remove_credentials()
        result["redirect_uri"] = service.redirect_uri(request)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/google-drive/connect", dependencies=admin)
    async def connect(request: Request):
        return JSONResponse(
            await service.begin_connect(request),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/v1/google-drive/callback")
    async def callback(
        code: str = Query(default="", max_length=4096),
        state: str = Query(default="", max_length=512),
        error: str = Query(default="", max_length=128),
    ):
        # Google returns here cross-site.  The one-time, hashed state plus
        # PKCE verifier bind this callback to the owner-started flow; no
        # provider error text or authorization code is reflected or logged.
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
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/google-drive/files", dependencies=admin)
    async def files(
        folder_id: str = Query(default="root", max_length=256),
        page_token: str | None = Query(default=None, max_length=4096),
        page_size: int = Query(default=100, ge=1, le=100),
    ):
        return JSONResponse(
            await service.list_files(
                folder_id=folder_id, page_token=page_token, page_size=page_size
            ),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/v1/google-drive/files/{file_id}", dependencies=admin)
    async def metadata(file_id: str):
        return JSONResponse(
            await service.metadata(file_id),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/v1/google-drive/files/{file_id}/download", dependencies=admin)
    async def download(file_id: str):
        context = service.open_download(file_id)
        response, filename, mime, item = await context.__aenter__()

        async def body():
            try:
                async for chunk in response.iter_chunks():
                    yield chunk
            finally:
                await context.__aexit__(None, None, None)

        headers = {
            "Cache-Control": "private, no-store",
            "Content-Disposition": (
                "attachment; filename*=UTF-8''" + quote(filename, safe="")
            ),
            "X-Content-Type-Options": "nosniff",
        }
        length = response.headers.get("Content-Length") or item.get("size")
        if length is not None and not item.get("export_mime_type"):
            headers["Content-Length"] = str(length)
        return StreamingResponse(
            body(),
            media_type=mime
            or mimetypes.guess_type(filename)[0]
            or "application/octet-stream",
            headers=headers,
        )

    @app.get("/api/v1/google-drive/files/{file_id}/preview", dependencies=admin)
    async def preview(file_id: str, request: Request):
        context = service.open_download(
            file_id,
            preview=True,
            range_header=request.headers.get("range"),
        )
        response, filename, mime, item = await context.__aenter__()
        if response.status == 416:
            headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, no-store"}
            content_range = response.headers.get("Content-Range")
            if content_range:
                headers["Content-Range"] = content_range
            await context.__aexit__(None, None, None)
            return Response(status_code=416, headers=headers)

        async def body():
            try:
                async for chunk in response.iter_chunks():
                    yield chunk
            finally:
                await context.__aexit__(None, None, None)

        headers = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "private, no-store",
            "Content-Disposition": (
                "inline; filename*=UTF-8''" + quote(filename, safe="")
            ),
            "Content-Security-Policy": "sandbox",
            "X-Content-Type-Options": "nosniff",
        }
        content_range = response.headers.get("Content-Range")
        if content_range:
            headers["Content-Range"] = content_range
        length = response.headers.get("Content-Length")
        if length is None and response.status == 200 and not item.get(
            "export_mime_type"
        ):
            length = item.get("size")
        if length is not None:
            headers["Content-Length"] = str(length)
        return StreamingResponse(
            body(),
            status_code=response.status,
            media_type=mime
            or mimetypes.guess_type(filename)[0]
            or "application/octet-stream",
            headers=headers,
        )

    @app.post("/api/v1/google-drive/import", dependencies=admin)
    async def import_item(payload: ImportRequest):
        record = await service.start_import(
            file_id=payload.file_id, destination=payload.destination
        )
        return JSONResponse(
            {"id": record.id, "job": record.as_dict()},
            status_code=202,
            headers={"Cache-Control": "no-store"},
        )
