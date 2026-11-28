from __future__ import annotations

import inspect
import json
import logging
import math
import os
import re
import secrets
import stat
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import PurePosixPath
from threading import Event, Lock, Thread, current_thread

from .domain import PhotoFrame
from .library import (
    CurationIndex,
    LibraryBoundary,
    LibraryScanCancelled,
    ScanObservation,
    scan_library,
)

LOGGER = logging.getLogger(__name__)
_PHASE_MESSAGES = {
    "idle": "A sincronização começa somente quando solicitada.",
    "preparing": "Preparando a sincronização.",
    "discovering": "Descobrindo arquivos da biblioteca.",
    "reading_metadata": "Lendo metadata das fotografias.",
    "building_snapshot": "Montando o novo snapshot.",
    "validating": "Validando o snapshot preparado.",
    "publishing": "Publicando o snapshot validado.",
    "complete": "Sincronização concluída e snapshot publicado.",
    "failed": "Falha na sincronização. O snapshot anterior foi preservado.",
}
_MAX_SUMMARY_BYTES = 16 * 1024
_MAX_SUMMARY_NUMBER = 2**63 - 1
_MAX_ERROR_CODES = 8
_ERROR_CODE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,119}$")


@dataclass(frozen=True, slots=True)
class SyncResult:
    outcome: str
    started_at: str
    finished_at: str
    duration_seconds: float
    old_photo_count: int | None = None
    new_photo_count: int | None = None
    added_count: int | None = None
    updated_count: int | None = None
    removed_count: int | None = None
    metadata_error_count: int | None = None
    metadata_errors: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ReconciliationStatus:
    state: str
    phase: str
    message: str
    started_at: str | None = None
    finished_at: str | None = None
    elapsed_seconds: float | None = None
    directories_processed: int | None = None
    files_processed: int | None = None
    photos_processed: int | None = None
    photos_total: int | None = None
    metadata_errors: int | None = None
    current_item: str | None = None

    @property
    def running(self) -> bool:
        return self.state == "running"


@dataclass(frozen=True, slots=True)
class SyncStart:
    started: bool
    status: ReconciliationStatus


class SyncSummaryError(RuntimeError):
    """A persisted operational summary is unsafe or invalid."""


class SyncSummaryStore:
    """Persist one bounded result in the already-pinned cache directory."""

    _FILENAME = "sync-summary.json"

    def __init__(self, cache_directory_descriptor: int):
        self._directory_descriptor = os.dup(cache_directory_descriptor)

    def __del__(self):
        descriptor = getattr(self, "_directory_descriptor", None)
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
            self._directory_descriptor = None

    def _open_existing(self) -> int:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        descriptor = os.open(self._FILENAME, flags, dir_fd=self._directory_descriptor)
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            os.close(descriptor)
            raise SyncSummaryError("Sync summary must be a regular file without hard links")
        if metadata.st_size > _MAX_SUMMARY_BYTES:
            os.close(descriptor)
            raise SyncSummaryError("Sync summary exceeds its size limit")
        return descriptor

    @staticmethod
    def _count(value: object) -> int | None:
        if value is None:
            return None
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 <= value <= _MAX_SUMMARY_NUMBER
        ):
            raise SyncSummaryError("Sync summary contains an invalid count")
        return value

    @staticmethod
    def _timestamp(value: object) -> str:
        if not isinstance(value, str) or len(value) > 64:
            raise SyncSummaryError("Sync summary contains an invalid timestamp")
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise SyncSummaryError("Sync summary contains an invalid timestamp") from exc
        if parsed.tzinfo is None:
            raise SyncSummaryError("Sync summary timestamps must include a timezone")
        return value

    @classmethod
    def _decode_result(cls, payload: object) -> SyncResult:
        if not isinstance(payload, dict) or set(payload) != {
            "outcome",
            "started_at",
            "finished_at",
            "duration_seconds",
            "old_photo_count",
            "new_photo_count",
            "added_count",
            "updated_count",
            "removed_count",
            "metadata_error_count",
            "metadata_errors",
        }:
            raise SyncSummaryError("Sync summary schema is invalid")
        outcome = payload["outcome"]
        if outcome not in {"success", "failed"}:
            raise SyncSummaryError("Sync summary outcome is invalid")
        duration = payload["duration_seconds"]
        if isinstance(duration, bool) or not isinstance(duration, (int, float)):
            raise SyncSummaryError("Sync summary duration is invalid")
        try:
            duration_seconds = float(duration)
        except (OverflowError, ValueError) as exc:
            raise SyncSummaryError("Sync summary duration is invalid") from exc
        if not math.isfinite(duration_seconds) or not 0 <= duration_seconds <= _MAX_SUMMARY_NUMBER:
            raise SyncSummaryError("Sync summary duration is invalid")
        errors = payload["metadata_errors"]
        if not isinstance(errors, list) or len(errors) > _MAX_ERROR_CODES:
            raise SyncSummaryError("Sync summary metadata errors are invalid")
        if not all(
            isinstance(code, str) and _ERROR_CODE_PATTERN.fullmatch(code) for code in errors
        ):
            raise SyncSummaryError("Sync summary metadata errors are invalid")
        return SyncResult(
            outcome=outcome,
            started_at=cls._timestamp(payload["started_at"]),
            finished_at=cls._timestamp(payload["finished_at"]),
            duration_seconds=duration_seconds,
            old_photo_count=cls._count(payload["old_photo_count"]),
            new_photo_count=cls._count(payload["new_photo_count"]),
            added_count=cls._count(payload["added_count"]),
            updated_count=cls._count(payload["updated_count"]),
            removed_count=cls._count(payload["removed_count"]),
            metadata_error_count=cls._count(payload["metadata_error_count"]),
            metadata_errors=tuple(errors),
        )

    def load(self) -> SyncResult | None:
        try:
            descriptor = self._open_existing()
        except FileNotFoundError:
            return None
        try:
            chunks = []
            remaining = _MAX_SUMMARY_BYTES + 1
            while remaining > 0 and (chunk := os.read(descriptor, min(remaining, 4096))):
                chunks.append(chunk)
                remaining -= len(chunk)
        finally:
            os.close(descriptor)
        data = b"".join(chunks)
        if len(data) > _MAX_SUMMARY_BYTES:
            raise SyncSummaryError("Sync summary exceeds its size limit")
        try:
            document = json.loads(data)
        except (ValueError, RecursionError) as exc:
            raise SyncSummaryError("Sync summary is not valid JSON") from exc
        if not isinstance(document, dict) or set(document) != {"version", "result"}:
            raise SyncSummaryError("Sync summary document schema is invalid")
        if document["version"] != 1:
            raise SyncSummaryError("Sync summary version is unsupported")
        return self._decode_result(document["result"])

    def _validate_destination(self) -> None:
        try:
            metadata = os.stat(
                self._FILENAME,
                dir_fd=self._directory_descriptor,
                follow_symlinks=False,
            )
        except FileNotFoundError:
            return
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise SyncSummaryError("Refusing to replace an unsafe sync summary")

    def save(self, result: SyncResult) -> None:
        document = {"version": 1, "result": asdict(result)}
        data = json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
        if len(data) > _MAX_SUMMARY_BYTES:
            raise SyncSummaryError("Sync summary exceeds its size limit")
        staging_name = f".sync-summary-{os.getpid()}-{secrets.token_hex(8)}.json"
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        descriptor = os.open(staging_name, flags, 0o600, dir_fd=self._directory_descriptor)
        try:
            view = memoryview(data)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise OSError("Sync summary write made no progress")
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        try:
            self._validate_destination()
            os.replace(
                staging_name,
                self._FILENAME,
                src_dir_fd=self._directory_descriptor,
                dst_dir_fd=self._directory_descriptor,
            )
            os.fsync(self._directory_descriptor)
        finally:
            try:
                os.unlink(staging_name, dir_fd=self._directory_descriptor)
            except FileNotFoundError:
                pass


def _safe_current_item(value: str | None) -> str | None:
    if not value:
        return None
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".."} for part in path.parts):
        return None
    if value == ".":
        return "Biblioteca"
    name = path.name.strip()
    if not name:
        return None
    return name[:160]


def _safe_error_codes(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    codes = []
    for candidate in value.split(","):
        normalized = candidate.strip().casefold()
        code = normalized if _ERROR_CODE_PATTERN.fullmatch(normalized) else "metadata-error"
        if code not in codes:
            codes.append(code)
        if len(codes) == _MAX_ERROR_CODES:
            break
    return tuple(codes)


class IndexReconciler:
    """Own one explicit sync worker while the committed snapshot remains readable."""

    def __init__(
        self,
        boundary: LibraryBoundary,
        index: CurationIndex,
        scanner: Callable[..., list[PhotoFrame]] = scan_library,
        summary_store: SyncSummaryStore | None = None,
    ):
        self.boundary = boundary
        self.index = index
        self.scanner = scanner
        self.summary_store = summary_store
        self._flight_lock = Lock()
        self._status_lock = Lock()
        self._worker_lock = Lock()
        self._shutdown_requested = Event()
        self._worker: Thread | None = None
        self._started_monotonic: float | None = None
        self._metadata_error_codes: list[str] = []
        self._last_result = self._load_last_result()
        self._status = ReconciliationStatus(
            "idle",
            "idle",
            index.startup_message,
        )

    def _load_last_result(self) -> SyncResult | None:
        if self.summary_store is None:
            return None
        try:
            return self.summary_store.load()
        except (OSError, SyncSummaryError):
            LOGGER.exception("Persisted sync summary was ignored safely")
            return None

    @property
    def status(self) -> ReconciliationStatus:
        with self._status_lock:
            status = self._status
            started_monotonic = self._started_monotonic
        if status.running and started_monotonic is not None:
            return replace(status, elapsed_seconds=max(0.0, time.monotonic() - started_monotonic))
        return status

    @property
    def last_result(self) -> SyncResult | None:
        with self._status_lock:
            return self._last_result

    @property
    def worker(self) -> Thread | None:
        with self._worker_lock:
            self._reap_dead_worker_locked()
            return self._worker

    def _reap_dead_worker_locked(self) -> None:
        worker = self._worker
        if worker is not None and not worker.is_alive():
            self._worker = None

    def _set_status(self, status: ReconciliationStatus) -> None:
        with self._status_lock:
            self._status = status

    def _begin(self) -> ReconciliationStatus:
        started_at = datetime.now(UTC).isoformat(timespec="seconds")
        self._started_monotonic = time.monotonic()
        self._metadata_error_codes = []
        status = ReconciliationStatus(
            "running",
            "preparing",
            _PHASE_MESSAGES["preparing"],
            started_at=started_at,
            elapsed_seconds=0.0,
        )
        self._set_status(status)
        return status

    def _already_running(self) -> ReconciliationStatus:
        status = self.status
        if status.running:
            return replace(status, message="Sincronização já em andamento.")
        return ReconciliationStatus(
            "running",
            "preparing",
            "Sincronização já em andamento.",
        )

    def start(self) -> SyncStart:
        with self._worker_lock:
            self._reap_dead_worker_locked()
            if self._shutdown_requested.is_set():
                status = ReconciliationStatus(
                    "failed",
                    "failed",
                    "Sincronização indisponível durante o encerramento.",
                )
                return SyncStart(False, status)
            if self._worker is not None:
                return SyncStart(False, self._already_running())
            if not self._flight_lock.acquire(blocking=False):
                return SyncStart(False, self._already_running())

            try:
                status = self._begin()
                worker = Thread(
                    target=self._run_reserved,
                    name="phototool-library-sync",
                    daemon=False,
                )
                self._worker = worker
                worker.start()
            except Exception:
                self._worker = None
                self._flight_lock.release()
                raise
        return SyncStart(True, status)

    def reconcile(self) -> ReconciliationStatus:
        """Run synchronously for controlled fixtures and command-side maintenance."""
        if not self._flight_lock.acquire(blocking=False):
            return self._already_running()
        self._begin()
        self._run_reserved()
        return self.status

    def _scanner_accepts_progress(self) -> bool:
        try:
            parameters = inspect.signature(self.scanner).parameters.values()
        except (TypeError, ValueError):
            return False
        return any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters) or {
            "observer",
            "cancelled",
        }.issubset({parameter.name for parameter in parameters})

    def _scan(self) -> list[PhotoFrame]:
        if self._scanner_accepts_progress():
            return self.scanner(
                self.boundary,
                observer=self._observe_scan,
                cancelled=self._shutdown_requested.is_set,
            )
        return self.scanner(self.boundary)

    def _observe_scan(self, observation: ScanObservation) -> None:
        if self._shutdown_requested.is_set():
            raise LibraryScanCancelled("Library scan was cancelled by its owner")
        self._record_metadata_errors(observation.metadata_error)
        with self._status_lock:
            current = self._status
            self._status = replace(
                current,
                phase=observation.phase,
                message=_PHASE_MESSAGES[observation.phase],
                directories_processed=observation.directories_processed,
                files_processed=observation.files_processed,
                photos_processed=observation.photos_processed,
                photos_total=observation.photos_total,
                metadata_errors=observation.metadata_errors,
                current_item=_safe_current_item(observation.current_item),
            )

    def _record_metadata_errors(self, value: str | None) -> None:
        for code in _safe_error_codes(value):
            if len(self._metadata_error_codes) >= _MAX_ERROR_CODES:
                return
            if code not in self._metadata_error_codes:
                self._metadata_error_codes.append(code)

    def _observe_rebuild(self, phase: str) -> None:
        with self._status_lock:
            current = self._status
            self._status = replace(
                current,
                phase=phase,
                message=_PHASE_MESSAGES[phase],
                current_item=None,
            )

    @staticmethod
    def _delta(
        old_versions: dict[str, str] | None,
        new_versions: dict[str, str] | None,
    ) -> tuple[int | None, int | None, int | None]:
        if old_versions is None or new_versions is None:
            return None, None, None
        old_ids = set(old_versions)
        new_ids = set(new_versions)
        added = len(new_ids - old_ids)
        removed = len(old_ids - new_ids)
        updated = sum(
            old_versions[photo_id] != new_versions[photo_id] for photo_id in old_ids & new_ids
        )
        return added, updated, removed

    def _finish(
        self,
        *,
        outcome: str,
        old_versions: dict[str, str] | None,
        new_versions: dict[str, str] | None,
        metadata_error_count: int | None,
    ) -> None:
        finished_at = datetime.now(UTC).isoformat(timespec="seconds")
        duration = max(0.0, time.monotonic() - (self._started_monotonic or time.monotonic()))
        added, updated, removed = self._delta(old_versions, new_versions)
        result = SyncResult(
            outcome=outcome,
            started_at=self.status.started_at or finished_at,
            finished_at=finished_at,
            duration_seconds=duration,
            old_photo_count=len(old_versions) if old_versions is not None else None,
            new_photo_count=len(new_versions) if new_versions is not None else None,
            added_count=added,
            updated_count=updated,
            removed_count=removed,
            metadata_error_count=metadata_error_count,
            metadata_errors=tuple(self._metadata_error_codes),
        )
        if self.summary_store is not None:
            try:
                self.summary_store.save(result)
            except (OSError, SyncSummaryError):
                LOGGER.exception("Sync result could not be persisted")
        state = "complete" if outcome == "success" else "failed"
        with self._status_lock:
            current = self._status
            self._last_result = result
            self._status = replace(
                current,
                state=state,
                phase=state,
                message=_PHASE_MESSAGES[state],
                finished_at=finished_at,
                elapsed_seconds=duration,
                current_item=None,
            )

    def _read_editorial_states(self, frames: list[PhotoFrame]) -> list[PhotoFrame]:
        from .xmp import XMPError, XMPStore

        store = XMPStore(self.boundary)
        observed: list[PhotoFrame] = []
        for frame in frames:
            if self._shutdown_requested.is_set():
                raise LibraryScanCancelled("Library scan was cancelled by its owner")
            try:
                observed.append(replace(frame, editorial=store.read(frame)))
            except (LibraryScanCancelled, KeyboardInterrupt):
                raise
            except (OSError, RuntimeError, XMPError):
                observed.append(frame)
        return observed

    def _run_reserved(self) -> None:
        old_versions: dict[str, str] | None = None
        new_versions: dict[str, str] | None = None
        metadata_error_count: int | None = None
        try:
            old_versions = self.index.snapshot_versions()
            frames = self._scan()
            if self._shutdown_requested.is_set():
                raise LibraryScanCancelled("Library scan was cancelled by its owner")
            observed_editorial_revision = self.index.observe_editorial_revision()
            frames = self._read_editorial_states(frames)
            metadata_error_count = sum(frame.metadata.error is not None for frame in frames)
            for frame in frames:
                self._record_metadata_errors(frame.metadata.error)
            self.index.rebuild(
                frames,
                observer=self._observe_rebuild,
                observed_editorial_revision=observed_editorial_revision,
            )
            new_versions = self.index.snapshot_versions()
        except Exception:
            LOGGER.exception("Photo library synchronization failed")
            status = self.status
            if metadata_error_count is None:
                metadata_error_count = status.metadata_errors
            self._finish(
                outcome="failed",
                old_versions=old_versions,
                new_versions=new_versions,
                metadata_error_count=metadata_error_count,
            )
        else:
            self._finish(
                outcome="success",
                old_versions=old_versions,
                new_versions=new_versions,
                metadata_error_count=metadata_error_count,
            )
        finally:
            self._flight_lock.release()

    def shutdown(self) -> None:
        with self._worker_lock:
            self._shutdown_requested.set()
            self._reap_dead_worker_locked()
            worker = self._worker
        if worker is not None and worker is not current_thread():
            worker.join()
            with self._worker_lock:
                if self._worker is worker and not worker.is_alive():
                    self._worker = None
