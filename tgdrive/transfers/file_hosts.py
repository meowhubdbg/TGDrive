"""Public MediaFire and MEGA link resolution and streaming downloads.

Only public share links are supported. The user's URL is never fetched
directly: it is parsed, reduced to a provider handle/key, and every request
is rebuilt against a pinned provider host and sent through
:class:`~tgdrive.transfers.remote.RemoteClient`, so the existing SSRF,
redirect, timeout, scheduler and size policies apply unchanged.

A MEGA link carries its decryption key in the fragment, so the link itself
is a secret. Nothing in this module logs URLs, keys, passwords or signed
download links, and error messages never contain provider response detail.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import html
import json
import mimetypes
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from tgdrive.core.security import safe_name
from tgdrive.transfers.remote import (
    DownloadResult,
    ProgressCallback,
    RemoteClient,
    RemoteError,
    RemoteHTTPError,
    source_retryable,
)

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
_MF = "media" + "fire"
_MG = "me" + "ga"
_MEDIAFIRE_HOSTS = {f"{_MF}.com", f"www.{_MF}.com"}
_MEGA_HOSTS = {
    f"{_MG}.nz",
    f"www.{_MG}.nz",
    f"{_MG}.co.nz",
    f"www.{_MG}.co.nz",
    f"{_MG}.io",
    f"www.{_MG}.io",
}
_MEDIAFIRE_KEY = re.compile(r"^[A-Za-z0-9]{8,32}$")
_MEDIAFIRE_CDN = re.compile(rf"^download\d+\.{_MF}\.com$")
_MEGA_HANDLE = re.compile(r"^[A-Za-z0-9_-]{6,16}$")
_MEGA_API_HOST = f"g.api.{_MG}.co.nz"
_MEGA_API_URL = f"https://{_MEGA_API_HOST}/cs"
_METADATA_LIMIT = 8 * 1024 * 1024
MAX_MEDIAFIRE_ITEMS = 1000
MAX_MEDIAFIRE_DEPTH = 32
MAX_MEGA_ITEMS = 10_000
MAX_MEGA_DEPTH = 64

_MESSAGES = {
    "invalid_link": "That MediaFire or MEGA link is not valid.",
    "missing_key": (
        "That MEGA link has no decryption key. Paste the full link, "
        "including the part after the # sign."
    ),
    "password_required": "That link is protected by a password.",
    "wrong_password": "That password does not unlock this link.",
    "password_protected": (
        "Password-protected MediaFire links cannot be imported. "
        "Use a public link without a password."
    ),
    "not_found": "That link was not found, or the file was deleted.",
    "private": "That content is private or is not publicly accessible.",
    "quota": "The provider download quota is exhausted. Wait and retry later.",
    "unavailable": "The provider is unavailable right now. Retry later.",
    "too_many_items": "That folder has too many items to import at once.",
    "too_deep": "That folder is nested too deeply to import.",
    "unsupported": "That link type is not supported for import.",
    "integrity": "The downloaded file did not pass its integrity check.",
    "provider": "The provider returned an unexpected response. Retry later.",
}


class FileHostError(RemoteError):
    """Safe, translatable file-host failure (never carries provider detail)."""

    def __init__(
        self,
        code: str,
        *,
        status: int = 502,
        retryable: bool = False,
        retry_after: float | None = None,
    ):
        self.code = code
        self.status = status
        self.retryable = retryable
        # Seconds to wait before retrying (provider Retry-After), if given.
        self.retry_after = retry_after
        super().__init__(_MESSAGES.get(code, _MESSAGES["provider"]))


def _parse_retry_after(value: str | None) -> float | None:
    """Parse an HTTP Retry-After value into seconds, or None if unusable."""
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(int(value)))
    except ValueError, OverflowError:
        pass
    try:
        from datetime import UTC, datetime
        from email.utils import parsedate_to_datetime

        when = parsedate_to_datetime(value)
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return max(0.0, (when - datetime.now(UTC)).total_seconds())
    except ValueError, TypeError, OverflowError:
        return None


def _retry_after_from_headers(headers) -> float | None:
    if not headers:
        return None
    for name, value in headers.items():
        if str(name).lower() == "retry-after":
            return _parse_retry_after(str(value))
    return None


def _error(code: str, **kwargs: Any) -> FileHostError:
    defaults = {
        "invalid_link": 400,
        "missing_key": 400,
        "password_required": 400,
        "wrong_password": 400,
        "password_protected": 400,
        "not_found": 404,
        "private": 403,
        "quota": 429,
        "unsupported": 400,
        "too_many_items": 400,
        "too_deep": 400,
    }
    kwargs.setdefault("status", defaults.get(code, 502))
    return FileHostError(code, **kwargs)


@dataclass(frozen=True, slots=True)
class ParsedLink:
    source: str  # "mediafire" | "mega"
    kind: str  # "file" | "folder" | "unknown" (legacy MediaFire)
    handle: str
    key: bytes | None = None
    sub_handle: str | None = None
    password_data: bytes | None = None

    @property
    def needs_password(self) -> bool:
        return self.password_data is not None


@dataclass(slots=True)
class HostFile:
    name: str
    size: int
    folders: tuple[str, ...] = ()
    # Provider locator: MediaFire quickkey, or MEGA node handle.
    locator: str = ""
    key: bytes | None = None  # MEGA file key (secret, memory only)
    folder_handle: str | None = None  # MEGA public folder handle
    sha256: str | None = None  # MediaFire hash when provided
    content_type: str | None = None

    @property
    def completion_key(self) -> str:
        return "/".join((*self.folders, self.locator))


@dataclass(slots=True)
class HostManifest:
    source: str
    kind: str
    name: str
    files: list[HostFile] = field(default_factory=list)
    folders: list[tuple[str, ...]] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)

    @property
    def total_size(self) -> int:
        return sum(item.size for item in self.files)

    @property
    def content_type(self) -> str | None:
        if self.kind == "folder":
            return None
        return self.files[0].content_type if self.files else None


def _b64url_decode(value: str) -> bytes:
    value = value.strip().replace("-", "+").replace("_", "/")
    value += "=" * (-len(value) % 4)
    return base64.b64decode(value, validate=True)


def _b64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def _split_link(url: str):
    if not isinstance(url, str) or len(url) > 16384:
        return None
    url = url.strip()
    if any(ord(character) < 0x20 for character in url):
        return None
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if _MEDIAFIRE_CDN.fullmatch(host) or host.endswith(f".{_MG}.co.nz"):
        # A signed CDN/storage link is temporary and carries a token; ask
        # for the regular share link instead of storing the signed one.
        raise _error("unsupported")
    if host not in _MEDIAFIRE_HOSTS and host not in _MEGA_HOSTS:
        return None
    if (
        parsed.scheme.lower() != "https"
        or parsed.username is not None
        or parsed.password is not None
        or port is not None
    ):
        raise _error("invalid_link")
    return host, parsed


def parse_link(url: str) -> ParsedLink | None:
    """Parse a MediaFire/MEGA share link, or return None for other URLs.

    Raises FileHostError for a provider host with a malformed, keyless or
    otherwise unusable link, so the UI can explain instead of treating it
    as a direct download.
    """
    split = _split_link(url)
    if split is None:
        return None
    host, parsed = split
    if host in _MEDIAFIRE_HOSTS:
        return _parse_mediafire(parsed)
    return _parse_mega(parsed)


def _parse_mediafire(parsed) -> ParsedLink:
    segments = [unquote(part) for part in parsed.path.split("/") if part]
    fragment = unquote(parsed.fragment or "")
    if segments and segments[0] in {
        "file",
        "file_premium",
        "download",
        "view",
        "watch",
    }:
        if len(segments) < 2 or not _MEDIAFIRE_KEY.fullmatch(segments[1]):
            raise _error("invalid_link")
        return ParsedLink("mediafire", "file", segments[1])
    if segments and segments[0] == "folder":
        if len(segments) < 2 or not _MEDIAFIRE_KEY.fullmatch(segments[1]):
            raise _error("invalid_link")
        # A fragment may select a subfolder; import from that folder.
        handle = segments[1]
        if fragment and _MEDIAFIRE_KEY.fullmatch(fragment):
            handle = fragment
        return ParsedLink("mediafire", "folder", handle)
    # Legacy forms: /?<key>, /download.php?<key>, /view/?<key>
    query = (parsed.query or "").strip()
    if query and "=" not in query and _MEDIAFIRE_KEY.fullmatch(query):
        return ParsedLink("mediafire", "unknown", query)
    raise _error("invalid_link")


def _mega_key(fragment: str, expected: int) -> bytes:
    if not fragment:
        raise _error("missing_key")
    try:
        key = _b64url_decode(fragment)
    except binascii.Error, ValueError:
        raise _error("invalid_link") from None
    if len(key) != expected:
        raise _error("invalid_link")
    return key


def _parse_mega(parsed) -> ParsedLink:
    segments = [unquote(part) for part in parsed.path.split("/") if part]
    fragment = parsed.fragment or ""
    if fragment.startswith("P!"):
        try:
            data = _b64url_decode(fragment[2:])
        except binascii.Error, ValueError:
            raise _error("invalid_link") from None
        # alg(1) type(1) handle(6) salt(32) key(16|32) mac(32)
        if (
            len(data) not in (88, 104)
            or data[0] not in (0, 1, 2)
            or data[1] not in (0, 1)
        ):
            raise _error("invalid_link")
        return ParsedLink(
            "mega",
            "folder" if data[1] == 0 else "file",
            _b64url_encode(data[2:8]),
            password_data=data,
        )
    if segments and segments[0] in {"file", "folder"}:
        kind = segments[0]
        if len(segments) < 2 or not _MEGA_HANDLE.fullmatch(segments[1]):
            raise _error("invalid_link")
        key_fragment, _, tail = fragment.partition("/")
        key = _mega_key(key_fragment, 32 if kind == "file" else 16)
        sub_handle = None
        if tail:
            tail_segments = [part for part in tail.split("/") if part]
            if (
                kind != "folder"
                or len(tail_segments) != 2
                or tail_segments[0] not in {"file", "folder"}
                or not _MEGA_HANDLE.fullmatch(tail_segments[1])
            ):
                raise _error("invalid_link")
            sub_handle = tail_segments[1]
        return ParsedLink("mega", kind, segments[1], key=key, sub_handle=sub_handle)
    # Legacy forms: #!<handle>!<key> and #F!<handle>!<key>
    legacy = re.fullmatch(
        r"(F?)!([A-Za-z0-9_-]{6,16})!([^!]+)(?:!([A-Za-z0-9_-]{6,16}))?",
        fragment,
    )
    if legacy:
        kind = "folder" if legacy.group(1) else "file"
        key = _mega_key(legacy.group(3), 32 if kind == "file" else 16)
        return ParsedLink(
            "mega", kind, legacy.group(2), key=key, sub_handle=legacy.group(4)
        )
    if segments:
        raise _error("invalid_link")
    raise _error("missing_key")


def unlock_password_link(parsed: ParsedLink, password: str | None) -> ParsedLink:
    """Decrypt a MEGA password-protected link key locally (PBKDF2 + HMAC)."""
    if not parsed.needs_password:
        return parsed
    if not password:
        raise _error("password_required")
    data = parsed.password_data or b""
    key_length = 16 if parsed.kind == "folder" else 32
    salt = data[8:40]
    encrypted_key = data[40 : 40 + key_length]
    tag = data[40 + key_length :]
    derived = hashlib.pbkdf2_hmac("sha512", password.encode(), salt, 100_000, dklen=64)
    if data[0] == 1:
        # Old web-client algorithm: HMAC key and message are swapped.
        expected_tag = hmac.new(data[: 40 + key_length], derived[32:], hashlib.sha256)
    else:
        expected_tag = hmac.new(derived[32:], data[: 40 + key_length], hashlib.sha256)
    if not hmac.compare_digest(expected_tag.digest(), tag):
        raise _error("wrong_password")
    key = bytes(a ^ b for a, b in zip(encrypted_key, derived[:key_length], strict=True))
    return ParsedLink("mega", parsed.kind, parsed.handle, key=key)


# -- MEGA crypto -----------------------------------------------------------


def _words(data: bytes) -> tuple[int, ...]:
    return struct.unpack(f">{len(data) // 4}I", data)


def _unwords(words: tuple[int, ...]) -> bytes:
    return struct.pack(f">{len(words)}I", *words)


def _aes_ecb(key: bytes, data: bytes, *, decrypt: bool) -> bytes:
    cipher = Cipher(algorithms.AES(key), modes.ECB())  # noqa: S305 - MEGA protocol
    context = cipher.decryptor() if decrypt else cipher.encryptor()
    return context.update(data) + context.finalize()


def mega_file_key_parts(key: bytes) -> tuple[bytes, bytes, tuple[int, int]]:
    """Split a 32-byte MEGA file key into AES key, CTR nonce and meta MAC."""
    if len(key) != 32:
        raise _error("invalid_link")
    words = _words(key)
    aes_key = _unwords(
        (
            words[0] ^ words[4],
            words[1] ^ words[5],
            words[2] ^ words[6],
            words[3] ^ words[7],
        )
    )
    return aes_key, key[16:24], (words[6], words[7])


def mega_decrypt_attributes(encrypted: bytes, aes_key: bytes) -> dict[str, Any]:
    if not encrypted or len(encrypted) % 16:
        raise _error("integrity")
    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(b"\0" * 16))
    decryptor = cipher.decryptor()
    plain = decryptor.update(encrypted) + decryptor.finalize()
    text = plain.decode("utf-8", "replace").rstrip("\0")
    if not text.startswith("MEGA"):
        raise _error("integrity")
    try:
        attributes = json.loads(text[4:])
    except ValueError:
        raise _error("integrity") from None
    if not isinstance(attributes, dict):
        raise _error("integrity")
    return attributes


def mega_chunk_sizes(size: int) -> list[int]:
    """MEGA MAC chunk boundaries: 128 KiB ramping by 128 KiB to 1 MiB."""
    chunks: list[int] = []
    remaining = size
    step = 1
    while remaining > 0:
        chunk = min(remaining, min(step, 8) * 0x20000)
        chunks.append(chunk)
        remaining -= chunk
        step += 1
    return chunks


class MegaDecryptor:
    """Streaming AES-CTR decryption with chained CBC-MAC verification."""

    def __init__(self, key: bytes, size: int):
        self._aes_key, nonce, self._meta_mac = mega_file_key_parts(key)
        self._nonce_words = _words(nonce)
        self._nonce = nonce
        self._size = size
        self._reset_state(0)

    def _reset_state(self, offset: int) -> None:
        # AES-CTR counter is the nonce plus a 64-bit big-endian block
        # counter. Resuming mid-block consumes the keystream prefix of
        # that block by decrypting zero bytes and discarding the result.
        counter = self._nonce + struct.pack(">Q", offset // 16)
        cipher = Cipher(algorithms.AES(self._aes_key), modes.CTR(counter))
        self._decryptor = cipher.decryptor()
        if offset % 16:
            self._decryptor.update(b"\0" * (offset % 16))
        self._chunks = mega_chunk_sizes(self._size)
        self._chunk_index = 0
        self._chunk_remaining = self._chunks[0] if self._chunks else 0
        self._chunk_written = 0
        self._mac_cipher = self._new_mac_cipher()
        self._mac_tail = b""
        self._file_mac = (0, 0, 0, 0)
        self._received = 0

    def reset(self) -> None:
        """Restart decryption/MAC from byte zero (server ignored Range)."""
        self._reset_state(0)

    def prepare_resume(self, path: Path, offset: int) -> None:
        """Rebuild CTR/MAC state from the plaintext partial already on disk.

        Runs in a worker thread (called via ``asyncio.to_thread``) and reads
        the partial in bounded chunks, never whole into memory.
        """
        if offset < 0 or offset > self._size:
            raise _error("integrity")
        self._reset_state(offset)
        remaining = offset
        with open(path, "rb") as handle:
            while remaining:
                piece = handle.read(min(1024 * 1024, remaining))
                if not piece:
                    raise _error("integrity")
                remaining -= len(piece)
                self._feed_mac(piece)
            if handle.read(1):
                raise _error("integrity")
        self._received = offset

    def _new_mac_cipher(self):
        # Chunk MAC is AES-CBC over the padded plaintext with the nonce
        # repeated as IV; the last block feeds the chained file MAC.
        cipher = Cipher(
            algorithms.AES(self._aes_key), modes.CBC(self._nonce + self._nonce)
        )
        return cipher.encryptor()

    def _finish_chunk(self) -> None:
        padding = (-self._chunk_written) % 16
        tail = self._mac_cipher.update(b"\0" * padding) + self._mac_cipher.finalize()
        chunk_mac = _words((self._mac_tail + tail)[-16:])
        mixed = tuple(a ^ b for a, b in zip(self._file_mac, chunk_mac, strict=True))
        self._file_mac = _words(_aes_ecb(self._aes_key, _unwords(mixed), decrypt=False))
        self._mac_cipher = self._new_mac_cipher()
        self._mac_tail = b""
        self._chunk_written = 0

    def _feed_mac(self, plain: bytes) -> None:
        view = memoryview(plain)
        offset = 0
        while offset < len(view):
            take = min(self._chunk_remaining, len(view) - offset)
            if take <= 0:
                raise _error("integrity")
            piece = bytes(view[offset : offset + take])
            offset += take
            self._chunk_remaining -= take
            self._chunk_written += take
            self._mac_tail = (self._mac_tail + self._mac_cipher.update(piece))[-16:]
            if self._chunk_remaining == 0:
                self._finish_chunk()
                self._chunk_index += 1
                if self._chunk_index < len(self._chunks):
                    self._chunk_remaining = self._chunks[self._chunk_index]

    def update(self, chunk: bytes) -> bytes:
        plain = self._decryptor.update(chunk)
        self._received += len(plain)
        self._feed_mac(plain)
        return plain

    def finalize(self) -> None:
        if self._received != self._size:
            raise _error("integrity")
        if self._size == 0:
            return
        mac = (
            self._file_mac[0] ^ self._file_mac[1],
            self._file_mac[2] ^ self._file_mac[3],
        )
        if mac != self._meta_mac:
            raise _error("integrity")


class _HashVerifier:
    def __init__(self, sha256: str | None):
        self._expected = sha256.lower() if sha256 else None
        self._hash = hashlib.sha256()

    def reset(self) -> None:
        """Restart hashing from byte zero (server ignored Range)."""
        self._hash = hashlib.sha256()

    def prepare_resume(self, path: Path, offset: int) -> None:
        """Rebuild the hash from the partial already on disk, in chunks."""
        self.reset()
        remaining = offset
        with open(path, "rb") as handle:
            while remaining:
                piece = handle.read(min(1024 * 1024, remaining))
                if not piece:
                    raise _error("integrity")
                remaining -= len(piece)
                self._hash.update(piece)
            if handle.read(1):
                raise _error("integrity")

    def update(self, chunk: bytes) -> bytes:
        self._hash.update(chunk)
        return chunk

    def finalize(self) -> None:
        if self._expected and self._hash.hexdigest() != self._expected:
            raise _error("integrity")


def _partial_size(partial_path: Path) -> int | None:
    if partial_path.is_symlink() or not partial_path.is_file():
        return None
    return partial_path.stat().st_size


def _safe_component(name: Any, fallback: str) -> str:
    cleaned = safe_name(str(name or "")).strip()
    return cleaned or fallback


def _content_type(name: str, declared: Any = None) -> str | None:
    if isinstance(declared, str) and "/" in declared:
        return declared.split(";", 1)[0].strip().lower() or None
    return mimetypes.guess_type(name)[0]


def _item_error(name: str, error: FileHostError) -> dict[str, str]:
    return {"name": name, "code": error.code, "detail": str(error)}


def _solve_hashcash(challenge: str) -> str:
    """Solve MEGA's X-Hashcash challenge with strict work caps.

    The server must not be able to turn this into a CPU denial of service:
    easiness and attempts are capped, and callers run this in a thread.
    """
    parts = challenge.split(":")
    if len(parts) != 4 or parts[0] != "1":
        raise _error("unavailable", retryable=True)
    try:
        easiness = int(parts[1])
        token = _b64url_decode(parts[3])
    except ValueError, binascii.Error:
        raise _error("unavailable", retryable=True) from None
    if not 0 <= easiness <= 255 or not token or len(token) > 128:
        raise _error("unavailable", retryable=True)
    threshold = (((easiness & 63) << 1) + 1) << (((easiness >> 6) * 7) + 3)
    buffer = bytearray(4) + token * 262144
    for nonce in range(1 << 24):
        buffer[0:4] = struct.pack("<I", nonce)
        digest = hashlib.sha256(buffer).digest()
        if struct.unpack(">I", digest[:4])[0] <= threshold:
            return f"1:{parts[3]}:{_b64url_encode(struct.pack('<I', nonce))}"
    raise _error("unavailable", retryable=True)


class FileHostClient:
    """Resolve manifests and download files for MediaFire and MEGA links."""

    def __init__(self, remote: RemoteClient):
        self.remote = remote
        self._request_id = 0

    # -- shared ---------------------------------------------------------
    async def manifest(
        self,
        parsed: ParsedLink,
        *,
        password: str | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> HostManifest:
        parsed = unlock_password_link(parsed, password)
        if parsed.source == "mediafire":
            return await self._mediafire_manifest(parsed, cancel_event)
        return await self._mega_manifest(parsed, cancel_event)

    async def download_file(
        self,
        manifest_source: str,
        item: HostFile,
        output_dir: Path,
        *,
        max_bytes: int,
        cancel_event: asyncio.Event | None = None,
        progress: ProgressCallback | None = None,
        partial_path: Path | None = None,
    ) -> DownloadResult:
        # A complete partial is verified and published without resolving a
        # fresh signed link, so provider quota cannot block finished bytes.
        complete_partial = (
            partial_path is not None
            and item.size <= max_bytes
            and await asyncio.to_thread(_partial_size, partial_path) == item.size
        )
        if complete_partial and partial_path is not None:
            transform = (
                _HashVerifier(item.sha256)
                if manifest_source == "mediafire"
                else MegaDecryptor(item.key or b"", item.size)
            )
            return await self.remote.publish_complete_partial(
                partial_path,
                output_dir,
                filename=item.name,
                size=item.size,
                transform=transform,
                progress=progress,
            )
        # A fresh signed link is resolved on every call; only the partial
        # plaintext on disk carries over between attempts.
        if manifest_source == "mediafire":
            return await self._mediafire_download(
                item, output_dir, max_bytes, cancel_event, progress, partial_path
            )
        return await self._mega_download(
            item, output_dir, max_bytes, cancel_event, progress, partial_path
        )

    async def _fetch(
        self,
        url: str,
        *,
        method: str = "GET",
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        cancel_event: asyncio.Event | None = None,
        allowed_url=None,
    ) -> tuple[int, bytes]:
        status, _headers, payload = await self._fetch_with_headers(
            url,
            method=method,
            body=body,
            headers=headers,
            cancel_event=cancel_event,
            allowed_url=allowed_url,
        )
        return status, payload

    async def _fetch_with_headers(
        self,
        url: str,
        *,
        method: str = "GET",
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        cancel_event: asyncio.Event | None = None,
        allowed_url=None,
    ):
        merged = {"User-Agent": _USER_AGENT, **(headers or {})}
        try:
            status, response_headers, payload, _final = await self.remote.fetch_limited(
                url,
                method=method,
                body=body,
                headers=merged,
                max_bytes=_METADATA_LIMIT,
                cancel_event=cancel_event,
                allowed_url=allowed_url,
            )
        except FileHostError:
            raise
        except asyncio.CancelledError:
            raise
        except Exception as error:
            raise self._map_remote_error(error) from None
        return status, response_headers, payload

    @staticmethod
    def _map_remote_error(error: Exception) -> FileHostError:
        if isinstance(error, RemoteHTTPError):
            if error.status in {509, 429}:
                return _error(
                    "quota", retry_after=_parse_retry_after(error.retry_after)
                )
            if error.status in {404, 410}:
                return _error("not_found")
            if error.status in {401, 403}:
                return _error("private")
        if source_retryable(error):
            return _error("unavailable", retryable=True)
        return _error("provider")

    @staticmethod
    def _check_status(status: int, headers=None) -> None:
        if status == 200:
            return
        if status in {509, 429}:
            raise _error("quota", retry_after=_retry_after_from_headers(headers))
        if status in {404, 410}:
            raise _error("not_found")
        if status in {401, 403}:
            raise _error("private")
        if status >= 500 or status == 408:
            raise _error("unavailable", retryable=True)
        raise _error("provider")

    # -- MediaFire --------------------------------------------------------
    @staticmethod
    def _mediafire_allowed(url: str) -> bool:
        parsed = urlsplit(url)
        return (
            parsed.scheme == "https"
            and (parsed.hostname or "") in _MEDIAFIRE_HOSTS
            and parsed.username is None
            and parsed.port is None
        )

    @staticmethod
    def _mediafire_cdn_allowed(url: str) -> bool:
        parsed = urlsplit(url)
        return (
            parsed.scheme == "https"
            and bool(_MEDIAFIRE_CDN.fullmatch(parsed.hostname or ""))
            and parsed.username is None
            and parsed.port is None
        )

    async def _mediafire_api(
        self, path: str, params: dict[str, str], cancel_event
    ) -> dict[str, Any]:
        query = "&".join(
            f"{quote(key)}={quote(value)}" for key, value in params.items()
        )
        url = f"https://www.{_MF}.com/api/1.5/{path}?{query}&response_format=json"
        status, headers, payload = await self._fetch_with_headers(
            url,
            cancel_event=cancel_event,
            allowed_url=self._mediafire_allowed,
        )
        self._check_status(status, headers)
        try:
            data = json.loads(payload)
        except ValueError:
            raise _error("provider") from None
        response = data.get("response") if isinstance(data, dict) else None
        if not isinstance(response, dict):
            raise _error("provider")
        if response.get("result") != "Success":
            code = str(response.get("error") or "")
            if code in {"110", "112"}:
                raise _error("not_found")
            if code == "114":
                raise _error("private")
            raise _error("provider")
        return response

    @staticmethod
    def _mediafire_size(value: Any) -> int:
        try:
            size = int(str(value))
        except TypeError, ValueError:
            raise _error("provider") from None
        if size < 0:
            raise _error("provider")
        return size

    def _mediafire_file(self, info: dict[str, Any], folders=()) -> HostFile:
        name = _safe_component(info.get("filename"), "download.bin")
        hash_value = info.get("hash")
        return HostFile(
            name=name,
            size=self._mediafire_size(info.get("size")),
            folders=folders,
            locator=str(info.get("quickkey") or ""),
            sha256=(
                hash_value.lower()
                if isinstance(hash_value, str)
                and re.fullmatch(r"[0-9a-fA-F]{64}", hash_value)
                else None
            ),
            content_type=_content_type(name, info.get("mimetype")),
        )

    @staticmethod
    def _mediafire_check_public(info: dict[str, Any]) -> None:
        if str(info.get("password_protected") or "").lower() == "yes":
            raise _error("password_protected")
        privacy = str(info.get("privacy") or "public").lower()
        if privacy != "public":
            raise _error("private")

    async def _mediafire_manifest(self, parsed, cancel_event) -> HostManifest:
        if parsed.kind == "file":
            return await self._mediafire_file_manifest(parsed.handle, cancel_event)
        if parsed.kind == "folder":
            return await self._mediafire_folder_manifest(parsed.handle, cancel_event)
        # Legacy link: try file first, then folder.
        try:
            return await self._mediafire_file_manifest(parsed.handle, cancel_event)
        except FileHostError as error:
            if error.code != "not_found":
                raise
            return await self._mediafire_folder_manifest(parsed.handle, cancel_event)

    async def _mediafire_file_manifest(self, quickkey, cancel_event):
        response = await self._mediafire_api(
            "file/get_info.php", {"quick_key": quickkey}, cancel_event
        )
        info = response.get("file_info")
        if not isinstance(info, dict):
            raise _error("provider")
        info = {**info, "quickkey": info.get("quickkey") or quickkey}
        self._mediafire_check_public(info)
        item = self._mediafire_file(info)
        if not item.locator:
            raise _error("provider")
        return HostManifest("mediafire", "file", item.name, files=[item])

    async def _mediafire_folder_content(
        self, folder_key: str, content_type: str, cancel_event
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        chunk = 1
        while True:
            response = await self._mediafire_api(
                "folder/get_content.php",
                {
                    "folder_key": folder_key,
                    "content_type": content_type,
                    "chunk": str(chunk),
                    "chunk_size": "100",
                },
                cancel_event,
            )
            content = response.get("folder_content")
            if not isinstance(content, dict):
                raise _error("provider")
            rows = content.get(content_type)
            if isinstance(rows, list):
                items.extend(row for row in rows if isinstance(row, dict))
            if len(items) > MAX_MEDIAFIRE_ITEMS:
                raise _error("too_many_items")
            if str(content.get("more_chunks") or "").lower() != "yes":
                return items
            chunk += 1
            if chunk > MAX_MEDIAFIRE_ITEMS // 100 + 2:
                raise _error("too_many_items")

    async def _mediafire_folder_manifest(self, folder_key, cancel_event):
        response = await self._mediafire_api(
            "folder/get_info.php",
            {"folder_key": folder_key, "details": "yes"},
            cancel_event,
        )
        info = response.get("folder_info")
        if not isinstance(info, dict):
            raise _error("provider")
        self._mediafire_check_public(info)
        root_name = _safe_component(info.get("name"), "MediaFire folder")
        manifest = HostManifest("mediafire", "folder", root_name)
        seen_folders: set[str] = set()
        seen_files: set[str] = set()

        async def walk(key: str, folders: tuple[str, ...], depth: int) -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError
            if depth > MAX_MEDIAFIRE_DEPTH:
                manifest.errors.append(
                    _item_error(
                        folders[-1] if folders else root_name, _error("too_deep")
                    )
                )
                return
            if key in seen_folders:
                return
            seen_folders.add(key)
            if folders:
                manifest.folders.append(folders)
            files = await self._mediafire_folder_content(key, "files", cancel_event)
            for row in files:
                if len(manifest.files) + len(manifest.errors) > MAX_MEDIAFIRE_ITEMS:
                    raise _error("too_many_items")
                quickkey = str(row.get("quickkey") or "")
                name = _safe_component(row.get("filename"), "download.bin")
                if not quickkey or quickkey in seen_files:
                    continue
                seen_files.add(quickkey)
                try:
                    self._mediafire_check_public(row)
                    manifest.files.append(self._mediafire_file(row, folders))
                except FileHostError as error:
                    manifest.errors.append(_item_error(name, error))
            subfolders = await self._mediafire_folder_content(
                key, "folders", cancel_event
            )
            for row in subfolders:
                sub_key = str(row.get("folderkey") or "")
                if not sub_key or sub_key in seen_folders:
                    continue
                name = _safe_component(row.get("name"), "folder")
                try:
                    self._mediafire_check_public(row)
                except FileHostError as error:
                    manifest.errors.append(_item_error(name, error))
                    continue
                await walk(sub_key, (*folders, name), depth + 1)

        await walk(folder_key, (root_name,), 0)
        return manifest

    async def _mediafire_direct_url(self, quickkey: str, cancel_event) -> str:
        url = f"https://www.{_MF}.com/file/{quote(quickkey)}/file"
        status, headers, payload = await self._fetch_with_headers(
            url,
            cancel_event=cancel_event,
            allowed_url=self._mediafire_allowed,
        )
        self._check_status(status, headers)
        page = payload.decode("utf-8", "replace")
        if 'name="downloadp"' in page or "name='downloadp'" in page:
            raise _error("password_protected")
        if "Invalid or Deleted File" in page:
            raise _error("not_found")
        match = (
            re.search(
                r'<a[^>]+id=["\']downloadButton["\'][^>]*href=["\']([^"\']+)["\']',
                page,
                re.IGNORECASE,
            )
            or re.search(
                r'<a[^>]+href=["\']([^"\']+)["\'][^>]*id=["\']downloadButton["\']',
                page,
                re.IGNORECASE,
            )
            or re.search(
                r'<a[^>]+class=["\'][^"\']*\bpopsok\b[^"\']*["\']'
                r'[^>]*href=["\']([^"\']+)["\']',
                page,
                re.IGNORECASE,
            )
        )
        if not match:
            raise _error("unavailable", retryable=True)
        direct = html.unescape(match.group(1)).strip()
        if not self._mediafire_cdn_allowed(direct):
            raise _error("provider")
        return direct

    async def _mediafire_download(
        self, item, output_dir, max_bytes, cancel_event, progress, partial_path=None
    ) -> DownloadResult:
        last_error: Exception | None = None
        for attempt in range(2):
            direct = await self._mediafire_direct_url(item.locator, cancel_event)
            try:
                return await self.remote.stream_to_file(
                    direct,
                    output_dir,
                    filename=item.name,
                    expected_size=item.size,
                    max_bytes=max_bytes,
                    headers={"User-Agent": _USER_AGENT},
                    cancel_event=cancel_event,
                    progress=progress,
                    allowed_url=self._mediafire_cdn_allowed,
                    transform=_HashVerifier(item.sha256),
                    partial_path=partial_path,
                )
            except RemoteHTTPError as error:
                # Signed CDN links expire; re-resolve once, never persist them.
                if error.status in {403, 410} and attempt == 0:
                    last_error = error
                    continue
                raise self._map_remote_error(error) from None
            except FileHostError:
                raise
            except asyncio.CancelledError:
                raise
            except Exception as error:
                raise self._map_remote_error(error) from None
        raise self._map_remote_error(last_error)  # pragma: no cover

    # -- MEGA -------------------------------------------------------------
    @staticmethod
    def _mega_api_allowed(url: str) -> bool:
        parsed = urlsplit(url)
        return (
            parsed.scheme == "https"
            and parsed.hostname == _MEGA_API_HOST
            and parsed.username is None
            and parsed.port is None
        )

    @staticmethod
    def _mega_download_allowed(url: str) -> bool:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        return (
            parsed.scheme == "https"
            and (
                host == f"{_MG}.co.nz"
                or host.endswith(f".{_MG}.co.nz")
                or host == f"{_MG}.nz"
                or host.endswith(f".{_MG}.nz")
            )
            and parsed.username is None
            and parsed.port is None
        )

    async def _mega_api(
        self,
        command: dict[str, Any],
        *,
        folder_handle: str | None = None,
        cancel_event=None,
    ) -> Any:
        self._request_id += 1
        url = f"{_MEGA_API_URL}?id={self._request_id}"
        if folder_handle:
            url += f"&n={quote(folder_handle)}"
        body = json.dumps([command]).encode()
        headers = {"Content-Type": "application/json"}
        status, response_headers, payload = await self._fetch_with_headers(
            url,
            method="POST",
            body=body,
            headers=headers,
            cancel_event=cancel_event,
            allowed_url=self._mega_api_allowed,
        )
        challenge = None
        for name, value in response_headers.items():
            if str(name).lower() == "x-hashcash":
                challenge = str(value)
                break
        if challenge:
            solution = await asyncio.to_thread(_solve_hashcash, challenge)
            status, response_headers, payload = await self._fetch_with_headers(
                url,
                method="POST",
                body=body,
                headers={**headers, "X-Hashcash": solution},
                cancel_event=cancel_event,
                allowed_url=self._mega_api_allowed,
            )
        self._check_status(status, response_headers)
        try:
            data = json.loads(payload)
        except ValueError:
            raise _error("provider") from None
        result = data[0] if isinstance(data, list) and data else data
        if isinstance(result, int):
            raise self._mega_error(result)
        return result

    @staticmethod
    def _mega_error(code: int) -> FileHostError:
        if code in {-9, -16, -8}:
            return _error("not_found")
        if code in {-17, -4, -6, -401}:
            return _error("quota")
        if code in {-11, -14, -29}:
            return _error("private")
        if code in {-3, -18, -19}:
            return _error("unavailable", retryable=True)
        return _error("provider")

    async def _mega_file_info(self, parsed: ParsedLink, cancel_event):
        try:
            result = await self._mega_api(
                {"a": "g", "p": parsed.handle}, cancel_event=cancel_event
            )
        except FileHostError as error:
            if error.code != "provider":
                raise
            result = None
        if not isinstance(result, dict) or "at" not in result or "s" not in result:
            result = await self._mega_api(
                {"a": "g", "g": 1, "ssl": 2, "p": parsed.handle},
                cancel_event=cancel_event,
            )
        if not isinstance(result, dict) or "at" not in result:
            raise _error("provider")
        return result

    async def _mega_manifest(self, parsed, cancel_event) -> HostManifest:
        if parsed.kind == "file":
            info = await self._mega_file_info(parsed, cancel_event)
            aes_key, _nonce, _mac = mega_file_key_parts(parsed.key or b"")
            try:
                attributes = mega_decrypt_attributes(
                    _b64url_decode(str(info["at"])), aes_key
                )
            except binascii.Error, ValueError:
                raise _error("provider") from None
            name = _safe_component(attributes.get("n"), "download.bin")
            size = info.get("s")
            if type(size) is not int or size < 0:
                raise _error("provider")
            item = HostFile(
                name=name,
                size=size,
                locator=parsed.handle,
                key=parsed.key,
                content_type=_content_type(name),
            )
            return HostManifest("mega", "file", name, files=[item])
        return await self._mega_folder_manifest(parsed, cancel_event)

    async def _mega_folder_manifest(self, parsed, cancel_event) -> HostManifest:
        share_key = parsed.key or b""
        result = await self._mega_api(
            {"a": "f", "c": 1, "r": 1, "ca": 1},
            folder_handle=parsed.handle,
            cancel_event=cancel_event,
        )
        nodes = result.get("f") if isinstance(result, dict) else None
        if not isinstance(nodes, list) or not nodes:
            raise _error("not_found")
        if len(nodes) > MAX_MEGA_ITEMS:
            raise _error("too_many_items")
        by_handle: dict[str, dict[str, Any]] = {}
        children: dict[str, list[dict[str, Any]]] = {}
        root: dict[str, Any] | None = None
        for node in nodes:
            if not isinstance(node, dict) or not isinstance(node.get("h"), str):
                continue
            by_handle[node["h"]] = node
            parent = node.get("p")
            if isinstance(parent, str) and parent:
                children.setdefault(parent, []).append(node)
            if node["h"] == parsed.handle:
                root = node
        if root is None:
            root = next(
                (
                    node
                    for node in by_handle.values()
                    if node.get("t") == 1 and not node.get("p")
                ),
                None,
            )
        if root is None:
            raise _error("provider")
        start = root
        if parsed.sub_handle:
            start = by_handle.get(parsed.sub_handle)
            if start is None:
                raise _error("not_found")
        manifest = HostManifest("mega", "folder", "MEGA folder")

        def node_key(node: dict[str, Any], expected: int) -> bytes:
            raw = str(node.get("k") or "")
            candidates = [part.split(":", 1)[-1] for part in raw.split("/")]
            for candidate in candidates:
                try:
                    encrypted = _b64url_decode(candidate)
                except binascii.Error, ValueError:
                    continue
                if len(encrypted) == expected:
                    if node["h"] == root["h"] and expected == 16:
                        return share_key
                    return _aes_ecb(share_key, encrypted, decrypt=True)
            if node["h"] == root["h"] and expected == 16:
                return share_key
            raise _error("integrity")

        def node_name(node: dict[str, Any], key: bytes) -> str:
            aes_key = mega_file_key_parts(key)[0] if len(key) == 32 else key
            attributes = mega_decrypt_attributes(
                _b64url_decode(str(node.get("a") or "")), aes_key
            )
            return _safe_component(attributes.get("n"), "download.bin")

        def walk_file(node, folders) -> None:
            name = "download.bin"
            try:
                key = node_key(node, 32)
                name = node_name(node, key)
                size = node.get("s")
                if type(size) is not int or size < 0:
                    raise _error("provider")
                manifest.files.append(
                    HostFile(
                        name=name,
                        size=size,
                        folders=folders,
                        locator=str(node["h"]),
                        key=key,
                        folder_handle=parsed.handle,
                        content_type=_content_type(name),
                    )
                )
            except FileHostError as error:
                manifest.errors.append(_item_error(name, error))
            except binascii.Error, ValueError:
                manifest.errors.append(_item_error(name, _error("integrity")))

        def walk(node, folders, depth: int, seen: set[str]) -> None:
            if depth > MAX_MEGA_DEPTH:
                manifest.errors.append(
                    _item_error(folders[-1] if folders else "MEGA", _error("too_deep"))
                )
                return
            handle = str(node["h"])
            if handle in seen:
                return
            seen = seen | {handle}
            if node.get("t") == 0:
                walk_file(node, folders)
                return
            try:
                key = node_key(node, 16)
                name = node_name(node, key)
            except FileHostError, binascii.Error, ValueError:
                manifest.errors.append(_item_error("folder", _error("integrity")))
                return
            path = (*folders, name)
            manifest.folders.append(path)
            for child in children.get(handle, []):
                if len(manifest.files) + len(manifest.errors) > MAX_MEGA_ITEMS:
                    raise _error("too_many_items")
                walk(child, path, depth + 1, seen)

        if start.get("t") == 0:
            try:
                key = node_key(start, 32)
                name = node_name(start, key)
            except FileHostError, binascii.Error, ValueError:
                raise _error("integrity") from None
            manifest.kind = "file"
            manifest.name = name
            walk_file(start, ())
            return manifest
        walk(start, (), 0, set())
        if manifest.folders:
            manifest.name = manifest.folders[0][-1]
        return manifest

    async def _mega_download(
        self, item, output_dir, max_bytes, cancel_event, progress, partial_path=None
    ) -> DownloadResult:
        if item.folder_handle:
            result = await self._mega_api(
                {"a": "g", "g": 1, "ssl": 2, "n": item.locator},
                folder_handle=item.folder_handle,
                cancel_event=cancel_event,
            )
        else:
            result = await self._mega_api(
                {"a": "g", "g": 1, "ssl": 2, "p": item.locator},
                cancel_event=cancel_event,
            )
        download_url = result.get("g") if isinstance(result, dict) else None
        if not isinstance(download_url, str) or not self._mega_download_allowed(
            download_url
        ):
            raise _error("provider")
        try:
            return await self.remote.stream_to_file(
                download_url,
                output_dir,
                filename=item.name,
                expected_size=item.size,
                max_bytes=max_bytes,
                headers={"User-Agent": _USER_AGENT},
                cancel_event=cancel_event,
                progress=progress,
                allowed_url=self._mega_download_allowed,
                transform=MegaDecryptor(item.key or b"", item.size),
                partial_path=partial_path,
            )
        except FileHostError:
            raise
        except asyncio.CancelledError:
            raise
        except Exception as error:
            raise self._map_remote_error(error) from None
