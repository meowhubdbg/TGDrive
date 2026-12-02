from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import tgdrive.transfers.manager as manager_module
from tgdrive.storage.store import DriveStore
from tgdrive.transfers.file_hosts import FileHostError, HostFile, HostManifest
from tgdrive.transfers.manager import TransferManager
from tgdrive.transfers.remote import RemoteClient
from tgdrive.transfers.tasks import TransferRegistry, TransferStatus

MG_WWW = "https://" + "me" + "ga.nz"
SECRET_KEY = base64.urlsafe_b64encode(bytes(range(16))).decode().rstrip("=")
URL = f"{MG_WWW}/folder/Root1234#{SECRET_KEY}"


class FakeSession:
    async def request(self, method, url, **kwargs):  # pragma: no cover
        raise AssertionError(url)

    async def close(self):
        pass


def quota_error(retry_after=None):
    try:
        return FileHostError("quota", retry_after=retry_after)
    except TypeError:  # contract attribute without constructor support
        error = FileHostError("quota")
        error.retry_after = retry_after
        return error


def make_manager(tmp_path):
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
    remote = RemoteClient(session=FakeSession())
    manager = TransferManager(
        settings=settings, pool=None, store=store, remote=remote, registry=registry
    )
    return manager, registry, settings


def single_manifest(size=5):
    return HostManifest(
        "mega",
        "file",
        "a.txt",
        files=[HostFile(name="a.txt", size=size, locator="File1234")],
        folders=[],
    )


def install(manager, registry, manifest_fn, download_fn, uploaded=None):
    manager.file_hosts.manifest = manifest_fn
    manager.file_hosts.download_file = download_fn

    async def fake_enqueue(local_path, destination, file_name, size, **kwargs):
        if uploaded is not None:
            uploaded.append((destination, file_name))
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


def simple_download(content=b"abcde"):
    async def fake_download(source, item, output_dir, **kwargs):
        assert kwargs["partial_path"] == Path(output_dir) / "0.part"
        path = Path(output_dir) / item.name
        path.write_bytes(content[: item.size])
        return SimpleNamespace(path=path, filename=item.name, size=item.size)

    return fake_download


class WaitCapture:
    """Record quota/retry waits instead of sleeping; snapshot via callback."""

    def __init__(self, on_wait=None):
        self.delays = []
        self.on_wait = on_wait

    async def wait(self, delay, cancel_event):
        self.delays.append(delay)
        if self.on_wait is not None:
            self.on_wait(delay)


def small_quota_constants(monkeypatch, *, initial=0.01, maximum=0.04, after=1.0):
    monkeypatch.setattr(manager_module, "QUOTA_RETRY_INITIAL_SECONDS", initial)
    monkeypatch.setattr(manager_module, "QUOTA_RETRY_MAX_SECONDS", maximum)
    monkeypatch.setattr(manager_module, "QUOTA_RETRY_AFTER_MAX_SECONDS", after)


async def direct_record(
    manager,
    registry,
    settings,
    *,
    transfer_id="quota-job",
    phase="quota_wait",
    current=0,
    total=0,
    context_extra=None,
):
    staging_dir = settings.resolved_cache_dir / "file-hosts" / transfer_id
    context = dict(
        kind="file_host",
        source_kind="mega",
        encrypted_source=manager._encrypt_file_host_source(URL, "hunter2"),
        destination="/",
        name="Root",
        file_host_total_files=0,
        file_host_completed_files=0,
        file_host_skipped_files=0,
        file_host_failed_files=0,
        file_host_errors=[],
        file_host_completed_keys=[],
        staging_directory=str(staging_dir),
        staging_size=0,
        staging_written=0,
    )
    context.update(context_extra or {})
    record = await registry.create(
        phase, total=total, transfer_id=transfer_id, context=context
    )
    await registry.update(
        record.id, status=TransferStatus.RUNNING, phase=phase, current=current
    )
    return record, staging_dir


async def wait_for_phase(record, phase):
    for _ in range(200):
        if record.phase == phase:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"phase stayed {record.phase!r}, wanted {phase!r}")


@pytest.mark.asyncio
async def test_quota_before_download_then_success(tmp_path, monkeypatch):
    small_quota_constants(monkeypatch)
    manager, registry, _settings = make_manager(tmp_path)
    manifest = single_manifest()
    calls = {"manifest": 0, "download": 0}

    async def fake_manifest(parsed, password=None, cancel_event=None):
        calls["manifest"] += 1
        if calls["manifest"] == 1:
            raise quota_error()
        return manifest

    async def fake_download(source, item, output_dir, **kwargs):
        calls["download"] += 1
        return await simple_download()(source, item, output_dir, **kwargs)

    install(manager, registry, fake_manifest, fake_download)
    capture = WaitCapture()
    manager._file_host_wait = capture.wait
    record = await manager.start_remote(
        url=URL, destination="/", filename="Root", password="hunter2"
    )
    await record.task
    assert record.status is TransferStatus.COMPLETED
    assert calls == {"manifest": 2, "download": 1}
    assert capture.delays == [0.01]
    files = record.as_dict()["file_host_files"]
    assert files["completed"] == 1 and files["failed"] == 0
    snapshot = json.dumps(record.as_dict()) + json.dumps(
        registry.history_snapshot(record)
    )
    assert SECRET_KEY not in snapshot and "hunter2" not in snapshot


@pytest.mark.asyncio
async def test_quota_mid_download_keeps_partial_and_resumes(tmp_path, monkeypatch):
    small_quota_constants(monkeypatch)
    manager, registry, settings = make_manager(tmp_path)
    manifest = single_manifest(size=5)
    calls = {"download": 0}
    holder = {}
    snapshots = []

    async def fake_manifest(parsed, password=None, cancel_event=None):
        return manifest

    async def fake_download(source, item, output_dir, **kwargs):
        calls["download"] += 1
        partial_path = kwargs["partial_path"]
        assert partial_path == Path(output_dir) / "0.part"
        if calls["download"] == 1:
            partial_path.write_bytes(b"ab")
            await kwargs["progress"](2, 5)
            raise quota_error()
        # Resume: the partial from the quota failure is still there.
        assert partial_path.read_bytes() == b"ab"
        assert holder["record"].context["staging_written"] == 2
        path = Path(output_dir) / item.name
        path.write_bytes(partial_path.read_bytes() + b"cde")
        await kwargs["progress"](5, 5)
        return SimpleNamespace(path=path, filename=item.name, size=5)

    install(manager, registry, fake_manifest, fake_download)

    def snapshot(delay):
        record = holder["record"]
        snapshots.append(
            dict(
                delay=delay,
                phase=record.phase,
                current=record.current,
                total=record.total,
                staging_size=record.context["staging_size"],
                staging_written=record.context["staging_written"],
                quota_attempt=record.context["quota_attempt"],
                quota_retry_at=record.context["quota_retry_at"],
                public=record.as_dict(),
            )
        )

    capture = WaitCapture(snapshot)
    manager._file_host_wait = capture.wait
    record = await manager.start_remote(
        url=URL, destination="/", filename="Root", password="hunter2"
    )
    holder["record"] = record
    await record.task
    assert record.status is TransferStatus.COMPLETED
    assert calls["download"] == 2
    assert len(snapshots) == 1
    snap = snapshots[0]
    assert snap["phase"] == "quota_wait"
    assert (snap["current"], snap["total"]) == (2, 5)
    assert (snap["staging_size"], snap["staging_written"]) == (5, 2)
    assert snap["quota_attempt"] == 1
    assert snap["public"]["retry_at"] == snap["quota_retry_at"]
    assert snap["public"]["quota_attempt"] == 1
    assert "source_attempt" not in snap["public"]
    assert "source_max_attempts" not in snap["public"]
    assert SECRET_KEY not in json.dumps(snap["public"])
    files = record.as_dict()["file_host_files"]
    assert files["completed"] == 1 and files["failed"] == 0
    assert not (settings.resolved_cache_dir / "file-hosts" / record.id).exists()


@pytest.mark.asyncio
async def test_quota_backoff_and_retry_after(tmp_path, monkeypatch):
    small_quota_constants(monkeypatch, initial=10.0, maximum=25.0, after=100.0)
    manager, registry, _settings = make_manager(tmp_path)
    manifest = single_manifest()
    retry_afters = [None, 5.0, 1000.0, 30.0]
    attempts = []

    async def fake_manifest(parsed, password=None, cancel_event=None):
        if retry_afters:
            raise quota_error(retry_afters.pop(0))
        return manifest

    install(manager, registry, fake_manifest, simple_download())
    holder = {}

    def snapshot(delay):
        attempts.append(holder["record"].context["quota_attempt"])

    capture = WaitCapture(snapshot)
    manager._file_host_wait = capture.wait
    record = await manager.start_remote(url=URL, destination="/", filename="Root")
    holder["record"] = record
    await record.task
    assert record.status is TransferStatus.COMPLETED
    # 10, doubling to 20 (Retry-After 5 is smaller), capped backoff 25 but
    # Retry-After honoured up to the 100 cap, then 30 over the 25 cap.
    assert capture.delays == [10.0, 20.0, 100.0, 30.0]
    assert attempts == [1, 2, 3, 4]
    assert record.as_dict()["file_host_files"]["failed"] == 0


@pytest.mark.asyncio
async def test_quota_does_not_consume_regular_attempts(tmp_path, monkeypatch):
    small_quota_constants(monkeypatch)
    manager, registry, _settings = make_manager(tmp_path)
    manifest = single_manifest()
    source_attempts = []
    holder = {}
    outcomes = ["quota", "retryable", "retryable", "retryable", "ok"]

    async def fake_manifest(parsed, password=None, cancel_event=None):
        return manifest

    async def fake_download(source, item, output_dir, **kwargs):
        source_attempts.append(holder["record"].context["source_attempt"])
        outcome = outcomes.pop(0)
        if outcome == "quota":
            kwargs["partial_path"].write_bytes(b"a")
            raise quota_error()
        if outcome == "retryable":
            raise FileHostError("unavailable", retryable=True)
        return await simple_download()(source, item, output_dir, **kwargs)

    install(manager, registry, fake_manifest, fake_download)
    capture = WaitCapture()
    manager._file_host_wait = capture.wait
    record = await manager.start_remote(url=URL, destination="/", filename="Root")
    holder["record"] = record
    await record.task
    assert record.status is TransferStatus.COMPLETED
    # The quota retry repeats attempt 1; three retryable errors then succeed
    # on the fourth regular attempt.
    assert source_attempts == [1, 1, 2, 3, 4]
    assert capture.delays == [0.01, 2.0, 4.0, 8.0]
    assert record.as_dict()["file_host_files"]["failed"] == 0


@pytest.mark.asyncio
async def test_cancel_during_quota_wait_cleans_partial(tmp_path):
    manager, registry, settings = make_manager(tmp_path)
    manifest = single_manifest()
    calls = {"download": 0}

    async def fake_manifest(parsed, password=None, cancel_event=None):
        return manifest

    async def fake_download(source, item, output_dir, **kwargs):
        calls["download"] += 1
        kwargs["partial_path"].write_bytes(b"ab")
        raise quota_error()

    install(manager, registry, fake_manifest, fake_download)
    # Real wait with the default 300s backoff: cancellation must be immediate.
    record = await manager.start_remote(url=URL, destination="/", filename="Root")
    await wait_for_phase(record, "quota_wait")
    staging_dir = settings.resolved_cache_dir / "file-hosts" / record.id
    assert (staging_dir / "0.part").read_bytes() == b"ab"
    await registry.cancel(record.id)
    await asyncio.wait_for(record.task, timeout=5)
    assert record.status is TransferStatus.CANCELLED
    assert calls["download"] == 1
    assert not staging_dir.exists()
    assert record.as_dict()["file_host_files"]["failed"] == 0


def two_file_manifest():
    return HostManifest(
        "mega",
        "folder",
        "Root",
        files=[
            HostFile(name="a.txt", size=3, folders=("Root",), locator="File1234"),
            HostFile(name="b.txt", size=5, folders=("Root",), locator="File5678"),
        ],
        folders=[("Root",)],
    )


async def restart_record(manager, registry, settings, *, quota_retry_at):
    manifest = two_file_manifest()
    record, staging_dir = await direct_record(
        manager,
        registry,
        settings,
        current=5,
        total=8,
        context_extra=dict(
            file_host_total_files=2,
            file_host_completed_files=1,
            file_host_completed_keys=[manifest.files[0].completion_key],
            staging_size=5,
            staging_written=2,
            quota_retry_at=quota_retry_at,
            quota_attempt=2,
            file_host_partial_key=manifest.files[1].completion_key,
            file_host_partial_size=5,
        ),
    )
    staging_dir.mkdir(parents=True)
    (staging_dir / "1.part").write_bytes(b"ab")
    return record, staging_dir, manifest


@pytest.mark.asyncio
async def test_restart_future_quota_waits_then_resumes_partial(tmp_path):
    manager, registry, settings = make_manager(tmp_path)
    retry_at = time.time() + 120
    record, staging_dir, manifest = await restart_record(
        manager, registry, settings, quota_retry_at=retry_at
    )
    calls = {"manifest": 0, "download": []}
    snapshots = []

    async def fake_manifest(parsed, password=None, cancel_event=None):
        calls["manifest"] += 1
        return manifest

    async def fake_download(source, item, output_dir, **kwargs):
        calls["download"].append(item.name)
        assert kwargs["partial_path"] == Path(output_dir) / "1.part"
        assert kwargs["partial_path"].read_bytes() == b"ab"
        path = Path(output_dir) / item.name
        path.write_bytes(b"abcde")
        return SimpleNamespace(path=path, filename=item.name, size=5)

    install(manager, registry, fake_manifest, fake_download)

    def snapshot(delay):
        snapshots.append(
            dict(
                delay=delay,
                manifest_calls=calls["manifest"],
                phase=record.phase,
                current=record.current,
                total=record.total,
            )
        )

    capture = WaitCapture(snapshot)
    manager._file_host_wait = capture.wait
    await manager._file_host_pipeline(record)
    assert record.status is TransferStatus.COMPLETED
    # Waited the remaining quota time before any provider attempt, with
    # completed (3) + partial (2) progress preserved.
    assert len(snapshots) == 1
    assert 100 < snapshots[0]["delay"] <= 120
    assert snapshots[0]["manifest_calls"] == 0
    assert snapshots[0]["phase"] == "quota_wait"
    assert (snapshots[0]["current"], snapshots[0]["total"]) == (5, 8)
    assert calls["download"] == ["b.txt"]
    assert (record.current, record.total) == (8, 8)
    assert record.as_dict()["file_host_files"]["completed"] == 2
    assert not staging_dir.exists()


@pytest.mark.asyncio
async def test_restart_past_quota_tries_immediately(tmp_path):
    manager, registry, settings = make_manager(tmp_path)
    record, staging_dir, manifest = await restart_record(
        manager, registry, settings, quota_retry_at=time.time() - 10
    )
    seen = {}

    async def fake_manifest(parsed, password=None, cancel_event=None):
        seen["current"] = record.current
        seen["total"] = record.total
        return manifest

    async def fake_download(source, item, output_dir, **kwargs):
        assert kwargs["partial_path"].read_bytes() == b"ab"
        seen["staging_written"] = record.context["staging_written"]
        path = Path(output_dir) / item.name
        path.write_bytes(b"abcde")
        return SimpleNamespace(path=path, filename=item.name, size=5)

    install(manager, registry, fake_manifest, fake_download)
    capture = WaitCapture()
    manager._file_host_wait = capture.wait
    await manager._file_host_pipeline(record)
    assert record.status is TransferStatus.COMPLETED
    assert capture.delays == []
    # Current was not reset on recovery: completed 3 + partial 2.
    assert (seen["current"], seen["total"]) == (5, 8)
    assert seen["staging_written"] == 2
    assert (record.current, record.total) == (8, 8)
    assert not staging_dir.exists()


@pytest.mark.asyncio
async def test_shutdown_cancelled_error_preserves_partial(tmp_path):
    manager, registry, settings = make_manager(tmp_path)
    manifest = single_manifest()
    record, staging_dir = await direct_record(
        manager, registry, settings, phase="downloading", current=0, total=5
    )

    async def fake_manifest(parsed, password=None, cancel_event=None):
        return manifest

    async def fake_download(source, item, output_dir, **kwargs):
        kwargs["partial_path"].write_bytes(b"ab")
        await kwargs["progress"](2, 5)
        raise quota_error()

    install(manager, registry, fake_manifest, fake_download)
    # Real 300s quota wait; cancelling the task without cancel_event is a
    # shutdown, not a manual cancel.
    task = asyncio.create_task(manager._file_host_pipeline(record))
    await wait_for_phase(record, "quota_wait")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert record.status is not TransferStatus.CANCELLED
    assert record.phase == "quota_wait"
    assert (record.current, record.total) == (2, 5)
    assert (staging_dir / "0.part").read_bytes() == b"ab"
    assert record.context["file_host_partial_key"] == manifest.files[0].completion_key
    assert record.context["quota_retry_at"] > time.time()


@pytest.mark.asyncio
async def test_partial_mismatch_discarded_before_download(tmp_path, monkeypatch):
    small_quota_constants(monkeypatch)
    manager, registry, settings = make_manager(tmp_path)
    manifest = single_manifest()
    record, staging_dir = await direct_record(
        manager,
        registry,
        settings,
        phase="downloading",
        current=0,
        total=5,
        context_extra=dict(
            staging_size=99,
            staging_written=4,
            file_host_partial_key="Root/OtherFile",
            file_host_partial_size=99,
        ),
    )
    staging_dir.mkdir(parents=True)
    (staging_dir / "0.part").write_bytes(b"old!")
    (staging_dir / "7.part").write_bytes(b"stale")
    seen = {}

    async def fake_manifest(parsed, password=None, cancel_event=None):
        return manifest

    async def fake_download(source, item, output_dir, **kwargs):
        seen["partial_exists"] = kwargs["partial_path"].exists()
        seen["staging_written"] = record.context["staging_written"]
        seen["staging_size"] = record.context["staging_size"]
        seen["key"] = record.context["file_host_partial_key"]
        seen["size"] = record.context["file_host_partial_size"]
        return await simple_download()(source, item, output_dir, **kwargs)

    install(manager, registry, fake_manifest, fake_download)
    capture = WaitCapture()
    manager._file_host_wait = capture.wait
    await manager._file_host_pipeline(record)
    assert record.status is TransferStatus.COMPLETED
    assert seen == {
        "partial_exists": False,
        "staging_written": 0,
        "staging_size": 5,
        "key": manifest.files[0].completion_key,
        "size": 5,
    }
    assert not staging_dir.exists()
