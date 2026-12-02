from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import socket
import struct
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp.abc import AbstractResolver
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from tgdrive.storage.store import DriveStore
from tgdrive.transfers.file_hosts import (
    FileHostClient,
    FileHostError,
    HostFile,
    HostManifest,
    MegaDecryptor,
    mega_chunk_sizes,
    parse_link,
    unlock_password_link,
)
from tgdrive.transfers.manager import TransferManager
from tgdrive.transfers.remote import RemoteClient
from tgdrive.transfers.tasks import TransferRegistry, TransferStatus

MF = "media" + "fire.com"
MG = "me" + "ga.nz"
MF_WWW = f"https://www.{MF}"
MG_WWW = f"https://{MG}"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


class FakeResolver(AbstractResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        return [
            {
                "hostname": host,
                "host": "93.184.216.34",
                "port": port,
                "family": socket.AF_INET,
                "proto": 0,
                "flags": 0,
            }
        ]

    async def close(self):
        pass


class FakeContent:
    def __init__(self, chunks):
        self.chunks = deque(chunks)

    async def read(self, limit):
        await asyncio.sleep(0)
        if not self.chunks:
            return b""
        chunk = self.chunks.popleft()
        if isinstance(chunk, BaseException):
            raise chunk
        if len(chunk) > limit:
            self.chunks.appendleft(chunk[limit:])
            return chunk[:limit]
        return chunk


class FakeResponse:
    def __init__(self, status=200, *, headers=None, body=b"", chunks=None):
        self.status = status
        self.headers = headers or {}
        if body and "Content-Length" not in self.headers:
            self.headers["Content-Length"] = str(len(body))
        self.content = FakeContent(
            chunks if chunks is not None else [body] if body else []
        )
        self.released = False

    def release(self):
        self.released = True


class FakeSession:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    async def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.handler(method, url, kwargs)

    async def close(self):
        pass


def make_client(handler) -> tuple[FileHostClient, FakeSession]:
    session = FakeSession(handler)
    remote = RemoteClient(session=session, resolver=FakeResolver())
    return FileHostClient(remote), session


def json_response(payload, status=200):
    return FakeResponse(status, body=json.dumps(payload).encode())


# -- parsing ---------------------------------------------------------------


@pytest.mark.parametrize(
    "url,kind",
    [
        (f"{MF_WWW}/file/abcdefghijklmno/name.zip/file", "file"),
        (f"{MF_WWW}/download/abcdefghijklmno/name.zip", "file"),
        (f"{MF_WWW}/view/abcdefghijklmno/name.zip", "file"),
        (f"{MF_WWW}/folder/abcdefghijklm/folder-name", "folder"),
        (f"{MF_WWW}/?abcdefghijklmno", "unknown"),
    ],
)
def test_parse_mediafire_formats(url, kind):
    parsed = parse_link(url)
    assert parsed is not None
    assert (parsed.source, parsed.kind) == ("mediafire", kind)


def test_parse_mega_formats():
    file_key = b64url(bytes(range(32)))
    folder_key = b64url(bytes(range(16)))
    parsed = parse_link(f"{MG_WWW}/file/AbCd1234#{file_key}")
    assert parsed is not None and parsed.kind == "file" and len(parsed.key) == 32
    parsed = parse_link(f"{MG_WWW}/folder/AbCd1234#{folder_key}/file/XyZ98765")
    assert parsed is not None and parsed.sub_handle == "XyZ98765"
    parsed = parse_link(f"{MG_WWW}/#!AbCd1234!{file_key}")
    assert parsed is not None and parsed.kind == "file"
    parsed = parse_link(f"{MG_WWW}/#F!AbCd1234!{folder_key}")
    assert parsed is not None and parsed.kind == "folder"
    assert parse_link("https://example.org/file.bin") is None


@pytest.mark.parametrize(
    "url,code",
    [
        (f"https://{MF}.evil.example/file/abcdefghijklmno/x", None),
        (f"https://www.{MF}@evil.example/file/abcdefghijklmno/x", None),
        (f"http://www.{MF}/file/abcdefghijklmno/x", "invalid_link"),
        (f"{MG_WWW}/file/AbCd1234", "missing_key"),
        (f"{MG_WWW}/file/AbCd1234#short", "invalid_link"),
        (f"https://download123.{MF}/token/abcdefghijklmno/x.zip", "unsupported"),
    ],
)
def test_parse_rejects_lookalikes_and_keyless(url, code):
    if code is None:
        assert parse_link(url) is None
    else:
        with pytest.raises(FileHostError) as raised:
            parse_link(url)
        assert raised.value.code == code


# -- MediaFire -------------------------------------------------------------


def mediafire_handler(content=b"hello mediafire", *, direct_statuses=None):
    statuses = deque(direct_statuses or [])
    digest = hashlib.sha256(content).hexdigest()

    def handler(method, url, kwargs):
        if "file/get_info.php" in url:
            return json_response(
                {
                    "response": {
                        "result": "Success",
                        "file_info": {
                            "quickkey": "abcdefghijklmno",
                            "filename": "hello.txt",
                            "size": str(len(content)),
                            "privacy": "public",
                            "password_protected": "no",
                            "hash": digest,
                            "mimetype": "text/plain",
                        },
                    }
                }
            )
        if url.endswith("/file"):
            page = (
                f'<a id="downloadButton" href="https://download123.{MF}'
                f'/signedtoken/abcdefghijklmno/hello.txt">Download</a>'
            )
            return FakeResponse(body=page.encode())
        if f"download123.{MF}" in url:
            status = statuses.popleft() if statuses else 200
            if status != 200:
                return FakeResponse(status, body=b"expired")
            return FakeResponse(
                headers={"Content-Length": str(len(content))},
                chunks=[content[:5], content[5:]],
            )
        raise AssertionError(url)

    return handler


@pytest.mark.asyncio
async def test_mediafire_file_manifest_and_download(tmp_path):
    client, session = make_client(mediafire_handler())
    parsed = parse_link(f"{MF_WWW}/file/abcdefghijklmno/hello.txt/file")
    manifest = await client.manifest(parsed)
    assert manifest.name == "hello.txt"
    assert manifest.total_size == 15
    assert manifest.content_type == "text/plain"
    result = await client.download_file(
        "mediafire", manifest.files[0], tmp_path, max_bytes=1024
    )
    assert result.path.read_bytes() == b"hello mediafire"
    # The user's URL is never fetched; only canonical provider URLs are.
    assert all("hello.txt/file" not in url for _m, url, _k in session.calls)
    assert all(
        "Authorization" not in kwargs.get("headers", {})
        and "Cookie" not in kwargs.get("headers", {})
        for _m, _u, kwargs in session.calls
    )
    # Providers gzip metadata when allowed; the bounded fetch requires
    # identity encoding, so it must ask for it explicitly.
    assert all(
        kwargs.get("headers", {}).get("Accept-Encoding") == "identity"
        for _m, url, kwargs in session.calls
        if "get_info.php" in url or url.endswith("/file")
    )


@pytest.mark.asyncio
async def test_mediafire_direct_link_reresolved_once(tmp_path):
    client, session = make_client(mediafire_handler(direct_statuses=[403]))
    item = HostFile(
        name="hello.txt",
        size=15,
        locator="abcdefghijklmno",
        sha256=hashlib.sha256(b"hello mediafire").hexdigest(),
    )
    result = await client.download_file("mediafire", item, tmp_path, max_bytes=1024)
    assert result.size == 15
    pages = [url for _m, url, _k in session.calls if url.endswith("/file")]
    assert len(pages) == 2


@pytest.mark.parametrize(
    "info,code",
    [
        ({"result": "Error", "error": "110"}, "not_found"),
        ({"result": "Error", "error": "114"}, "private"),
    ],
)
@pytest.mark.asyncio
async def test_mediafire_api_errors(info, code):
    client, _session = make_client(lambda m, u, k: json_response({"response": info}))
    with pytest.raises(FileHostError) as raised:
        await client.manifest(parse_link(f"{MF_WWW}/file/abcdefghijklmno/x"))
    assert raised.value.code == code


@pytest.mark.asyncio
async def test_mediafire_password_and_private():
    def handler(method, url, kwargs):
        return json_response(
            {
                "response": {
                    "result": "Success",
                    "file_info": {
                        "filename": "x.bin",
                        "size": "3",
                        "privacy": "public",
                        "password_protected": "yes",
                    },
                }
            }
        )

    client, _session = make_client(handler)
    with pytest.raises(FileHostError) as raised:
        await client.manifest(parse_link(f"{MF_WWW}/file/abcdefghijklmno/x"))
    assert raised.value.code == "password_protected"


@pytest.mark.asyncio
async def test_mediafire_folder_pagination_and_skips():
    def handler(method, url, kwargs):
        if "folder/get_info.php" in url:
            return json_response(
                {
                    "response": {
                        "result": "Success",
                        "folder_info": {"name": "Root", "privacy": "public"},
                    }
                }
            )
        if "content_type=files" in url and "folder_key=rootkey12345" in url:
            chunk = "chunk=2" in url
            rows = (
                [
                    {
                        "quickkey": "filekey22222222",
                        "filename": "b.txt",
                        "size": "2",
                        "privacy": "public",
                    }
                ]
                if chunk
                else [
                    {
                        "quickkey": "filekey11111111",
                        "filename": "a.txt",
                        "size": "1",
                        "privacy": "public",
                    },
                    {
                        "quickkey": "filekey33333333",
                        "filename": "secret.txt",
                        "size": "9",
                        "privacy": "private",
                    },
                ]
            )
            return json_response(
                {
                    "response": {
                        "result": "Success",
                        "folder_content": {
                            "files": rows,
                            "more_chunks": "no" if chunk else "yes",
                        },
                    }
                }
            )
        if "content_type=folders" in url and "folder_key=rootkey12345" in url:
            return json_response(
                {
                    "response": {
                        "result": "Success",
                        "folder_content": {
                            "folders": [
                                {
                                    "folderkey": "subkey1234567",
                                    "name": "Sub",
                                    "privacy": "public",
                                }
                            ],
                            "more_chunks": "no",
                        },
                    }
                }
            )
        if "content_type=files" in url:
            return json_response(
                {
                    "response": {
                        "result": "Success",
                        "folder_content": {
                            "files": [
                                {
                                    "quickkey": "filekey44444444",
                                    "filename": "../../evil.txt",
                                    "size": "4",
                                    "privacy": "public",
                                }
                            ],
                            "more_chunks": "no",
                        },
                    }
                }
            )
        return json_response(
            {
                "response": {
                    "result": "Success",
                    "folder_content": {"folders": [], "more_chunks": "no"},
                }
            }
        )

    client, _session = make_client(handler)
    manifest = await client.manifest(parse_link(f"{MF_WWW}/folder/rootkey12345/Root"))
    assert [item.name for item in manifest.files] == ["a.txt", "b.txt", "evil.txt"]
    assert manifest.files[-1].folders == ("Root", "Sub")
    assert manifest.errors[0]["code"] == "private"
    assert manifest.total_size == 7


@pytest.mark.asyncio
async def test_mediafire_redirect_to_private_is_blocked():
    def handler(method, url, kwargs):
        return FakeResponse(302, headers={"Location": "https://127.0.0.1/admin"})

    client, session = make_client(handler)
    with pytest.raises(FileHostError):
        await client.manifest(parse_link(f"{MF_WWW}/file/abcdefghijklmno/x"))
    assert len(session.calls) == 1


# -- MEGA crypto -----------------------------------------------------------


def mega_encrypt_file(plaintext: bytes, aes_key: bytes, nonce: bytes):
    """Build (file_key, ciphertext) the way MEGA does, for test vectors."""
    cipher = Cipher(algorithms.AES(aes_key), modes.CTR(nonce + b"\0" * 8))
    encryptor = cipher.encryptor()
    ciphertext = encryptor.update(plaintext) + encryptor.finalize()

    def words(data):
        return struct.unpack(f">{len(data) // 4}I", data)

    def unwords(values):
        return struct.pack(f">{len(values)}I", *values)

    def ecb(data):
        ctx = Cipher(algorithms.AES(aes_key), modes.ECB()).encryptor()  # noqa: S305 - MEGA protocol
        return ctx.update(data) + ctx.finalize()

    nonce_words = words(nonce)
    file_mac = (0, 0, 0, 0)
    offset = 0
    for chunk_size in mega_chunk_sizes(len(plaintext)):
        chunk = plaintext[offset : offset + chunk_size]
        offset += chunk_size
        chunk_mac = (nonce_words[0], nonce_words[1], nonce_words[0], nonce_words[1])
        for start in range(0, len(chunk), 16):
            block = words(chunk[start : start + 16].ljust(16, b"\0"))
            chunk_mac = words(
                ecb(
                    unwords(tuple(a ^ b for a, b in zip(chunk_mac, block, strict=True)))
                )
            )
        file_mac = words(
            ecb(unwords(tuple(a ^ b for a, b in zip(file_mac, chunk_mac, strict=True))))
        )
    meta_mac = (file_mac[0] ^ file_mac[1], file_mac[2] ^ file_mac[3])
    aes_words = words(aes_key)
    tail = (*nonce_words, *meta_mac)
    key = unwords(tuple(a ^ b for a, b in zip(aes_words, tail, strict=True)) + tail)
    return key, ciphertext


def mega_attributes(name: str, aes_key: bytes) -> str:
    plain = b"MEGA" + json.dumps({"n": name}).encode()
    plain = plain.ljust((len(plain) + 15) // 16 * 16, b"\0")
    ctx = Cipher(algorithms.AES(aes_key), modes.CBC(b"\0" * 16)).encryptor()
    return b64url(ctx.update(plain) + ctx.finalize())


def test_mega_decryptor_vector_and_tamper():
    plaintext = bytes((index * 7) % 256 for index in range(300_000))
    aes_key = bytes(range(16))
    nonce = bytes(range(16, 24))
    key, ciphertext = mega_encrypt_file(plaintext, aes_key, nonce)
    decryptor = MegaDecryptor(key, len(plaintext))
    output = b"".join(
        decryptor.update(ciphertext[start : start + 65537])
        for start in range(0, len(ciphertext), 65537)
    )
    decryptor.finalize()
    assert output == plaintext

    tampered = bytearray(ciphertext)
    tampered[10] ^= 1
    decryptor = MegaDecryptor(key, len(plaintext))
    decryptor.update(bytes(tampered))
    with pytest.raises(FileHostError) as raised:
        decryptor.finalize()
    assert raised.value.code == "integrity"


def mega_file_handler(plaintext=b"mega hello world", *, api_result=None):
    aes_key = bytes(range(16))
    nonce = bytes(range(16, 24))
    key, ciphertext = mega_encrypt_file(plaintext, aes_key, nonce)
    storage = "gfs1.userstorage." + "me" + "ga.co.nz"

    def handler(method, url, kwargs):
        if "/cs?" in url:
            if api_result is not None:
                return json_response(api_result)
            command = json.loads(kwargs["data"])[0]
            result = {
                "s": len(plaintext),
                "at": mega_attributes("hello.txt", aes_key),
            }
            if command.get("g"):
                result["g"] = f"https://{storage}/dl/token"
            return json_response([result])
        return FakeResponse(
            headers={"Content-Length": str(len(ciphertext))},
            chunks=[ciphertext[:4], ciphertext[4:]],
        )

    return handler, key


@pytest.mark.asyncio
async def test_mega_file_manifest_and_download(tmp_path):
    handler, key = mega_file_handler()
    client, session = make_client(handler)
    parsed = parse_link(f"{MG_WWW}/file/AbCd1234#{b64url(key)}")
    manifest = await client.manifest(parsed)
    assert manifest.name == "hello.txt"
    assert manifest.total_size == 16
    result = await client.download_file(
        "mega", manifest.files[0], tmp_path, max_bytes=1024
    )
    assert result.path.read_bytes() == b"mega hello world"
    # The key never leaves the server: no request URL or body contains it.
    for _method, url, kwargs in session.calls:
        assert b64url(key) not in url
        assert b64url(key).encode() not in (kwargs.get("data") or b"")


@pytest.mark.parametrize(
    "api_result,code",
    [([-9], "not_found"), ([-17], "quota"), ([-11], "private")],
)
@pytest.mark.asyncio
async def test_mega_api_errors(api_result, code):
    handler, key = mega_file_handler(api_result=api_result)
    client, _session = make_client(handler)
    with pytest.raises(FileHostError) as raised:
        await client.manifest(parse_link(f"{MG_WWW}/file/AbCd1234#{b64url(key)}"))
    assert raised.value.code == code


def ecb_encrypt(key: bytes, data: bytes) -> str:
    ctx = Cipher(algorithms.AES(key), modes.ECB()).encryptor()  # noqa: S305 - MEGA protocol
    return b64url(ctx.update(data) + ctx.finalize())


@pytest.mark.asyncio
async def test_mega_folder_manifest_structure(tmp_path):
    share_key = bytes(range(16, 32))
    plaintext = b"nested file"
    aes_key = bytes(range(16))
    nonce = bytes(range(16, 24))
    file_key, ciphertext = mega_encrypt_file(plaintext, aes_key, nonce)
    sub_key = bytes(range(32, 48))
    storage = "gfs1.userstorage." + "me" + "ga.co.nz"
    nodes = [
        {
            "h": "Root1234",
            "p": "",
            "t": 1,
            "a": mega_attributes("Root", share_key),
            "k": f"owner:{ecb_encrypt(share_key, share_key)}",
        },
        {
            "h": "Sub12345",
            "p": "Root1234",
            "t": 1,
            "a": mega_attributes("Sub", sub_key),
            "k": f"owner:{ecb_encrypt(share_key, sub_key)}",
        },
        {
            "h": "File1234",
            "p": "Sub12345",
            "t": 0,
            "s": len(plaintext),
            "a": mega_attributes("nested.txt", aes_key),
            "k": f"owner:{ecb_encrypt(share_key, file_key)}",
        },
    ]

    def handler(method, url, kwargs):
        if "/cs?" in url:
            command = json.loads(kwargs["data"])[0]
            if command["a"] == "f":
                assert "n=Root1234" in url
                return json_response([{"f": nodes}])
            assert command == {"a": "g", "g": 1, "ssl": 2, "n": "File1234"}
            assert "n=Root1234" in url
            return json_response([{"g": f"https://{storage}/dl/token"}])
        return FakeResponse(
            headers={"Content-Length": str(len(ciphertext))}, body=ciphertext
        )

    client, _session = make_client(handler)
    parsed = parse_link(f"{MG_WWW}/folder/Root1234#{b64url(share_key)}")
    manifest = await client.manifest(parsed)
    assert manifest.name == "Root"
    assert manifest.folders == [("Root",), ("Root", "Sub")]
    assert manifest.files[0].folders == ("Root", "Sub")
    result = await client.download_file(
        "mega", manifest.files[0], tmp_path, max_bytes=1024
    )
    assert result.path.read_bytes() == plaintext


def test_mega_password_link_unlock():
    handle = bytes(range(6))
    salt = bytes(range(32))
    file_key = bytes(range(32))
    password = "correct horse"
    derived = hashlib.pbkdf2_hmac("sha512", password.encode(), salt, 100_000, dklen=64)
    encrypted = bytes(a ^ b for a, b in zip(file_key, derived[:32], strict=True))
    data = bytes([0, 1]) + handle + salt + encrypted
    tag = hmac.new(derived[32:], data, hashlib.sha256).digest()
    parsed = parse_link(f"{MG_WWW}/#P!{b64url(data + tag)}")
    assert parsed is not None and parsed.needs_password
    with pytest.raises(FileHostError) as raised:
        unlock_password_link(parsed, None)
    assert raised.value.code == "password_required"
    with pytest.raises(FileHostError) as raised:
        unlock_password_link(parsed, "wrong")
    assert raised.value.code == "wrong_password"
    unlocked = unlock_password_link(parsed, password)
    assert unlocked.key == file_key
    assert unlocked.handle == b64url(handle)


# -- manager pipeline --------------------------------------------------------


@pytest.mark.asyncio
async def test_manager_folder_pipeline_hides_secret(tmp_path):
    settings = SimpleNamespace(
        resolved_cache_dir=tmp_path / "cache",
        upload_limit=1024,
        staging_budget_bytes=1024 * 1024,
        min_free_bytes=0,
        max_concurrent_transfers=2,
        demo_mode=False,
        session_key=hashlib.sha256(b"test-session").digest(),
    )
    settings.resolved_cache_dir.mkdir(parents=True)
    store = DriveStore.create(tmp_path / "drive.json")
    registry = TransferRegistry()
    remote = RemoteClient(session=FakeSession(lambda m, u, k: FakeResponse()))
    manager = TransferManager(
        settings=settings, pool=None, store=store, remote=remote, registry=registry
    )
    manifest = HostManifest(
        "mega",
        "folder",
        "Root",
        files=[
            HostFile(name="a.txt", size=3, folders=("Root",), locator="File1234"),
            HostFile(name="b.txt", size=3, folders=("Root", "Sub"), locator="File5678"),
        ],
        folders=[("Root",), ("Root", "Sub")],
    )

    async def fake_manifest(parsed, password=None, cancel_event=None):
        return manifest

    async def fake_download(source, item, output_dir, **kwargs):
        path = Path(output_dir) / item.name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"abc")
        return SimpleNamespace(path=path, filename=item.name, size=3)

    manager.file_hosts.manifest = fake_manifest
    manager.file_hosts.download_file = fake_download
    uploaded = []

    async def fake_enqueue(local_path, destination, file_name, size, **kwargs):
        uploaded.append((destination, file_name, kwargs.get("context_extra")))
        record = await registry.create(
            "uploading",
            total=size,
            context={
                "kind": "upload",
                "name": file_name,
                **(kwargs.get("context_extra") or {}),
            },
        )
        await registry.update(
            record.id, status=TransferStatus.COMPLETED, phase="completed"
        )
        return record

    manager.enqueue_upload = fake_enqueue
    secret_key = b64url(bytes(range(16)))
    url = f"{MG_WWW}/folder/Root1234#{secret_key}"
    record = await manager.start_remote(
        url=url, destination="/", filename="Root", password="hunter2"
    )
    # Durable context and public snapshots never contain the link or password.
    assert secret_key not in json.dumps(record.context)
    assert "hunter2" not in json.dumps(record.context)
    assert url not in json.dumps(record.context)
    await record.task
    assert record.status is TransferStatus.COMPLETED
    snapshot = json.dumps(record.as_dict()) + json.dumps(
        registry.history_snapshot(record)
    )
    assert secret_key not in snapshot and "hunter2" not in snapshot
    assert record.as_dict()["file_host_files"]["completed"] == 2
    assert [name for _dest, name, _extra in uploaded] == ["a.txt", "b.txt"]
    assert all(
        extra == {"file_host_parent_id": record.id} for _dest, _name, extra in uploaded
    )
    assert not (settings.resolved_cache_dir / "file-hosts" / record.id).exists()


def test_mega_password_link_algorithm2_vector():
    payload = (
        "AgEBsJ0R8aEAAQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eH5iLq_niLZYmGwpjYD4"
        "mhN8H8ZO6XMocKYX5RBqD4EyPgEML2ULRHRpk-EzCRoAYLQ3okBK91a2QNysnOZUCUJk"
    )
    parsed = parse_link(f"{MG_WWW}/#P!{payload}")
    assert parsed is not None and parsed.kind == "file"
    unlocked = unlock_password_link(parsed, "correct horse battery staple")
    assert b64url(unlocked.key) == "ECEyQ1RldodBZ6yxGe35QBAgMEBQYHCASW6muhXg908"


def test_mega_hashcash_solver():
    from tgdrive.transfers.file_hosts import _solve_hashcash

    token = b64url(b"test-token")
    solution = _solve_hashcash(f"1:255:20261202:{token}")
    version, returned_token, nonce = solution.split(":")
    assert (version, returned_token) == ("1", token)
    assert len(base64.urlsafe_b64decode(nonce + "==")) == 4


# -- resume / quota ----------------------------------------------------------


def range_offset(kwargs) -> int | None:
    value = kwargs.get("headers", {}).get("Range")
    if value is None:
        return None
    assert value.startswith("bytes=") and value.endswith("-")
    return int(value[len("bytes=") : -1])


def partial_response(body: bytes, offset: int) -> FakeResponse:
    return FakeResponse(
        206,
        headers={
            "Content-Length": str(len(body) - offset),
            "Content-Range": f"bytes {offset}-{len(body) - 1}/{len(body)}",
        },
        chunks=[body[offset:]],
    )


@pytest.mark.asyncio
async def test_mega_quota_before_download_leaves_no_partial(tmp_path):
    handler, key = mega_file_handler(api_result=[-17])
    client, session = make_client(handler)
    item = HostFile(name="hello.txt", size=16, locator="AbCd1234", key=key)
    partial = tmp_path / "0.part"
    with pytest.raises(FileHostError) as raised:
        await client.download_file(
            "mega", item, tmp_path, max_bytes=1024, partial_path=partial
        )
    assert raised.value.code == "quota"
    assert raised.value.retry_after is None
    assert not partial.exists() or partial.stat().st_size == 0
    assert all("/dl/" not in url for _m, url, _k in session.calls)


@pytest.mark.asyncio
async def test_mega_api_http_429_passes_retry_after(tmp_path):
    def handler(method, url, kwargs):
        return FakeResponse(429, headers={"Retry-After": "90"}, body=b"slow down")

    client, _session = make_client(handler)
    item = HostFile(name="hello.txt", size=16, locator="AbCd1234", key=bytes(32))
    with pytest.raises(FileHostError) as raised:
        await client.download_file(
            "mega", item, tmp_path, max_bytes=1024, partial_path=tmp_path / "0.part"
        )
    assert raised.value.code == "quota"
    assert raised.value.retry_after == 90.0


@pytest.mark.asyncio
async def test_mega_resume_after_disconnect_and_quota_unaligned(tmp_path):
    plaintext = bytes((index * 11) % 256 for index in range(300_000))
    aes_key = bytes(range(16))
    nonce = bytes(range(16, 24))
    key, ciphertext = mega_encrypt_file(plaintext, aes_key, nonce)
    storage = "gfs1.userstorage." + "me" + "ga.co.nz"
    cut = 200_003  # not a multiple of 16; crosses a MAC chunk boundary
    assert cut % 16 != 0
    attempts = deque(["cut", "quota", "resume"])
    seen_ranges = []

    def handler(method, url, kwargs):
        if "/cs?" in url:
            return json_response([{"g": f"https://{storage}/dl/token"}])
        seen_ranges.append(range_offset(kwargs))
        mode = attempts.popleft()
        if mode == "cut":
            return FakeResponse(
                headers={"Content-Length": str(len(ciphertext))},
                chunks=[ciphertext[:cut], ConnectionError("dropped")],
            )
        if mode == "quota":
            return FakeResponse(509, headers={"Retry-After": "120"}, body=b"quota")
        offset = seen_ranges[-1]
        assert offset == cut
        return partial_response(ciphertext, offset)

    client, _session = make_client(handler)
    item = HostFile(name="big.bin", size=len(plaintext), locator="AbCd1234", key=key)
    partial = tmp_path / "0.part"
    with pytest.raises(FileHostError) as raised:
        await client.download_file(
            "mega", item, tmp_path, max_bytes=10**7, partial_path=partial
        )
    assert raised.value.code == "unavailable"
    assert partial.read_bytes() == plaintext[:cut]

    with pytest.raises(FileHostError) as raised:
        await client.download_file(
            "mega", item, tmp_path, max_bytes=10**7, partial_path=partial
        )
    assert raised.value.code == "quota"
    assert raised.value.retry_after == 120.0
    assert partial.read_bytes() == plaintext[:cut]

    progress = []
    result = await client.download_file(
        "mega",
        item,
        tmp_path,
        max_bytes=10**7,
        partial_path=partial,
        progress=lambda done, total: progress.append((done, total)),
    )
    assert seen_ranges == [None, cut, cut]
    assert result.size == len(plaintext)
    assert result.path.read_bytes() == plaintext
    assert progress[0] == (cut, len(plaintext))
    assert progress[-1] == (len(plaintext), len(plaintext))
    assert not partial.exists()


@pytest.mark.asyncio
async def test_mega_complete_partial_publishes_without_network(tmp_path):
    plaintext = b"already here, all of it"
    key, _ciphertext = mega_encrypt_file(
        plaintext, bytes(range(16)), bytes(range(16, 24))
    )

    def handler(method, url, kwargs):
        raise AssertionError(f"network used for complete partial: {url}")

    client, session = make_client(handler)
    item = HostFile(name="done.txt", size=len(plaintext), locator="AbCd1234", key=key)
    partial = tmp_path / "0.part"
    partial.write_bytes(plaintext)
    result = await client.download_file(
        "mega", item, tmp_path, max_bytes=1024, partial_path=partial
    )
    assert result.size == len(plaintext)
    assert result.path.read_bytes() == plaintext
    assert session.calls == []
    assert not partial.exists()


@pytest.mark.asyncio
async def test_mega_corrupt_partial_fails_integrity_and_is_deleted(tmp_path):
    plaintext = bytes((index * 5) % 256 for index in range(1000))
    key, ciphertext = mega_encrypt_file(
        plaintext, bytes(range(16)), bytes(range(16, 24))
    )
    storage = "gfs1.userstorage." + "me" + "ga.co.nz"

    def handler(method, url, kwargs):
        if "/cs?" in url:
            return json_response([{"g": f"https://{storage}/dl/token"}])
        return partial_response(ciphertext, range_offset(kwargs))

    client, _session = make_client(handler)
    item = HostFile(name="x.bin", size=len(plaintext), locator="AbCd1234", key=key)
    partial = tmp_path / "0.part"
    damaged = bytearray(plaintext[:400])
    damaged[10] ^= 1
    partial.write_bytes(bytes(damaged))
    with pytest.raises(FileHostError) as raised:
        await client.download_file(
            "mega", item, tmp_path, max_bytes=4096, partial_path=partial
        )
    assert raised.value.code == "integrity"
    assert not partial.exists()
    assert not (tmp_path / "x.bin").exists()


@pytest.mark.asyncio
async def test_mega_server_ignoring_range_restarts_from_zero(tmp_path):
    plaintext = b"restart me from the beginning please"
    key, ciphertext = mega_encrypt_file(
        plaintext, bytes(range(16)), bytes(range(16, 24))
    )
    storage = "gfs1.userstorage." + "me" + "ga.co.nz"

    def handler(method, url, kwargs):
        if "/cs?" in url:
            return json_response([{"g": f"https://{storage}/dl/token"}])
        assert range_offset(kwargs) == 10
        return FakeResponse(
            headers={"Content-Length": str(len(ciphertext))}, body=ciphertext
        )

    client, _session = make_client(handler)
    item = HostFile(name="r.txt", size=len(plaintext), locator="AbCd1234", key=key)
    partial = tmp_path / "0.part"
    partial.write_bytes(plaintext[:10])
    result = await client.download_file(
        "mega", item, tmp_path, max_bytes=1024, partial_path=partial
    )
    assert result.path.read_bytes() == plaintext
    assert result.size == len(plaintext)


@pytest.mark.asyncio
async def test_oversize_partial_is_deleted(tmp_path):
    handler, key = mega_file_handler()
    client, _session = make_client(handler)
    item = HostFile(name="hello.txt", size=16, locator="AbCd1234", key=key)
    partial = tmp_path / "0.part"
    partial.write_bytes(b"x" * 17)
    with pytest.raises(FileHostError):
        await client.download_file(
            "mega", item, tmp_path, max_bytes=1024, partial_path=partial
        )
    assert not partial.exists()
    assert not (tmp_path / "hello.txt").exists()


@pytest.mark.asyncio
async def test_mediafire_429_mid_download_then_resume_with_hash(tmp_path):
    content = bytes((index * 3) % 256 for index in range(5000))
    cut = 1234
    attempts = deque(["cut", "quota", "resume"])
    seen_ranges = []

    def handler(method, url, kwargs):
        if url.endswith("/file"):
            page = (
                f'<a id="downloadButton" href="https://download123.{MF}'
                f'/signedtoken/abcdefghijklmno/data.bin">Download</a>'
            )
            return FakeResponse(body=page.encode())
        assert f"download123.{MF}" in url
        seen_ranges.append(range_offset(kwargs))
        mode = attempts.popleft()
        if mode == "cut":
            return FakeResponse(
                headers={"Content-Length": str(len(content))},
                chunks=[content[:cut], ConnectionError("dropped")],
            )
        if mode == "quota":
            return FakeResponse(429, headers={"Retry-After": "45"}, body=b"quota")
        assert seen_ranges[-1] == cut
        return partial_response(content, cut)

    client, session = make_client(handler)
    item = HostFile(
        name="data.bin",
        size=len(content),
        locator="abcdefghijklmno",
        sha256=hashlib.sha256(content).hexdigest(),
    )
    partial = tmp_path / "0.part"
    with pytest.raises(FileHostError) as raised:
        await client.download_file(
            "mediafire", item, tmp_path, max_bytes=10**6, partial_path=partial
        )
    assert raised.value.code == "unavailable"
    assert partial.read_bytes() == content[:cut]

    with pytest.raises(FileHostError) as raised:
        await client.download_file(
            "mediafire", item, tmp_path, max_bytes=10**6, partial_path=partial
        )
    assert raised.value.code == "quota"
    assert raised.value.retry_after == 45.0
    assert partial.read_bytes() == content[:cut]

    result = await client.download_file(
        "mediafire", item, tmp_path, max_bytes=10**6, partial_path=partial
    )
    assert seen_ranges == [None, cut, cut]
    assert result.size == len(content)
    assert result.path.read_bytes() == content
    assert not partial.exists()
    # A fresh signed link was resolved for every attempt.
    pages = [url for _m, url, _k in session.calls if url.endswith("/file")]
    assert len(pages) == 3


@pytest.mark.asyncio
async def test_resume_wrong_content_range_keeps_partial(tmp_path):
    content = b"0123456789abcdef" * 10

    def handler(method, url, kwargs):
        if url.endswith("/file"):
            page = (
                f'<a id="downloadButton" href="https://download123.{MF}'
                f'/signedtoken/abcdefghijklmno/data.bin">Download</a>'
            )
            return FakeResponse(body=page.encode())
        return FakeResponse(
            206,
            headers={
                "Content-Length": str(len(content) - 5),
                "Content-Range": f"bytes 5-{len(content) - 1}/{len(content)}",
            },
            chunks=[content[5:]],
        )

    client, _session = make_client(handler)
    item = HostFile(
        name="data.bin",
        size=len(content),
        locator="abcdefghijklmno",
        sha256=hashlib.sha256(content).hexdigest(),
    )
    partial = tmp_path / "0.part"
    partial.write_bytes(content[:40])
    with pytest.raises(FileHostError):
        await client.download_file(
            "mediafire", item, tmp_path, max_bytes=4096, partial_path=partial
        )
    assert partial.read_bytes() == content[:40]
    assert not (tmp_path / "data.bin").exists()
