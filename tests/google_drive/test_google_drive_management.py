"""Google Drive owner management, write scope, capabilities and uploads.

All provider traffic goes to FakeGoogleTransport; uploads are synthetic
byte streams, never real files.
"""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.google_drive.test_google_drive import (
    FakeGoogleTransport,
    FakeImportTransfers,
    connect,
)
from tests.google_drive.test_google_drive_shares import connect_app, create_share
from tests.support.app_fixtures import app_client as app_client
from tests.support.app_fixtures import login
from tests.support.mongo_fixtures import FakeMongoBackend
from tgdrive.google_drive import service as service_module
from tgdrive.google_drive.service import (
    READONLY_SCOPE,
    SCOPE,
    GoogleDriveError,
    GoogleDriveService,
)
from tgdrive.storage.store import DriveStore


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


def factory(identity):
    return f"derived-{identity}"


async def chunks_of(*pieces):
    for piece in pieces:
        yield piece


# -- scope -----------------------------------------------------------------


async def test_new_connection_requests_full_drive_scope(google):
    service, _runtime, transport, _settings = google
    assert SCOPE == "https://www.googleapis.com/auth/drive"
    query = await connect(service)
    assert query["scope"] == ["https://www.googleapis.com/auth/drive"]
    status = await service.status()
    assert status["write_access"] is True
    assert status["reconnect_required"] is False
    assert status["granted_scope"] == SCOPE
    assert status["required_scope"] == SCOPE
    assert transport.granted_scope == SCOPE


async def test_readonly_connection_reads_and_shares_but_cannot_write(google):
    service, _runtime, transport, _settings = google
    transport.granted_scope = READONLY_SCOPE
    await connect(service)
    status = await service.status()
    assert status["connected"] is True
    assert status["write_access"] is False
    assert status["reconnect_required"] is True
    assert status["granted_scope"] == READONLY_SCOPE
    assert status["required_scope"] == SCOPE

    # Reads and sharing keep working on the old read-only grant.
    page = await service.list_files()
    assert page["items"]
    assert (await service.metadata("file1"))["name"] == "hello.txt"
    share = await service.create_share(
        "file1", expires_at=None, label="", token_factory=factory
    )
    assert share["path"] == "/file1"
    _share, _raw, item = await service.authorize_share(share["auth"], "file1")
    assert item["id"] == "file1"

    writes = [
        service.create_folder(parent_id="root", name="Nope"),
        service.rename("file1", "nope.txt"),
        service.star(["file1"], True),
        service.move(["file1"], "dest1"),
        service.copy(["file1"]),
        service.trash(["file1"]),
        service.restore(["trashed1"]),
        service.delete_permanently(["trashed1"]),
        service.upload_stream(
            folder_id="root",
            name="nope.txt",
            mime_type="text/plain",
            size=1,
            chunks=chunks_of(b"x"),
        ),
    ]
    for write in writes:
        with pytest.raises(GoogleDriveError) as error:
            await write
        assert error.value.code == "GOOGLE_DRIVE_WRITE_RECONNECT_REQUIRED"
        assert error.value.status == 409
    # Nothing was mutated at the provider.
    assert transport.files["file1"]["name"] == "hello.txt"
    assert not transport.files["file1"].get("trashed")

    # Reconnecting asks for the full scope again.
    result = await service.begin_connect(
        SimpleNamespace(base_url="https://drive.example.com/")
    )
    query = parse_qs(urlsplit(result["authorization_url"]).query)
    assert query["scope"] == [SCOPE]


# -- rename / create / star --------------------------------------------------


async def test_create_folder_rename_and_star(google):
    service, _runtime, transport, _settings = google
    await connect(service)
    created = await service.create_folder(parent_id="dest1", name="  New Folder  ")
    assert created["is_folder"] is True
    assert created["name"] == "New Folder"
    assert transport.files[created["id"]]["parents"] == ["dest1"]
    reused = await service.create_folder(
        parent_id="dest1", name="new folder", reuse_existing=True
    )
    assert reused["id"] == created["id"]
    with pytest.raises(GoogleDriveError) as error:
        await service.create_folder(parent_id="file1", name="Nope")
    assert error.value.code == "GOOGLE_DRIVE_INVALID_OPERATION"

    renamed = await service.rename("file1", "renamed.txt")
    assert renamed["name"] == "renamed.txt"
    assert transport.files["file1"]["name"] == "renamed.txt"
    for bad in ["", "a/b", "a\\b", "..", "x" * 256]:
        with pytest.raises(GoogleDriveError) as error:
            await service.rename("file1", bad)
        assert error.value.code == "GOOGLE_DRIVE_NAME_INVALID"
    with pytest.raises(GoogleDriveError) as error:
        await service.rename("root", "Nope")
    assert error.value.code == "GOOGLE_DRIVE_INVALID_OPERATION"

    starred = await service.star(["file1"], True)
    assert starred[0]["status"] == "starred"
    assert transport.files["file1"]["starred"] is True
    unstarred = await service.star(["file1"], False)
    assert unstarred[0]["status"] == "unstarred"
    assert transport.files["file1"]["starred"] is False


# -- move --------------------------------------------------------------------


async def test_move_keep_both_skip_and_already_there(google):
    service, _runtime, transport, _settings = google
    await connect(service)
    skipped = await service.move(["file1"], "dest-conflict", conflict="skip")
    assert skipped == [{"id": "file1", "status": "skipped"}]
    assert transport.files["file1"]["parents"] == ["root", "folder1"]

    moved = await service.move(["file1"], "dest-conflict", conflict="keep_both")
    assert moved[0]["status"] == "moved"
    assert moved[0]["item"]["name"] == "hello (1).txt"
    assert transport.files["file1"]["parents"] == ["dest-conflict"]
    assert transport.files["file1"]["name"] == "hello (1).txt"

    already = await service.move(["file2"], "folder2")
    assert already == [{"id": "file2", "status": "skipped"}]
    plain = await service.move(["file2"], "dest1")
    assert plain[0]["status"] == "moved"
    assert plain[0]["item"]["name"] == "nested.bin"
    assert transport.files["file2"]["parents"] == ["dest1"]

    with pytest.raises(GoogleDriveError) as error:
        await service.move(["file2"], "dest1", conflict="replace")
    assert error.value.code == "GOOGLE_DRIVE_INVALID_OPERATION"


async def test_move_folder_into_itself_or_descendant_rejected(google):
    service, _runtime, transport, _settings = google
    await connect(service)
    for destination in ["folder1", "folder2"]:
        with pytest.raises(GoogleDriveError) as error:
            await service.move(["folder1"], destination)
        assert error.value.code == "GOOGLE_DRIVE_INVALID_OPERATION"
        assert error.value.status == 400
    assert transport.files["folder1"]["parents"] == ["root"]


async def test_move_into_public_folder_needs_confirmation(google):
    service, _runtime, transport, _settings = google
    await connect(service)
    await service.create_share(
        "public-dest", expires_at=None, label="", token_factory=factory
    )
    with pytest.raises(GoogleDriveError) as error:
        await service.move(["file2"], "public-dest")
    assert error.value.code == "GOOGLE_DRIVE_PUBLIC_EXPOSURE_CONFIRMATION_REQUIRED"
    assert error.value.status == 409
    assert transport.files["file2"]["parents"] == ["folder2"]

    moved = await service.move(["file2"], "public-dest", allow_public_exposure=True)
    assert moved[0]["status"] == "moved"
    assert transport.files["file2"]["parents"] == ["public-dest"]


# -- copy --------------------------------------------------------------------


async def test_copy_file_same_parent_and_to_destination(google):
    service, _runtime, transport, _settings = google
    await connect(service)
    same = await service.copy(["file2"])
    assert same[0]["status"] == "copied"
    assert same[0]["item"]["name"] == "Copy of nested.bin"
    assert transport.files[same[0]["item"]["id"]]["parents"] == ["folder2"]
    assert transport.contents[same[0]["item"]["id"]] == b"data"

    elsewhere = await service.copy(["file2"], "dest1")
    assert elsewhere[0]["item"]["name"] == "nested.bin"
    assert transport.files[elsewhere[0]["item"]["id"]]["parents"] == ["dest1"]


async def test_copy_folder_recursively(google):
    service, _runtime, transport, _settings = google
    await connect(service)
    result = await service.copy(["copy-src"], "dest1")
    copied_root = result[0]["item"]
    assert copied_root["name"] == "Copy Source"
    assert copied_root["is_folder"] is True
    assert transport.files[copied_root["id"]]["parents"] == ["dest1"]

    children = await service.list_all_files(folder_id=copied_root["id"])
    by_name = {child["name"]: child for child in children}
    assert set(by_name) == {"Child", "copy-me.txt"}
    grandchildren = await service.list_all_files(folder_id=by_name["Child"]["id"])
    assert [child["name"] for child in grandchildren] == ["deep-copy.txt"]
    copied_file = by_name["copy-me.txt"]
    assert transport.contents[copied_file["id"]] == b"copy-me"
    assert transport.contents[grandchildren[0]["id"]] == b"deep-copy"
    # The source tree is untouched.
    assert transport.files["copy-src"]["parents"] == []


# -- trash / restore / delete -------------------------------------------------


async def test_trash_revokes_subtree_shares_only(google):
    service, runtime, transport, _settings = google
    await connect(service)
    await service.create_share(
        "folder1", expires_at=None, label="folder", token_factory=factory
    )
    await service.create_share(
        "file2", expires_at=None, label="descendant", token_factory=factory
    )
    unrelated = await service.create_share(
        "doc1", expires_at=None, label="unrelated", token_factory=factory
    )
    result = await service.trash(["folder1"])
    assert result == [{"id": "folder1", "status": "trashed"}]
    assert transport.files["folder1"]["trashed"] is True
    remaining = await service.list_shares()
    assert [row["id"] for row in remaining] == [unrelated["id"]]
    assert len(runtime.mongo.db.google_drive_shares.find({})) == 1


async def test_restore_needs_public_exposure_confirmation(google):
    service, _runtime, transport, _settings = google
    await connect(service)
    restored = await service.restore(["trashed1"])
    assert restored == [{"id": "trashed1", "status": "restored"}]
    assert transport.files["trashed1"]["trashed"] is False

    await service.create_share(
        "restore-parent", expires_at=None, label="", token_factory=factory
    )
    with pytest.raises(GoogleDriveError) as error:
        await service.restore(["trashed-child"])
    assert error.value.code == "GOOGLE_DRIVE_PUBLIC_EXPOSURE_CONFIRMATION_REQUIRED"
    assert transport.files["trashed-child"]["trashed"] is True
    restored = await service.restore(["trashed-child"], allow_public_exposure=True)
    assert restored[0]["status"] == "restored"
    assert transport.files["trashed-child"]["trashed"] is False


async def test_delete_permanently_only_from_trash(google):
    service, _runtime, transport, _settings = google
    await connect(service)
    with pytest.raises(GoogleDriveError) as error:
        await service.delete_permanently(["file1"])
    assert error.value.code == "GOOGLE_DRIVE_INVALID_OPERATION"
    assert error.value.status == 409
    assert "file1" in transport.files

    deleted = await service.delete_permanently(["trashed1"])
    assert deleted == [{"id": "trashed1", "status": "deleted"}]
    assert "trashed1" not in transport.files


# -- views / search -------------------------------------------------------------


async def test_search_starred_and_trash_views(google):
    service, _runtime, _transport, _settings = google
    await connect(service)
    search = await service.list_files(query="notes")
    assert [item["id"] for item in search["items"]] == ["shared-notes"]
    quoted = await service.list_files(query="o'clock")
    assert [item["id"] for item in quoted["items"]] == ["quoted1"]
    starred = await service.list_files(view="starred")
    assert [item["id"] for item in starred["items"]] == ["starred1"]
    trash = await service.list_files(view="trash")
    assert {item["id"] for item in trash["items"]} == {
        "trashed1",
        "trashed-child",
        "locked-trashed",
    }
    trash_search = await service.list_files(view="trash", query="child")
    assert [item["id"] for item in trash_search["items"]] == ["trashed-child"]
    with pytest.raises(GoogleDriveError) as error:
        await service.list_files(view="recent")
    assert error.value.code == "GOOGLE_DRIVE_INVALID_OPERATION"


# -- upload ---------------------------------------------------------------------


async def test_upload_resumable_empty_and_unique_name(google):
    service, _runtime, transport, _settings = google
    await connect(service)
    empty = await service.upload_stream(
        folder_id="dest1",
        name="empty-upload.txt",
        mime_type="text/plain",
        size=0,
        chunks=chunks_of(),
    )
    assert empty["size"] == 0
    assert transport.contents[empty["id"]] == b""
    assert transport.files[empty["id"]]["parents"] == ["dest1"]
    assert transport.upload_chunks[-1][0]["Content-Range"] == "bytes */0"

    uploaded = await service.upload_stream(
        folder_id="shared1",
        name="notes.txt",
        mime_type="text/plain",
        size=5,
        chunks=chunks_of(b"he", b"llo"),
    )
    assert uploaded["name"] == "notes (1).txt"
    assert transport.contents[uploaded["id"]] == b"hello"


async def test_upload_resumable_multiple_chunks(google, monkeypatch):
    service, _runtime, transport, _settings = google
    await connect(service)
    monkeypatch.setattr(service_module, "_UPLOAD_CHUNK", 4)
    content = b"0123456789"
    uploaded = await service.upload_stream(
        folder_id="dest1",
        name="chunked.bin",
        mime_type="application/octet-stream",
        size=len(content),
        chunks=chunks_of(b"012", b"3456", b"789"),
    )
    assert transport.contents[uploaded["id"]] == content
    ranges = [headers["Content-Range"] for headers, _ in transport.upload_chunks]
    assert ranges == ["bytes 0-3/10", "bytes 4-7/10", "bytes 8-9/10"]
    sent = b"".join(piece for _headers, piece in transport.upload_chunks)
    assert sent == content


async def test_upload_size_mismatch_rejected(google):
    service, _runtime, _transport, _settings = google
    await connect(service)
    with pytest.raises(GoogleDriveError) as error:
        await service.upload_stream(
            folder_id="dest1",
            name="short.txt",
            mime_type="text/plain",
            size=10,
            chunks=chunks_of(b"short"),
        )
    assert error.value.code == "GOOGLE_DRIVE_INVALID_OPERATION"
    with pytest.raises(GoogleDriveError) as error:
        await service.upload_stream(
            folder_id="dest1",
            name="long.txt",
            mime_type="text/plain",
            size=2,
            chunks=chunks_of(b"too-long"),
        )
    assert error.value.code == "GOOGLE_DRIVE_INVALID_OPERATION"


# -- capabilities / provider errors ----------------------------------------------


async def test_capabilities_block_writes_without_provider_detail(google):
    service, _runtime, transport, _settings = google
    await connect(service)
    attempts = [
        service.rename("locked1", "new.txt"),
        service.star(["locked1"], True),
        service.move(["locked1"], "dest1"),
        service.copy(["locked1"], "dest1"),
        service.trash(["locked1"]),
        service.delete_permanently(["locked-trashed"]),
        service.create_folder(parent_id="locked-folder", name="Nope"),
        service.upload_stream(
            folder_id="locked-folder",
            name="nope.txt",
            mime_type="text/plain",
            size=1,
            chunks=chunks_of(b"x"),
        ),
    ]
    for attempt in attempts:
        with pytest.raises(GoogleDriveError) as error:
            await attempt
        assert error.value.code == "GOOGLE_DRIVE_PERMISSION_DENIED"
        assert error.value.status == 403
        assert "provider detail" not in error.value.detail
    mutations = [
        call
        for call in transport.calls
        if call[0] in {"PATCH", "DELETE", "UPLOAD"}
        or (call[0] == "POST" and "/copy" in call[1])
    ]
    assert mutations == []
    assert transport.files["locked1"]["name"] == "locked.txt"


@pytest.mark.parametrize(
    ("status", "payload", "code", "expected_status"),
    [
        (
            404,
            {"error": {"message": "raw google detail"}},
            "GOOGLE_DRIVE_NOT_FOUND",
            404,
        ),
        (
            403,
            {
                "error": {
                    "message": "raw google detail",
                    "errors": [{"reason": "insufficientFilePermissions"}],
                }
            },
            "GOOGLE_DRIVE_PERMISSION_DENIED",
            403,
        ),
        (
            403,
            {
                "error": {
                    "message": "raw google detail",
                    "errors": [{"reason": "storageQuotaExceeded"}],
                }
            },
            "GOOGLE_DRIVE_QUOTA_EXCEEDED",
            403,
        ),
        (
            429,
            {"error": {"message": "raw google detail"}},
            "GOOGLE_DRIVE_RATE_LIMITED",
            429,
        ),
        (
            400,
            {"error": {"message": "raw google detail"}},
            "GOOGLE_DRIVE_INVALID_OPERATION",
            400,
        ),
        (
            409,
            {"error": {"message": "raw google detail"}},
            "GOOGLE_DRIVE_CONFLICT",
            409,
        ),
        (
            500,
            {"error": {"message": "raw google detail"}},
            "GOOGLE_DRIVE_PROVIDER_ERROR",
            502,
        ),
    ],
)
async def test_provider_errors_mapped_to_safe_codes(
    google, status, payload, code, expected_status
):
    service, _runtime, transport, _settings = google
    await connect(service)
    transport.error_rules.append(("PATCH", "/files/file1", status, payload))
    with pytest.raises(GoogleDriveError) as error:
        await service.rename("file1", "renamed.txt")
    assert error.value.code == code
    assert error.value.status == expected_status
    assert "raw google detail" not in error.value.detail


async def test_thumbnail_host_validation(google):
    service, _runtime, transport, _settings = google
    await connect(service)
    item = await service.metadata("image1")
    result = await service.thumbnail_bytes(item)
    assert result == (transport.thumbnail_content, "image/jpeg")

    calls_before = len(transport.calls)
    evil = await service.metadata("evil-thumb")
    assert await service.thumbnail_bytes(evil) is None
    spoofed = dict(item)
    spoofed["_thumbnail_link"] = "https://googleusercontent.com.evil.example/x.jpg"
    assert await service.thumbnail_bytes(spoofed) is None
    plain_http = dict(item)
    plain_http["_thumbnail_link"] = "http://lh3.googleusercontent.com/x.jpg"
    assert await service.thumbnail_bytes(plain_http) is None
    # Only metadata reads happened; no stream to an untrusted host.
    new_calls = transport.calls[calls_before:]
    assert all(call[0] != "STREAM" for call in new_calls)


# -- owner API surface -------------------------------------------------------------


def test_management_api_routes_and_views(app_client):
    client, _store, runtime, _settings = app_client
    transport = connect_app(client, runtime)

    created = client.post(
        "/api/v1/google-drive/folders",
        json={"parent_id": "dest1", "name": "API Folder"},
    )
    assert created.status_code == 201, created.text
    assert created.json()["item"]["name"] == "API Folder"

    renamed = client.patch(
        "/api/v1/google-drive/files/file1/rename", json={"name": "api.txt"}
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["item"]["name"] == "api.txt"
    assert "_thumbnail_link" not in renamed.text

    starred = client.post(
        "/api/v1/google-drive/items/star",
        json={"file_ids": ["file1"], "starred": True},
    )
    assert starred.json()["results"][0]["status"] == "starred"
    starred_view = client.get(
        "/api/v1/google-drive/files", params={"view": "starred", "all_items": True}
    )
    assert {item["id"] for item in starred_view.json()["items"]} == {
        "starred1",
        "file1",
    }
    trash_view = client.get(
        "/api/v1/google-drive/files", params={"view": "trash", "all_items": True}
    )
    assert "trashed1" in {item["id"] for item in trash_view.json()["items"]}
    search = client.get(
        "/api/v1/google-drive/files", params={"q": "notes", "all_items": True}
    )
    assert [item["id"] for item in search.json()["items"]] == ["shared-notes"]

    moved = client.post(
        "/api/v1/google-drive/items/move",
        json={"file_ids": ["file2"], "destination_id": "dest1"},
    )
    assert moved.json()["results"][0]["status"] == "moved"
    copied = client.post(
        "/api/v1/google-drive/items/copy",
        json={"file_ids": ["copy-src"], "destination_id": "dest1"},
    )
    assert copied.json()["results"][0]["status"] == "copied"

    uploaded = client.post(
        "/api/v1/google-drive/uploads",
        params={
            "folder_id": "dest1",
            "name": "api-upload.txt",
            "mime_type": "text/plain",
        },
        content=b"api-bytes",
    )
    assert uploaded.status_code == 201, uploaded.text
    assert transport.contents[uploaded.json()["item"]["id"]] == b"api-bytes"
    empty = client.post(
        "/api/v1/google-drive/uploads",
        params={"folder_id": "dest1", "name": "api-empty.txt"},
        content=b"",
    )
    assert empty.status_code == 201, empty.text
    assert empty.json()["item"]["size"] == 0

    trashed = client.post(
        "/api/v1/google-drive/items/trash", json={"file_ids": ["file1"]}
    )
    assert trashed.json()["results"][0]["status"] == "trashed"
    restored = client.post(
        "/api/v1/google-drive/items/restore", json={"file_ids": ["file1"]}
    )
    assert restored.json()["results"][0]["status"] == "restored"
    client.post("/api/v1/google-drive/items/trash", json={"file_ids": ["file1"]})
    deleted = client.post(
        "/api/v1/google-drive/items/delete", json={"file_ids": ["file1"]}
    )
    assert deleted.json()["results"][0]["status"] == "deleted"
    assert "file1" not in transport.files

    # Owner-only: management routes reject anonymous callers.
    client.cookies.clear()
    assert client.get("/api/v1/google-drive/files").status_code == 401
    assert (
        client.post(
            "/api/v1/google-drive/items/trash", json={"file_ids": ["file2"]}
        ).status_code
        == 401
    )
    login(client)


def test_management_api_move_public_exposure_confirmation(app_client):
    client, _store, runtime, _settings = app_client
    connect_app(client, runtime)
    create_share(client, "public-dest")
    blocked = client.post(
        "/api/v1/google-drive/items/move",
        json={"file_ids": ["file2"], "destination_id": "public-dest"},
    )
    assert blocked.status_code == 409
    assert (
        blocked.json()["code"] == "GOOGLE_DRIVE_PUBLIC_EXPOSURE_CONFIRMATION_REQUIRED"
    )
    allowed = client.post(
        "/api/v1/google-drive/items/move",
        json={
            "file_ids": ["file2"],
            "destination_id": "public-dest",
            "allow_public_exposure": True,
        },
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["results"][0]["status"] == "moved"


async def test_move_into_nested_public_folder_needs_confirmation(google):
    service, _runtime, transport, _settings = google
    await connect(service)
    await service.create_share(
        "shared1", expires_at=None, label="", token_factory=factory
    )
    with pytest.raises(GoogleDriveError) as error:
        await service.move(["file2"], "shared2")
    assert error.value.code == "GOOGLE_DRIVE_PUBLIC_EXPOSURE_CONFIRMATION_REQUIRED"
    assert transport.files["file2"]["parents"] == ["folder2"]
    moved = await service.move(["file2"], "shared2", allow_public_exposure=True)
    assert moved[0]["status"] == "moved"
