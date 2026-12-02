"""Backup compatibility for the google_drive_shares collection.

New snapshots include the collection; snapshots written before Google
Drive sharing (no google_drive_shares anywhere) still decode, with the
collection treated as empty.  Synthetic Mongo double only.
"""

from __future__ import annotations

import hashlib
import os
import zlib
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

from bson import json_util
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from tests.support.mongo_fixtures import FakeMongoBackend
from tgdrive.recovery import recovery_file
from tgdrive.recovery.mongo_backup import (
    COLLECTIONS,
    MAGIC,
    decode_snapshot,
    write_snapshot,
)
from tgdrive.storage.mongo_store import MongoStore

KEY = bytes.fromhex("a1" * 32)
SHARE_ROW = {
    "_id": "google_backup1",
    "id": "google_backup1",
    "source": "google_drive",
    "google_id": "file1",
    "requested_id": "file1",
    "type": "file",
    "name": "hello.txt",
    "size": 5,
    "parent_id": "root",
    "parent_name": None,
    "mime_type": "text/plain",
    "token_hash": hashlib.sha256(b"backup-token").hexdigest(),
    "created_at": "2026-12-02T00:00:00Z",
    "expires_at": None,
    "label": "Backup",
}


def make_backend():
    backend = FakeMongoBackend()
    backend.client = SimpleNamespace(
        start_session=Mock(side_effect=lambda **_kwargs: nullcontext(object()))
    )
    store = MongoStore.create(backend, storage_channel=-1001234567890)
    store.add_file("/", "Report.txt", 41, 3)
    return backend, store


def test_new_snapshot_includes_google_drive_shares(tmp_path):
    backend, store = make_backend()
    try:
        backend.db.google_drive_shares.insert_one(dict(SHARE_ROW))
        assert "google_drive_shares" in COLLECTIONS

        captured = recovery_file.capture_database(backend)
        assert captured["google_drive_shares"] == [SHARE_ROW]
        recovery_file.snapshot_catalog(captured)

        path = tmp_path / "snapshot.tgdb"
        _revision, counts, _digest = write_snapshot(backend, path, KEY)
        assert counts["google_drive_shares"] == 1
        decoded = decode_snapshot(path, KEY)
        assert decoded["google_drive_shares"] == [SHARE_ROW]
        assert set(decoded) == set(COLLECTIONS)
    finally:
        store.close()


def encode_legacy_snapshot(records):
    """Frame records exactly like write_snapshot, minus google_drive_shares."""
    legacy = {
        name: rows for name, rows in records.items() if name != "google_drive_shares"
    }
    lines = [
        {
            "format": "tgdrive-mongodb",
            "version": 1,
            "created_at": datetime.now(UTC),
        }
    ]
    for name, rows in legacy.items():
        lines.extend({"collection": name, "document": row} for row in rows)
    lines.append(
        {
            "complete": True,
            "counts": {name: len(rows) for name, rows in legacy.items()},
        }
    )
    content = b"".join(
        (json_util.dumps(line, separators=(",", ":")) + "\n").encode() for line in lines
    )
    nonce = os.urandom(12)
    encryptor = Cipher(algorithms.AES(KEY), modes.GCM(nonce)).encryptor()
    encryptor.authenticate_additional_data(MAGIC)
    ciphertext = encryptor.update(zlib.compress(content)) + encryptor.finalize()
    return MAGIC + nonce + ciphertext + encryptor.tag


def test_old_snapshot_without_google_drive_shares_still_loads(tmp_path):
    backend, store = make_backend()
    try:
        records = recovery_file.capture_database(backend)
        # Recovery-file validation accepts the pre-sharing shape and
        # restores the collection as empty.
        legacy_records = {
            name: rows
            for name, rows in records.items()
            if name != "google_drive_shares"
        }
        catalog = recovery_file.snapshot_catalog(legacy_records)
        assert catalog["revision"] >= 1
        assert legacy_records["google_drive_shares"] == []

        path = tmp_path / "legacy.tgdb"
        path.write_bytes(encode_legacy_snapshot(records))
        decoded = decode_snapshot(path, KEY)
        assert decoded["google_drive_shares"] == []
        assert set(decoded) == set(COLLECTIONS)
        assert decoded["catalog"] == records["catalog"]
        assert decoded["nodes"] == records["nodes"]
    finally:
        store.close()
