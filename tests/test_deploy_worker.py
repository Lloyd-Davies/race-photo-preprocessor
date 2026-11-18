"""Tests for DeployWorker QThread — upload order and skip logic."""
from __future__ import annotations

from pathlib import Path

import pytest
from pytestqt.plugin import QtBot  # type: ignore[import]

import preprocessor.config as cfg
import preprocessor.store_api as store_api
from preprocessor.workers.deploy_worker import DeployWorker


@pytest.fixture(autouse=True)
def _checksum_transport_for_existing_worker_tests(monkeypatch):
    # These tests exercise worker ordering/resume using fake server records.
    # Dedicated integrity tests cover the real checksum transport and corruption.
    def verify(base, token, event, kind, path, expected):
        statuses = store_api.get_photo_upload_statuses(base, token, event)
        return 'matching' if store_api.upload_status_has_kind(statuses.get(path.stem), kind) else 'missing'
    monkeypatch.setattr(store_api, 'verify_photo', verify)
    monkeypatch.setattr(store_api, 'verify_photos', lambda base, token, event, items: [verify(base, token, event, kind, path, expected) for kind, path, expected in items])


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_jpeg(path: Path) -> None:
    """Write a minimal valid JPEG (1×1 white pixel)."""
    from PIL import Image
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (1, 1), color=(255, 255, 255)).save(str(path), format="JPEG")


def _seed_event_files(root: Path, slug: str, ids: list[str]) -> None:
    """Create proof + original JPEG stubs for each photo id."""
    for pid in ids:
        _make_jpeg(root / "proofs" / slug / f"{pid}.jpg")
        _make_jpeg(root / "originals" / slug / f"{pid}.jpg")


def _patch_cfg(monkeypatch, tmp_path: Path, slug: str = "test-event") -> None:
    monkeypatch.setattr(cfg, "get_store_url", lambda: "http://fake-store")
    monkeypatch.setattr(cfg, "get_admin_credential", lambda: "testtoken")
    monkeypatch.setattr(cfg, "get_event_slug", lambda: slug)
    monkeypatch.setattr(cfg, "get_output_root", lambda: str(tmp_path))


def _wait_thread_stopped(worker: DeployWorker) -> None:
    assert worker.wait(5_000), "worker thread did not stop in time"


# ── Tests ─────────────────────────────────────────────────────────────────────


def test_proofs_uploaded_before_originals(
    qtbot: QtBot,
    monkeypatch,
    tmp_path: Path,
) -> None:
    """Proof files must be uploaded before their corresponding originals."""
    slug = "event-order"
    _patch_cfg(monkeypatch, tmp_path, slug)
    _seed_event_files(tmp_path, slug, ["img001", "img002"])

    monkeypatch.setattr(store_api, "find_event_id_by_slug", lambda *_: 1)
    upload_calls: list[tuple[str, str]] = []  # (photo_id, kind)

    def fake_upload(_base_url, _token, _event_id, photo_id, kind, _path):
        upload_calls.append((photo_id, kind))
        return {}

    def fake_statuses(_base_url, _token, _event_id, photo_ids=None):
        if not upload_calls:
            return {}
        ids = set(photo_ids or ["img001", "img002"])
        return {
            pid: store_api.PhotoUploadStatus(pid, True, True, True, "READY")
            for pid in ids
        }

    monkeypatch.setattr(store_api, "get_photo_upload_statuses", fake_statuses)
    monkeypatch.setattr(store_api, "upload_photo", fake_upload)

    worker = DeployWorker(upload_originals=True, upload_proofs=True, upload_bibs=False)

    with qtbot.waitSignal(worker.finished, timeout=15_000) as blocker:
        worker.start()

    _wait_thread_stopped(worker)

    success, _ = blocker.args
    assert success, "Worker should finish successfully"

    kinds = [kind for _, kind in upload_calls]
    # All proof uploads must precede any original upload
    last_proof_idx = max((i for i, k in enumerate(kinds) if k == "proof"), default=-1)
    first_orig_idx = min((i for i, k in enumerate(kinds) if k == "original"), default=len(kinds))
    assert last_proof_idx < first_orig_idx, (
        f"Expected all proofs before originals; got order: {kinds}"
    )


def test_already_uploaded_photos_skipped(
    qtbot: QtBot,
    monkeypatch,
    tmp_path: Path,
) -> None:
    """Photos whose stem is in get_uploaded_photo_ids are not re-uploaded."""
    slug = "event-skip"
    _patch_cfg(monkeypatch, tmp_path, slug)
    _seed_event_files(tmp_path, slug, ["img001", "img002", "img003"])

    monkeypatch.setattr(store_api, "find_event_id_by_slug", lambda *_: 2)
    upload_calls: list[str] = []

    def fake_upload(_base, _tok, _eid, photo_id, kind, _path):
        upload_calls.append(photo_id)
        return {}

    def fake_statuses(_base_url, _token, _event_id, photo_ids=None):
        ids = set(photo_ids or ["img001", "img002"])
        if upload_calls:
            ids.update(upload_calls)
        return {
            pid: store_api.PhotoUploadStatus(pid, True, True, True, "READY")
            for pid in ids
        }

    monkeypatch.setattr(store_api, "get_photo_upload_statuses", fake_statuses)
    monkeypatch.setattr(store_api, "upload_photo", fake_upload)

    worker = DeployWorker(upload_originals=True, upload_proofs=True, upload_bibs=False)

    with qtbot.waitSignal(worker.finished, timeout=15_000) as blocker:
        worker.start()

    _wait_thread_stopped(worker)

    success, _ = blocker.args
    assert success

    # Only img003 should have been uploaded
    assert set(upload_calls) == {"img003"}
    assert "img001" not in upload_calls
    assert "img002" not in upload_calls


def test_deploy_worker_missing_store_url_aborts(
    qtbot: QtBot,
    monkeypatch,
    tmp_path: Path,
) -> None:
    """Worker emits finished(False, ...) immediately when store URL is empty."""
    monkeypatch.setattr(cfg, "get_store_url", lambda: "")
    monkeypatch.setattr(cfg, "get_admin_credential", lambda: "tok")
    monkeypatch.setattr(cfg, "get_event_slug", lambda: "ev")
    monkeypatch.setattr(cfg, "get_output_root", lambda: str(tmp_path))

    worker = DeployWorker()

    with qtbot.waitSignal(worker.finished, timeout=5_000) as blocker:
        worker.start()

    _wait_thread_stopped(worker)

    success, message = blocker.args
    assert not success
    assert "URL" in message or "required" in message.lower()


def test_deploy_worker_missing_slug_aborts(
    qtbot: QtBot,
    monkeypatch,
    tmp_path: Path,
) -> None:
    """Worker emits finished(False, ...) when event slug is empty."""
    monkeypatch.setattr(cfg, "get_store_url", lambda: "http://store")
    monkeypatch.setattr(cfg, "get_admin_credential", lambda: "tok")
    monkeypatch.setattr(cfg, "get_event_slug", lambda: "")
    monkeypatch.setattr(cfg, "get_output_root", lambda: str(tmp_path))

    worker = DeployWorker()

    with qtbot.waitSignal(worker.finished, timeout=5_000) as blocker:
        worker.start()

    _wait_thread_stopped(worker)

    success, message = blocker.args
    assert not success
    assert "slug" in message.lower()


def test_deploy_worker_event_not_found_aborts(
    qtbot: QtBot,
    monkeypatch,
    tmp_path: Path,
) -> None:
    """Worker emits finished(False, ...) when event slug not found in the store."""
    _patch_cfg(monkeypatch, tmp_path)
    monkeypatch.setattr(store_api, "find_event_id_by_slug", lambda *_: None)

    worker = DeployWorker()

    with qtbot.waitSignal(worker.finished, timeout=5_000) as blocker:
        worker.start()

    _wait_thread_stopped(worker)

    success, message = blocker.args
    assert not success
    assert "not found" in message.lower()


def test_deploy_worker_nothing_to_upload_aborts(
    qtbot: QtBot,
    monkeypatch,
    tmp_path: Path,
) -> None:
    """Worker emits finished(False, ...) when no files to upload exist."""
    _patch_cfg(monkeypatch, tmp_path, "empty-event")
    monkeypatch.setattr(store_api, "find_event_id_by_slug", lambda *_: 5)
    monkeypatch.setattr(store_api, "get_photo_upload_statuses", lambda *_args, **_kwargs: {})

    # No files on disk → nothing to upload
    worker = DeployWorker(upload_originals=True, upload_proofs=True, upload_bibs=False)

    with qtbot.waitSignal(worker.finished, timeout=5_000) as blocker:
        worker.start()

    _wait_thread_stopped(worker)

    success, message = blocker.args
    assert not success
    assert "nothing" in message.lower()


def test_deploy_worker_preflight_status_failure_aborts(
    qtbot: QtBot,
    monkeypatch,
    tmp_path: Path,
) -> None:
    _patch_cfg(monkeypatch, tmp_path, "event-preflight")
    _seed_event_files(tmp_path, "event-preflight", ["img001"])

    monkeypatch.setattr(store_api, "find_event_id_by_slug", lambda *_: 9)

    def fail_status(*_args, **_kwargs):
        raise RuntimeError("status unavailable")

    def fail_upload(*_args, **_kwargs):
        raise AssertionError("upload_photo should not be called")

    monkeypatch.setattr(store_api, "get_photo_upload_statuses", fail_status)
    monkeypatch.setattr(store_api, "upload_photo", fail_upload)

    worker = DeployWorker(upload_originals=True, upload_proofs=True, upload_bibs=False)

    with qtbot.waitSignal(worker.finished, timeout=5_000) as blocker:
        worker.start()

    _wait_thread_stopped(worker)

    success, message = blocker.args
    assert not success
    assert "status" in message.lower()
    assert "aborted" in message.lower()


def test_deploy_worker_recovers_upload_error_when_status_confirms_kind(
    qtbot: QtBot,
    monkeypatch,
    tmp_path: Path,
) -> None:
    slug = "event-recover"
    _patch_cfg(monkeypatch, tmp_path, slug)
    _make_jpeg(tmp_path / "originals" / slug / "img001.jpg")

    monkeypatch.setattr(store_api, "find_event_id_by_slug", lambda *_: 10)
    accepted = {"value": False}

    def fake_statuses(_base_url, _token, _event_id, photo_ids=None):
        ids = set(photo_ids or ["img001"])
        if not accepted["value"]:
            return {}
        return {
            pid: store_api.PhotoUploadStatus(pid, True, False, True, "READY")
            for pid in ids
        }

    def fake_upload(*_args, **_kwargs):
        import httpx
        accepted["value"] = True
        raise httpx.ReadTimeout("Response lost after accepted upload")

    monkeypatch.setattr(store_api, "get_photo_upload_statuses", fake_statuses)
    monkeypatch.setattr(store_api, "upload_photo", fake_upload)

    worker = DeployWorker(upload_originals=True, upload_proofs=False, upload_bibs=False)

    with qtbot.waitSignal(worker.finished, timeout=5_000) as blocker:
        worker.start()

    _wait_thread_stopped(worker)

    success, message = blocker.args
    assert success
    assert "verification passed" in message.lower()


def test_deploy_worker_verify_reports_missing_files(
    qtbot: QtBot,
    monkeypatch,
    tmp_path: Path,
) -> None:
    slug = "event-verify"
    _patch_cfg(monkeypatch, tmp_path, slug)
    _seed_event_files(tmp_path, slug, ["img001", "img002"])

    monkeypatch.setattr(store_api, "find_event_id_by_slug", lambda *_: 11)

    def fake_statuses(_base_url, _token, _event_id, photo_ids=None):
        ids = set(photo_ids or ["img001"])
        return {
            "img001": store_api.PhotoUploadStatus("img001", True, True, True, "READY")
        } if "img001" in ids else {}

    monkeypatch.setattr(store_api, "get_photo_upload_statuses", fake_statuses)

    worker = DeployWorker(upload_originals=True, upload_proofs=True, upload_bibs=False, operation="verify")

    with qtbot.waitSignal(worker.finished, timeout=5_000) as blocker:
        worker.start()

    _wait_thread_stopped(worker)

    success, message = blocker.args
    assert not success
    assert "missing proof" in message.lower()
    assert "missing original" in message.lower()


def test_deploy_worker_upload_missing_uploads_only_missing_paths(
    qtbot: QtBot,
    monkeypatch,
    tmp_path: Path,
) -> None:
    slug = "event-missing"
    _patch_cfg(monkeypatch, tmp_path, slug)
    _seed_event_files(tmp_path, slug, ["img001", "img002"])
    proof_missing = tmp_path / "proofs" / slug / "img001.jpg"
    original_missing = tmp_path / "originals" / slug / "img002.jpg"

    monkeypatch.setattr(store_api, "find_event_id_by_slug", lambda *_: 12)
    uploaded: list[tuple[str, str]] = []

    def fake_upload(_base_url, _token, _event_id, photo_id, kind, _path):
        uploaded.append((photo_id, kind))
        return {}

    def fake_statuses(_base_url, _token, _event_id, photo_ids=None):
        ids = set(photo_ids or ["img001", "img002"])
        return {
            pid: store_api.PhotoUploadStatus(pid, True, True, True, "READY")
            for pid in ids
        }

    monkeypatch.setattr(store_api, "upload_photo", fake_upload)
    monkeypatch.setattr(store_api, "get_photo_upload_statuses", fake_statuses)

    worker = DeployWorker(
        upload_originals=True,
        upload_proofs=True,
        upload_bibs=False,
        operation="upload_missing",
        missing_proofs=[proof_missing],
        missing_originals=[original_missing],
    )

    with qtbot.waitSignal(worker.finished, timeout=5_000) as blocker:
        worker.start()

    _wait_thread_stopped(worker)

    success, _message = blocker.args
    assert success
    assert set(uploaded) == {("img001", "proof"), ("img002", "original")}
