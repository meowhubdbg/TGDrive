"""Installer-owned Google Drive OAuth, live browsing, download and import.

Only fixed Google endpoints are contacted.  The installer supplies their own
OAuth web client; credentials and tokens stay in the private MongoDB settings
collection and are never returned by the status API.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import secrets
import shutil
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote, urlencode, urlsplit

import aiofiles
import aiohttp

from tgdrive.core.security import safe_name
from tgdrive.transfers.staging import check_staging
from tgdrive.transfers.tasks import TransferRecord, TransferStatus

logger = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_OAUTH_ENDPOINT = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
DRIVE_API = "https://www.googleapis.com/drive/v3"
SCOPE = "https://www.googleapis.com/auth/drive.readonly"
CALLBACK_PATH = "/api/v1/google-drive/callback"
FOLDER_MIME = "application/vnd.google-apps.folder"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,512}$")
_CHUNK = 1024 * 1024
_STATE_TTL = 600
_MAX_IMPORT_ITEMS = 10000
_MAX_IMPORT_DEPTH = 64

# Google-native documents are exported to editable, widely supported formats.
EXPORT_FORMATS: dict[str, tuple[str, str]] = {
    "application/vnd.google-apps.document": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".docx",
    ),
    "application/vnd.google-apps.spreadsheet": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xlsx",
    ),
    "application/vnd.google-apps.presentation": (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".pptx",
    ),
    "application/vnd.google-apps.drawing": ("image/png", ".png"),
}


class GoogleDriveError(RuntimeError):
    """Safe, user-facing Google Drive failure (never contains provider bodies)."""

    def __init__(self, detail: str, *, code: str, status: int = 502):
        super().__init__(detail)
        self.detail = detail
        self.code = code
        self.status = status


class StreamResponse(Protocol):
    status: int
    headers: Any

    def iter_chunks(self) -> AsyncIterator[bytes]: ...


class GoogleTransport(Protocol):
    async def request_json(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]: ...

    def stream(
        self, url: str, *, headers: dict[str, str], params: dict[str, str] | None = None
    ) -> Any: ...


class _AiohttpStream:
    def __init__(self, response: Any):
        self._response = response
        self.status = response.status
        self.headers = response.headers

    async def iter_chunks(self) -> AsyncIterator[bytes]:
        async for chunk in self._response.content.iter_chunked(_CHUNK):
            if chunk:
                yield chunk


class AiohttpGoogleTransport:
    """Small fixed-endpoint transport; redirects are never followed blindly."""

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                # No total timeout: large downloads/imports stream for as
                # long as bytes keep arriving. JSON calls bound themselves.
                timeout=aiohttp.ClientTimeout(
                    total=None, sock_connect=30, sock_read=120
                ),
                trust_env=False,
            )
        return self._session

    async def request_json(self, method, url, *, headers=None, params=None, data=None):
        try:
            async with self._get_session().request(
                method,
                url,
                headers=headers,
                params=params,
                data=data,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=60, sock_read=60),
            ) as response:
                try:
                    payload = await response.json(content_type=None)
                except Exception:
                    payload = {}
                return response.status, payload if isinstance(payload, dict) else {}
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise GoogleDriveError(
                "Google Drive could not be reached. "
                "Check the server connection and retry.",
                code="GOOGLE_DRIVE_UNAVAILABLE",
                status=503,
            ) from exc

    @asynccontextmanager
    async def stream(self, url, *, headers, params=None):
        try:
            async with self._get_session().get(
                url,
                headers={"Accept-Encoding": "identity", **headers},
                params=params,
                allow_redirects=True,
            ) as response:
                yield _AiohttpStream(response)
        except GoogleDriveError:
            raise
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise GoogleDriveError(
                "Google Drive could not be reached. "
                "Check the server connection and retry.",
                code="GOOGLE_DRIVE_UNAVAILABLE",
                status=503,
            ) from exc

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def validate_file_id(value: str) -> str:
    if value == "root" or _ID_RE.fullmatch(value or ""):
        return value
    raise GoogleDriveError(
        "The Google Drive item identifier is invalid.",
        code="GOOGLE_DRIVE_INVALID_ID",
        status=400,
    )


def export_target(mime_type: str, name: str) -> tuple[str, str] | None:
    target = EXPORT_FORMATS.get(mime_type)
    if target is None:
        return None
    export_mime, extension = target
    stem = safe_name(name)
    if not stem.lower().endswith(extension):
        stem += extension
    return export_mime, stem


def describe_file(row: dict[str, Any]) -> dict[str, Any]:
    mime = str(row.get("mimeType") or "application/octet-stream")
    name = str(row.get("name") or "Untitled")
    shortcut = row.get("shortcutDetails") or {}
    target_mime = shortcut.get("targetMimeType") if isinstance(shortcut, dict) else None
    effective_mime = str(target_mime or mime)
    export = export_target(effective_mime, name)
    size_raw = row.get("size")
    try:
        size = int(size_raw) if size_raw is not None else None
    except TypeError, ValueError:
        size = None
    is_folder = effective_mime == FOLDER_MIME
    downloadable = bool(
        not is_folder
        and (export or not effective_mime.startswith("application/vnd.google-apps."))
    )
    preview_mime = export[0] if export else effective_mime
    preview_kind = (
        "image"
        if downloadable and preview_mime.startswith("image/")
        else "video"
        if downloadable and preview_mime.startswith("video/")
        else None
    )
    return {
        "id": str(row.get("id") or ""),
        "name": name,
        "mime_type": mime,
        "size": size,
        "modified_time": row.get("modifiedTime"),
        "is_folder": is_folder,
        "is_shortcut": mime == SHORTCUT_MIME,
        "target_id": shortcut.get("targetId") if isinstance(shortcut, dict) else None,
        "target_mime_type": target_mime,
        "export_mime_type": export[0] if export else None,
        "export_name": export[1] if export else None,
        "downloadable": downloadable,
        "preview_kind": preview_kind,
        "unsupported": bool(not is_folder and not downloadable),
    }


def _import_error(name: Any, code: str, detail: str) -> dict[str, str]:
    """Structured per-item import error; the UI translates by code."""
    return {"name": str(name), "code": code, "detail": detail}


class GoogleDriveService:
    def __init__(
        self,
        settings: Any,
        runtime_provider: Callable[[], Any],
        *,
        transport: GoogleTransport | None = None,
    ) -> None:
        self.settings = settings
        self._runtime_provider = runtime_provider
        self.transport = transport or AiohttpGoogleTransport()
        self._pending: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()

    # -- storage ---------------------------------------------------------
    def _backend(self) -> Any:
        runtime = self._runtime_provider()
        backend = getattr(runtime, "mongo", None)
        if backend is None:
            from tgdrive.storage.mongo import for_directory

            backend = for_directory(self.settings.resolved_data_dir)
        if backend is None:
            raise GoogleDriveError(
                "Google Drive settings require a configured MongoDB database.",
                code="GOOGLE_DRIVE_UNAVAILABLE",
                status=503,
            )
        return backend

    def _read(self) -> dict[str, Any]:
        backend = self._backend()
        try:
            row = backend.db.settings.find_one({"_id": "google_drive"})
        except Exception as exc:
            raise GoogleDriveError(
                "Google Drive settings are unavailable. Check MongoDB and retry.",
                code="GOOGLE_DRIVE_UNAVAILABLE",
                status=503,
            ) from exc
        document = (row or {}).get("document")
        return dict(document) if isinstance(document, dict) else {}

    def _write(self, document: dict[str, Any]) -> None:
        backend = self._backend()
        value = {"_id": "google_drive", "document": document}
        try:
            if callable(getattr(backend, "write", None)):
                backend.write(
                    backend.db.settings,
                    "replace_one",
                    {"_id": "google_drive"},
                    value,
                    upsert=True,
                )
            else:
                backend.db.settings.replace_one(
                    {"_id": "google_drive"}, value, upsert=True
                )
        except GoogleDriveError:
            raise
        except Exception as exc:
            raise GoogleDriveError(
                "Google Drive settings could not be saved. Check MongoDB and retry.",
                code="GOOGLE_DRIVE_UNAVAILABLE",
                status=503,
            ) from exc

    def _delete(self) -> None:
        backend = self._backend()
        try:
            if callable(getattr(backend, "write", None)):
                backend.write(
                    backend.db.settings, "delete_one", {"_id": "google_drive"}
                )
            else:
                backend.db.settings.delete_one({"_id": "google_drive"})
        except Exception as exc:
            raise GoogleDriveError(
                "Google Drive settings could not be removed. Check MongoDB and retry.",
                code="GOOGLE_DRIVE_UNAVAILABLE",
                status=503,
            ) from exc

    # -- status / credentials -------------------------------------------
    def redirect_uri(self, request: Any | None = None) -> str:
        public = getattr(self.settings, "public_url", None)
        if public:
            return str(public).rstrip("/") + CALLBACK_PATH
        if request is not None:
            return str(request.base_url).rstrip("/") + CALLBACK_PATH
        return CALLBACK_PATH

    async def status(self, request: Any | None = None) -> dict[str, Any]:
        document = await asyncio.to_thread(self._read)
        return {
            "configured": bool(
                document.get("client_id") and document.get("client_secret")
            ),
            "connected": bool(document.get("refresh_token")),
            "client_id": document.get("client_id") or "",
            "client_secret_configured": bool(document.get("client_secret")),
            "account_name": document.get("account_name") or "",
            "account_email": document.get("account_email") or "",
            "connected_at": document.get("connected_at"),
            "redirect_uri": self.redirect_uri(request),
            "scope": SCOPE,
        }

    async def _revoke_tokens(self, document: dict[str, Any]) -> None:
        tokens = {
            str(document[key])
            for key in ("refresh_token", "access_token")
            if document.get(key)
        }
        for token in tokens:
            with suppress(Exception):
                await self.transport.request_json(
                    "POST", REVOKE_URL, data={"token": token}
                )

    async def save_credentials(
        self, client_id: str, client_secret: str | None
    ) -> dict[str, Any]:
        client_id = (client_id or "").strip()
        secret = (client_secret or "").strip()
        if not _CLIENT_ID_RE.fullmatch(client_id):
            raise GoogleDriveError(
                "Enter a valid Google OAuth client ID.",
                code="GOOGLE_DRIVE_CREDENTIALS_INVALID",
                status=400,
            )
        if secret and (
            not 8 <= len(secret) <= 512
            or any(character.isspace() or ord(character) < 32 for character in secret)
        ):
            raise GoogleDriveError(
                "Enter a valid Google OAuth client secret.",
                code="GOOGLE_DRIVE_CREDENTIALS_INVALID",
                status=400,
            )
        async with self._lock:
            document = await asyncio.to_thread(self._read)
            if not secret:
                if document.get("client_id") != client_id or not document.get(
                    "client_secret"
                ):
                    raise GoogleDriveError(
                        "Enter the Google OAuth client secret.",
                        code="GOOGLE_DRIVE_CREDENTIALS_INVALID",
                        status=400,
                    )
                secret = str(document["client_secret"])
            changed = (
                document.get("client_id") != client_id
                or document.get("client_secret") != secret
            )
            if changed:
                await self._revoke_tokens(document)
            updated = {
                "schema_version": 1,
                "client_id": client_id,
                "client_secret": secret,
            }
            if not changed:
                updated.update(
                    {
                        key: document[key]
                        for key in (
                            "access_token",
                            "refresh_token",
                            "token_expiry",
                            "account_name",
                            "account_email",
                            "connected_at",
                            "scope",
                        )
                        if key in document
                    }
                )
            await asyncio.to_thread(self._write, updated)
        return await self.status()

    async def remove_credentials(self) -> dict[str, Any]:
        await self.disconnect()
        async with self._lock:
            await asyncio.to_thread(self._delete)
        return await self.status()

    # -- OAuth ------------------------------------------------------------
    async def begin_connect(self, request: Any) -> dict[str, str]:
        document = await asyncio.to_thread(self._read)
        if not document.get("client_id") or not document.get("client_secret"):
            raise GoogleDriveError(
                "Save your Google OAuth client ID and secret first.",
                code="GOOGLE_DRIVE_NOT_CONFIGURED",
                status=409,
            )
        redirect_uri = self.redirect_uri(request)
        parsed = urlsplit(redirect_uri)
        if parsed.scheme != "https" and parsed.hostname not in {
            "localhost",
            "127.0.0.1",
        }:
            raise GoogleDriveError(
                "Google sign-in needs the public HTTPS address of this TGDrive. "
                "Set PUBLIC_URL and register the exact redirect URI shown here.",
                code="GOOGLE_DRIVE_REDIRECT_INVALID",
                status=409,
            )
        state = secrets.token_urlsafe(32)
        verifier = _b64url(secrets.token_bytes(48))
        challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
        now = time.time()
        self._pending = {
            key: value
            for key, value in self._pending.items()
            if value["expires_at"] > now
        }
        self._pending[hashlib.sha256(state.encode()).hexdigest()] = {
            "expires_at": now + _STATE_TTL,
            "verifier": verifier,
            "redirect_uri": redirect_uri,
            "client_id": document["client_id"],
        }
        query = urlencode(
            {
                "client_id": document["client_id"],
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": SCOPE,
                "access_type": "offline",
                "prompt": "consent",
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        return {"authorization_url": f"{AUTH_URL}?{query}"}

    async def complete_connect(self, *, code: str, state: str) -> None:
        key = hashlib.sha256((state or "").encode()).hexdigest()
        pending = self._pending.pop(key, None)
        if (
            pending is None
            or pending["expires_at"] <= time.time()
            or not code
            or len(code) > 4096
        ):
            raise GoogleDriveError(
                "The Google sign-in link expired or was not started by TGDrive. "
                "Start the connection again.",
                code="GOOGLE_DRIVE_STATE_INVALID",
                status=400,
            )
        async with self._lock:
            document = await asyncio.to_thread(self._read)
            if document.get("client_id") != pending["client_id"]:
                raise GoogleDriveError(
                    "The Google OAuth client changed during sign-in. Start again.",
                    code="GOOGLE_DRIVE_STATE_INVALID",
                    status=400,
                )
            status, payload = await self.transport.request_json(
                "POST",
                GOOGLE_OAUTH_ENDPOINT,
                data={
                    "client_id": str(document["client_id"]),
                    "client_secret": str(document["client_secret"]),
                    "code": code,
                    "code_verifier": pending["verifier"],
                    "grant_type": "authorization_code",
                    "redirect_uri": pending["redirect_uri"],
                },
            )
            if status != 200 or not payload.get("access_token"):
                raise GoogleDriveError(
                    "Google did not accept the sign-in. Check the OAuth client "
                    "and redirect URI, then start again.",
                    code="GOOGLE_DRIVE_OAUTH_FAILED",
                    status=502,
                )
            refresh = payload.get("refresh_token")
            if not refresh:
                raise GoogleDriveError(
                    "Google did not return offline access. Remove TGDrive from "
                    "your Google account permissions and connect again.",
                    code="GOOGLE_DRIVE_REFRESH_MISSING",
                    status=502,
                )
            updated = dict(document)
            updated.update(
                access_token=str(payload["access_token"]),
                refresh_token=str(refresh),
                token_expiry=time.time() + int(payload.get("expires_in") or 3600),
                connected_at=time.time(),
                scope=SCOPE,
            )
            await asyncio.to_thread(self._write, updated)
            try:
                about = await self._api_get_locked(
                    "/about", {"fields": "user(displayName,emailAddress)"}
                )
                user = about.get("user") or {}
                document = await asyncio.to_thread(self._read)
                document.update(
                    account_name=str(user.get("displayName") or ""),
                    account_email=str(user.get("emailAddress") or ""),
                )
                await asyncio.to_thread(self._write, document)
            except GoogleDriveError:
                logger.warning("Google Drive account details could not be loaded")

    async def disconnect(self) -> dict[str, Any]:
        async with self._lock:
            document = await asyncio.to_thread(self._read)
            await self._revoke_tokens(document)
            for key in (
                "access_token",
                "refresh_token",
                "token_expiry",
                "account_name",
                "account_email",
                "connected_at",
                "scope",
            ):
                document.pop(key, None)
            if document:
                await asyncio.to_thread(self._write, document)
        return await self.status()

    async def _access_token_locked(self, *, force_refresh: bool = False) -> str:
        document = await asyncio.to_thread(self._read)
        if not document.get("client_id") or not document.get("client_secret"):
            raise GoogleDriveError(
                "Save your Google OAuth client ID and secret first.",
                code="GOOGLE_DRIVE_NOT_CONFIGURED",
                status=409,
            )
        if not document.get("refresh_token"):
            raise GoogleDriveError(
                "Connect a Google Drive account first.",
                code="GOOGLE_DRIVE_NOT_CONNECTED",
                status=409,
            )
        expiry = document.get("token_expiry")
        if (
            not force_refresh
            and document.get("access_token")
            and isinstance(expiry, (int, float))
            and expiry > time.time() + 60
        ):
            return str(document["access_token"])
        status, payload = await self.transport.request_json(
            "POST",
            GOOGLE_OAUTH_ENDPOINT,
            data={
                "client_id": str(document["client_id"]),
                "client_secret": str(document["client_secret"]),
                "refresh_token": str(document["refresh_token"]),
                "grant_type": "refresh_token",
            },
        )
        if status != 200 or not payload.get("access_token"):
            if payload.get("error") == "invalid_grant" or status in {400, 401}:
                for key in (
                    "access_token",
                    "refresh_token",
                    "token_expiry",
                    "account_name",
                    "account_email",
                    "connected_at",
                ):
                    document.pop(key, None)
                await asyncio.to_thread(self._write, document)
                raise GoogleDriveError(
                    "Google Drive access expired or was revoked. "
                    "Connect the account again.",
                    code="GOOGLE_DRIVE_REAUTH_REQUIRED",
                    status=409,
                )
            raise GoogleDriveError(
                "Google Drive access could not be refreshed. Retry shortly.",
                code="GOOGLE_DRIVE_UNAVAILABLE",
                status=503,
            )
        document["access_token"] = str(payload["access_token"])
        if payload.get("refresh_token"):
            document["refresh_token"] = str(payload["refresh_token"])
        document["token_expiry"] = time.time() + int(payload.get("expires_in") or 3600)
        await asyncio.to_thread(self._write, document)
        return str(document["access_token"])

    def _provider_error(self, status: int) -> GoogleDriveError:
        if status == 404:
            return GoogleDriveError(
                "That Google Drive item was not found.",
                code="GOOGLE_DRIVE_NOT_FOUND",
                status=404,
            )
        if status == 429:
            return GoogleDriveError(
                "Google Drive is rate limiting requests. Retry shortly.",
                code="GOOGLE_DRIVE_RATE_LIMITED",
                status=429,
            )
        if status == 403:
            return GoogleDriveError(
                "Google Drive refused access to that item or quota was exceeded.",
                code="GOOGLE_DRIVE_FORBIDDEN",
                status=403,
            )
        return GoogleDriveError(
            "Google Drive returned an error. Retry shortly.",
            code="GOOGLE_DRIVE_PROVIDER_ERROR",
            status=502,
        )

    async def _api_get_locked(
        self, path: str, params: dict[str, str] | None = None
    ) -> dict[str, Any]:
        token = await self._access_token_locked()
        status, payload = await self.transport.request_json(
            "GET",
            DRIVE_API + path,
            headers={"Authorization": f"Bearer {token}"},
            params=params,
        )
        if status == 401:
            token = await self._access_token_locked(force_refresh=True)
            status, payload = await self.transport.request_json(
                "GET",
                DRIVE_API + path,
                headers={"Authorization": f"Bearer {token}"},
                params=params,
            )
        if status != 200:
            raise self._provider_error(status)
        return payload

    async def _api_get(
        self, path: str, params: dict[str, str] | None = None
    ) -> dict[str, Any]:
        async with self._lock:
            return await self._api_get_locked(path, params)

    # -- live browsing ----------------------------------------------------
    async def list_files(
        self,
        *,
        folder_id: str = "root",
        page_token: str | None = None,
        page_size: int = 100,
    ) -> dict[str, Any]:
        folder_id = validate_file_id(folder_id)
        if page_token is not None and len(page_token) > 4096:
            raise GoogleDriveError(
                "The Google Drive page token is invalid.",
                code="GOOGLE_DRIVE_INVALID_PAGE",
                status=400,
            )
        page_size = max(1, min(100, page_size))
        params = {
            "q": f"'{folder_id}' in parents and trashed = false",
            "fields": (
                "nextPageToken,files(id,name,mimeType,size,modifiedTime,parents,"
                "shortcutDetails(targetId,targetMimeType))"
            ),
            "pageSize": str(page_size),
            "orderBy": "folder,name",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if page_token:
            params["pageToken"] = page_token
        payload = await self._api_get("/files", params)
        return {
            "folder_id": folder_id,
            "items": [describe_file(row) for row in payload.get("files") or []],
            "next_page_token": payload.get("nextPageToken"),
        }

    async def metadata(self, file_id: str) -> dict[str, Any]:
        file_id = validate_file_id(file_id)
        payload = await self._api_get(
            f"/files/{quote(file_id, safe='')}",
            {
                "fields": (
                    "id,name,mimeType,size,modifiedTime,parents,"
                    "shortcutDetails(targetId,targetMimeType)"
                ),
                "supportsAllDrives": "true",
            },
        )
        return describe_file(payload)

    async def _resolve(self, file_id: str) -> dict[str, Any]:
        seen: set[str] = set()
        current = await self.metadata(file_id)
        while current["is_shortcut"]:
            target = current.get("target_id")
            if not target or target in seen or len(seen) >= 5:
                raise GoogleDriveError(
                    "That Google Drive shortcut cannot be followed.",
                    code="GOOGLE_DRIVE_UNSUPPORTED",
                    status=400,
                )
            seen.add(str(current["id"]))
            current = await self.metadata(str(target))
        return current

    async def _download_request(
        self, item: dict[str, Any]
    ) -> tuple[str, dict[str, str], str, str]:
        if item["is_folder"]:
            raise GoogleDriveError(
                "Folders cannot be downloaded directly. Import the folder instead.",
                code="GOOGLE_DRIVE_FOLDER_DOWNLOAD",
                status=400,
            )
        if not item["downloadable"]:
            raise GoogleDriveError(
                "That Google Drive item type cannot be downloaded or exported.",
                code="GOOGLE_DRIVE_UNSUPPORTED",
                status=400,
            )
        file_id = quote(str(item["id"]), safe="")
        if item.get("export_mime_type"):
            return (
                f"{DRIVE_API}/files/{file_id}/export",
                {"mimeType": str(item["export_mime_type"])},
                str(item["export_name"]),
                str(item["export_mime_type"]),
            )
        return (
            f"{DRIVE_API}/files/{file_id}",
            {"alt": "media", "supportsAllDrives": "true"},
            safe_name(str(item["name"])),
            str(item["mime_type"]),
        )

    @asynccontextmanager
    async def open_download(
        self,
        file_id: str,
        *,
        preview: bool = False,
        range_header: str | None = None,
    ):
        item = await self._resolve(file_id)
        if preview and not item.get("preview_kind"):
            raise GoogleDriveError(
                "That Google Drive item type cannot be previewed.",
                code="GOOGLE_DRIVE_UNSUPPORTED",
                status=400,
            )
        url, params, filename, mime = await self._download_request(item)
        # Forward only a single, well-formed byte range. Video seeking uses
        # this; anything else is ignored rather than reflected to Google.
        range_value = (
            range_header
            if range_header
            and re.fullmatch(r"bytes=(?:\d+-\d*|-\d+)", range_header.strip())
            else None
        )
        accepted = {200, 206, 416} if range_value else {200}
        async with self._lock:
            token = await self._access_token_locked()
        headers = {"Authorization": f"Bearer {token}"}
        if range_value:
            headers["Range"] = range_value.strip()
        async with self.transport.stream(
            url, headers=headers, params=params
        ) as response:
            if response.status == 401:
                async with self._lock:
                    token = await self._access_token_locked(force_refresh=True)
                headers = {"Authorization": f"Bearer {token}"}
                if range_value:
                    headers["Range"] = range_value.strip()
                async with self.transport.stream(
                    url, headers=headers, params=params
                ) as retry:
                    if retry.status not in accepted:
                        raise self._provider_error(retry.status)
                    yield retry, filename, mime, item
                return
            if response.status not in accepted:
                raise self._provider_error(response.status)
            yield response, filename, mime, item

    # -- import -----------------------------------------------------------
    async def start_import(
        self, *, file_id: str, destination: str = "/"
    ) -> TransferRecord:
        runtime = self._runtime_provider()
        store = getattr(runtime, "store", None)
        transfers = getattr(runtime, "transfers", None)
        if store is None or transfers is None:
            raise GoogleDriveError(
                "TGDrive is not ready for imports yet.",
                code="GOOGLE_DRIVE_UNAVAILABLE",
                status=503,
            )
        # Fail before creating a job when the account is not connected.
        async with self._lock:
            await self._access_token_locked()
        root = await self._resolve(file_id)
        binding = store.upload_destination(destination or "/")
        record = await transfers.registry.create(
            "checking_source",
            total=int(root.get("size") or 0),
            context={
                "kind": "google_drive",
                "source_kind": "google_drive",
                "google_file_id": str(root["id"]),
                "destination": binding["path"],
                "destination_id": binding["id"],
                "name": safe_name(str(root["name"])),
                "google_total_files": 0,
                "google_completed_files": 0,
                "google_skipped_files": 0,
                "google_failed_files": 0,
                "google_errors": [],
                "google_completed_keys": [],
                "staging_directory": str(
                    self.settings.resolved_cache_dir / "google-drive" / "pending"
                ),
                "staging_size": 0,
                "staging_written": 0,
            },
        )
        record.context["staging_directory"] = str(
            self.settings.resolved_cache_dir / "google-drive" / record.id
        )
        await transfers.registry.persist(record)
        transfers.registry.spawn(record.id, self.import_pipeline)
        return record

    async def _list_all(self, folder_id: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        token: str | None = None
        while True:
            page = await self.list_files(
                folder_id=folder_id, page_token=token, page_size=100
            )
            items.extend(page["items"])
            token = page.get("next_page_token")
            if not token:
                return items
            if len(items) > _MAX_IMPORT_ITEMS:
                raise GoogleDriveError(
                    "That Google Drive folder has too many items to import at once.",
                    code="GOOGLE_DRIVE_TOO_MANY_ITEMS",
                    status=400,
                )

    async def _collect(
        self,
        root: dict[str, Any],
        destination: str,
        record: TransferRecord,
    ) -> tuple[list[tuple[dict[str, Any], str]], list[dict[str, str]]]:
        """Return (file, destination path) pairs, creating folders as needed."""
        runtime = self._runtime_provider()
        store = runtime.store
        errors: list[dict[str, str]] = []
        files: list[tuple[dict[str, Any], str]] = []
        if not root["is_folder"]:
            return [(root, destination)], errors

        async def walk(
            folder: dict[str, Any], parent_path: str, depth: int, seen: set[str]
        ) -> None:
            if record.cancel_event.is_set():
                raise asyncio.CancelledError
            if depth > _MAX_IMPORT_DEPTH:
                errors.append(
                    _import_error(
                        folder["name"],
                        "GOOGLE_DRIVE_TOO_DEEP",
                        "Folder nesting is too deep.",
                    )
                )
                return
            folder_id = str(folder["id"])
            if folder_id in seen:
                errors.append(
                    _import_error(
                        folder["name"],
                        "GOOGLE_DRIVE_SHORTCUT_CYCLE",
                        "Shortcut cycle skipped.",
                    )
                )
                return
            seen = seen | {folder_id}
            folder_name = safe_name(str(folder["name"]))
            try:
                existing = await asyncio.to_thread(store.list_directory, parent_path)
                match = next(
                    (
                        row
                        for row in existing.values()
                        if row.get("type") == "folder"
                        and str(row.get("name") or "").casefold()
                        == folder_name.casefold()
                    ),
                    None,
                )
                if match is not None:
                    created_id = str(match["id"])
                else:
                    created = await asyncio.to_thread(
                        store.create_folder, parent_path, folder_name
                    )
                    created_id = str(created["id"])
            except Exception as exc:
                errors.append(
                    _import_error(
                        folder["name"],
                        "GOOGLE_DRIVE_FOLDER_CREATE_FAILED",
                        type(exc).__name__,
                    )
                )
                return
            # Store records carry the parent path; the node path adds the id.
            path = (
                (parent_path.rstrip("/") + "/" + created_id)
                if parent_path != "/"
                else "/" + created_id
            )
            for child in await self._list_all(folder_id):
                if len(files) + len(errors) > _MAX_IMPORT_ITEMS:
                    raise GoogleDriveError(
                        "That Google Drive folder has too many items "
                        "to import at once.",
                        code="GOOGLE_DRIVE_TOO_MANY_ITEMS",
                        status=400,
                    )
                try:
                    resolved = (
                        await self._resolve(str(child["id"]))
                        if child["is_shortcut"]
                        else child
                    )
                except GoogleDriveError as exc:
                    errors.append(_import_error(child["name"], exc.code, exc.detail))
                    continue
                if resolved["is_folder"]:
                    await walk(resolved, path, depth + 1, seen)
                else:
                    files.append((resolved, path))

        await walk(root, destination, 0, set())
        return files, errors

    async def _download_to_staging(
        self,
        item: dict[str, Any],
        target: Path,
        record: TransferRecord,
        *,
        limit: int,
        already_current: int,
    ) -> tuple[str, int]:
        url, params, filename, _mime = await self._download_request(item)
        expected = item.get("size")
        if (
            isinstance(expected, int)
            and expected > limit
            and not item.get("export_mime_type")
        ):
            raise GoogleDriveError(
                "That file exceeds the TGDrive upload limit.",
                code="GOOGLE_DRIVE_FILE_TOO_LARGE",
                status=400,
            )
        # Known sizes reserve exactly. Exports and unknown sizes start with a
        # bounded claim and grow it (re-checking the shared budget) as bytes
        # actually arrive, instead of reserving the whole upload limit.
        if (
            isinstance(expected, int)
            and expected > 0
            and not item.get("export_mime_type")
        ):
            reservation = min(expected, limit)
        else:
            reservation = min(limit, 16 * 1024 * 1024)
        runtime = self._runtime_provider()
        target.parent.mkdir(parents=True, exist_ok=True)
        # The parent record is excluded; other jobs still count against budget.
        check_staging(
            self.settings,
            runtime.transfers,
            reservation,
            exclude=record.id,
        )
        record.context["staging_size"] = reservation
        record.context["staging_written"] = 0
        await runtime.transfers.registry.persist(record)
        written = 0
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            for attempt in range(2):
                async with self._lock:
                    token = await self._access_token_locked(force_refresh=attempt == 1)
                async with self.transport.stream(
                    url,
                    headers={"Authorization": f"Bearer {token}"},
                    params=params,
                ) as response:
                    if response.status == 401 and attempt == 0:
                        continue
                    if response.status != 200:
                        raise self._provider_error(response.status)
                    async with aiofiles.open(target, "xb") as output:
                        async for chunk in response.iter_chunks():
                            if record.cancel_event.is_set():
                                raise asyncio.CancelledError
                            written += len(chunk)
                            if written > limit:
                                raise GoogleDriveError(
                                    "That file exceeds the TGDrive upload limit.",
                                    code="GOOGLE_DRIVE_FILE_TOO_LARGE",
                                    status=400,
                                )
                            if written > reservation:
                                reservation = min(limit, max(written, reservation * 2))
                                check_staging(
                                    self.settings,
                                    runtime.transfers,
                                    reservation,
                                    exclude=record.id,
                                    written=written,
                                )
                                record.context["staging_size"] = reservation
                            await output.write(chunk)
                            record.context["staging_written"] = written
                            await runtime.transfers.registry.update(
                                record.id,
                                current=already_current + written,
                                phase="downloading",
                                checkpoint_progress=False,
                            )
                    break
        except BaseException:
            with suppress(FileNotFoundError):
                await asyncio.to_thread(target.unlink, missing_ok=True)
            raise
        if written == 0:
            with suppress(FileNotFoundError):
                await asyncio.to_thread(target.unlink, missing_ok=True)
            raise GoogleDriveError(
                "That Google Drive file is empty and cannot be uploaded to Telegram.",
                code="GOOGLE_DRIVE_EMPTY_FILE",
                status=400,
            )
        return filename, written

    async def import_pipeline(self, record: TransferRecord) -> None:
        runtime = self._runtime_provider()
        transfers = runtime.transfers
        registry = transfers.registry
        staging_dir = Path(
            record.context.get("staging_directory")
            or self.settings.resolved_cache_dir / "google-drive" / record.id
        )
        # A retry/resume re-walks the source but skips destinations already
        # completed by this job, so partial folder imports do not duplicate.
        completed_keys = {
            str(key) for key in record.context.get("google_completed_keys") or []
        }
        errors: list[dict[str, str]] = []
        completed = len(completed_keys)
        skipped = 0
        failed = 0
        downloaded_bytes = 0
        try:
            if record.cancel_event.is_set():
                raise asyncio.CancelledError
            await registry.update(
                record.id, status=TransferStatus.RUNNING, phase="checking_source"
            )
            root = await self._resolve(str(record.context["google_file_id"]))
            destination = str(record.context.get("destination") or "/")
            files, collect_errors = await self._collect(root, destination, record)
            errors.extend(collect_errors)
            skipped += len(collect_errors)
            total_bytes = sum(int(item.get("size") or 0) for item, _ in files)
            record.context.update(
                google_total_files=len(files),
                google_skipped_files=skipped,
                google_errors=errors[-50:],
                google_completed_keys=sorted(completed_keys),
            )
            await registry.update(
                record.id, phase="downloading", current=0, total=total_bytes
            )
            limit = int(self.settings.upload_limit)
            for index, (item, dest) in enumerate(files):
                if record.cancel_event.is_set():
                    raise asyncio.CancelledError
                completion_key = f"{dest}\0{item['id']}"
                if completion_key in completed_keys:
                    continue
                if not item["downloadable"]:
                    skipped += 1
                    errors.append(
                        _import_error(
                            item["name"],
                            "GOOGLE_DRIVE_UNSUPPORTED",
                            "Unsupported Google Drive item type.",
                        )
                    )
                    continue
                staged = staging_dir / f"{index}.download"
                try:
                    filename, size = await self._download_to_staging(
                        item,
                        staged,
                        record,
                        limit=limit,
                        already_current=downloaded_bytes,
                    )
                    downloaded_bytes += size
                    child = await transfers.enqueue_upload(
                        staged,
                        dest,
                        filename,
                        size,
                        context_extra={"google_parent_id": record.id},
                    )
                    # Wait for this file before staging the next one, so a large
                    # folder never fills the staging budget with queued copies.
                    while not child.terminal:
                        if record.cancel_event.is_set():
                            await transfers.cancel_job(child.id)
                            raise asyncio.CancelledError
                        await asyncio.sleep(0.25)
                    if child.status is TransferStatus.COMPLETED:
                        completed += 1
                        completed_keys.add(completion_key)
                    elif child.status is TransferStatus.CANCELLED:
                        raise asyncio.CancelledError
                    else:
                        failed += 1
                        errors.append(
                            _import_error(
                                item["name"],
                                "GOOGLE_DRIVE_UPLOAD_FAILED",
                                child.error or "Upload failed.",
                            )
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    failed += 1
                    detail = (
                        exc.detail
                        if isinstance(exc, GoogleDriveError)
                        else str(exc) or type(exc).__name__
                    )
                    errors.append(
                        _import_error(
                            item["name"],
                            exc.code
                            if isinstance(exc, GoogleDriveError)
                            else "GOOGLE_DRIVE_IMPORT_FAILED",
                            detail,
                        )
                    )
                    with suppress(FileNotFoundError):
                        await asyncio.to_thread(staged.unlink, missing_ok=True)
                finally:
                    record.context.update(
                        google_completed_files=completed,
                        google_skipped_files=skipped,
                        google_failed_files=failed,
                        google_errors=errors[-50:],
                        google_completed_keys=sorted(completed_keys),
                        staging_size=0,
                        staging_written=0,
                    )
                    await registry.update(
                        record.id,
                        current=downloaded_bytes,
                        total=max(total_bytes, downloaded_bytes),
                        phase="downloading",
                        checkpoint_progress=False,
                    )
            record.context.update(
                google_completed_files=completed,
                google_skipped_files=skipped,
                google_failed_files=failed,
                google_errors=errors[-50:],
                google_completed_keys=sorted(completed_keys),
                staging_size=0,
                staging_written=0,
            )
            if completed == 0 and (failed or skipped):
                await registry.update(
                    record.id,
                    status=TransferStatus.ERROR,
                    phase="error",
                    error="Google Drive import failed.",
                )
            else:
                await registry.update(
                    record.id,
                    status=TransferStatus.COMPLETED,
                    phase="completed",
                    current=downloaded_bytes,
                    total=max(total_bytes, downloaded_bytes),
                    error=(
                        "Google Drive import completed with skipped or failed items."
                        if errors
                        else None
                    ),
                )
        except asyncio.CancelledError:
            record.context.update(
                google_completed_files=completed,
                google_skipped_files=skipped,
                google_failed_files=failed,
                google_errors=errors[-50:],
                google_completed_keys=sorted(completed_keys),
                staging_size=0,
                staging_written=0,
            )
            await registry.update(
                record.id,
                status=TransferStatus.CANCELLED,
                phase="cancelled",
                error="Transfer cancelled",
            )
        except Exception as exc:
            detail = (
                exc.detail
                if isinstance(exc, GoogleDriveError)
                else str(exc) or type(exc).__name__
            )
            logger.warning("Google Drive import failed: %s", type(exc).__name__)
            record.context.update(
                google_completed_files=completed,
                google_skipped_files=skipped,
                google_failed_files=failed,
                google_errors=[
                    *errors,
                    _import_error(
                        record.context.get("name") or "Google Drive",
                        exc.code
                        if isinstance(exc, GoogleDriveError)
                        else "GOOGLE_DRIVE_IMPORT_FAILED",
                        detail,
                    ),
                ][-50:],
                staging_size=0,
                staging_written=0,
            )
            await registry.update(
                record.id,
                status=TransferStatus.ERROR,
                phase="error",
                error=detail,
            )
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

    async def close(self) -> None:
        close = getattr(self.transport, "close", None)
        if callable(close):
            await close()
