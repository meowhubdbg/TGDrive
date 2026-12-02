"""Installer-owned Google Drive OAuth, file management, sharing and import.

Only fixed Google endpoints are contacted (plus validated Google thumbnail
hosts).  The installer supplies their own OAuth web client; credentials and
tokens stay in the private MongoDB settings collection and are never returned
by the status API.  New connections request full Drive access so the owner can
manage files; an older read-only connection keeps working for reads and
sharing until the owner reconnects.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import mimetypes
import re
import secrets
import shutil
import time
import unicodedata
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePath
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
DRIVE_UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"
SCOPE = "https://www.googleapis.com/auth/drive"
READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
CALLBACK_PATH = "/api/v1/google-drive/callback"
FOLDER_MIME = "application/vnd.google-apps.folder"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
SHARE_COLLECTION = "google_drive_shares"
MAX_SHARE_TOKENS_PER_ITEM = 100
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,512}$")
_CHUNK = 1024 * 1024
_UPLOAD_CHUNK = 8 * 1024 * 1024
_STATE_TTL = 600
_MAX_IMPORT_ITEMS = 10000
_MAX_IMPORT_DEPTH = 64
_MAX_LIST_ITEMS = 10000
_FILE_FIELDS = (
    "id,name,mimeType,size,modifiedTime,createdTime,parents,trashed,starred,"
    "ownedByMe,shared,driveId,thumbnailLink,hasThumbnail,"
    "shortcutDetails(targetId,targetMimeType),"
    "capabilities(canEdit,canDelete,canTrash,canRename,canMoveItemWithinDrive,"
    "canAddChildren,canDownload,canCopy)"
)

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
        json_body: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]: ...

    async def request_json_with_headers(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any], dict[str, str]]: ...

    async def upload_chunk(
        self, url: str, *, headers: dict[str, str], content: bytes
    ) -> tuple[int, dict[str, Any], dict[str, str]]: ...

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

    async def request_json(
        self, method, url, *, headers=None, params=None, data=None, json_body=None
    ):
        status, payload, _headers = await self.request_json_with_headers(
            method,
            url,
            headers=headers,
            params=params,
            data=data,
            json_body=json_body,
        )
        return status, payload

    async def request_json_with_headers(
        self, method, url, *, headers=None, params=None, data=None, json_body=None
    ):
        try:
            async with self._get_session().request(
                method,
                url,
                headers=headers,
                params=params,
                data=data,
                json=json_body,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=60, sock_read=60),
            ) as response:
                try:
                    payload = await response.json(content_type=None)
                except Exception:
                    payload = {}
                return (
                    response.status,
                    payload if isinstance(payload, dict) else {},
                    {key.lower(): value for key, value in response.headers.items()},
                )
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise GoogleDriveError(
                "Google Drive could not be reached. "
                "Check the server connection and retry.",
                code="GOOGLE_DRIVE_UNAVAILABLE",
                status=503,
            ) from exc

    async def upload_chunk(self, url, *, headers, content):
        try:
            async with self._get_session().put(
                url,
                headers=headers,
                data=content,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(
                    total=None, sock_connect=30, sock_read=120
                ),
            ) as response:
                try:
                    payload = await response.json(content_type=None)
                except Exception:
                    payload = {}
                return (
                    response.status,
                    payload if isinstance(payload, dict) else {},
                    {key.lower(): value for key, value in response.headers.items()},
                )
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
    if not isinstance(shortcut, dict):
        shortcut = {}
    target_mime = shortcut.get("targetMimeType")
    effective_mime = str(target_mime or mime)
    export = export_target(effective_mime, name)
    size_raw = row.get("size")
    try:
        size = int(size_raw) if size_raw is not None else None
    except TypeError, ValueError:
        size = None
    is_folder = effective_mime == FOLDER_MIME
    capabilities = row.get("capabilities")
    if not isinstance(capabilities, dict):
        capabilities = {}
    can_download = capabilities.get("canDownload") is not False
    downloadable = bool(
        can_download
        and not is_folder
        and (export or not effective_mime.startswith("application/vnd.google-apps."))
    )
    preview_mime = export[0] if export else effective_mime
    preview_kind = (
        "image"
        if downloadable and preview_mime.startswith("image/")
        else "video"
        if downloadable and preview_mime.startswith("video/")
        else "audio"
        if downloadable and preview_mime.startswith("audio/")
        else None
    )
    parents = row.get("parents")
    return {
        "id": str(row.get("id") or ""),
        "name": name,
        "mime_type": mime,
        "effective_mime_type": effective_mime,
        "size": size,
        "modified_time": row.get("modifiedTime"),
        "created_time": row.get("createdTime"),
        "parents": [str(value) for value in parents]
        if isinstance(parents, list)
        else [],
        "trashed": bool(row.get("trashed")),
        "starred": bool(row.get("starred")),
        "owned_by_me": row.get("ownedByMe") is not False,
        "shared": bool(row.get("shared")),
        "drive_id": row.get("driveId"),
        "has_thumbnail": bool(row.get("hasThumbnail") or row.get("thumbnailLink")),
        # The thumbnail URL itself is a bearer-like Google URL; keep it
        # server-side and expose only the proxied thumbnail/poster routes.
        "_thumbnail_link": row.get("thumbnailLink"),
        "capabilities": {
            "can_edit": capabilities.get("canEdit") is not False,
            "can_delete": capabilities.get("canDelete") is not False,
            "can_trash": capabilities.get("canTrash") is not False,
            "can_rename": capabilities.get("canRename") is not False,
            "can_move": capabilities.get("canMoveItemWithinDrive") is not False,
            "can_add_children": capabilities.get("canAddChildren") is not False,
            "can_download": can_download,
            "can_copy": capabilities.get("canCopy") is not False,
        },
        "is_folder": is_folder,
        "is_shortcut": mime == SHORTCUT_MIME,
        "target_id": shortcut.get("targetId"),
        "target_mime_type": target_mime,
        "export_mime_type": export[0] if export else None,
        "export_name": export[1] if export else None,
        "downloadable": downloadable,
        "preview_kind": preview_kind,
        "unsupported": bool(not is_folder and not downloadable),
    }


def public_item(item: dict[str, Any]) -> dict[str, Any]:
    """Strip server-only fields before an owner API response."""
    return {key: value for key, value in item.items() if not key.startswith("_")}


def drive_item(
    item: dict[str, Any], *, parent_path: str = "/", public: bool = False
) -> dict[str, Any]:
    """Convert a Google item to the exact DriveItem shape FileBrowser uses."""
    name = str(item.get("export_name") or item.get("name") or "Untitled")
    result: dict[str, Any] = {
        "id": str(item["id"]),
        "name": name,
        "path": parent_path,
        "type": "folder" if item.get("is_folder") else "file",
        "upload_date": item.get("modified_time") or item.get("created_time"),
        "source": "google_drive",
        "google": {
            "name": item.get("name"),
            "mime_type": item.get("mime_type"),
            "effective_mime_type": item.get("effective_mime_type"),
            "parents": item.get("parents") or [],
            "trashed": bool(item.get("trashed")),
            "is_shortcut": bool(item.get("is_shortcut")),
            "target_id": item.get("target_id"),
            "target_mime_type": item.get("target_mime_type"),
            "export_name": item.get("export_name"),
            "downloadable": bool(item.get("downloadable")),
            "unsupported": bool(item.get("unsupported")),
            "owned_by_me": bool(item.get("owned_by_me", True)),
            "shared": bool(item.get("shared")),
            "capabilities": item.get("capabilities") or {},
            "has_thumbnail": bool(item.get("has_thumbnail")),
        },
    }
    if item.get("size") is not None:
        result["size"] = int(item["size"])
    if not public:
        result["starred"] = bool(item.get("starred"))
    return result


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _validate_timestamp(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise GoogleDriveError(
            "Link expiry must be a valid date and time.",
            code="GOOGLE_DRIVE_SHARE_INVALID",
            status=400,
        )
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise GoogleDriveError(
            "Link expiry must be a valid date and time.",
            code="GOOGLE_DRIVE_SHARE_INVALID",
            status=400,
        ) from exc
    if parsed.tzinfo is None:
        raise GoogleDriveError(
            "Link expiry must include a timezone.",
            code="GOOGLE_DRIVE_SHARE_INVALID",
            status=400,
        )
    return parsed.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _share_label(value: Any) -> str:
    if (
        not isinstance(value, str)
        or len(value) > 80
        or any(unicodedata.category(char) in {"Cc", "Cs"} for char in value)
    ):
        raise GoogleDriveError(
            "Link label must be at most 80 characters without controls.",
            code="GOOGLE_DRIVE_SHARE_INVALID",
            status=400,
        )
    return unicodedata.normalize("NFC", value).strip()


def validate_name(value: Any) -> str:
    name = unicodedata.normalize("NFC", str(value or "")).strip()
    if (
        not name
        or name in {".", ".."}
        or len(name) > 255
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or any(unicodedata.category(char) in {"Cc", "Cs"} for char in name)
    ):
        raise GoogleDriveError(
            "Enter a valid name without path separators.",
            code="GOOGLE_DRIVE_NAME_INVALID",
            status=400,
        )
    return name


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

    @staticmethod
    def _has_write_access(document: dict[str, Any]) -> bool:
        granted = str(document.get("scope") or "")
        return SCOPE in granted.split()

    async def status(self, request: Any | None = None) -> dict[str, Any]:
        document = await asyncio.to_thread(self._read)
        connected = bool(document.get("refresh_token"))
        write_access = connected and self._has_write_access(document)
        return {
            "configured": bool(
                document.get("client_id") and document.get("client_secret")
            ),
            "connected": connected,
            "client_id": document.get("client_id") or "",
            "client_secret_configured": bool(document.get("client_secret")),
            "account_name": document.get("account_name") or "",
            "account_email": document.get("account_email") or "",
            "connected_at": document.get("connected_at"),
            "redirect_uri": self.redirect_uri(request),
            # ``scope`` is the granted scope for a live connection and the
            # scope a new connection will request otherwise.
            "scope": str(document.get("scope") or SCOPE) if connected else SCOPE,
            "granted_scope": str(document.get("scope") or "") if connected else "",
            "required_scope": SCOPE,
            "write_access": write_access,
            "reconnect_required": bool(connected and not write_access),
        }

    async def require_write_access(self) -> None:
        document = await asyncio.to_thread(self._read)
        if not document.get("refresh_token"):
            raise GoogleDriveError(
                "Connect a Google Drive account first.",
                code="GOOGLE_DRIVE_NOT_CONNECTED",
                status=409,
            )
        if not self._has_write_access(document):
            raise GoogleDriveError(
                "This Google Drive connection is read-only. Reconnect it and "
                "approve full Drive access before changing files.",
                code="GOOGLE_DRIVE_WRITE_RECONNECT_REQUIRED",
                status=409,
            )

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
                scope=str(payload.get("scope") or SCOPE),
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

    def _provider_error(
        self, status: int, payload: dict[str, Any] | None = None
    ) -> GoogleDriveError:
        reason = ""
        error = (payload or {}).get("error")
        if isinstance(error, dict):
            errors = error.get("errors")
            if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                reason = str(errors[0].get("reason") or "")
            reason = reason or str(error.get("status") or "")
        if status == 404:
            return GoogleDriveError(
                "That Google Drive item was not found.",
                code="GOOGLE_DRIVE_NOT_FOUND",
                status=404,
            )
        if status == 429 or reason in {"rateLimitExceeded", "userRateLimitExceeded"}:
            return GoogleDriveError(
                "Google Drive is rate limiting requests. Retry shortly.",
                code="GOOGLE_DRIVE_RATE_LIMITED",
                status=429,
            )
        if reason in {"storageQuotaExceeded", "quotaExceeded"}:
            return GoogleDriveError(
                "Google Drive storage quota was exceeded.",
                code="GOOGLE_DRIVE_QUOTA_EXCEEDED",
                status=403,
            )
        if status == 403 or reason in {
            "insufficientPermissions",
            "insufficientFilePermissions",
            "PERMISSION_DENIED",
        }:
            return GoogleDriveError(
                "Google Drive refused access to that item. "
                "You may not have permission to change it.",
                code="GOOGLE_DRIVE_PERMISSION_DENIED",
                status=403,
            )
        if status == 400:
            return GoogleDriveError(
                "Google Drive could not complete that change. "
                "Check the item and destination, then retry.",
                code="GOOGLE_DRIVE_INVALID_OPERATION",
                status=400,
            )
        if status == 409:
            return GoogleDriveError(
                "Google Drive reported a conflict. Refresh and retry.",
                code="GOOGLE_DRIVE_CONFLICT",
                status=409,
            )
        return GoogleDriveError(
            "Google Drive returned an error. Retry shortly.",
            code="GOOGLE_DRIVE_PROVIDER_ERROR",
            status=502,
        )

    async def _api_request_locked(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        expected: set[int] | None = None,
        base: str = DRIVE_API,
    ) -> tuple[int, dict[str, Any], dict[str, str]]:
        token = await self._access_token_locked()
        status, payload, headers = await self.transport.request_json_with_headers(
            method,
            base + path,
            headers={"Authorization": f"Bearer {token}"},
            params=params,
            json_body=json_body,
        )
        if status == 401:
            token = await self._access_token_locked(force_refresh=True)
            status, payload, headers = await self.transport.request_json_with_headers(
                method,
                base + path,
                headers={"Authorization": f"Bearer {token}"},
                params=params,
                json_body=json_body,
            )
        if status not in (expected or {200}):
            raise self._provider_error(status, payload)
        return status, payload, headers

    async def _api_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        expected: set[int] | None = None,
        base: str = DRIVE_API,
    ) -> tuple[int, dict[str, Any], dict[str, str]]:
        async with self._lock:
            return await self._api_request_locked(
                method,
                path,
                params=params,
                json_body=json_body,
                expected=expected,
                base=base,
            )

    async def _api_get_locked(
        self, path: str, params: dict[str, str] | None = None
    ) -> dict[str, Any]:
        _status, payload, _headers = await self._api_request_locked(
            "GET", path, params=params
        )
        return payload

    async def _api_get(
        self, path: str, params: dict[str, str] | None = None
    ) -> dict[str, Any]:
        async with self._lock:
            return await self._api_get_locked(path, params)

    # -- live browsing ----------------------------------------------------
    @staticmethod
    def _query_escape(value: str) -> str:
        return value.replace("\\", "\\\\").replace("'", "\\'")

    async def list_files(
        self,
        *,
        folder_id: str = "root",
        page_token: str | None = None,
        page_size: int = 100,
        query: str = "",
        view: str = "files",
    ) -> dict[str, Any]:
        folder_id = validate_file_id(folder_id)
        if view not in {"files", "starred", "trash"}:
            raise GoogleDriveError(
                "The Google Drive view is invalid.",
                code="GOOGLE_DRIVE_INVALID_OPERATION",
                status=400,
            )
        if page_token is not None and len(page_token) > 4096:
            raise GoogleDriveError(
                "The Google Drive page token is invalid.",
                code="GOOGLE_DRIVE_INVALID_PAGE",
                status=400,
            )
        if view == "files" and not query and folder_id != "root":
            # Opening a folder shortcut lists its target, while the
            # shortcut itself keeps its own location for ancestry checks.
            _raw, folder = await self._resolve_with_raw(folder_id)
            if not folder.get("is_folder") or folder.get("trashed"):
                raise GoogleDriveError(
                    "That Google Drive destination is not an available folder.",
                    code="GOOGLE_DRIVE_INVALID_OPERATION",
                    status=400,
                )
            folder_id = str(folder["id"])
        query = unicodedata.normalize("NFC", query or "").strip()
        if len(query) > 255:
            raise GoogleDriveError(
                "Search names with at most 255 characters.",
                code="GOOGLE_DRIVE_INVALID_OPERATION",
                status=400,
            )
        page_size = max(1, min(100, page_size))
        clauses: list[str] = []
        if view == "trash":
            clauses.append("trashed = true")
        elif view == "starred":
            clauses.extend(["starred = true", "trashed = false"])
        elif query:
            clauses.append("trashed = false")
        else:
            clauses.extend([f"'{folder_id}' in parents", "trashed = false"])
        if query:
            clauses.append(f"name contains '{self._query_escape(query)}'")
        params = {
            "q": " and ".join(clauses),
            "fields": f"nextPageToken,files({_FILE_FIELDS})",
            "pageSize": str(page_size),
            "orderBy": "folder,name",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "corpora": "allDrives",
        }
        if page_token:
            params["pageToken"] = page_token
        payload = await self._api_get("/files", params)
        return {
            "folder_id": folder_id,
            "view": view,
            "query": query,
            "items": [describe_file(row) for row in payload.get("files") or []],
            "next_page_token": payload.get("nextPageToken"),
        }

    async def list_all_files(
        self,
        *,
        folder_id: str = "root",
        query: str = "",
        view: str = "files",
        limit: int = _MAX_LIST_ITEMS,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page_token: str | None = None
        while True:
            page = await self.list_files(
                folder_id=folder_id,
                page_token=page_token,
                page_size=100,
                query=query,
                view=view,
            )
            items.extend(page["items"])
            if len(items) > limit:
                raise GoogleDriveError(
                    "That Google Drive folder has too many items to show at once.",
                    code="GOOGLE_DRIVE_TOO_MANY_ITEMS",
                    status=400,
                )
            page_token = page.get("next_page_token")
            if not page_token:
                return items

    async def metadata(self, file_id: str) -> dict[str, Any]:
        file_id = validate_file_id(file_id)
        payload = await self._api_get(
            f"/files/{quote(file_id, safe='')}",
            {"fields": _FILE_FIELDS, "supportsAllDrives": "true"},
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

    async def _resolve_with_raw(
        self, file_id: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        raw = await self.metadata(file_id)
        if not raw["is_shortcut"]:
            return raw, raw
        return raw, await self._resolve(file_id)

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
        if item.get("trashed"):
            raise GoogleDriveError(
                "That Google Drive item was not found.",
                code="GOOGLE_DRIVE_NOT_FOUND",
                status=404,
            )
        if preview and not item.get("downloadable"):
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

    async def read_range(self, file_id: str, start: int, count: int) -> bytes:
        if start < 0 or count <= 0:
            raise GoogleDriveError(
                "The requested Google Drive range is invalid.",
                code="GOOGLE_DRIVE_INVALID_OPERATION",
                status=400,
            )
        end = start + count - 1
        async with self.open_download(file_id, range_header=f"bytes={start}-{end}") as (
            response,
            _name,
            _mime,
            _item,
        ):
            if response.status == 416:
                raise GoogleDriveError(
                    "That Google Drive item ended early. Reopen it.",
                    code="GOOGLE_DRIVE_CONFLICT",
                    status=409,
                )
            chunks: list[bytes] = []
            remaining = count
            skip = start if response.status == 200 else 0
            async for chunk in response.iter_chunks():
                if skip:
                    if len(chunk) <= skip:
                        skip -= len(chunk)
                        continue
                    chunk = chunk[skip:]
                    skip = 0
                chunks.append(chunk[:remaining])
                remaining -= min(len(chunk), remaining)
                if remaining <= 0:
                    break
            content = b"".join(chunks)
        if len(content) != count:
            raise GoogleDriveError(
                "That Google Drive item ended early. Reopen it.",
                code="GOOGLE_DRIVE_CONFLICT",
                status=409,
            )
        return content

    async def _read_prefix(self, file_id: str, limit: int) -> tuple[bytes, bool]:
        async with self.open_download(file_id, range_header=f"bytes=0-{limit}") as (
            response,
            _name,
            _mime,
            item,
        ):
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.iter_chunks():
                chunks.append(chunk)
                total += len(chunk)
                if total > limit:
                    break
            content = b"".join(chunks)
        size = item.get("size")
        truncated = len(content) > limit or (
            isinstance(size, int) and size > min(len(content), limit)
        )
        return content[:limit], truncated

    async def _export_text_prefix(
        self, item: dict[str, Any], mime_type: str, limit: int
    ) -> tuple[bytes, bool]:
        file_id = quote(str(item["id"]), safe="")
        url = f"{DRIVE_API}/files/{file_id}/export"
        params = {"mimeType": mime_type}
        async with self._lock:
            token = await self._access_token_locked()
        headers = {
            "Authorization": f"Bearer {token}",
            "Range": f"bytes=0-{limit}",
        }
        async with self.transport.stream(
            url, headers=headers, params=params
        ) as response:
            if response.status == 401:
                async with self._lock:
                    token = await self._access_token_locked(force_refresh=True)
                headers["Authorization"] = f"Bearer {token}"
                async with self.transport.stream(
                    url, headers=headers, params=params
                ) as retry:
                    if retry.status not in {200, 206}:
                        raise self._provider_error(retry.status)
                    chunks = []
                    total = 0
                    async for chunk in retry.iter_chunks():
                        chunks.append(chunk)
                        total += len(chunk)
                        if total > limit:
                            break
                    content = b"".join(chunks)
                    return content[:limit], len(content) > limit
            if response.status not in {200, 206}:
                raise self._provider_error(response.status)
            chunks = []
            total = 0
            async for chunk in response.iter_chunks():
                chunks.append(chunk)
                total += len(chunk)
                if total > limit:
                    break
            content = b"".join(chunks)
            return content[:limit], len(content) > limit

    async def preview_descriptor(
        self,
        item: dict[str, Any],
        *,
        path: str,
        auth: str | None = None,
        owner: bool = False,
    ) -> dict[str, Any]:
        """Return the regular Preview descriptor for a resolved Google file."""
        from tgdrive.media.previews import (
            _TEXT_LANGUAGES,
            TEXT_PREVIEW_BYTES,
            _decode_preview_text,
        )
        from tgdrive.media.streaming import PDF_PREVIEW_BYTES

        name = str(item.get("export_name") or item.get("name") or "Untitled")
        size = int(item.get("size") or 0)
        base: dict[str, Any] = {"name": name, "size": size}
        if item.get("is_folder") or not item.get("downloadable"):
            return base | {"kind": "unsupported"}
        extension = PurePath(name).suffix.lower().lstrip(".")
        mime = str(
            item.get("export_mime_type") or item.get("effective_mime_type") or ""
        )
        if extension in {"epub", "cbz", "cbr"}:
            return base | {"kind": "book", "format": extension}
        if extension == "pdf" or mime == "application/pdf":
            if size > PDF_PREVIEW_BYTES:
                return base | {"kind": "unsupported"}
            if owner:
                url = (
                    "/api/v1/google-drive/files/"
                    + quote(str(item["id"]), safe="")
                    + "/content?preview=1"
                )
            else:
                query = {"path": path, "preview": "1"}
                if auth:
                    query["auth"] = auth
                url = "/file?" + urlencode(query)
            return base | {"kind": "pdf", "url": url}
        if mime.startswith("video/"):
            return base | {"kind": "video"}
        native_mime = str(item.get("effective_mime_type") or "")
        text_export = {
            "application/vnd.google-apps.document": ("text/plain", "text"),
            "application/vnd.google-apps.presentation": ("text/plain", "text"),
            "application/vnd.google-apps.spreadsheet": ("text/csv", "csv"),
        }.get(native_mime)
        language = _TEXT_LANGUAGES.get(extension or name.lower().lstrip("."))
        if text_export is None and language is None and not mime.startswith("text/"):
            return base | {"kind": "unsupported"}
        if text_export is not None:
            data, truncated = await self._export_text_prefix(
                item, text_export[0], TEXT_PREVIEW_BYTES
            )
            language = text_export[1]
        else:
            data, truncated = await self._read_prefix(
                str(item["id"]), TEXT_PREVIEW_BYTES
            )
            language = language or "text"
        text = _decode_preview_text(data, truncated=truncated)
        if text is None:
            return base | {"kind": "unsupported"}
        return base | {
            "kind": "text",
            "text": text,
            "language": language,
            "truncated": truncated,
            "preview_bytes": len(data),
        }

    async def thumbnail_bytes(
        self, item: dict[str, Any], *, maximum: int = 1024 * 1024
    ) -> tuple[bytes, str] | None:
        link = item.get("_thumbnail_link")
        if not isinstance(link, str) or not link:
            return None
        parsed = urlsplit(link)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not (
            host == "googleusercontent.com" or host.endswith(".googleusercontent.com")
        ):
            return None
        async with self.transport.stream(link, headers={}) as response:
            if response.status != 200:
                return None
            mime = str(response.headers.get("Content-Type") or "").split(";")[0].strip()
            if mime not in {"image/jpeg", "image/png", "image/webp"}:
                return None
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.iter_chunks():
                total += len(chunk)
                if total > maximum:
                    return None
                chunks.append(chunk)
            return b"".join(chunks), mime

    # -- Google Drive shares ---------------------------------------------
    # Shares live in their own MongoDB collection because regular TGDrive
    # shares are bound to catalog nodes and backup validation.  The API and
    # UI merge both sources; token derivation and hashing are identical.
    def _share_collection(self) -> Any:
        backend = self._backend()
        collection = backend.db[SHARE_COLLECTION]
        with suppress(Exception):
            collection.create_index("token_hash", unique=True)
            collection.create_index("google_id")
        return collection

    def _collection_write(
        self, collection: Any, method: str, *args: Any, **kwargs: Any
    ):
        backend = self._backend()
        try:
            if callable(getattr(backend, "write", None)):
                return backend.write(collection, method, *args, **kwargs)
            return getattr(collection, method)(*args, **kwargs)
        except GoogleDriveError:
            raise
        except Exception as exc:
            raise GoogleDriveError(
                "Google Drive shares are unavailable. Check MongoDB and retry.",
                code="GOOGLE_DRIVE_UNAVAILABLE",
                status=503,
            ) from exc

    def _share_rows_sync(self) -> list[dict[str, Any]]:
        try:
            return list(self._share_collection().find({}))
        except GoogleDriveError:
            raise
        except Exception as exc:
            raise GoogleDriveError(
                "Google Drive shares are unavailable. Check MongoDB and retry.",
                code="GOOGLE_DRIVE_UNAVAILABLE",
                status=503,
            ) from exc

    @staticmethod
    def _share_public_row(
        row: dict[str, Any], token_factory: Callable[[str], str] | None = None
    ) -> dict[str, Any]:
        copyable = bool(
            token_factory
            and hmac.compare_digest(
                str(row.get("token_hash") or ""),
                hashlib.sha256(token_factory(str(row["id"])).encode()).hexdigest(),
            )
        )
        return {
            "id": str(row["id"]),
            "label": str(row.get("label") or ""),
            "node_id": str(row["google_id"]),
            "google_id": str(row["google_id"]),
            "source": "google_drive",
            "path": "/" + str(row["google_id"]),
            "created_at": row.get("created_at"),
            "expires_at": row.get("expires_at"),
            "name": row.get("name") or "Shared Item",
            "type": row.get("type") or "file",
            "size": row.get("size"),
            "folder_path": "/",
            "folder_label": "Google Drive",
            "parent_id": row.get("parent_id"),
            "parent_name": row.get("parent_name"),
            "requested_id": row.get("requested_id"),
            "copyable": copyable,
        }

    async def list_shares(
        self,
        *,
        token_factory: Callable[[str], str] | None = None,
        include_expired: bool = True,
    ) -> list[dict[str, Any]]:
        rows = await asyncio.to_thread(self._share_rows_sync)
        now = _utc_now()
        result = []
        for row in rows:
            if (
                not include_expired
                and row.get("expires_at") is not None
                and str(row["expires_at"]) <= now
            ):
                continue
            result.append(self._share_public_row(row, token_factory))
        return result

    async def create_share(
        self,
        file_id: str,
        *,
        expires_at: str | None,
        label: str,
        token_factory: Callable[[str], str],
    ) -> dict[str, Any]:
        raw, item = await self._resolve_with_raw(file_id)
        if item.get("trashed") or raw.get("trashed"):
            raise GoogleDriveError(
                "Trashed Google Drive items cannot be shared.",
                code="GOOGLE_DRIVE_SHARE_INVALID",
                status=400,
            )
        if not item.get("is_folder") and not item.get("downloadable"):
            raise GoogleDriveError(
                "That Google Drive item type cannot be downloaded or exported.",
                code="GOOGLE_DRIVE_UNSUPPORTED",
                status=400,
            )
        label = _share_label(label)
        expiry = _validate_timestamp(expires_at) if expires_at is not None else None
        created = _utc_now()
        if expiry is not None and expiry <= created:
            raise GoogleDriveError(
                "Link expiry must be in the future.",
                code="GOOGLE_DRIVE_SHARE_INVALID",
                status=400,
            )
        parent_id = (raw.get("parents") or [None])[0]
        parent_name = None
        if parent_id and parent_id != "root":
            with suppress(GoogleDriveError):
                parent_name = (await self.metadata(str(parent_id))).get("name")
        identity = "google_" + secrets.token_urlsafe(16)
        token = token_factory(identity)
        row = {
            "_id": identity,
            "id": identity,
            "source": "google_drive",
            "google_id": str(item["id"]),
            "requested_id": str(raw["id"]),
            "type": "folder" if item.get("is_folder") else "file",
            "name": str(item.get("export_name") or item.get("name") or "Shared Item"),
            "size": item.get("size"),
            "parent_id": parent_id,
            "parent_name": parent_name,
            "mime_type": item.get("effective_mime_type"),
            "token_hash": hashlib.sha256(token.encode()).hexdigest(),
            "created_at": created,
            "expires_at": expiry,
            "label": label,
        }

        def insert() -> None:
            collection = self._share_collection()
            count = collection.count_documents({"google_id": row["google_id"]})
            if count >= MAX_SHARE_TOKENS_PER_ITEM:
                raise GoogleDriveError(
                    "This item has 100 links. Remove an old link first.",
                    code="GOOGLE_DRIVE_SHARE_LIMIT",
                    status=400,
                )
            self._collection_write(collection, "insert_one", row)

        await asyncio.to_thread(insert)
        return {
            "auth": token,
            "id": identity,
            "path": "/" + row["google_id"],
            "type": row["type"],
            "node_id": row["google_id"],
            "expires_at": expiry,
            "label": label,
        }

    async def selected_share(
        self,
        *,
        share_id: str | None = None,
        path: str | None = None,
        token_factory: Callable[[str], str] | None = None,
    ) -> dict[str, Any] | None:
        rows = await self.list_shares(
            token_factory=token_factory, include_expired=False
        )
        if share_id:
            return next((row for row in rows if row["id"] == share_id), None)
        if path:
            google_id = path.rstrip("/").rsplit("/", 1)[-1]
            matches = [row for row in rows if row["google_id"] == google_id]
            if len(matches) > 1:
                raise GoogleDriveError(
                    "Choose the individual link in Shared Links.",
                    code="GOOGLE_DRIVE_SHARE_AMBIGUOUS",
                    status=409,
                )
            return matches[0] if matches else None
        return None

    async def update_share(self, share_id: str, changes: dict[str, Any]) -> bool:
        updates: dict[str, Any] = {}
        if "label" in changes:
            updates["label"] = _share_label(changes["label"])
        if "expires_at" in changes:
            expiry = changes["expires_at"]
            updates["expires_at"] = (
                _validate_timestamp(expiry) if expiry is not None else None
            )
            if (
                updates["expires_at"] is not None
                and updates["expires_at"] <= _utc_now()
            ):
                raise GoogleDriveError(
                    "Link expiry must be in the future.",
                    code="GOOGLE_DRIVE_SHARE_INVALID",
                    status=400,
                )
        if not updates:
            rows = await asyncio.to_thread(self._share_rows_sync)
            return any(row.get("id") == share_id for row in rows)

        def update() -> bool:
            collection = self._share_collection()
            result = self._collection_write(
                collection, "update_one", {"_id": share_id}, {"$set": updates}
            )
            return bool(getattr(result, "matched_count", 0))

        return await asyncio.to_thread(update)

    async def revoke_share(
        self, *, share_id: str | None = None, path: str | None = None
    ) -> bool:
        def revoke() -> bool:
            collection = self._share_collection()
            if share_id:
                result = self._collection_write(
                    collection, "delete_one", {"_id": share_id}
                )
                return bool(getattr(result, "deleted_count", 0))
            if path:
                google_id = path.rstrip("/").rsplit("/", 1)[-1]
                result = self._collection_write(
                    collection, "delete_many", {"google_id": google_id}
                )
                return bool(getattr(result, "deleted_count", 0))
            return False

        return await asyncio.to_thread(revoke)

    async def download_link(
        self,
        file_id: str,
        *,
        token_factory: Callable[[str], str],
        base_url: str,
    ) -> dict[str, Any]:
        _raw, item = await self._resolve_with_raw(file_id)
        if item.get("is_folder"):
            raise GoogleDriveError(
                "Folders cannot be downloaded directly. Import the folder instead.",
                code="GOOGLE_DRIVE_FOLDER_DOWNLOAD",
                status=400,
            )
        rows = await self.list_shares(
            token_factory=token_factory, include_expired=False
        )
        reusable = [
            row
            for row in rows
            if row["google_id"] == str(item["id"])
            and row.get("label") == "Download link"
            and row.get("copyable")
        ]
        if reusable:
            row = reusable[0]
            token = token_factory(str(row["id"]))
            expires = row.get("expires_at")
        else:
            expires = (
                (datetime.now(UTC) + timedelta(days=1))
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z")
            )
            created = await self.create_share(
                str(item["id"]),
                expires_at=expires,
                label="Download link",
                token_factory=token_factory,
            )
            token = created["auth"]
        path = "/" + str(item["id"])
        url = (
            base_url.rstrip("/")
            + "/file?"
            + urlencode({"path": path, "auth": token, "download": "1"})
        )
        return {"url": url, "expires_at": expires, "path": path}

    def find_share_by_token_sync(self, token: str | None) -> dict[str, Any] | None:
        if not token:
            return None
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        try:
            row = self._share_collection().find_one({"token_hash": token_hash})
        except Exception:
            return None
        return dict(row) if isinstance(row, dict) else None

    async def find_share_by_token(self, token: str | None) -> dict[str, Any] | None:
        return await asyncio.to_thread(self.find_share_by_token_sync, token)

    async def _is_descendant_or_root(
        self,
        file_id: str,
        root_id: str,
        *,
        seen: set[str] | None = None,
        depth: int = 0,
        allow_trashed: bool = False,
    ) -> bool:
        if depth > _MAX_IMPORT_DEPTH:
            return False
        seen = set() if seen is None else seen
        if file_id in seen:
            return False
        seen = seen | {file_id}
        try:
            raw, item = await self._resolve_with_raw(file_id)
        except GoogleDriveError:
            return False
        if not allow_trashed and (raw.get("trashed") or item.get("trashed")):
            return False
        if str(item["id"]) == root_id or str(raw["id"]) == root_id:
            return True
        # A shortcut's location is where the shortcut lives, not where its
        # target lives.  That grants the target only through this shortcut.
        for parent_id in raw.get("parents") or []:
            parent_id = str(parent_id)
            if parent_id == root_id:
                return True
            if await self._is_descendant_or_root(
                parent_id,
                root_id,
                seen=seen,
                depth=depth + 1,
                allow_trashed=allow_trashed,
            ):
                return True
        return False

    async def _valid_share_chain(self, segments: list[str], root_id: str) -> bool:
        if not segments:
            return False
        if not await self._is_descendant_or_root(segments[0], root_id):
            return False
        previous_raw, previous = await self._resolve_with_raw(segments[0])
        if previous.get("trashed") or previous_raw.get("trashed"):
            return False
        for segment in segments[1:]:
            raw, item = await self._resolve_with_raw(segment)
            if raw.get("trashed") or item.get("trashed"):
                return False
            parents = {str(value) for value in raw.get("parents") or []}
            if (
                str(previous["id"]) not in parents
                and str(previous_raw["id"]) not in parents
            ):
                return False
            previous_raw, previous = raw, item
        return True

    async def authorize_share(
        self,
        token: str | None,
        requested_id: str,
        *,
        expected_type: str | None = None,
        path_segments: list[str] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        share = await self.find_share_by_token(token)
        if share is None:
            raise GoogleDriveError(
                "Invalid share link",
                code="GOOGLE_DRIVE_SHARE_INVALID",
                status=403,
            )
        expires = share.get("expires_at")
        if expires is not None and str(expires) <= _utc_now():
            raise GoogleDriveError(
                "Invalid share link",
                code="GOOGLE_DRIVE_SHARE_EXPIRED",
                status=403,
            )
        requested_id = validate_file_id(requested_id)
        raw, item = await self._resolve_with_raw(requested_id)
        if raw.get("trashed") or item.get("trashed"):
            raise GoogleDriveError(
                "Invalid share link",
                code="GOOGLE_DRIVE_SHARE_INVALID",
                status=403,
            )
        actual_type = "folder" if item.get("is_folder") else "file"
        if expected_type and actual_type != expected_type:
            raise GoogleDriveError(
                "Invalid share link",
                code="GOOGLE_DRIVE_SHARE_INVALID",
                status=403,
            )
        root_id = str(share["google_id"])
        if share.get("type") == "file":
            allowed = str(item["id"]) == root_id
        else:
            segments = [segment for segment in (path_segments or []) if segment]
            allowed = False
            if segments and segments[-1] in {
                requested_id,
                str(item["id"]),
                str(raw["id"]),
            }:
                allowed = await self._valid_share_chain(segments, root_id)
            if not allowed:
                allowed = await self._is_descendant_or_root(requested_id, root_id)
        if not allowed:
            raise GoogleDriveError(
                "Invalid share link",
                code="GOOGLE_DRIVE_SHARE_INVALID",
                status=403,
            )
        return share, raw, item

    async def public_directory(
        self, token: str | None, path_segments: list[str]
    ) -> tuple[dict[str, Any], str]:
        if not path_segments:
            raise GoogleDriveError(
                "Invalid share link",
                code="GOOGLE_DRIVE_SHARE_INVALID",
                status=403,
            )
        share, _raw, folder = await self.authorize_share(
            token,
            path_segments[-1],
            expected_type="folder",
            path_segments=path_segments,
        )
        children = await self.list_all_files(folder_id=str(folder["id"]))
        parent_path = "/" + "/".join(path_segments)
        contents = {
            str(child["id"]): drive_item(child, parent_path=parent_path, public=True)
            for child in children
            if not child.get("trashed")
        }
        return (
            {"name": folder.get("name") or "Shared Folder", "contents": contents},
            "/" + str(share["google_id"]),
        )

    async def revoke_shares_for_subtree(self, root_id: str) -> int:
        rows = await asyncio.to_thread(self._share_rows_sync)
        revoke_ids: list[str] = []
        for row in rows:
            google_id = str(row.get("google_id") or "")
            if google_id == root_id or await self._is_descendant_or_root(
                google_id, root_id, allow_trashed=True
            ):
                revoke_ids.append(str(row["id"]))
        if not revoke_ids:
            return 0

        def revoke() -> int:
            collection = self._share_collection()
            result = self._collection_write(
                collection, "delete_many", {"_id": {"$in": revoke_ids}}
            )
            return int(getattr(result, "deleted_count", 0) or 0)

        return await asyncio.to_thread(revoke)

    async def is_publicly_shared(self, file_id: str) -> bool:
        rows = await self.list_shares(include_expired=False)
        for row in rows:
            if row.get("type") == "folder" and await self._is_descendant_or_root(
                file_id, str(row["google_id"])
            ):
                return True
            if row.get("type") == "file" and row["google_id"] == file_id:
                return True
        return False

    # -- owner file management -------------------------------------------
    async def _require_folder(
        self, folder_id: str, *, writable: bool = False
    ) -> dict[str, Any]:
        folder_id = validate_file_id(folder_id)
        if folder_id == "root":
            return {
                "id": "root",
                "name": "My Drive",
                "is_folder": True,
                "trashed": False,
                "capabilities": {"can_add_children": True},
            }
        _raw, folder = await self._resolve_with_raw(folder_id)
        if not folder.get("is_folder") or folder.get("trashed"):
            raise GoogleDriveError(
                "That Google Drive destination is not an available folder.",
                code="GOOGLE_DRIVE_INVALID_OPERATION",
                status=400,
            )
        if writable and not (folder.get("capabilities") or {}).get(
            "can_add_children", True
        ):
            raise GoogleDriveError(
                "Google Drive refused access to that item. "
                "You may not have permission to change it.",
                code="GOOGLE_DRIVE_PERMISSION_DENIED",
                status=403,
            )
        return folder

    @staticmethod
    def _require_capability(item: dict[str, Any], capability: str) -> None:
        if not (item.get("capabilities") or {}).get(capability, True):
            raise GoogleDriveError(
                "Google Drive refused access to that item. "
                "You may not have permission to change it.",
                code="GOOGLE_DRIVE_PERMISSION_DENIED",
                status=403,
            )

    async def _unique_name(
        self, folder_id: str, name: str, *, exclude_id: str | None = None
    ) -> str:
        children = await self.list_all_files(folder_id=folder_id)
        used = {
            str(child.get("name") or "").casefold()
            for child in children
            if str(child.get("id")) != str(exclude_id)
        }
        if name.casefold() not in used:
            return name
        stem, dot, extension = name.rpartition(".")
        if not dot or not stem:
            stem, extension = name, ""
        else:
            extension = "." + extension
        for number in range(1, 10000):
            candidate = f"{stem} ({number}){extension}"
            if candidate.casefold() not in used:
                return candidate
        raise GoogleDriveError(
            "Google Drive reported a conflict. Refresh and retry.",
            code="GOOGLE_DRIVE_CONFLICT",
            status=409,
        )

    async def create_folder(
        self, *, parent_id: str, name: str, reuse_existing: bool = False
    ) -> dict[str, Any]:
        await self.require_write_access()
        parent = await self._require_folder(parent_id, writable=True)
        name = validate_name(name)
        if reuse_existing:
            children = await self.list_all_files(folder_id=str(parent["id"]))
            for child in children:
                _raw, resolved = await self._resolve_with_raw(str(child["id"]))
                if (
                    resolved.get("is_folder")
                    and str(child.get("name") or "").casefold() == name.casefold()
                ):
                    return resolved
        _status, payload, _headers = await self._api_request(
            "POST",
            "/files",
            params={
                "supportsAllDrives": "true",
                "fields": _FILE_FIELDS,
            },
            json_body={
                "name": name,
                "mimeType": FOLDER_MIME,
                "parents": [str(parent["id"])],
            },
            expected={200, 201},
        )
        return describe_file(payload)

    async def rename(self, file_id: str, name: str) -> dict[str, Any]:
        await self.require_write_access()
        file_id = validate_file_id(file_id)
        if file_id == "root":
            raise GoogleDriveError(
                "The Google Drive root cannot be renamed.",
                code="GOOGLE_DRIVE_INVALID_OPERATION",
                status=400,
            )
        item = await self.metadata(file_id)
        self._require_capability(item, "can_rename")
        name = validate_name(name)
        _status, payload, _headers = await self._api_request(
            "PATCH",
            f"/files/{quote(file_id, safe='')}",
            params={"supportsAllDrives": "true", "fields": _FILE_FIELDS},
            json_body={"name": name},
        )
        return describe_file(payload)

    async def star(self, file_ids: list[str], starred: bool) -> list[dict[str, Any]]:
        await self.require_write_access()
        results = []
        for file_id in file_ids:
            file_id = validate_file_id(file_id)
            item = await self.metadata(file_id)
            self._require_capability(item, "can_edit")
            _status, payload, _headers = await self._api_request(
                "PATCH",
                f"/files/{quote(file_id, safe='')}",
                params={"supportsAllDrives": "true", "fields": _FILE_FIELDS},
                json_body={"starred": bool(starred)},
            )
            results.append(
                {
                    "id": file_id,
                    "status": "starred" if starred else "unstarred",
                    "item": public_item(describe_file(payload)),
                }
            )
        return results

    async def move(
        self,
        file_ids: list[str],
        destination_id: str,
        *,
        conflict: str = "keep_both",
        allow_public_exposure: bool = False,
    ) -> list[dict[str, Any]]:
        await self.require_write_access()
        if conflict not in {"keep_both", "skip"}:
            raise GoogleDriveError(
                "The Google Drive move option is invalid.",
                code="GOOGLE_DRIVE_INVALID_OPERATION",
                status=400,
            )
        destination = await self._require_folder(destination_id, writable=True)
        destination_id = str(destination["id"])
        if (
            not allow_public_exposure
            and destination_id != "root"
            and await self.is_publicly_shared(destination_id)
        ):
            raise GoogleDriveError(
                "This destination is publicly shared. Confirm to expose these items.",
                code="GOOGLE_DRIVE_PUBLIC_EXPOSURE_CONFIRMATION_REQUIRED",
                status=409,
            )
        results: list[dict[str, Any]] = []
        for file_id in file_ids:
            file_id = validate_file_id(file_id)
            if file_id == "root":
                raise GoogleDriveError(
                    "The Google Drive root cannot be moved.",
                    code="GOOGLE_DRIVE_INVALID_OPERATION",
                    status=400,
                )
            item = await self.metadata(file_id)
            self._require_capability(item, "can_move")
            _raw, resolved = await self._resolve_with_raw(file_id)
            if resolved.get("is_folder") and await self._is_descendant_or_root(
                destination_id, str(resolved["id"])
            ):
                raise GoogleDriveError(
                    "A folder cannot be moved into itself or one of its subfolders.",
                    code="GOOGLE_DRIVE_INVALID_OPERATION",
                    status=400,
                )
            parents = [str(value) for value in item.get("parents") or []]
            if destination_id in parents:
                results.append({"id": file_id, "status": "skipped"})
                continue
            children = await self.list_all_files(folder_id=destination_id)
            conflicted = any(
                str(child.get("name") or "").casefold()
                == str(item.get("name") or "").casefold()
                for child in children
            )
            if conflicted and conflict == "skip":
                results.append({"id": file_id, "status": "skipped"})
                continue
            body: dict[str, Any] = {}
            if conflicted:
                body["name"] = await self._unique_name(
                    destination_id, str(item["name"]), exclude_id=file_id
                )
            params = {
                "supportsAllDrives": "true",
                "fields": _FILE_FIELDS,
                "addParents": destination_id,
            }
            if parents:
                params["removeParents"] = ",".join(parents)
            _status, payload, _headers = await self._api_request(
                "PATCH",
                f"/files/{quote(file_id, safe='')}",
                params=params,
                json_body=body,
            )
            results.append(
                {
                    "id": file_id,
                    "status": "moved",
                    "item": public_item(describe_file(payload)),
                }
            )
        return results

    async def copy(
        self,
        file_ids: list[str],
        destination_id: str | None = None,
        *,
        allow_public_exposure: bool = False,
    ) -> list[dict[str, Any]]:
        await self.require_write_access()
        destination = (
            await self._require_folder(destination_id, writable=True)
            if destination_id
            else None
        )
        if (
            destination is not None
            and not allow_public_exposure
            and str(destination["id"]) != "root"
            and await self.is_publicly_shared(str(destination["id"]))
        ):
            raise GoogleDriveError(
                "This destination is publicly shared. Confirm to expose these items.",
                code="GOOGLE_DRIVE_PUBLIC_EXPOSURE_CONFIRMATION_REQUIRED",
                status=409,
            )
        results: list[dict[str, Any]] = []
        counter = [0]

        async def copy_one(
            file_id: str, parent_id: str, *, depth: int, seen: set[str]
        ) -> dict[str, Any]:
            if depth > _MAX_IMPORT_DEPTH:
                raise GoogleDriveError(
                    "Folder nesting is too deep.",
                    code="GOOGLE_DRIVE_TOO_DEEP",
                    status=400,
                )
            counter[0] += 1
            if counter[0] > _MAX_IMPORT_ITEMS:
                raise GoogleDriveError(
                    "That Google Drive folder has too many items to copy at once.",
                    code="GOOGLE_DRIVE_TOO_MANY_ITEMS",
                    status=400,
                )
            raw, item = await self._resolve_with_raw(file_id)
            if raw.get("trashed") or item.get("trashed"):
                raise GoogleDriveError(
                    "That Google Drive item was not found.",
                    code="GOOGLE_DRIVE_NOT_FOUND",
                    status=404,
                )
            self._require_capability(raw, "can_copy")
            same_parent = parent_id in [
                str(value) for value in raw.get("parents") or []
            ]
            desired = (
                f"Copy of {raw['name']}"
                if same_parent and depth == 0
                else str(raw["name"])
            )
            name = await self._unique_name(parent_id, desired)
            if item.get("is_folder"):
                if str(item["id"]) in seen:
                    raise GoogleDriveError(
                        "Shortcut cycle skipped.",
                        code="GOOGLE_DRIVE_SHORTCUT_CYCLE",
                        status=400,
                    )
                folder = await self.create_folder(parent_id=parent_id, name=name)
                for child in await self.list_all_files(folder_id=str(item["id"])):
                    await copy_one(
                        str(child["id"]),
                        str(folder["id"]),
                        depth=depth + 1,
                        seen=seen | {str(item["id"])},
                    )
                return folder
            _status, payload, _headers = await self._api_request(
                "POST",
                f"/files/{quote(str(raw['id']), safe='')}/copy",
                params={"supportsAllDrives": "true", "fields": _FILE_FIELDS},
                json_body={"name": name, "parents": [parent_id]},
                expected={200, 201},
            )
            return describe_file(payload)

        for file_id in file_ids:
            file_id = validate_file_id(file_id)
            raw = await self.metadata(file_id)
            parent_id = (
                str(destination["id"])
                if destination
                else str((raw.get("parents") or ["root"])[0])
            )
            copied = await copy_one(file_id, parent_id, depth=0, seen=set())
            results.append(
                {"id": file_id, "status": "copied", "item": public_item(copied)}
            )
        return results

    async def trash(self, file_ids: list[str]) -> list[dict[str, Any]]:
        await self.require_write_access()
        results = []
        for file_id in file_ids:
            file_id = validate_file_id(file_id)
            if file_id == "root":
                raise GoogleDriveError(
                    "The Google Drive root cannot be moved to trash.",
                    code="GOOGLE_DRIVE_INVALID_OPERATION",
                    status=400,
                )
            item = await self.metadata(file_id)
            self._require_capability(item, "can_trash")
            _raw, resolved = await self._resolve_with_raw(file_id)
            await self._api_request(
                "PATCH",
                f"/files/{quote(file_id, safe='')}",
                params={"supportsAllDrives": "true", "fields": _FILE_FIELDS},
                json_body={"trashed": True},
            )
            # Regular TGDrive trash revokes direct and subtree shares.  Do
            # the same for the item and, for a folder shortcut, its target.
            await self.revoke_shares_for_subtree(str(resolved["id"]))
            if str(resolved["id"]) != file_id:
                await self.revoke_shares_for_subtree(file_id)
            results.append({"id": file_id, "status": "trashed"})
        return results

    async def restore(
        self, file_ids: list[str], *, allow_public_exposure: bool = False
    ) -> list[dict[str, Any]]:
        await self.require_write_access()
        items = []
        for file_id in file_ids:
            file_id = validate_file_id(file_id)
            item = await self.metadata(file_id)
            self._require_capability(item, "can_trash")
            items.append((file_id, item))
            if not allow_public_exposure:
                for parent_id in item.get("parents") or []:
                    if str(parent_id) != "root" and await self.is_publicly_shared(
                        str(parent_id)
                    ):
                        raise GoogleDriveError(
                            "Restoring here makes content publicly accessible.",
                            code="GOOGLE_DRIVE_PUBLIC_EXPOSURE_CONFIRMATION_REQUIRED",
                            status=409,
                        )
        results = []
        for file_id, _item in items:
            await self._api_request(
                "PATCH",
                f"/files/{quote(file_id, safe='')}",
                params={"supportsAllDrives": "true", "fields": _FILE_FIELDS},
                json_body={"trashed": False},
            )
            results.append({"id": file_id, "status": "restored"})
        return results

    async def delete_permanently(self, file_ids: list[str]) -> list[dict[str, Any]]:
        await self.require_write_access()
        items = []
        for file_id in file_ids:
            file_id = validate_file_id(file_id)
            item = await self.metadata(file_id)
            if not item.get("trashed"):
                raise GoogleDriveError(
                    "Move the Google Drive item to trash before deleting it "
                    "permanently.",
                    code="GOOGLE_DRIVE_INVALID_OPERATION",
                    status=409,
                )
            self._require_capability(item, "can_delete")
            _raw, resolved = await self._resolve_with_raw(file_id)
            items.append((file_id, resolved))
        results = []
        for file_id, resolved in items:
            await self._api_request(
                "DELETE",
                f"/files/{quote(file_id, safe='')}",
                params={"supportsAllDrives": "true"},
                expected={200, 204},
            )
            await self.revoke_shares_for_subtree(str(resolved["id"]))
            if str(resolved["id"]) != file_id:
                await self.revoke_shares_for_subtree(file_id)
            results.append({"id": file_id, "status": "deleted"})
        return results

    async def upload_stream(
        self,
        *,
        folder_id: str,
        name: str,
        mime_type: str,
        size: int,
        chunks: AsyncIterator[bytes],
        allow_public_exposure: bool = False,
    ) -> dict[str, Any]:
        await self.require_write_access()
        folder = await self._require_folder(folder_id, writable=True)
        if (
            not allow_public_exposure
            and str(folder["id"]) != "root"
            and await self.is_publicly_shared(str(folder["id"]))
        ):
            raise GoogleDriveError(
                "This destination is publicly shared. Confirm to expose these items.",
                code="GOOGLE_DRIVE_PUBLIC_EXPOSURE_CONFIRMATION_REQUIRED",
                status=409,
            )
        name = validate_name(name)
        if size < 0:
            raise GoogleDriveError(
                "The Google Drive upload size is invalid.",
                code="GOOGLE_DRIVE_INVALID_OPERATION",
                status=400,
            )
        mime_type = (
            mime_type
            if re.fullmatch(
                r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", mime_type or ""
            )
            else mimetypes.guess_type(name)[0] or "application/octet-stream"
        )
        name = await self._unique_name(str(folder["id"]), name)
        async with self._lock:
            token = await self._access_token_locked()
        _status, _payload, headers = await self.transport.request_json_with_headers(
            "POST",
            DRIVE_UPLOAD_API + "/files",
            headers={
                "Authorization": f"Bearer {token}",
                "X-Upload-Content-Type": mime_type,
                "X-Upload-Content-Length": str(size),
            },
            params={
                "uploadType": "resumable",
                "supportsAllDrives": "true",
                "fields": _FILE_FIELDS,
            },
            json_body={"name": name, "parents": [str(folder["id"])]},
        )
        if _status == 401:
            async with self._lock:
                token = await self._access_token_locked(force_refresh=True)
            _status, _payload, headers = await self.transport.request_json_with_headers(
                "POST",
                DRIVE_UPLOAD_API + "/files",
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Upload-Content-Type": mime_type,
                    "X-Upload-Content-Length": str(size),
                },
                params={
                    "uploadType": "resumable",
                    "supportsAllDrives": "true",
                    "fields": _FILE_FIELDS,
                },
                json_body={"name": name, "parents": [str(folder["id"])]},
            )
        if _status not in {200, 201}:
            raise self._provider_error(_status, _payload)
        session_url = headers.get("location") or ""
        parsed = urlsplit(session_url)
        if parsed.scheme != "https" or parsed.hostname != "www.googleapis.com":
            raise GoogleDriveError(
                "Google Drive returned an error. Retry shortly.",
                code="GOOGLE_DRIVE_PROVIDER_ERROR",
                status=502,
            )
        if size == 0:
            status, payload, _headers = await self.transport.upload_chunk(
                session_url,
                headers={"Content-Length": "0", "Content-Range": "bytes */0"},
                content=b"",
            )
            if status not in {200, 201}:
                raise self._provider_error(status, payload)
            return describe_file(payload)
        buffer = bytearray()
        offset = 0
        final_payload: dict[str, Any] | None = None

        async def send(content: bytes) -> None:
            nonlocal offset, final_payload
            if not content:
                return
            end = offset + len(content) - 1
            status, payload, _headers = await self.transport.upload_chunk(
                session_url,
                headers={
                    "Content-Length": str(len(content)),
                    "Content-Type": mime_type,
                    "Content-Range": f"bytes {offset}-{end}/{size}",
                },
                content=content,
            )
            if status == 308:
                if offset + len(content) >= size:
                    raise GoogleDriveError(
                        "Google Drive returned an error. Retry shortly.",
                        code="GOOGLE_DRIVE_PROVIDER_ERROR",
                        status=502,
                    )
            elif status in {200, 201}:
                final_payload = payload
            else:
                raise self._provider_error(status, payload)
            offset += len(content)

        async for chunk in chunks:
            if not chunk:
                continue
            buffer.extend(chunk)
            while len(buffer) >= _UPLOAD_CHUNK and offset + _UPLOAD_CHUNK < size:
                await send(bytes(buffer[:_UPLOAD_CHUNK]))
                del buffer[:_UPLOAD_CHUNK]
            if offset + len(buffer) > size:
                raise GoogleDriveError(
                    "The Google Drive upload size is invalid.",
                    code="GOOGLE_DRIVE_INVALID_OPERATION",
                    status=400,
                )
        if offset + len(buffer) != size:
            raise GoogleDriveError(
                "The Google Drive upload ended early. Retry.",
                code="GOOGLE_DRIVE_INVALID_OPERATION",
                status=400,
            )
        await send(bytes(buffer))
        if final_payload is None:
            raise GoogleDriveError(
                "Google Drive returned an error. Retry shortly.",
                code="GOOGLE_DRIVE_PROVIDER_ERROR",
                status=502,
            )
        return describe_file(final_payload)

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
        if root.get("trashed"):
            raise GoogleDriveError(
                "That Google Drive item was not found.",
                code="GOOGLE_DRIVE_NOT_FOUND",
                status=404,
            )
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
