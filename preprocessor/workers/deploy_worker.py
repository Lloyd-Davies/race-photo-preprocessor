"""Background worker for store API deployment."""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Literal

import httpx
import preprocessor.config as cfg
from preprocessor import store_api

from PySide6.QtCore import QThread, Signal

_UPLOAD_DEFAULT_WORKERS = 4
_UPLOAD_MAX_ATTEMPTS = 3
_UPLOAD_RETRY_DELAY_SECONDS = 0.75

DeployOperation = Literal["upload", "verify", "upload_missing"]


@dataclass
class VerificationResult:
    checked_proofs: int = 0
    checked_originals: int = 0
    missing_proofs: list[Path] = field(default_factory=list)
    missing_originals: list[Path] = field(default_factory=list)
    local_without_record: list[str] = field(default_factory=list)
    server_without_local: list[str] = field(default_factory=list)
    mismatched_proofs: list[Path] = field(default_factory=list)
    mismatched_originals: list[Path] = field(default_factory=list)
    unavailable: list[Path] = field(default_factory=list)

    @property
    def missing_upload_count(self) -> int:
        return len(self.missing_proofs) + len(self.missing_originals)

    @property
    def problem_count(self) -> int:
        return (
            self.missing_upload_count
            + len(self.local_without_record)
            + len(self.server_without_local)
            + len(self.mismatched_proofs) + len(self.mismatched_originals)
            + len(self.unavailable)
        )


class DeployWorker(QThread):
    """Uploads photos and/or bib tags to the race-photo-store."""

    progress: Signal = Signal(int, int, str)   # current, total, label
    log: Signal = Signal(str)                  # log line
    verification: Signal = Signal(object)      # VerificationResult
    finished: Signal = Signal(bool, str)       # success, message

    def __init__(
        self,
        *,
        upload_originals: bool = True,
        upload_proofs: bool = True,
        upload_bibs: bool = True,
        replace_bibs: bool = False,
        overwrite_originals: bool = False,
        overwrite_proofs: bool = False,
        max_workers: int | None = None,
        operation: DeployOperation = "upload",
        missing_proofs: list[Path] | None = None,
        missing_originals: list[Path] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._upload_originals = upload_originals
        self._upload_proofs = upload_proofs
        self._upload_bibs = upload_bibs
        self._replace_bibs = replace_bibs
        self._overwrite_originals = overwrite_originals
        self._overwrite_proofs = overwrite_proofs
        self._max_workers = max_workers if (max_workers and max_workers > 0) else _UPLOAD_DEFAULT_WORKERS
        self._operation = operation
        self._missing_proofs = list(missing_proofs or [])
        self._missing_originals = list(missing_originals or [])
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def _emit_log(self, msg: str) -> None:
        self.log.emit(msg)

    def _check_stop(self) -> bool:
        if self._stop:
            self.finished.emit(False, "Cancelled by user.")
        return self._stop

    def _resolve_context(self) -> tuple[str, str, str, Path, int] | None:
        base_url = cfg.get_store_url()
        token = cfg.get_admin_credential()
        slug = cfg.get_event_slug()
        output_root = cfg.get_output_root()

        if not base_url or not token:
            self.finished.emit(False, "Store URL and admin credential are required - set them in the sidebar.")
            return None
        if not slug:
            self.finished.emit(False, "Event slug is required - set it in the sidebar.")
            return None
        if not output_root:
            self.finished.emit(False, "Output root is required - set it in the sidebar.")
            return None

        self._emit_log("Looking up event in store...")
        event_id = store_api.find_event_id_by_slug(base_url, token, slug)
        if event_id is None:
            self.finished.emit(
                False,
                (
                    f"Connected to the store, but event '{slug}' was not found. "
                    "Create the event in store admin first, then upload again."
                ),
            )
            return None
        self._emit_log(f"Event ID: {event_id}")
        return base_url, token, slug, Path(output_root), event_id

    def _local_files(self, root: Path, slug: str) -> tuple[list[Path], list[Path], Path]:
        originals_dir = root / "originals" / slug
        proofs_dir = root / "proofs" / slug
        bibs_csv = root / "bibs" / slug / "bib_tags.csv"
        originals = sorted(originals_dir.glob("*.jpg")) if originals_dir.exists() else []
        proofs = sorted(proofs_dir.glob("*.jpg")) if proofs_dir.exists() else []
        return originals, proofs, bibs_csv

    def _server_statuses(
        self,
        base_url: str,
        token: str,
        event_id: int,
        photo_ids: list[str] | set[str] | None = None,
    ) -> dict[str, store_api.PhotoUploadStatus]:
        return store_api.get_photo_upload_statuses(base_url, token, event_id, photo_ids)

    def _verify(
        self,
        base_url: str,
        token: str,
        event_id: int,
        local_originals: list[Path],
        local_proofs: list[Path],
    ) -> VerificationResult:
        result = VerificationResult()
        selected_originals = local_originals if self._upload_originals else []
        selected_proofs = local_proofs if self._upload_proofs else []
        local_ids = {p.stem for p in selected_originals} | {p.stem for p in selected_proofs}

        self._emit_log("Checking server upload status...")
        all_statuses = self._server_statuses(base_url, token, event_id)
        statuses = dict(all_statuses)
        missing_status_ids = sorted(local_ids - set(statuses))
        if missing_status_ids:
            statuses.update(self._server_statuses(base_url, token, event_id, missing_status_ids))

        proof_by_id = {p.stem: p for p in selected_proofs}
        original_by_id = {p.stem: p for p in selected_originals}
        result.checked_proofs = len(proof_by_id)
        result.checked_originals = len(original_by_id)

        selected = [('proof', p) for p in selected_proofs] + [('original', p) for p in selected_originals]
        def verify_batch(batch):
            items = []
            for kind, path in batch:
                if self._stop:
                    raise RuntimeError('Cancelled by user')
                self.progress.emit(0, len(selected), 'Hashing and verifying photos')
                items.append((kind, path, store_api.fingerprint(path, cancelled=lambda: self._stop)))
            try:
                statuses = store_api.verify_photos(base_url, token, event_id, items)
            except store_api.ChecksumUnsupported:
                raise
            except (httpx.TransportError, httpx.HTTPStatusError):
                statuses = ['unavailable'] * len(items)
            return [(kind, path, status) for (kind, path, _), status in zip(items, statuses)]
        present_ids = {photo_id for photo_id, row in statuses.items() if row.record_exists}
        to_check = [(kind, path) for kind, path in selected if path.stem in present_ids]
        known_missing = [(kind, path) for kind, path in selected if path.stem not in present_ids]
        # Missing DB records cannot be complete; still probe capability before first upload.
        if not to_check and known_missing:
            to_check.append(known_missing.pop(0))
        for kind, path in known_missing:
            getattr(result, f'missing_{kind}s').append(path)
            result.local_without_record.append(path.stem)
        batches = [to_check[i:i + 10] for i in range(0, len(to_check), 10)]
        checked = len(known_missing)
        # Ten files/request, at most two requests; server streams each batch serially.
        with ThreadPoolExecutor(max_workers=2) as pool:
            for offset in range(0, len(batches), 2):
                if self._stop:
                    raise RuntimeError('Cancelled by user')
                for rows in pool.map(verify_batch, batches[offset:offset + 2]):
                    for kind, path, status in rows:
                        if status == 'missing':
                            getattr(result, f'missing_{kind}s').append(path)
                        elif status == 'mismatched':
                            getattr(result, f'mismatched_{kind}s').append(path)
                        elif status == 'unavailable':
                            result.unavailable.append(path)
                        record = statuses.get(path.stem)
                        if record is None or not record.record_exists:
                            result.local_without_record.append(path.stem)
                        checked += 1
                    self.progress.emit(checked, len(selected), 'Verifying checksums')

        local_ids_all = {p.stem for p in local_originals} | {p.stem for p in local_proofs}
        result.server_without_local = sorted(set(all_statuses) - local_ids_all)
        result.local_without_record = sorted(set(result.local_without_record))

        self._emit_verification_summary(result)
        self.verification.emit(result)
        return result

    def _emit_verification_summary(self, result: VerificationResult) -> None:
        self._emit_log(
            (
                f"Verification checked {result.checked_proofs} proof(s) and "
                f"{result.checked_originals} original(s)."
            )
        )
        self._emit_log(f'  Checksum mismatches: {len(result.mismatched_proofs) + len(result.mismatched_originals)}; unavailable: {len(result.unavailable)}')
        if result.problem_count == 0:
            self._emit_log("  OK - selected local photos match server checksums.")
            return
        if result.missing_proofs:
            self._emit_log(f"  Missing proof(s): {self._preview_paths(result.missing_proofs)}")
        if result.missing_originals:
            self._emit_log(f"  Missing original(s): {self._preview_paths(result.missing_originals)}")
        if result.local_without_record:
            self._emit_log(f"  Local ID(s) with no server record: {self._preview_ids(result.local_without_record)}")
        if result.server_without_local:
            self._emit_log(f"  Server record(s) without local file: {self._preview_ids(result.server_without_local)}")

    def _preview_paths(self, paths: list[Path], limit: int = 8) -> str:
        values = [p.stem for p in paths]
        return self._preview_ids(values, limit=limit)

    def _preview_ids(self, values: list[str], limit: int = 8) -> str:
        shown = ", ".join(values[:limit])
        if len(values) > limit:
            shown += f", ... (+{len(values) - limit})"
        return shown

    def _is_transient_upload_error(self, exc: Exception) -> bool:
        if isinstance(exc, httpx.HTTPStatusError):
            code = exc.response.status_code
            return code == 429 or code >= 500
        return isinstance(exc, (httpx.TimeoutException, httpx.TransportError))

    def _upload_one_with_recovery(
        self,
        path: Path,
        kind: str,
        base_url: str,
        token: str,
        event_id: int,
    ) -> tuple[str, str]:
        expected = store_api.fingerprint(path, cancelled=lambda: self._stop)
        for attempt in range(1, _UPLOAD_MAX_ATTEMPTS + 1):
            if self._stop:
                raise RuntimeError('Cancelled by user')
            try:
                store_api.upload_photo(base_url, token, event_id, path.stem, kind, path)
                return path.stem, 'uploaded'
            except Exception as exc:
                if not self._is_transient_upload_error(exc):
                    raise
                # Resolve ambiguous acceptance before another multipart transfer.
                try:
                    status = store_api.verify_photo(base_url, token, event_id, kind, path, expected)
                except store_api.ChecksumUnsupported:
                    raise
                except (httpx.TransportError, httpx.HTTPStatusError):
                    status = 'unavailable'
                if status == 'matching':
                    return path.stem, 'recovered by checksum verification'
                authorized_repair = (self._operation == 'upload_missing' or
                                     (self._overwrite_originals if kind == 'original' else self._overwrite_proofs))
                if status == 'mismatched' and not authorized_repair:
                    raise RuntimeError('Server content differs; verify and select repair explicitly') from exc
                if attempt == _UPLOAD_MAX_ATTEMPTS:
                    raise
                deadline = time.monotonic() + _UPLOAD_RETRY_DELAY_SECONDS * attempt
                while not self._stop and time.monotonic() < deadline:
                    time.sleep(0.05)
        raise RuntimeError('Cancelled by user')

    def _upload_batch(
        self,
        files: list[Path],
        kind: str,
        base_url: str,
        token: str,
        event_id: int,
        current_start: int,
        total: int,
    ) -> tuple[int, int]:
        errors = 0
        counter = current_start
        lock = threading.Lock()

        with ThreadPoolExecutor(
            max_workers=min(self._max_workers, len(files)),
            thread_name_prefix="upload",
        ) as ex:
            future_map = {
                ex.submit(self._upload_one_with_recovery, p, kind, base_url, token, event_id): p
                for p in files
            }
            for future in as_completed(future_map):
                path = future_map[future]
                photo_id = path.stem
                with lock:
                    counter += 1
                    c = counter
                self.progress.emit(c, total, f"Uploading {kind}: {photo_id}")
                if self._stop:
                    for f in future_map:
                        f.cancel()
                    break
                try:
                    _, status = future.result()
                    if status == "uploaded":
                        self._emit_log(f"  OK {kind} {photo_id}")
                    else:
                        self._emit_log(f"  RECOVERED {kind} {photo_id} - {status}")
                except Exception as exc:
                    self._emit_log(f"  FAILED {kind} {photo_id} - {store_api._user_error(exc)}")
                    errors += 1

        return errors, counter

    def _upload_photo_groups(
        self,
        proofs: list[Path],
        originals: list[Path],
        base_url: str,
        token: str,
        event_id: int,
        current: int,
        total: int,
    ) -> tuple[int, int]:
        errors = 0
        if proofs:
            self._emit_log(f"Uploading {len(proofs)} proof(s) ({self._max_workers} connections)...")
            batch_errors, current = self._upload_batch(proofs, "proof", base_url, token, event_id, current, total)
            errors += batch_errors
            if self._stop:
                return errors, current

        if originals:
            self._emit_log(f"Uploading {len(originals)} original(s) ({self._max_workers} connections)...")
            batch_errors, current = self._upload_batch(
                originals, "original", base_url, token, event_id, current, total
            )
            errors += batch_errors
        return errors, current

    def run(self) -> None:
        try:
            with store_api.operation_session(cancelled=lambda: self._stop):
                self._run()
        except Exception as exc:
            self.finished.emit(False, store_api._user_error(exc))

    def _run(self) -> None:
        context = self._resolve_context()
        if context is None:
            return
        base_url, token, slug, root, event_id = context
        local_originals, local_proofs, bibs_csv = self._local_files(root, slug)

        if self._operation == "verify":
            try:
                result = self._verify(base_url, token, event_id, local_originals, local_proofs)
            except Exception as exc:
                self.finished.emit(False, f"Verification failed - {store_api._user_error(exc)}")
                return
            self.finished.emit(result.problem_count == 0, self._verification_message(result))
            return

        if self._operation == "upload_missing":
            for kind, paths in (('proof', self._missing_proofs), ('original', self._missing_originals)):
                expected_parent = (root / f'{kind}s' / slug).resolve()
                if any(path.resolve().parent != expected_parent for path in paths):
                    self.finished.emit(False, 'Verify the current event again before repairing selected files.')
                    return
            proofs = [p for p in self._missing_proofs if self._upload_proofs and p.exists()]
            originals = [p for p in self._missing_originals if self._upload_originals and p.exists()]
            total = len(proofs) + len(originals)
            if total == 0:
                self.finished.emit(False, "No missing selected files to upload.")
                return
            errors, current = self._upload_photo_groups(proofs, originals, base_url, token, event_id, 0, total)
            if self._stop:
                self.finished.emit(False, "Cancelled by user.")
                return
            self.progress.emit(current, total, "Verifying upload")
            try:
                verification = self._verify(base_url, token, event_id, local_originals, local_proofs)
            except Exception as exc:
                self.finished.emit(False, f"Upload missing finished, but verification failed - {store_api._user_error(exc)}")
                return
            self.progress.emit(total, total, "Done")
            if errors or verification.problem_count:
                self.finished.emit(False, f"Upload missing completed with {errors} error(s); verification still found missing files.")
            else:
                self.finished.emit(True, "Upload missing complete - verification passed.")
            return

        try:
            initial = self._verify(base_url, token, event_id, local_originals, local_proofs)
            if initial.unavailable:
                raise RuntimeError('Storage verification unavailable; retry verification before uploading')
            if ((initial.mismatched_originals and not self._overwrite_originals)
                    or (initial.mismatched_proofs and not self._overwrite_proofs)):
                raise RuntimeError('Checksum mismatch: use Verify then explicitly repair selected files')
        except Exception as exc:
            self.finished.emit(
                False,
                f"Could not read existing server photo status - {store_api._user_error(exc)}. Upload aborted.",
            )
            return

        originals = list(local_originals) if self._upload_originals else []
        proofs = list(local_proofs) if self._upload_proofs else []

        before_orig = len(originals)
        before_proof = len(proofs)
        if not self._overwrite_originals:
            originals = [
                p for p in originals
                if p in initial.missing_originals
            ]
        if not self._overwrite_proofs:
            proofs = [
                p for p in proofs
                if p in initial.missing_proofs
            ]
        skipped = (before_orig - len(originals)) + (before_proof - len(proofs))
        if skipped:
            self._emit_log(f"{skipped} selected file(s) already on server - skipping.")

        bib_rows: list[dict] = []
        if self._upload_bibs and bibs_csv.exists():
            try:
                with bibs_csv.open("r", encoding="utf-8", newline="") as f:
                    bib_rows = list(csv.DictReader(f))
            except Exception as exc:
                self._emit_log(f"Warning: could not read bib CSV - {exc}")

        total = len(originals) + len(proofs) + (1 if bib_rows else 0) + 1
        if total == 1 and not (self._upload_originals or self._upload_proofs):
            self.finished.emit(False, "Nothing to upload - check your selections and output folder.")
            return
        if total == 1 and not bib_rows and not local_originals and not local_proofs:
            self.finished.emit(False, "Nothing to upload - check your selections and output folder.")
            return

        if total == 1:
            self.finished.emit(initial.problem_count == 0,
                               'Verification passed - no photo uploads required.' if initial.problem_count == 0
                               else self._verification_message(initial))
            return

        current = 0
        errors, current = self._upload_photo_groups(proofs, originals, base_url, token, event_id, current, total)
        if self._stop:
            self.finished.emit(False, "Cancelled by user.")
            return

        if bib_rows:
            if self._check_stop():
                return
            self.progress.emit(current, total, f"Uploading {len(bib_rows)} bib tag(s)...")
            try:
                payload = [
                    {
                        "photo_id": r["photo_id"],
                        "bib": r["bib"],
                        "confidence": float(r.get("confidence", 1.0)),
                    }
                    for r in bib_rows
                ]
                result = store_api.upload_bib_tags(base_url, token, event_id, payload, replace=self._replace_bibs)
                added = result.get("added", "?")
                self._emit_log(f"  OK bib tags - {added} added")
            except Exception as exc:
                self._emit_log(f"  FAILED bib tags - {store_api._user_error(exc)}")
                errors += 1
            current += 1

        self.progress.emit(current, total, "Verifying upload")
        try:
            verification = self._verify(base_url, token, event_id, local_originals, local_proofs)
        except Exception as exc:
            self.finished.emit(False, f"Upload finished, but verification failed - {store_api._user_error(exc)}")
            return

        self.progress.emit(total, total, "Done")
        if errors:
            self.finished.emit(False, f"Completed with {errors} error(s) - see log above.")
        elif verification.problem_count:
            self.finished.emit(False, "Upload completed, but verification found missing selected files.")
        else:
            self.finished.emit(True, f"Upload complete - verification passed for {total - 1} upload step(s).")

    def _verification_message(self, result: VerificationResult) -> str:
        if result.problem_count == 0:
            return "Verification passed - selected local photos match server checksums."
        return (
            f'Checksum mismatches: {len(result.mismatched_proofs) + len(result.mismatched_originals)}; '
            f'unavailable: {len(result.unavailable)}. '
            "Verification found "
            f"{len(result.missing_proofs)} missing proof(s), "
            f"{len(result.missing_originals)} missing original(s), "
            f"{len(result.local_without_record)} local ID(s) without a server record, and "
            f"{len(result.server_without_local)} server record(s) without a local file."
        )
