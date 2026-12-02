"""Private per-directory checksum manifest; unchanged files avoid repeated hashing."""
import hashlib
import json
import os
from pathlib import Path
import threading
from uuid import uuid4

_lock = threading.Lock()


def fingerprint(path: Path, cancelled=lambda: False) -> tuple[int, str]:
    path = Path(path)
    manifest = path.parent / '.upload-checksums.json'
    with _lock:
        try:
            entries = json.loads(manifest.read_text(encoding='utf-8'))
            if not isinstance(entries, dict):
                entries = {}
        except (OSError, ValueError):
            entries = {}
        stat = path.stat()
        key = [stat.st_size, stat.st_mtime_ns]
        cached = entries.get(path.name)
        if isinstance(cached, dict) and cached.get('key') == key:
            checksum = cached.get('sha256', '')
            if isinstance(checksum, str) and len(checksum) == 64 and all(c in '0123456789abcdef' for c in checksum):
                return stat.st_size, checksum
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        while chunk := stream.read(262144):
            if cancelled():
                raise RuntimeError('Cancelled by user')
            digest.update(chunk)
    if cancelled():
        raise RuntimeError('Cancelled by user')
    after = path.stat()
    if key != [after.st_size, after.st_mtime_ns]:
        raise RuntimeError('Local image changed while hashing; retry verification')
    if not stat.st_size:
        raise ValueError('Cannot upload or verify an empty local file')
    checksum = digest.hexdigest()
    with _lock:
        try:
            entries = json.loads(manifest.read_text(encoding='utf-8'))
            if not isinstance(entries, dict):
                entries = {}
        except (OSError, ValueError):
            entries = {}
        entries[path.name] = {'key': key, 'sha256': checksum}
        temporary = manifest.with_name(f'.upload-checksums-{uuid4().hex}.tmp')
        try:
            temporary.write_text(json.dumps(entries), encoding='utf-8')
            os.replace(temporary, manifest)
        except OSError:
            # The manifest is an optimization; readable photos still upload when
            # the output folder is read-only or Windows temporarily locks the cache.
            pass
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
    return stat.st_size, checksum
