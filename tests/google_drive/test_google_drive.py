"""Google Drive OAuth, browsing, download and import with a fake provider."""

from __future__ import annotations

import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from tests.support.app_fixtures import FakeRuntime, login, make_settings
from tests.support.app_fixtures import app_client as app_client
from tests.support.mongo_fixtures import FakeMongoBackend, register_test_backend
from tgdrive.google_drive.service import (
    DRIVE_API,
    GOOGLE_OAUTH_ENDPOINT,
    REVOKE_URL,
    SCOPE,
    GoogleDriveError,
    GoogleDriveService,
)
from tgdrive.storage.store import DriveStore
from tgdrive.transfers.tasks import TransferRegistry, TransferStatus
from tgdrive.web.app import create_app

FOLDER = "application/vnd.google-apps.folder"
SHORTCUT = "application/vnd.google-apps.shortcut"
DOC = "application/vnd.google-apps.document"
SHEET = "application/vnd.google-apps.spreadsheet"
SLIDES = "application/vnd.google-apps.presentation"
FORM = "application/vnd.google-apps.form"


def row(file_id, name, mime, size=None, **extra):
    value = {
        "id": file_id,
        "name": name,
        "mimeType": mime,
        "modifiedTime": "2026-12-02T10:00:00Z",
    }
    if size is not None:
        value["size"] = str(size)
    value.update(extra)
    return value


class FakeStream:
    def __init__(self, content=b"", status=200, headers=None):
        self.status = status
        self.headers = headers or {"Content-Length": str(len(content))}
        self._content = content

    async def iter_chunks(self):
        for index in range(0, len(self._content), 3):
            yield self._content[index : index + 3]


class FakeGoogleTransport:
    def __init__(self):
        self.calls = []
        self.revoked = []
        self.refresh_error = False
        self.files = {
            "root": row("root", "My Drive", FOLDER),
            "folder1": row("folder1", "Photos", FOLDER),
            "folder2": row("folder2", "Nested", FOLDER),
            "file1": row("file1", "hello.txt", "text/plain", 5),
            "image1": row("image1", "photo.jpg", "image/jpeg", 10),
            "video1": row("video1", "clip.mp4", "video/mp4", 10),
            "file2": row("file2", "nested.bin", "application/octet-stream", 4),
            "doc1": row("doc1", "Report", DOC),
            "sheet1": row("sheet1", "Budget", SHEET),
            "slides1": row("slides1", "Deck", SLIDES),
            "form1": row("form1", "Survey", FORM),
            "empty1": row("empty1", "empty.txt", "text/plain", 0),
            "big1": row("big1", "big.bin", "application/octet-stream", 9999),
            "shortcut1": row(
                "shortcut1",
                "Report link",
                SHORTCUT,
                shortcutDetails={"targetId": "doc1", "targetMimeType": DOC},
            ),
            "shortcut-folder": row(
                "shortcut-folder",
                "Photos link",
                SHORTCUT,
                shortcutDetails={
                    "targetId": "folder1",
                    "targetMimeType": FOLDER,
                },
            ),
        }
        self.children = {
            "root": ["folder1", "file1", "doc1", "form1", "shortcut1"],
            "folder1": ["folder2", "file1"],
            "folder2": ["file2", "form1"],
        }
        self.contents = {
            "file1": b"hello",
            "image1": b"jpeg-bytes",
            "video1": b"0123456789",
            "file2": b"data",
            "empty1": b"",
            "big1": b"x" * 9999,
        }
        self.exports = {
            "doc1": b"docx-bytes",
            "sheet1": b"xlsx-bytes",
            "slides1": b"pptx-bytes",
        }

    async def request_json(self, method, url, *, headers=None, params=None, data=None):
        self.calls.append((method, url, headers, params, data))
        if url == GOOGLE_OAUTH_ENDPOINT:
            if data["grant_type"] == "authorization_code":
                assert data["code"] == "auth-code"
                assert data["code_verifier"]
                return 200, {
                    "access_token": "access-1",
                    "refresh_token": "refresh-1",
                    "expires_in": 3600,
                }
            if self.refresh_error:
                return 400, {"error": "invalid_grant"}
            return 200, {"access_token": "access-2", "expires_in": 3600}
        if url == REVOKE_URL:
            self.revoked.append(data["token"])
            return 200, {}
        if url == DRIVE_API + "/about":
            return 200, {
                "user": {
                    "displayName": "Test User",
                    "emailAddress": "user@example.com",
                }
            }
        if url == DRIVE_API + "/files":
            folder_id = re.search(r"'([^']+)' in parents", params["q"]).group(1)
            ids = self.children.get(folder_id, [])
            offset = int(params.get("pageToken") or 0)
            size = int(params["pageSize"])
            page = ids[offset : offset + size]
            payload = {"files": [self.files[file_id] for file_id in page]}
            if offset + size < len(ids):
                payload["nextPageToken"] = str(offset + size)
            return 200, payload
        if url.startswith(DRIVE_API + "/files/"):
            file_id = url.rsplit("/", 1)[-1]
            if file_id not in self.files:
                return 404, {"error": {"message": "provider detail"}}
            return 200, self.files[file_id]
        raise AssertionError(f"Unexpected Google URL: {url}")

    @asynccontextmanager
    async def stream(self, url, *, headers, params=None):
        self.calls.append(("STREAM", url, headers, params, None))
        file_id = url.rstrip("/").split("/")[-2 if url.endswith("/export") else -1]
        if url.endswith("/export"):
            yield FakeStream(self.exports[file_id])
        else:
            content = self.contents[file_id]
            range_header = headers.get("Range")
            if range_header:
                match = re.fullmatch(r"bytes=(\d+)-(\d*)", range_header)
                assert match
                start = int(match.group(1))
                end = int(match.group(2)) if match.group(2) else len(content) - 1
                sliced = content[start : end + 1]
                yield FakeStream(
                    sliced,
                    status=206,
                    headers={
                        "Content-Length": str(len(sliced)),
                        "Content-Range": f"bytes {start}-{end}/{len(content)}",
                    },
                )
            else:
                yield FakeStream(content)

    async def close(self):
        pass


class FakeImportTransfers:
    def __init__(self):
        self.registry = TransferRegistry()
        self.uploaded = []

    async def enqueue_upload(
        self, local_path, destination, file_name, size, *, context_extra=None
    ):
        self.uploaded.append(
            {
                "content": Path(local_path).read_bytes(),
                "destination": destination,
                "name": file_name,
                "size": size,
                "context_extra": context_extra,
            }
        )
        record = await self.registry.create(
            "uploading",
            total=size,
            context={
                "kind": "upload",
                "name": file_name,
                "destination": destination,
                **(context_extra or {}),
            },
        )
        await self.registry.update(
            record.id, status=TransferStatus.COMPLETED, phase="completed"
        )
        return record

    async def cancel_job(self, job_id):
        return await self.registry.cancel(job_id)


@pytest.fixture
def google(tmp_path):
    settings = SimpleNamespace(
        public_url="https://drive.example.com",
        resolved_data_dir=tmp_path / "data",
        resolved_cache_dir=tmp_path / "cache",
        upload_limit=1024,
        staging_budget_bytes=1024 * 1024,
        min_free_bytes=0,
    )
    settings.resolved_cache_dir.mkdir(parents=True)
    runtime = SimpleNamespace(
        mongo=FakeMongoBackend(),
        store=DriveStore.create(tmp_path / "drive.json"),
        transfers=FakeImportTransfers(),
    )
    transport = FakeGoogleTransport()
    service = GoogleDriveService(settings, lambda: runtime, transport=transport)
    return service, runtime, transport, settings


async def connect(service):
    await service.save_credentials("client-id.apps.googleusercontent.com", "secret-123")
    result = await service.begin_connect(
        SimpleNamespace(base_url="https://drive.example.com/")
    )
    query = parse_qs(urlsplit(result["authorization_url"]).query)
    await service.complete_connect(code="auth-code", state=query["state"][0])
    return query


async def test_credentials_are_masked_and_change_revokes_old_token(google):
    service, _runtime, transport, _settings = google
    await connect(service)
    status = await service.status()
    assert status["configured"] is True
    assert status["connected"] is True
    assert status["client_secret_configured"] is True
    assert status["account_email"] == "user@example.com"
    assert status["redirect_uri"] == (
        "https://drive.example.com/api/v1/google-drive/callback"
    )
    assert "secret-123" not in repr(status)
    assert "refresh-1" not in repr(status)
    assert "access-1" not in repr(status)

    # Blank secret keeps the saved one for the same client.
    await service.save_credentials("client-id.apps.googleusercontent.com", "")
    assert (await service.status())["connected"] is True

    await service.save_credentials("other.apps.googleusercontent.com", "secret-456")
    assert sorted(transport.revoked) == ["access-1", "refresh-1"]
    status = await service.status()
    assert status["connected"] is False
    assert status["account_email"] == ""


async def test_oauth_url_state_pkce_and_wrong_state(google):
    service, _runtime, _transport, _settings = google
    await service.save_credentials("client-id.apps.googleusercontent.com", "secret-123")
    result = await service.begin_connect(
        SimpleNamespace(base_url="https://ignored.example/")
    )
    parsed = urlsplit(result["authorization_url"])
    query = parse_qs(parsed.query)
    assert parsed.netloc == "accounts.google.com"
    assert query["scope"] == [SCOPE]
    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent"]
    assert query["code_challenge_method"] == ["S256"]
    assert len(query["state"][0]) >= 32
    assert query["redirect_uri"] == [
        "https://drive.example.com/api/v1/google-drive/callback"
    ]
    with pytest.raises(GoogleDriveError) as error:
        await service.complete_connect(code="auth-code", state="wrong-state")
    assert error.value.code == "GOOGLE_DRIVE_STATE_INVALID"
    # The real state was not consumed by the wrong-state attempt.
    await service.complete_connect(code="auth-code", state=query["state"][0])
    assert (await service.status())["connected"] is True


async def test_refresh_and_invalid_grant_clears_connection(google):
    service, _runtime, transport, _settings = google
    await connect(service)
    document = service._read()
    document["token_expiry"] = time.time() - 1
    service._write(document)
    page = await service.list_files(page_size=1)
    assert page["items"][0]["id"] == "folder1"
    assert service._read()["access_token"] == "access-2"

    document = service._read()
    document["token_expiry"] = time.time() - 1
    service._write(document)
    transport.refresh_error = True
    with pytest.raises(GoogleDriveError) as error:
        await service.list_files()
    assert error.value.code == "GOOGLE_DRIVE_REAUTH_REQUIRED"
    status = await service.status()
    assert status["configured"] is True
    assert status["connected"] is False


async def test_disconnect_revokes_and_remove_credentials_deletes(google):
    service, _runtime, transport, _settings = google
    await connect(service)
    status = await service.disconnect()
    assert sorted(transport.revoked) == ["access-1", "refresh-1"]
    assert status["configured"] is True
    assert status["connected"] is False
    status = await service.remove_credentials()
    assert status["configured"] is False
    assert service._read() == {}


async def test_list_pagination_and_described_items(google):
    service, _runtime, _transport, _settings = google
    await connect(service)
    first = await service.list_files(page_size=2)
    assert [item["id"] for item in first["items"]] == ["folder1", "file1"]
    assert first["next_page_token"] == "2"
    second = await service.list_files(page_token=first["next_page_token"], page_size=2)
    assert [item["id"] for item in second["items"]] == ["doc1", "form1"]
    doc = second["items"][0]
    assert doc["export_name"] == "Report.docx"
    assert doc["downloadable"] is True
    assert second["items"][1]["unsupported"] is True
    shortcut = await service.metadata("shortcut1")
    assert shortcut["is_shortcut"] is True
    assert shortcut["target_id"] == "doc1"
    assert shortcut["export_name"] == "Report link.docx"


async def test_download_regular_export_shortcut_and_folder_error(google):
    service, _runtime, _transport, _settings = google
    await connect(service)
    async with service.open_download("file1") as (response, name, mime, _item):
        assert name == "hello.txt"
        assert mime == "text/plain"
        assert b"".join([chunk async for chunk in response.iter_chunks()]) == b"hello"
    async with service.open_download("sheet1") as (response, name, mime, _item):
        assert name == "Budget.xlsx"
        assert mime.endswith("spreadsheetml.sheet")
        assert (
            b"".join([chunk async for chunk in response.iter_chunks()]) == b"xlsx-bytes"
        )
    async with service.open_download("shortcut1") as (_response, name, _mime, _item):
        assert name == "Report.docx"
    async with service.open_download("slides1") as (_response, name, _mime, _item):
        assert name == "Deck.pptx"
    with pytest.raises(GoogleDriveError) as error:
        async with service.open_download("folder1"):
            pass
    assert error.value.code == "GOOGLE_DRIVE_FOLDER_DOWNLOAD"


async def test_preview_image_video_range_and_unsupported(google):
    service, _runtime, _transport, _settings = google
    await connect(service)
    assert (await service.metadata("image1"))["preview_kind"] == "image"
    assert (await service.metadata("video1"))["preview_kind"] == "video"
    assert (await service.metadata("file1"))["preview_kind"] is None
    async with service.open_download(
        "video1", preview=True, range_header="bytes=2-5"
    ) as (response, name, mime, _item):
        assert response.status == 206
        assert response.headers["Content-Range"] == "bytes 2-5/10"
        assert name == "clip.mp4"
        assert mime == "video/mp4"
        assert b"".join([chunk async for chunk in response.iter_chunks()]) == b"2345"
    with pytest.raises(GoogleDriveError) as error:
        async with service.open_download("file1", preview=True):
            pass
    assert error.value.code == "GOOGLE_DRIVE_UNSUPPORTED"


async def test_import_single_file_through_upload_pipeline(google):
    service, runtime, _transport, _settings = google
    await connect(service)
    record = await service.start_import(file_id="doc1", destination="/")
    await record.task
    assert record.status is TransferStatus.COMPLETED
    assert runtime.transfers.uploaded == [
        {
            "content": b"docx-bytes",
            "destination": "/",
            "name": "Report.docx",
            "size": 10,
            "context_extra": {"google_parent_id": record.id},
        }
    ]
    assert record.context["google_completed_files"] == 1
    assert record.as_dict()["google_files"]["completed"] == 1


async def test_import_folder_recursively_preserves_structure_and_reports_skips(google):
    service, runtime, _transport, _settings = google
    await connect(service)
    record = await service.start_import(file_id="folder1", destination="/")
    await record.task
    assert record.status is TransferStatus.COMPLETED
    assert record.context["google_total_files"] == 3
    assert record.context["google_completed_files"] == 2
    assert record.context["google_skipped_files"] == 1
    assert record.context["google_failed_files"] == 0
    assert record.context["google_errors"] == [
        {
            "name": "Survey",
            "code": "GOOGLE_DRIVE_UNSUPPORTED",
            "detail": "Unsupported Google Drive item type.",
        }
    ]
    uploads = {(item["name"], item["content"]) for item in runtime.transfers.uploaded}
    assert uploads == {("hello.txt", b"hello"), ("nested.bin", b"data")}
    destinations = {item["destination"] for item in runtime.transfers.uploaded}
    assert len(destinations) == 2
    root_contents = runtime.store.list_directory("/")
    photos = next(row for row in root_contents.values() if row["name"] == "Photos")
    photos_path = "/" + photos["id"]
    assert photos_path in destinations
    nested_contents = runtime.store.list_directory(photos_path)
    assert {row["name"] for row in nested_contents.values()} == {"Nested"}

    # A retry/resume of the same job skips already completed destinations.
    await service.import_pipeline(record)
    assert len(runtime.transfers.uploaded) == 2


@pytest.mark.parametrize(
    ("file_id", "code"),
    [
        ("empty1", "GOOGLE_DRIVE_EMPTY_FILE"),
        ("big1", "GOOGLE_DRIVE_FILE_TOO_LARGE"),
        ("form1", "GOOGLE_DRIVE_UNSUPPORTED"),
    ],
)
async def test_import_rejects_empty_large_and_unsupported(google, file_id, code):
    service, _runtime, _transport, _settings = google
    await connect(service)
    record = await service.start_import(file_id=file_id, destination="/")
    await record.task
    assert record.status is TransferStatus.ERROR
    assert record.context["google_errors"][0]["code"] == code


def test_api_requires_owner_and_callback_uses_state(app_client):
    client, _store, runtime, _settings = app_client
    assert client.get("/api/v1/google-drive/status").status_code == 401
    login(client)
    transport = FakeGoogleTransport()
    runtime.google_drive.transport = transport

    saved = client.put(
        "/api/v1/google-drive/credentials",
        json={
            "client_id": "client-id.apps.googleusercontent.com",
            "client_secret": "secret-123",
        },
    )
    assert saved.status_code == 200
    assert saved.json()["redirect_uri"] == (
        "https://testserver/api/v1/google-drive/callback"
    )
    assert "secret-123" not in saved.text

    connected = client.post("/api/v1/google-drive/connect", json={})
    assert connected.status_code == 200
    state = parse_qs(urlsplit(connected.json()["authorization_url"]).query)["state"][0]

    client.cookies.clear()
    wrong = client.get(
        "/api/v1/google-drive/callback",
        params={"code": "auth-code", "state": "wrong"},
        follow_redirects=False,
    )
    assert wrong.status_code == 303
    assert wrong.headers["location"] == "/?view=google-drive&google=error"
    callback = client.get(
        "/api/v1/google-drive/callback",
        params={"code": "auth-code", "state": state},
        follow_redirects=False,
    )
    assert callback.status_code == 303
    assert callback.headers["location"] == "/?view=google-drive&google=connected"

    login(client)
    status = client.get("/api/v1/google-drive/status")
    assert status.json()["connected"] is True
    assert "refresh-1" not in status.text
    files = client.get("/api/v1/google-drive/files", params={"page_size": 2})
    assert files.status_code == 200
    assert files.json()["next_page_token"] == "2"
    download = client.get("/api/v1/google-drive/files/doc1/download")
    assert download.status_code == 200
    assert download.content == b"docx-bytes"
    assert "Report.docx" in download.headers["content-disposition"]
    preview = client.get(
        "/api/v1/google-drive/files/video1/preview",
        headers={"Range": "bytes=2-5"},
    )
    assert preview.status_code == 206
    assert preview.content == b"2345"
    assert preview.headers["content-range"] == "bytes 2-5/10"
    assert preview.headers["accept-ranges"] == "bytes"
    assert preview.headers["content-disposition"].startswith("inline;")

    uploads = []

    async def enqueue_upload(
        local_path, destination, file_name, size, *, context_extra=None
    ):
        uploads.append((Path(local_path).read_bytes(), destination, file_name, size))
        record = await runtime.transfers.registry.create(
            "uploading", total=size, context={"kind": "upload", **context_extra}
        )
        await runtime.transfers.registry.update(
            record.id, status=TransferStatus.COMPLETED, phase="completed"
        )
        return record

    runtime.transfers.enqueue_upload = enqueue_upload
    _settings.min_free_bytes = 0
    imported = client.post(
        "/api/v1/google-drive/import",
        json={"file_id": "file1", "destination": "/"},
    )
    assert imported.status_code == 202
    job_id = imported.json()["id"]
    record = runtime.transfers.registry.get(job_id)
    assert record.task is not None
    # TestClient runs the app loop in a portal; poll the public jobs API.
    for _ in range(50):
        jobs = client.get("/api/v1/jobs").json()["jobs"]
        job = next(item for item in jobs if item["id"] == job_id)
        if job["status"] in {"completed", "error"}:
            break
    assert job["status"] == "completed", job["google_files"]["errors"]
    assert job["kind"] == "google_drive"
    assert job["google_files"]["completed"] == 1, job
    assert uploads == [(b"hello", "/", "hello.txt", 5)]
    # Child upload is hidden from the jobs list.
    assert all(item["kind"] != "upload" for item in jobs)


def test_api_blocked_in_read_only_demo(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)
    settings.demo_mode = True
    store = DriveStore.create(tmp_path / "drive.json")
    runtime = FakeRuntime(store)
    register_test_backend(monkeypatch, settings, runtime.mongo)
    app = create_app(settings, runtime=runtime)
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        response = client.get("/api/v1/google-drive/status")
        assert response.status_code == 403
        assert response.json()["code"] == "DEMO_MODE_READ_ONLY"
