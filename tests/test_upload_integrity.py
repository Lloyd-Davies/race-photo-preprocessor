import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
import time

import httpx
import pytest

from preprocessor import store_api
from preprocessor.upload_manifest import fingerprint
from preprocessor.workers.deploy_worker import DeployWorker


def test_manifest_cache_and_file_changes(tmp_path, monkeypatch):
    path = tmp_path / 'synthetic.jpg'
    path.write_bytes(b'first')
    first = fingerprint(path)
    assert first == (5, hashlib.sha256(b'first').hexdigest())
    with monkeypatch.context() as scoped:
        scoped.setattr(hashlib, 'sha256', lambda: pytest.fail('Unchanged file rehashed'))
        assert fingerprint(path) == first
    path.write_bytes(b'changed length')
    assert fingerprint(path) != first


def test_manifest_cancellation_and_empty_files(tmp_path):
    path = tmp_path / 'synthetic.jpg'
    path.write_bytes(b'x' * 600000)
    with pytest.raises(RuntimeError, match='Cancelled'):
        fingerprint(path, cancelled=lambda: True)
    path.write_bytes(b'')
    with pytest.raises(ValueError, match='empty'):
        fingerprint(path)


def test_verification_posts_expected_checksum_and_reports_unsupported(tmp_path, monkeypatch):
    path = tmp_path / 'synthetic.jpg'
    path.write_bytes(b'synthetic')
    requests = []
    def handle(request):
        requests.append(request)
        if request.url.path.endswith('/login'):
            return httpx.Response(200, json={'access_token': 'synthetic-session'})
        return httpx.Response(200, json={'status': 'mismatched'})
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(store_api, '_get_thread_client', lambda **kw: client)
        store_api._clear_thread_auth_cache_for_tests()
        assert store_api.verify_photo('http://synthetic', 'synthetic', 1, 'proof', path, fingerprint(path)) == 'mismatched'
        assert fingerprint(path)[1].encode() in requests[-1].content
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(404))) as client:
        monkeypatch.setattr(store_api, '_get_thread_client', lambda **kw: client)
        store_api._clear_thread_auth_cache_for_tests()
        with pytest.raises(store_api.ChecksumUnsupported):
            store_api.verify_photo('http://synthetic', 'synthetic', 1, 'proof', path, fingerprint(path))


def test_operation_shares_auth_across_threads_and_clears(monkeypatch):
    logins = []
    def handle(request):
        logins.append(request)
        return httpx.Response(200, json={'access_token': 'synthetic-session'})
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with store_api.operation_session(), ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: store_api._authenticate(client, 'http://synthetic', 'synthetic'), range(20)))
            assert all(result is results[0] for result in results)
        assert len(logins) == 1
        assert not store_api._OPERATION_AUTH
        with store_api.operation_session():
            store_api._authenticate(client, 'http://synthetic', 'synthetic')
        assert len(logins) == 2


def test_login_throttling_is_bounded(monkeypatch):
    calls = []
    monkeypatch.setattr(store_api.time, 'sleep', lambda _: None)
    def handle(request):
        calls.append(request)
        return httpx.Response(429, headers={'Retry-After': '1'})
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            store_api._authenticate(client, 'http://synthetic', 'synthetic')
    assert len(calls) == 1 + store_api._RATE_LIMIT_MAX_RETRIES


def test_ambiguous_acceptance_does_not_retransmit(qtbot, tmp_path, monkeypatch):
    path = tmp_path / 'synthetic.jpg'
    path.write_bytes(b'synthetic')
    calls = []
    def accepted(*args):
        calls.append(args)
        raise httpx.ReadTimeout('lost response')
    monkeypatch.setattr(store_api, 'upload_photo', accepted)
    monkeypatch.setattr(store_api, 'verify_photo', lambda *args: 'matching')
    worker = DeployWorker()
    result = worker._upload_one_with_recovery(path, 'original', 'http://synthetic', 'synthetic', 1)
    assert len(calls) == 1 and 'checksum' in result[1]


def test_permanent_upload_errors_are_not_retried(qtbot, tmp_path, monkeypatch):
    path = tmp_path / 'synthetic.jpg'
    path.write_bytes(b'synthetic')
    calls = []
    def rejected(*args):
        calls.append(args)
        raise httpx.HTTPStatusError('rejected', request=httpx.Request('POST', 'http://synthetic'), response=httpx.Response(422))
    monkeypatch.setattr(store_api, 'upload_photo', rejected)
    monkeypatch.setattr(store_api, 'verify_photo', lambda *args: pytest.fail('Permanent error verified'))
    with pytest.raises(httpx.HTTPStatusError):
        DeployWorker()._upload_one_with_recovery(path, 'original', 'http://synthetic', 'synthetic', 1)
    assert len(calls) == 1


def test_verification_is_bounded_and_separates_corruption(qtbot, tmp_path, monkeypatch):
    paths = []
    for number in range(8):
        path = tmp_path / f'synthetic-{number}.jpg'
        path.write_bytes(b'synthetic')
        paths.append(path)
    monkeypatch.setattr(store_api, 'get_photo_upload_statuses', lambda *args: {p.stem: store_api.PhotoUploadStatus(p.stem, True, True, True, 'READY') for p in paths})
    active = maximum = 0
    lock = threading.Lock()
    def verify(*args):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.01)
        with lock:
            active -= 1
        return 'mismatched'
    monkeypatch.setattr(store_api, 'verify_photo', verify)
    monkeypatch.setattr(store_api, 'verify_photos', lambda base, token, event, items: [verify(base, token, event, kind, path, expected) for kind, path, expected in items])
    result = DeployWorker()._verify('http://synthetic', 'synthetic', 1, paths, [])
    assert maximum <= 2
    assert result.mismatched_originals == paths
    assert not result.missing_originals and result.problem_count > 0


def test_normal_upload_does_not_silently_replace_mismatched_files(qtbot, tmp_path, monkeypatch):
    import preprocessor.config as cfg
    path = tmp_path / 'originals' / 'synthetic' / 'synthetic.jpg'
    path.parent.mkdir(parents=True)
    path.write_bytes(b'synthetic')
    for name, value in {'get_store_url': 'http://synthetic', 'get_admin_credential': 'synthetic',
                        'get_event_slug': 'synthetic', 'get_output_root': str(tmp_path)}.items():
        monkeypatch.setattr(cfg, name, lambda value=value: value)
    monkeypatch.setattr(store_api, 'find_event_id_by_slug', lambda *args: 1)
    monkeypatch.setattr(store_api, 'get_photo_upload_statuses', lambda *args: {})
    monkeypatch.setattr(store_api, 'verify_photos', lambda base, token, event, items: ['mismatched'] * len(items))
    monkeypatch.setattr(store_api, 'upload_photo', lambda *args: pytest.fail('Mismatched content overwritten'))
    worker = DeployWorker(upload_bibs=False)
    finished = []
    worker.finished.connect(lambda *args: finished.append(args))
    worker.run()
    assert finished and not finished[-1][0]
    assert 'repair' in finished[-1][1].lower()


def test_operation_retry_wait_can_be_cancelled():
    with store_api.operation_session(cancelled=lambda: True):
        with pytest.raises(RuntimeError, match='Cancelled'):
            store_api._sleep_retry(30)


@pytest.mark.parametrize('operation,status', [('upload', 'missing'), ('upload_missing', 'mismatched')])
def test_transient_repair_retries_remain_bounded(qtbot, tmp_path, monkeypatch, operation, status):
    import preprocessor.workers.deploy_worker as module
    path = tmp_path / 'synthetic.jpg'
    path.write_bytes(b'synthetic')
    calls = []
    def unavailable(*args):
        calls.append(args)
        raise httpx.ReadTimeout('synthetic failure')
    monkeypatch.setattr(store_api, 'upload_photo', unavailable)
    monkeypatch.setattr(store_api, 'verify_photo', lambda *args: status)
    monkeypatch.setattr(module, '_UPLOAD_RETRY_DELAY_SECONDS', 0)
    worker = DeployWorker(operation=operation)
    with pytest.raises(httpx.ReadTimeout):
        worker._upload_one_with_recovery(path, 'original', 'http://synthetic', 'synthetic', 1)
    assert len(calls) == 3


def test_batch_verification_preserves_identity_and_limits(tmp_path, monkeypatch):
    import json
    path = tmp_path / 'synthetic.jpg'
    path.write_bytes(b'synthetic')
    items = [('original', path, fingerprint(path))]
    def handle(request):
        if request.url.path.endswith('/login'):
            return httpx.Response(200, json={'access_token': 'synthetic-session'})
        rows = json.loads(request.content)['photos']
        assert len(rows) <= 10
        return httpx.Response(200, json={'photos': [dict(photo_id=row['photo_id'], kind=row['kind'], status='matching') for row in rows]})
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(store_api, '_get_thread_client', lambda **kw: client)
        store_api._clear_thread_auth_cache_for_tests()
        assert store_api.verify_photos('http://synthetic', 'synthetic', 1, items) == ['matching']
        with pytest.raises(ValueError):
            store_api.verify_photos('http://synthetic', 'synthetic', 1, items * 11)


def test_older_server_is_rejected_before_any_upload(qtbot, tmp_path, monkeypatch):
    import preprocessor.config as cfg
    path = tmp_path / 'originals' / 'synthetic' / 'synthetic.jpg'
    path.parent.mkdir(parents=True)
    path.write_bytes(b'synthetic')
    for name, value in {'get_store_url': 'http://synthetic', 'get_admin_credential': 'synthetic',
                        'get_event_slug': 'synthetic', 'get_output_root': str(tmp_path)}.items():
        monkeypatch.setattr(cfg, name, lambda value=value: value)
    monkeypatch.setattr(store_api, 'find_event_id_by_slug', lambda *args: 1)
    monkeypatch.setattr(store_api, 'get_photo_upload_statuses', lambda *args: {})
    def unsupported(*args):
        raise store_api.ChecksumUnsupported('Update server for checksum verification')
    monkeypatch.setattr(store_api, 'verify_photos', unsupported)
    monkeypatch.setattr(store_api, 'upload_photo', lambda *args: pytest.fail('Upload sent to unsupported server'))
    finished = []
    worker = DeployWorker(upload_bibs=False)
    worker.finished.connect(lambda *args: finished.append(args))
    worker.run()
    assert finished and not finished[-1][0] and 'Update server' in finished[-1][1]


def test_large_missing_inventory_does_not_build_an_oversized_query(qtbot, tmp_path, monkeypatch):
    paths = [tmp_path / f'synthetic-{index}.jpg' for index in range(1000)]
    for path in paths:
        path.write_bytes(b'synthetic')
    queries, batches = [], []
    def inventory(base, token, event, photo_ids=None):
        queries.append(photo_ids)
        return {}
    def verify(base, token, event, items):
        batches.append(items)
        return ['missing'] * len(items)
    monkeypatch.setattr(store_api, 'get_photo_upload_statuses', inventory)
    monkeypatch.setattr(store_api, 'verify_photos', verify)
    result = DeployWorker()._verify('http://synthetic', 'synthetic', 1, paths, [])
    assert len(result.missing_originals) == 1000
    assert queries == [None]
    assert len(batches) == 1 and len(batches[0]) == 1


def test_cache_write_failure_does_not_block_readable_photo(tmp_path, monkeypatch):
    import preprocessor.upload_manifest as manifest
    path = tmp_path / 'synthetic.jpg'
    path.write_bytes(b'synthetic')
    def locked(*args):
        raise PermissionError('Synthetic Windows cache lock')
    monkeypatch.setattr(manifest.os, 'replace', locked)
    assert fingerprint(path) == (9, hashlib.sha256(b'synthetic').hexdigest())


def test_selected_upload_does_not_require_unselected_server_files(qtbot, tmp_path, monkeypatch):
    from preprocessor.workers.deploy_worker import VerificationResult
    path = tmp_path / 'synthetic.jpg'
    path.write_bytes(b'synthetic')
    worker = DeployWorker(upload_bibs=False)
    monkeypatch.setattr(worker, '_resolve_context', lambda: ('http://synthetic', 'synthetic', 'synthetic', tmp_path, 1))
    monkeypatch.setattr(worker, '_local_files', lambda *args: ([path], [], tmp_path / 'absent.csv'))
    result = VerificationResult(checked_originals=1, server_without_local=['other-synthetic'])
    monkeypatch.setattr(worker, '_verify', lambda *args: result)
    finished = []
    worker.finished.connect(lambda *args: finished.append(args))
    worker.run()
    assert result.problem_count == 1 and result.selected_problem_count == 0
    assert finished[-1][0]


@pytest.mark.parametrize('bad_checksum', [None, 123, [], {}])
def test_malformed_cached_checksum_is_rehashed(tmp_path, bad_checksum):
    import json
    path = tmp_path / 'synthetic.jpg'
    path.write_bytes(b'synthetic')
    stat = path.stat()
    (tmp_path / '.upload-checksums.json').write_text(json.dumps({path.name: {
        'key': [stat.st_size, stat.st_mtime_ns], 'sha256': bad_checksum}}))
    assert fingerprint(path) == (9, hashlib.sha256(b'synthetic').hexdigest())
