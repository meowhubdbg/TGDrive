"""Google Drive share links: creation, public access and scope enforcement.

Everything runs against FakeGoogleTransport and the synthetic Mongo double;
no real Google account, file or network is involved.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from tests.google_drive.test_google_drive import (
    FakeGoogleTransport,
    FakeImportTransfers,
    connect,
)
from tests.support.app_fixtures import FakeRuntime, login, make_settings
from tests.support.app_fixtures import app_client as app_client
from tests.support.mongo_fixtures import FakeMongoBackend, register_test_backend
from tgdrive.google_drive.service import GoogleDriveError, GoogleDriveService
from tgdrive.storage.store import DriveStore
from tgdrive.web.app import create_app
from tgdrive.web.share_links import token_factory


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


def future(days=7):
    return (datetime.now(UTC) + timedelta(days=days)).isoformat()


def share_rows(runtime):
    return runtime.mongo.db.google_drive_shares.find({})


def connect_app(client, runtime, transport=None):
    transport = transport or FakeGoogleTransport()
    runtime.google_drive.transport = transport
    login(client)
    saved = client.put(
        "/api/v1/google-drive/credentials",
        json={
            "client_id": "client-id.apps.googleusercontent.com",
            "client_secret": "secret-123",
        },
    )
    assert saved.status_code == 200, saved.text
    connected = client.post("/api/v1/google-drive/connect", json={})
    assert connected.status_code == 200, connected.text
    state = parse_qs(urlsplit(connected.json()["authorization_url"]).query)["state"][0]
    client.cookies.clear()
    callback = client.get(
        "/api/v1/google-drive/callback",
        params={"code": "auth-code", "state": state},
        follow_redirects=False,
    )
    assert callback.status_code == 303, callback.text
    login(client)
    return transport


def create_share(client, file_id, **overrides):
    payload = {"file_id": file_id, "label": "Test link", "expires_in_days": 7}
    payload.update(overrides)
    response = client.post("/api/v1/google-drive/shares", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


# -- creation ------------------------------------------------------------


async def test_create_file_and_folder_shares_store_only_token_hash(google):
    service, runtime, _transport, _settings = google
    await connect(service)
    expiry = "2999-01-02T05:04:05+02:00"
    file_share = await service.create_share(
        "file1", expires_at=expiry, label="  Hello  ", token_factory=factory
    )
    assert file_share["path"] == "/file1"
    assert file_share["type"] == "file"
    assert file_share["node_id"] == "file1"
    assert file_share["id"].startswith("google_")
    assert file_share["auth"] == factory(file_share["id"])
    assert file_share["label"] == "Hello"
    # Expiry is normalized to UTC.
    assert file_share["expires_at"] == "2999-01-02T03:04:05Z"

    folder_share = await service.create_share(
        "shared1", expires_at=None, label="", token_factory=factory
    )
    assert folder_share["path"] == "/shared1"
    assert folder_share["type"] == "folder"
    assert folder_share["expires_at"] is None

    rows = share_rows(runtime)
    assert len(rows) == 2
    for row, created in zip(rows, [file_share, folder_share], strict=True):
        assert row["token_hash"] == hashlib.sha256(created["auth"].encode()).hexdigest()
        assert created["auth"] not in repr(row)
        assert "auth" not in row and "token" not in row
        assert row["source"] == "google_drive"

    listed = await service.list_shares(token_factory=factory)
    assert {row["id"] for row in listed} == {file_share["id"], folder_share["id"]}
    assert all(row["copyable"] for row in listed)
    assert all("token_hash" not in row and "auth" not in row for row in listed)
    by_id = {row["id"]: row for row in listed}
    assert by_id[file_share["id"]]["path"] == "/file1"
    assert by_id[file_share["id"]]["folder_label"] == "Google Drive"
    # A rotated/unrelated factory can no longer reproduce the token.
    rotated = await service.list_shares(token_factory=lambda identity: "other")
    assert not any(row["copyable"] for row in rotated)
    assert not any(row["copyable"] for row in await service.list_shares())


async def test_create_share_via_shortcut_shares_resolved_target(google):
    service, _runtime, _transport, _settings = google
    await connect(service)
    created = await service.create_share(
        "shortcut-out-folder", expires_at=None, label="", token_factory=factory
    )
    assert created["path"] == "/outside1"
    assert created["type"] == "folder"
    share, _raw, item = await service.authorize_share(
        created["auth"], "outside-file", expected_type="file"
    )
    assert share["google_id"] == "outside1"
    assert item["id"] == "outside-file"


async def test_share_limit_is_100_per_item(google):
    service, runtime, _transport, _settings = google
    await connect(service)
    collection = runtime.mongo.db.google_drive_shares
    for index in range(99):
        collection.insert_one(
            {
                "_id": f"google_seed{index}",
                "id": f"google_seed{index}",
                "google_id": "file1",
                "type": "file",
                "token_hash": hashlib.sha256(f"seed-{index}".encode()).hexdigest(),
            }
        )
    created = await service.create_share(
        "file1", expires_at=None, label="", token_factory=factory
    )
    assert created["path"] == "/file1"
    with pytest.raises(GoogleDriveError) as error:
        await service.create_share(
            "file1", expires_at=None, label="", token_factory=factory
        )
    assert error.value.code == "GOOGLE_DRIVE_SHARE_LIMIT"
    assert error.value.status == 400
    # The limit is per item, not global.
    other = await service.create_share(
        "shared1", expires_at=None, label="", token_factory=factory
    )
    assert other["type"] == "folder"


@pytest.mark.parametrize(
    ("label", "expires_at"),
    [
        ("x" * 81, None),
        ("bad\x01label", None),
        ("ok", "not-a-date"),
        ("ok", "2999-01-01T00:00:00"),  # no timezone
        ("ok", "2000-01-01T00:00:00Z"),  # in the past
    ],
)
async def test_create_share_rejects_invalid_label_and_expiry(google, label, expires_at):
    service, runtime, _transport, _settings = google
    await connect(service)
    with pytest.raises(GoogleDriveError) as error:
        await service.create_share(
            "file1", expires_at=expires_at, label=label, token_factory=factory
        )
    assert error.value.code == "GOOGLE_DRIVE_SHARE_INVALID"
    assert error.value.status == 400
    assert share_rows(runtime) == []


@pytest.mark.parametrize(
    ("file_id", "code"),
    [
        ("trashed1", "GOOGLE_DRIVE_SHARE_INVALID"),
        ("form1", "GOOGLE_DRIVE_UNSUPPORTED"),
        ("missing1", "GOOGLE_DRIVE_NOT_FOUND"),
    ],
)
async def test_create_share_rejects_trashed_unsupported_missing(google, file_id, code):
    service, _runtime, _transport, _settings = google
    await connect(service)
    with pytest.raises(GoogleDriveError) as error:
        await service.create_share(
            file_id, expires_at=None, label="", token_factory=factory
        )
    assert error.value.code == code
    assert "provider detail" not in error.value.detail


async def test_update_and_revoke_share_service(google):
    service, _runtime, _transport, _settings = google
    await connect(service)
    created = await service.create_share(
        "file1", expires_at=future(), label="Before", token_factory=factory
    )
    assert await service.update_share(created["id"], {"label": "After"}) is True
    assert await service.update_share(created["id"], {"expires_at": None}) is True
    row = (await service.list_shares())[0]
    assert row["label"] == "After"
    assert row["expires_at"] is None
    with pytest.raises(GoogleDriveError) as error:
        await service.update_share(created["id"], {"label": "x" * 81})
    assert error.value.code == "GOOGLE_DRIVE_SHARE_INVALID"
    with pytest.raises(GoogleDriveError):
        await service.update_share(
            created["id"], {"expires_at": "2000-01-01T00:00:00Z"}
        )
    assert await service.update_share("google_missing", {"label": "x"}) is False

    assert await service.revoke_share(share_id=created["id"]) is True
    assert await service.list_shares() == []
    assert await service.revoke_share(share_id=created["id"]) is False

    await service.create_share(
        "file1", expires_at=None, label="one", token_factory=factory
    )
    await service.create_share(
        "file1", expires_at=None, label="two", token_factory=factory
    )
    assert await service.revoke_share(path="/file1") is True
    assert await service.list_shares() == []


async def test_selected_share_ambiguity_and_expired_exclusion(google):
    service, runtime, _transport, _settings = google
    await connect(service)
    first = await service.create_share(
        "file1", expires_at=None, label="one", token_factory=factory
    )
    await service.create_share(
        "file1", expires_at=None, label="two", token_factory=factory
    )
    selected = await service.selected_share(share_id=first["id"], token_factory=factory)
    assert selected["label"] == "one"
    assert selected["copyable"] is True
    with pytest.raises(GoogleDriveError) as error:
        await service.selected_share(path="/file1", token_factory=factory)
    assert error.value.code == "GOOGLE_DRIVE_SHARE_AMBIGUOUS"
    assert error.value.status == 409

    runtime.mongo.db.google_drive_shares.update_one(
        {"_id": first["id"]},
        {"$set": {"expires_at": "2000-01-01T00:00:00Z"}},
    )
    assert (
        await service.selected_share(share_id=first["id"], token_factory=factory)
        is None
    )
    remaining = await service.selected_share(path="/file1", token_factory=factory)
    assert remaining["label"] == "two"


async def test_download_link_reuse_label_and_one_day_expiry(google):
    service, runtime, _transport, _settings = google
    await connect(service)
    before = datetime.now(UTC)
    first = await service.download_link(
        "file1", token_factory=factory, base_url="https://drive.example.com/"
    )
    after = datetime.now(UTC)
    assert first["path"] == "/file1"
    parsed = urlsplit(first["url"])
    query = parse_qs(parsed.query)
    assert parsed.path == "/file"
    assert query["path"] == ["/file1"]
    assert query["download"] == ["1"]
    expires = datetime.fromisoformat(first["expires_at"].replace("Z", "+00:00"))
    assert before + timedelta(hours=23) <= expires <= after + timedelta(hours=25)

    second = await service.download_link(
        "file1", token_factory=factory, base_url="https://drive.example.com"
    )
    assert second == first
    rows = [row for row in share_rows(runtime) if row["label"] == "Download link"]
    assert len(rows) == 1

    # After expiry a fresh link replaces the reusable one.
    runtime.mongo.db.google_drive_shares.update_one(
        {"_id": rows[0]["id"]},
        {"$set": {"expires_at": "2000-01-01T00:00:00Z"}},
    )
    third = await service.download_link(
        "file1", token_factory=factory, base_url="https://drive.example.com"
    )
    assert third["url"] != first["url"]
    with pytest.raises(GoogleDriveError) as error:
        await service.download_link(
            "shared1", token_factory=factory, base_url="https://drive.example.com"
        )
    assert error.value.code == "GOOGLE_DRIVE_FOLDER_DOWNLOAD"


# -- public file access ---------------------------------------------------


def test_public_file_share_range_head_download_and_errors(app_client):
    client, _store, runtime, _settings = app_client
    connect_app(client, runtime)
    created = create_share(client, "file1")
    assert created["path"] == "/file1"
    assert created["type"] == "file"
    auth = created["auth"]
    client.cookies.clear()

    response = client.get("/file", params={"path": "/file1", "auth": auth})
    assert response.status_code == 200
    assert response.content == b"hello"
    # Same disposition rules as regular TGDrive /file: text is attachment,
    # only audio/video/safe images (and PDF preview) are inline.
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.headers["accept-ranges"] == "bytes"

    download = client.get(
        "/file", params={"path": "/file1", "auth": auth, "download": "1"}
    )
    assert download.status_code == 200
    assert download.content == b"hello"
    assert download.headers["content-disposition"].startswith("attachment;")
    assert "hello.txt" in download.headers["content-disposition"]

    for range_header, expected, content_range in [
        ("bytes=1-3", b"ell", "bytes 1-3/5"),
        ("bytes=2-", b"llo", "bytes 2-4/5"),
        ("bytes=-2", b"lo", "bytes 3-4/5"),
        ("bytes=0-99", b"hello", "bytes 0-4/5"),
    ]:
        ranged = client.get(
            "/file",
            params={"path": "/file1", "auth": auth},
            headers={"Range": range_header},
        )
        assert ranged.status_code == 206, range_header
        assert ranged.content == expected
        assert ranged.headers["content-range"] == content_range
        assert ranged.headers["content-length"] == str(len(expected))

    head = client.head("/file", params={"path": "/file1", "auth": auth})
    assert head.status_code == 200
    assert head.content == b""
    assert head.headers["content-length"] == "5"
    head_range = client.head(
        "/file",
        params={"path": "/file1", "auth": auth},
        headers={"Range": "bytes=-2"},
    )
    assert head_range.status_code == 206
    assert head_range.headers["content-length"] == "2"
    assert head_range.headers["content-range"] == "bytes 3-4/5"

    unsatisfiable = client.get(
        "/file",
        params={"path": "/file1", "auth": auth},
        headers={"Range": "bytes=99-100"},
    )
    assert unsatisfiable.status_code == 416
    assert unsatisfiable.headers["content-range"] == "bytes */5"
    for malformed in ["bytes=abc", "bytes=1-2,3-4", "items=0-1", "bytes=-"]:
        bad = client.get(
            "/file",
            params={"path": "/file1", "auth": auth},
            headers={"Range": malformed},
        )
        assert bad.status_code == 400, malformed

    # No owner session and no/wrong token: nothing is served.  (A token
    # that matches no Google share falls through to regular authorization,
    # where the unknown Google id is a 404; see the xfail below.)
    for params in [{"path": "/file1"}, {"path": "/file1", "auth": "wrong"}]:
        denied = client.get("/file", params=params)
        assert denied.status_code in {403, 404}
        assert denied.content != b"hello"


def test_public_folder_share_directory_nested_and_descendant_download(app_client):
    client, _store, runtime, _settings = app_client
    connect_app(client, runtime)
    created = create_share(client, "shared1")
    assert created["type"] == "folder"
    auth = created["auth"]
    client.cookies.clear()

    root = client.post(
        "/api/getDirectory", json={"path": "/share_shared1", "auth": auth}
    )
    assert root.status_code == 200, root.text
    body = root.json()
    assert body["auth_home_path"] == "/shared1"
    assert body["data"]["name"] == "Shared Folder"
    contents = body["data"]["contents"]
    assert {
        "shared2",
        "shared-notes",
        "shared-video",
        "shared-image",
        "shared-pdf",
        "shortcut-out",
        "shortcut-out-folder",
    } <= set(contents)
    assert contents["shared2"]["type"] == "folder"
    assert contents["shared-notes"]["path"] == "/shared1"
    assert contents["shared-notes"]["source"] == "google_drive"
    assert "starred" not in contents["shared-notes"]
    assert "googleusercontent" not in root.text
    assert "token_hash" not in root.text

    nested = client.post(
        "/api/getDirectory",
        json={"path": "/share_shared1/shared2", "auth": auth},
    )
    assert nested.status_code == 200, nested.text
    nested_contents = nested.json()["data"]["contents"]
    assert set(nested_contents) == {"shared-file"}
    assert nested_contents["shared-file"]["path"] == "/shared1/shared2"

    descendant = client.get(
        "/file",
        params={"path": "/shared1/shared2/shared-file", "auth": auth, "download": "1"},
    )
    assert descendant.status_code == 200
    assert descendant.content == b"deep-content"
    ranged = client.get(
        "/file",
        params={"path": "/shared1/shared2/shared-file", "auth": auth},
        headers={"Range": "bytes=-7"},
    )
    assert ranged.status_code == 206
    assert ranged.content == b"content"


def test_public_embed_preview_media_poster_thumbnail_file_status(app_client):
    client, _store, runtime, _settings = app_client
    transport = connect_app(client, runtime)
    auth = create_share(client, "shared1")["auth"]
    client.cookies.clear()

    embed = client.get(
        "/api/v1/embed",
        params={"path": "/shared1/shared-notes", "auth": auth},
    )
    assert embed.status_code == 200, embed.text
    assert embed.json()["name"] == "notes.txt"
    assert embed.json()["source"] == "google_drive"
    assert embed.json()["size"] == 18
    assert "googleusercontent" not in embed.text
    assert "token_hash" not in embed.text

    preview = client.get(
        "/api/v1/preview",
        params={"path": "/shared1/shared-notes", "auth": auth},
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["kind"] == "text"
    assert preview.json()["text"] == "hello shared text\n"

    pdf = client.get(
        "/api/v1/preview", params={"path": "/shared1/shared-pdf", "auth": auth}
    )
    assert pdf.status_code == 200, pdf.text
    assert pdf.json()["kind"] == "pdf"
    pdf_query = parse_qs(urlsplit(pdf.json()["url"]).query)
    assert pdf_query["path"] == ["/shared1/shared-pdf"]
    assert pdf_query["preview"] == ["1"]
    assert pdf_query["auth"] == [auth]

    video = client.get(
        "/api/v1/preview", params={"path": "/shared1/shared-video", "auth": auth}
    )
    assert video.json()["kind"] == "video"

    media = client.get(
        "/api/v1/media", params={"path": "/shared1/shared-video", "auth": auth}
    )
    assert media.status_code == 200, media.text
    assert media.json()["original"]["size"] == 10
    assert media.json()["original"]["mime_type"] == "video/mp4"
    assert media.json()["variants"] == []

    for endpoint, file_id in [
        ("/api/v1/thumbnail", "shared-image"),
        ("/api/v1/poster", "shared-video"),
    ]:
        image = client.get(
            endpoint, params={"path": f"/shared1/{file_id}", "auth": auth}
        )
        assert image.status_code == 200, endpoint
        assert image.content == transport.thumbnail_content
        assert image.headers["content-type"].startswith("image/jpeg")
        assert image.headers["etag"]

    missing_thumb = client.get(
        "/api/v1/thumbnail",
        params={"path": "/shared1/shared-notes", "auth": auth},
    )
    assert missing_thumb.status_code == 204

    status = client.get(
        "/api/v1/file-status",
        params={
            "path": "/shared1/shared-video",
            "auth": auth,
            "request_id": "req123",
        },
    )
    assert status.status_code == 200, status.text
    assert status.json() == {
        "queue": None,
        "size": 10,
        "phase": None,
        "code": None,
        "retry_after": None,
    }


def test_public_google_doc_preview_exports_text(app_client):
    client, _store, runtime, _settings = app_client
    connect_app(client, runtime)
    auth = create_share(client, "doc1")["auth"]
    client.cookies.clear()
    preview = client.get("/api/v1/preview", params={"path": "/doc1", "auth": auth})
    assert preview.status_code == 200, preview.text
    assert preview.json()["kind"] == "text"
    assert preview.json()["text"] == "Report body text\n"
    download = client.get(
        "/file", params={"path": "/doc1", "auth": auth, "download": "1"}
    )
    assert download.status_code == 200
    assert download.content == b"docx-bytes"
    assert "Report.docx" in download.headers["content-disposition"]


# -- scope escape ----------------------------------------------------------


def test_file_token_cannot_open_other_files(app_client):
    client, _store, runtime, _settings = app_client
    connect_app(client, runtime)
    auth = create_share(client, "file1")["auth"]
    client.cookies.clear()
    for path in ["/file2", "/doc1", "/shared1/shared-notes", "/outside-file"]:
        assert (
            client.get("/file", params={"path": path, "auth": auth}).status_code == 403
        ), path
        assert (
            client.get("/api/v1/embed", params={"path": path, "auth": auth}).status_code
            == 403
        ), path
        assert (
            client.get(
                "/api/v1/preview", params={"path": path, "auth": auth}
            ).status_code
            == 403
        ), path
    # A file token is not a folder token either.
    directory = client.post(
        "/api/getDirectory", json={"path": "/share_file1", "auth": auth}
    )
    assert directory.status_code == 403


def test_folder_token_cannot_open_outside_ids(app_client):
    client, _store, runtime, _settings = app_client
    connect_app(client, runtime)
    auth = create_share(client, "shared1")["auth"]
    client.cookies.clear()
    for path in [
        "/outside-file",
        "/outside1/outside-file",
        "/shared1/outside-file",
        "/file1",
        "/folder1/file1",
    ]:
        response = client.get("/file", params={"path": path, "auth": auth})
        assert response.status_code == 403, path
        assert b"outside-secret" not in response.content
    directory = client.post(
        "/api/getDirectory", json={"path": "/share_shared1/outside1", "auth": auth}
    )
    assert directory.status_code == 403
    for endpoint in [
        "/api/v1/embed",
        "/api/v1/preview",
        "/api/v1/media",
        "/api/v1/thumbnail",
        "/api/v1/poster",
    ]:
        response = client.get(endpoint, params={"path": "/outside-file", "auth": auth})
        assert response.status_code == 403, endpoint
    status = client.get(
        "/api/v1/file-status",
        params={"path": "/outside-file", "auth": auth, "request_id": "req123"},
    )
    assert status.status_code == 403


def test_shortcut_inside_shared_folder_only_via_chain(app_client):
    client, _store, runtime, _settings = app_client
    connect_app(client, runtime)
    auth = create_share(client, "shared1")["auth"]
    client.cookies.clear()

    # Through the shortcut itself / a valid shortcut chain: allowed.
    direct = client.get("/file", params={"path": "/shared1/shortcut-out", "auth": auth})
    assert direct.status_code == 200
    assert direct.content == b"outside-secret"
    chained = client.get(
        "/file",
        params={"path": "/shared1/shortcut-out-folder/outside-file", "auth": auth},
    )
    assert chained.status_code == 200
    assert chained.content == b"outside-secret"
    directory = client.post(
        "/api/getDirectory",
        json={"path": "/share_shared1/shortcut-out-folder", "auth": auth},
    )
    assert directory.status_code == 200, directory.text
    assert set(directory.json()["data"]["contents"]) == {"outside-file"}

    # The target ID alone, or with a fabricated chain, stays forbidden.
    for path in [
        "/outside-file",
        "/outside1/outside-file",
        "/shared1/outside-file",
        "/shared1/shortcut-out/outside-file",
        "/shared1/shared2/outside-file",
    ]:
        response = client.get("/file", params={"path": path, "auth": auth})
        assert response.status_code == 403, path
        assert b"outside-secret" not in response.content


# -- expiry / revoke enforcement ------------------------------------------


def test_expiry_and_revoke_enforced_on_every_public_request(app_client):
    client, _store, runtime, _settings = app_client
    connect_app(client, runtime)
    created = create_share(client, "shared1")
    auth = created["auth"]
    client.cookies.clear()

    def public_statuses():
        return [
            client.get(
                "/file", params={"path": "/shared1/shared-notes", "auth": auth}
            ).status_code,
            client.get(
                "/file",
                params={"path": "/shared1/shared-notes", "auth": auth},
                headers={"Range": "bytes=0-1"},
            ).status_code,
            client.head(
                "/file", params={"path": "/shared1/shared-notes", "auth": auth}
            ).status_code,
            client.post(
                "/api/getDirectory",
                json={"path": "/share_shared1", "auth": auth},
            ).status_code,
            client.get(
                "/api/v1/embed",
                params={"path": "/shared1/shared-notes", "auth": auth},
            ).status_code,
            client.get(
                "/api/v1/preview",
                params={"path": "/shared1/shared-notes", "auth": auth},
            ).status_code,
        ]

    assert public_statuses() == [200, 206, 200, 200, 200, 200]

    runtime.mongo.db.google_drive_shares.update_one(
        {"_id": created["id"]},
        {"$set": {"expires_at": "2000-01-01T00:00:00Z"}},
    )
    assert public_statuses() == [403] * 6

    # Restoring a future expiry revives the same link; revoking kills it.
    runtime.mongo.db.google_drive_shares.update_one(
        {"_id": created["id"]}, {"$set": {"expires_at": future()}}
    )
    assert public_statuses() == [200, 206, 200, 200, 200, 200]
    login(client)
    revoked = client.request(
        "DELETE", "/api/v1/shares", json={"share_id": created["id"]}
    )
    assert revoked.status_code == 200, revoked.text
    client.cookies.clear()
    # Revoked: every request is denied (403 while the row exists/expired;
    # after deletion the unknown token falls through to regular auth).
    assert all(status in {403, 404} for status in public_statuses())


# -- Shared Links merge ----------------------------------------------------


def test_shared_links_merge_copy_download_link_and_revoke(app_client):
    client, store, runtime, settings = app_client
    connect_app(client, runtime)
    regular = store.add_file("/", "regular.txt", 4242, 5)
    regular_share = client.post(
        "/api/v1/shares",
        json={"path": "/" + regular["id"], "label": "Regular", "expires_in_days": 7},
    )
    assert regular_share.status_code == 201, regular_share.text
    google_share = create_share(client, "file1", label="Google file")
    assert google_share["auth"] == token_factory(settings)(google_share["id"])

    listed = client.get("/api/v1/shares")
    assert listed.status_code == 200, listed.text
    shares = listed.json()["shares"]
    google_rows = [row for row in shares if row.get("source") == "google_drive"]
    regular_rows = [row for row in shares if row.get("source") == "tgdrive"]
    assert [row["id"] for row in google_rows] == [google_share["id"]]
    assert google_rows[0]["path"] == "/file1"
    assert google_rows[0]["label"] == "Google file"
    assert google_rows[0]["copyable"] is True
    assert [row["label"] for row in regular_rows] == ["Regular"]
    assert "token_hash" not in listed.text

    copied = client.post("/api/v1/shares/link", json={"share_id": google_share["id"]})
    assert copied.status_code == 200, copied.text
    assert copied.json()["auth"] == google_share["auth"]
    assert copied.json()["path"] == "/file1"
    assert copied.json()["source"] == "google_drive"
    copied_by_path = client.post("/api/v1/shares/link", json={"path": "/file1"})
    assert copied_by_path.status_code == 200, copied_by_path.text
    assert copied_by_path.json()["auth"] == google_share["auth"]

    # Download-link reuse through the regular endpoint and the Google one.
    first = client.post("/api/v1/download-links", json={"path": "/file1"})
    assert first.status_code == 200, first.text
    second = client.post("/api/v1/download-links", json={"path": "/file1"})
    assert second.json() == first.json()
    google_endpoint = client.post(
        "/api/v1/google-drive/download-links", json={"file_id": "file1"}
    )
    assert google_endpoint.status_code == 200, google_endpoint.text
    assert google_endpoint.json()["url"] == first.json()["url"]
    expires = datetime.fromisoformat(first.json()["expires_at"].replace("Z", "+00:00"))
    assert timedelta(hours=23) <= expires - datetime.now(UTC) <= timedelta(hours=25)
    download_rows = [
        row
        for row in client.get("/api/v1/shares").json()["shares"]
        if row.get("label") == "Download link"
    ]
    assert len(download_rows) == 1
    assert download_rows[0]["source"] == "google_drive"

    # The download URL itself works without an owner session.
    query = parse_qs(urlsplit(first.json()["url"]).query)
    client.cookies.clear()
    downloaded = client.get(
        "/file",
        params={
            "path": query["path"][0],
            "auth": query["auth"][0],
            "download": query["download"][0],
        },
    )
    assert downloaded.status_code == 200
    assert downloaded.content == b"hello"
    login(client)

    # Edit label/expiry through the regular Shared Links API.
    edited = client.patch(
        "/api/v1/shares",
        json={
            "share_id": google_share["id"],
            "label": "Edited",
            "expires_at": future(30),
        },
    )
    assert edited.status_code == 200, edited.text
    row = next(
        row
        for row in client.get("/api/v1/shares").json()["shares"]
        if row["id"] == google_share["id"]
    )
    assert row["label"] == "Edited"
    cleared = client.patch(
        "/api/v1/shares",
        json={"share_id": google_share["id"], "label": "Edited", "expires_at": None},
    )
    assert cleared.status_code == 200, cleared.text
    row = next(
        row
        for row in client.get("/api/v1/shares").json()["shares"]
        if row["id"] == google_share["id"]
    )
    assert row["expires_at"] is None

    # Revoke through the regular API; the public link dies immediately.
    revoked = client.request(
        "DELETE", "/api/v1/shares", json={"share_id": google_share["id"]}
    )
    assert revoked.status_code == 200, revoked.text
    assert google_share["id"] not in {
        row["id"] for row in client.get("/api/v1/shares").json()["shares"]
    }
    client.cookies.clear()
    denied = client.get(
        "/file", params={"path": "/file1", "auth": google_share["auth"]}
    )
    assert denied.status_code in {403, 404}
    assert denied.content != b"hello"


def test_create_share_api_validation(app_client):
    client, _store, runtime, _settings = app_client
    connect_app(client, runtime)
    past = client.post(
        "/api/v1/google-drive/shares",
        json={"file_id": "file1", "expires_at": "2000-01-01T00:00:00Z"},
    )
    assert past.status_code == 400
    assert past.json()["code"] == "GOOGLE_DRIVE_SHARE_INVALID"
    long_label = client.post(
        "/api/v1/google-drive/shares",
        json={"file_id": "file1", "label": "x" * 81},
    )
    assert long_label.status_code == 422
    trashed = client.post("/api/v1/google-drive/shares", json={"file_id": "trashed1"})
    assert trashed.status_code == 400
    assert trashed.json()["code"] == "GOOGLE_DRIVE_SHARE_INVALID"


# -- demo read-only ---------------------------------------------------------


def test_demo_read_only_blocks_google_share_writes_and_management(
    tmp_path, monkeypatch
):
    settings = make_settings(tmp_path)
    settings.demo_mode = True
    store = DriveStore.create(tmp_path / "drive.json")
    runtime = FakeRuntime(store)
    register_test_backend(monkeypatch, settings, runtime.mongo)
    # An existing Google share row, as if created before demo mode.
    runtime.mongo.db.google_drive_shares.insert_one(
        {
            "_id": "google_demo1",
            "id": "google_demo1",
            "source": "google_drive",
            "google_id": "file1",
            "type": "file",
            "name": "hello.txt",
            "label": "Demo",
            "token_hash": hashlib.sha256(b"demo-token").hexdigest(),
            "created_at": "2026-12-02T00:00:00Z",
            "expires_at": None,
        }
    )
    app = create_app(settings, runtime=runtime)
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        attempts = [
            client.post("/api/v1/google-drive/shares", json={"file_id": "file1"}),
            client.patch(
                "/api/v1/shares",
                json={"share_id": "google_demo1", "label": "Nope"},
            ),
            client.request(
                "DELETE", "/api/v1/shares", json={"share_id": "google_demo1"}
            ),
            client.post("/api/v1/download-links", json={"path": "/file1"}),
            client.post(
                "/api/v1/google-drive/download-links", json={"file_id": "file1"}
            ),
            client.post(
                "/api/v1/google-drive/folders",
                json={"parent_id": "root", "name": "Nope"},
            ),
            client.patch(
                "/api/v1/google-drive/files/file1/rename", json={"name": "x.txt"}
            ),
            client.post(
                "/api/v1/google-drive/items/star",
                json={"file_ids": ["file1"], "starred": True},
            ),
            client.post(
                "/api/v1/google-drive/items/move",
                json={"file_ids": ["file1"], "destination_id": "dest1"},
            ),
            client.post(
                "/api/v1/google-drive/items/copy", json={"file_ids": ["file1"]}
            ),
            client.post(
                "/api/v1/google-drive/items/trash", json={"file_ids": ["file1"]}
            ),
            client.post(
                "/api/v1/google-drive/items/restore",
                json={"file_ids": ["trashed1"]},
            ),
            client.post(
                "/api/v1/google-drive/items/delete",
                json={"file_ids": ["trashed1"]},
            ),
            client.post(
                "/api/v1/google-drive/uploads",
                params={"folder_id": "root", "name": "x.txt"},
                content=b"data",
            ),
            client.get("/api/v1/google-drive/files"),
        ]
        for response in attempts:
            assert response.status_code == 403, response.text
            assert response.json()["code"] == "DEMO_MODE_READ_ONLY", response.text
        # The seeded share was neither edited nor revoked.
        rows = runtime.mongo.db.google_drive_shares.find({})
        assert len(rows) == 1
        assert rows[0]["label"] == "Demo"


def test_revoked_google_share_returns_403_invalid_link(app_client):
    client, _store, runtime, _settings = app_client
    connect_app(client, runtime)
    created = create_share(client, "file1")
    revoked = client.request(
        "DELETE", "/api/v1/shares", json={"share_id": created["id"]}
    )
    assert revoked.status_code == 200, revoked.text
    client.cookies.clear()
    response = client.get("/file", params={"path": "/file1", "auth": created["auth"]})
    assert response.status_code == 403


def test_moving_or_trashing_descendant_ends_public_access(app_client):
    client, _store, runtime, _settings = app_client
    transport = connect_app(client, runtime)
    auth = create_share(client, "shared1")["auth"]

    moved = client.post(
        "/api/v1/google-drive/items/move",
        json={"file_ids": ["shared-notes"], "destination_id": "dest1"},
    )
    assert moved.status_code == 200, moved.text
    trashed = client.post(
        "/api/v1/google-drive/items/trash", json={"file_ids": ["shared-file"]}
    )
    assert trashed.status_code == 200, trashed.text
    assert transport.files["shared-file"]["trashed"] is True

    client.cookies.clear()
    for path in ["/shared1/shared-notes", "/shared1/shared2/shared-file"]:
        response = client.get("/file", params={"path": path, "auth": auth})
        assert response.status_code == 403, path
    # The folder link itself is still alive for the remaining children.
    directory = client.post(
        "/api/getDirectory", json={"path": "/share_shared1", "auth": auth}
    )
    assert directory.status_code == 200
    assert "shared-notes" not in directory.json()["data"]["contents"]
    # A folder token cannot be used as a file download for the folder.
    assert (
        client.get("/file", params={"path": "/shared1", "auth": auth}).status_code
        == 403
    )


def test_expired_share_copy_link_is_gone(app_client):
    client, _store, runtime, _settings = app_client
    connect_app(client, runtime)
    created = create_share(client, "file1")
    runtime.mongo.db.google_drive_shares.update_one(
        {"_id": created["id"]},
        {"$set": {"expires_at": "2000-01-01T00:00:00Z"}},
    )
    copied = client.post("/api/v1/shares/link", json={"share_id": created["id"]})
    assert copied.status_code == 410
    # Expired rows still show in Shared Links so they can be cleaned up.
    rows = client.get("/api/v1/shares").json()["shares"]
    assert created["id"] in {row["id"] for row in rows}
