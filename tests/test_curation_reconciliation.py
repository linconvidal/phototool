from __future__ import annotations

import os
import time
from pathlib import Path
from threading import Event, Lock, Thread, current_thread
from unittest.mock import patch

from phototool_curation.library import (
    CurationIndex,
    LibraryBoundary,
    LibraryScanCancelled,
    ScanObservation,
    scan_library,
)
from phototool_curation.reconciliation import IndexReconciler, SyncSummaryStore


def _indexed_library(library: Path, cache: Path, jpeg_bytes: bytes):
    month = library / "2026.06"
    month.mkdir()
    (month / "IMG_0001.JPG").write_bytes(jpeg_bytes)
    boundary = LibraryBoundary(library)
    index = CurationIndex(cache / "curation.sqlite3", library_identity=boundary.identity)
    frames = scan_library(boundary)
    index.rebuild(frames)
    return boundary, index, frames


def _join_worker(reconciler: IndexReconciler, timeout: float = 5) -> None:
    worker = reconciler.worker
    if worker is not None:
        worker.join(timeout=timeout)
        assert not worker.is_alive()


def test_reconciliation_failure_keeps_last_committed_index(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    boundary, index, frames = _indexed_library(library, cache, jpeg_bytes)
    database = cache / "curation.sqlite3"
    before = database.read_bytes()

    def fail_scan(_boundary: LibraryBoundary):
        raise OSError("simulated scan failure")

    status = IndexReconciler(boundary, index, scanner=fail_scan).reconcile()

    assert status.state == "failed"
    assert "snapshot anterior foi preservado" in status.message
    assert index.list_frames("2026.06", 1, 24) == frames
    assert database.read_bytes() == before


def test_background_sync_is_single_flight_and_keeps_old_snapshot_readable(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    boundary, index, frames = _indexed_library(library, cache, jpeg_bytes)
    started = Event()
    release = Event()
    scans = []

    def blocking_scan(_boundary: LibraryBoundary, *, observer, cancelled):
        scans.append(True)
        observer(
            ScanObservation(
                "discovering",
                directories_processed=1,
                files_processed=1,
                current_item="2026.06",
            )
        )
        started.set()
        assert release.wait(timeout=5)
        assert not cancelled()
        return frames

    reconciler = IndexReconciler(boundary, index, scanner=blocking_scan)
    first = reconciler.start()
    assert first.started
    assert started.wait(timeout=5)

    second = reconciler.start()

    assert not second.started
    assert second.status.running
    assert "já em andamento" in second.status.message
    assert len(scans) == 1
    assert index.list_frames("2026.06", 1, 24) == frames
    assert reconciler.status.directories_processed == 1
    assert reconciler.status.files_processed == 1
    assert reconciler.status.photos_total is None

    release.set()
    _join_worker(reconciler)
    assert reconciler.status.state == "complete"
    assert len(scans) == 1
    assert index.list_frames("2026.06", 1, 24) == frames


def test_progress_exposes_only_observed_counters_and_bounded_item(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    boundary, index, frames = _indexed_library(library, cache, jpeg_bytes)
    discovery_observed = Event()
    metadata_observed = Event()
    release_discovery = Event()
    release_metadata = Event()

    def observed_scan(_boundary: LibraryBoundary, *, observer, cancelled):
        observer(
            ScanObservation(
                "discovering",
                directories_processed=2,
                files_processed=7,
                current_item="2026.06/private/subfolder",
            )
        )
        discovery_observed.set()
        assert release_discovery.wait(timeout=5)
        observer(
            ScanObservation(
                "reading_metadata",
                directories_processed=2,
                files_processed=7,
                photos_processed=1,
                photos_total=4,
                metadata_errors=1,
                current_item="2026.06/IMG_0001.JPG",
                metadata_error="unreadable-image-metadata",
            )
        )
        metadata_observed.set()
        assert release_metadata.wait(timeout=5)
        assert not cancelled()
        return frames

    reconciler = IndexReconciler(boundary, index, scanner=observed_scan)
    assert reconciler.start().started
    assert discovery_observed.wait(timeout=5)

    discovering = reconciler.status
    assert discovering.phase == "discovering"
    assert discovering.directories_processed == 2
    assert discovering.files_processed == 7
    assert discovering.photos_processed is None
    assert discovering.photos_total is None
    assert discovering.current_item == "subfolder"

    release_discovery.set()
    assert metadata_observed.wait(timeout=5)
    reading = reconciler.status
    assert reading.phase == "reading_metadata"
    assert reading.photos_processed == 1
    assert reading.photos_total == 4
    assert reading.metadata_errors == 1
    assert reading.current_item == "IMG_0001.JPG"

    release_metadata.set()
    _join_worker(reconciler)
    assert reconciler.last_result is not None
    assert reconciler.last_result.metadata_errors == ("unreadable-image-metadata",)


def test_metadata_error_summary_is_bounded_across_many_frames(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    boundary, index, frames = _indexed_library(library, cache, jpeg_bytes)

    def noisy_scan(_boundary: LibraryBoundary, *, observer, cancelled):
        for number in range(20):
            observer(
                ScanObservation(
                    "reading_metadata",
                    photos_processed=number + 1,
                    photos_total=20,
                    metadata_errors=number + 1,
                    metadata_error=f"decoder-error-{number}",
                )
            )
        assert not cancelled()
        return frames

    reconciler = IndexReconciler(boundary, index, scanner=noisy_scan)
    status = reconciler.reconcile()

    assert status.state == "complete"
    assert reconciler.last_result is not None
    assert len(reconciler.last_result.metadata_errors) == 8
    assert reconciler.last_result.metadata_errors == tuple(
        f"decoder-error-{number}" for number in range(8)
    )


def test_shutdown_cancels_and_joins_the_owned_worker(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    boundary, index, _frames = _indexed_library(library, cache, jpeg_bytes)
    started = Event()

    def cancellable_scan(_boundary: LibraryBoundary, *, observer, cancelled):
        observer(ScanObservation("discovering"))
        started.set()
        while not cancelled():
            time.sleep(0.005)
        raise LibraryScanCancelled("cancelled for shutdown")

    reconciler = IndexReconciler(boundary, index, scanner=cancellable_scan)
    assert reconciler.start().started
    assert started.wait(timeout=5)
    worker = reconciler.worker
    assert worker is not None and worker.is_alive()

    reconciler.shutdown()

    assert not worker.is_alive()
    assert reconciler.worker is None
    assert reconciler.status.state == "failed"
    assert not reconciler.start().started


def test_shutdown_serializes_with_worker_admission_and_joins_before_returning(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    boundary, index, _frames = _indexed_library(library, cache, jpeg_bytes)
    admission_paused = Event()
    release_admission = Event()
    shutdown_waiting = Event()
    shutdown_returned = Event()
    scanner_started = Event()
    scanner_stopped = Event()
    lifecycle_lock = Lock()
    admitted_workers: list[Thread] = []
    start_results = []
    scans = []

    class CoordinatedLifecycleLock:
        def __enter__(self):
            if current_thread().name == "test-reconciler-shutdown":
                shutdown_waiting.set()
            lifecycle_lock.acquire()
            return self

        def __exit__(self, *_args):
            lifecycle_lock.release()

    def cancellable_scan(_boundary: LibraryBoundary, *, observer, cancelled):
        scans.append(True)
        scanner_started.set()
        try:
            while not cancelled():
                time.sleep(0.005)
        finally:
            scanner_stopped.set()
        raise LibraryScanCancelled("cancelled during coordinated admission")

    def pause_worker_construction(*args, **kwargs):
        admission_paused.set()
        assert release_admission.wait(timeout=5)
        worker = Thread(*args, **kwargs)
        admitted_workers.append(worker)
        return worker

    reconciler = IndexReconciler(boundary, index, scanner=cancellable_scan)
    reconciler._worker_lock = CoordinatedLifecycleLock()

    def start_sync():
        start_results.append(reconciler.start())

    def shut_down():
        reconciler.shutdown()
        shutdown_returned.set()

    with patch(
        "phototool_curation.reconciliation.Thread",
        side_effect=pause_worker_construction,
    ):
        start_caller = Thread(target=start_sync, name="test-reconciler-start")
        start_caller.start()
        assert admission_paused.wait(timeout=5)
        assert lifecycle_lock.locked()

        shutdown_caller = Thread(target=shut_down, name="test-reconciler-shutdown")
        shutdown_caller.start()
        assert shutdown_waiting.wait(timeout=5)
        assert not shutdown_returned.is_set()
        assert admitted_workers == []

        release_admission.set()
        start_caller.join(timeout=5)
        shutdown_caller.join(timeout=5)

    assert not start_caller.is_alive()
    assert not shutdown_caller.is_alive()
    assert start_results[0].started
    assert scanner_started.is_set()
    assert scanner_stopped.is_set()
    assert shutdown_returned.is_set()
    assert len(admitted_workers) == 1
    assert not admitted_workers[0].daemon
    assert not admitted_workers[0].is_alive()
    assert reconciler.worker is None
    assert reconciler.status.state == "failed"

    assert not reconciler.start().started
    assert scans == [True]
    assert len(admitted_workers) == 1


def test_shutdown_joins_worker_paused_in_exact_finally_tail(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    boundary, index, frames = _indexed_library(library, cache, jpeg_bytes)
    worker_in_finally = Event()
    release_finally = Event()
    shutdown_returned = Event()
    underlying_flight_lock = Lock()
    workers: list[Thread] = []
    scans = []

    class PausingFlightLock:
        def acquire(self, blocking: bool = True):
            return underlying_flight_lock.acquire(blocking=blocking)

        def release(self):
            underlying_flight_lock.release()
            if current_thread().name == "phototool-library-sync":
                worker_in_finally.set()
                assert release_finally.wait(timeout=5)

    def immediate_scan(_boundary: LibraryBoundary):
        scans.append(True)
        workers.append(current_thread())
        return frames

    reconciler = IndexReconciler(boundary, index, scanner=immediate_scan)
    reconciler._flight_lock = PausingFlightLock()
    assert reconciler.start().started
    assert worker_in_finally.wait(timeout=5)
    worker = workers[0]

    assert worker.is_alive()
    assert not worker.daemon
    assert reconciler.worker is worker

    def shut_down():
        reconciler.shutdown()
        shutdown_returned.set()

    shutdown_caller = Thread(target=shut_down, name="test-finally-tail-shutdown")
    shutdown_caller.start()
    assert not shutdown_returned.wait(timeout=0.05)
    assert worker.is_alive()
    assert reconciler.worker is worker

    release_finally.set()
    shutdown_caller.join(timeout=5)

    assert not shutdown_caller.is_alive()
    assert shutdown_returned.is_set()
    assert not worker.is_alive()
    assert reconciler.worker is None
    assert reconciler.status.state == "complete"
    assert not reconciler.start().started
    assert scans == [True]


def test_success_summary_persists_truthful_delta_without_paths(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    boundary, index, _frames = _indexed_library(library, cache, jpeg_bytes)
    summary_store = SyncSummaryStore(os_descriptor := os_open_directory(cache))
    try:
        reconciler = IndexReconciler(boundary, index, summary_store=summary_store)
        status = reconciler.reconcile()
        assert status.state == "complete"
        result = reconciler.last_result
        assert result is not None
        assert result.outcome == "success"
        assert result.old_photo_count == 1
        assert result.new_photo_count == 1
        assert result.added_count == 0
        assert result.updated_count == 0
        assert result.removed_count == 0

        persisted = SyncSummaryStore(os_descriptor)
        try:
            assert persisted.load() == result
        finally:
            persisted.__del__()
        summary_bytes = (cache / "sync-summary.json").read_bytes()
        assert str(library).encode() not in summary_bytes
        assert b"IMG_0001.JPG" not in summary_bytes
    finally:
        summary_store.__del__()
        os.close(os_descriptor)


def os_open_directory(path: Path) -> int:
    return os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))


def test_summary_hard_link_is_rejected_without_modifying_linked_file(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    boundary, index, _frames = _indexed_library(library, cache, jpeg_bytes)
    protected = library.parent / "protected-summary-target"
    protected.write_bytes(b"must-remain-exact")
    os.link(protected, cache / "sync-summary.json")
    descriptor = os_open_directory(cache)
    store = SyncSummaryStore(descriptor)
    before = protected.read_bytes()
    try:
        reconciler = IndexReconciler(boundary, index, summary_store=store)
        status = reconciler.reconcile()
    finally:
        store.__del__()
        os.close(descriptor)

    assert status.state == "complete"
    assert protected.read_bytes() == before
    assert (cache / "sync-summary.json").read_bytes() == before


def test_index_from_another_library_stays_hidden_when_new_scan_fails(
    tmp_path: Path, jpeg_bytes: bytes
):
    library_a = tmp_path / "library-a"
    library_b = tmp_path / "library-b"
    cache = tmp_path / "cache"
    library_a.mkdir()
    library_b.mkdir()
    cache.mkdir()
    (library_a / "PRIVATE_A.JPG").write_bytes(jpeg_bytes)
    (library_b / "PHOTO_B.JPG").write_bytes(jpeg_bytes)
    boundary_a = LibraryBoundary(library_a)
    boundary_b = LibraryBoundary(library_b)
    database = cache / "curation.sqlite3"
    index_a = CurationIndex(database, library_identity=boundary_a.identity)
    index_a.rebuild(scan_library(boundary_a))
    assert index_a.count(".") == 1

    index_b = CurationIndex(database, library_identity=boundary_b.identity)

    assert index_b.folders() == []
    assert index_b.get(scan_library(boundary_a)[0].id) is None

    def fail_scan(_boundary: LibraryBoundary):
        raise OSError("simulated library-b failure")

    status = IndexReconciler(boundary_b, index_b, scanner=fail_scan).reconcile()
    assert status.state == "failed"
    assert index_b.folders() == []
