from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import secrets
import sqlite3
import stat
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from threading import Lock
from typing import TypeVar

import rawpy
from PIL import Image

from .domain import (
    JPEG_EXTENSIONS,
    RAW_EXTENSIONS,
    SUPPORTED_LABELS,
    XMP_EXTENSION,
    EditorialState,
    Flag,
    PhotoFrame,
    PhotoMetadata,
)
from .metadata import MAX_METADATA_SOURCE_BYTES, extract_photo_metadata

LOGGER = logging.getLogger(__name__)
_ReadResult = TypeVar("_ReadResult")
# SQLite bounds how many bound parameters one statement may carry. Batch selections can hold
# hundreds of thousands of ids, so every "IN (...)" lookup walks the selection in chunks.
_SQL_ID_CHUNK = 400


class LibrarySecurityError(RuntimeError):
    """A requested file could escape or violate the configured library boundary."""


class CacheConfigurationError(ValueError):
    """The rebuildable cache is not safely separated from the photo library."""


class LibraryScanCancelled(RuntimeError):
    """The owning process requested that an in-flight library scan stop."""


@dataclass(frozen=True, slots=True)
class ScanObservation:
    phase: str
    directories_processed: int | None = None
    files_processed: int | None = None
    photos_processed: int | None = None
    photos_total: int | None = None
    metadata_errors: int | None = None
    current_item: str | None = None
    metadata_error: str | None = None


class _WrongLibrarySnapshot(CacheConfigurationError):
    """The index is valid SQLite but belongs to another pinned library root."""


class _SyncRequiredSnapshot(CacheConfigurationError):
    """The snapshot is valid enough to diagnose but must be rebuilt before use."""


@dataclass(frozen=True, slots=True)
class _PreviousSnapshotAlias:
    path: Path
    device: int
    inode: int


@dataclass(frozen=True, slots=True)
class FrameQuery:
    search: str | None = None
    keyword: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    flag: str | None = None
    camera: str | None = None
    lens: str | None = None
    min_rating: int | None = None
    gps: str | None = None


@dataclass(frozen=True, slots=True)
class DateFilterOptions:
    years: tuple[tuple[int, int], ...] = ()
    months_by_year: dict[int, tuple[tuple[int, int], ...]] | None = None
    days_by_month: dict[tuple[int, int], tuple[tuple[int, int], ...]] | None = None

    def months_for(self, year: int | None) -> tuple[tuple[int, int], ...]:
        if year is None or self.months_by_year is None:
            return ()
        return self.months_by_year.get(year, ())

    def days_for(self, year: int | None, month: int | None) -> tuple[tuple[int, int], ...]:
        if year is None or month is None or self.days_by_month is None:
            return ()
        return self.days_by_month.get((year, month), ())


class LibraryBoundary:
    _DIRECTORY_FLAGS = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )

    def __init__(self, root: Path | str):
        candidate = Path(root).expanduser()
        if not candidate.is_dir():
            raise ValueError(f"Library root is not an accessible directory: {candidate}")
        if candidate.is_symlink():
            raise LibrarySecurityError("The configured library root may not be a symlink")
        self.root = candidate.resolve(strict=True)
        try:
            self._root_descriptor = os.open(self.root, self._DIRECTORY_FLAGS)
        except OSError as exc:
            raise LibrarySecurityError("Could not pin the configured library root") from exc
        metadata = os.fstat(self._root_descriptor)
        self._root_identity = (metadata.st_dev, metadata.st_ino)
        self.identity = hashlib.sha256(
            f"{self.root}\x00{metadata.st_dev}\x00{metadata.st_ino}".encode()
        ).hexdigest()

    def __del__(self):
        descriptor = getattr(self, "_root_descriptor", None)
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
            self._root_descriptor = None

    @contextmanager
    def open_pinned_root(self) -> Iterator[int]:
        descriptor = os.dup(self._root_descriptor)
        try:
            metadata = os.fstat(descriptor)
            if (metadata.st_dev, metadata.st_ino) != self._root_identity:
                raise LibrarySecurityError("Pinned library root identity changed unexpectedly")
            yield descriptor
        finally:
            os.close(descriptor)

    def _relative_path(self, relative: str) -> PurePosixPath:
        if not relative or "\x00" in relative or "\\" in relative:
            raise LibrarySecurityError("Invalid relative library path")
        path = PurePosixPath(relative)
        if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
            raise LibrarySecurityError("Library paths must be normalized and relative")
        return path

    def _open_directory(self, parts: tuple[str, ...]) -> int:
        descriptor = os.dup(self._root_descriptor)
        try:
            for part in parts:
                following = os.open(part, self._DIRECTORY_FLAGS, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = following
        except OSError as exc:
            os.close(descriptor)
            raise LibrarySecurityError(
                "Library directory traversal encountered an unsafe path"
            ) from exc
        return descriptor

    def open_existing_descriptor(
        self, relative: str, allowed_suffixes: frozenset[str] | None = None
    ) -> tuple[int, os.stat_result]:
        rel = self._relative_path(relative)
        if (
            allowed_suffixes is not None
            and Path(rel.name).suffix.casefold() not in allowed_suffixes
        ):
            raise LibrarySecurityError("Unexpected library file type")
        parent_descriptor = self._open_directory(rel.parts[:-1])
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            descriptor = os.open(rel.name, flags, dir_fd=parent_descriptor)
        except OSError as exc:
            raise LibrarySecurityError("Library file is missing, symlinked, or unsafe") from exc
        finally:
            os.close(parent_descriptor)
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            os.close(descriptor)
            raise LibrarySecurityError("Library file is not a regular file")
        return descriptor, metadata

    def resolve_existing(
        self, relative: str, allowed_suffixes: frozenset[str] | None = None
    ) -> Path:
        descriptor, _ = self.open_existing_descriptor(relative, allowed_suffixes)
        try:
            resolved = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        except OSError as exc:
            raise LibrarySecurityError("Could not resolve the pinned library file") from exc
        finally:
            os.close(descriptor)
        if not resolved.is_relative_to(self.root):
            raise LibrarySecurityError("Library file escapes the configured root")
        return resolved

    @contextmanager
    def open_sidecar_parent(self, relative: str) -> Iterator[tuple[int, str]]:
        rel = self._relative_path(relative)
        if Path(rel.name).suffix.casefold() != XMP_EXTENSION:
            raise LibrarySecurityError("Only XMP sidecars may be opened for writing")
        descriptor = self._open_directory(rel.parts[:-1])
        try:
            yield descriptor, rel.name
        finally:
            os.close(descriptor)

    @contextmanager
    def open_fuji_profile_parent(self, relative: str) -> Iterator[tuple[int, str]]:
        """Open a pinned parent for an existing X RAW Studio FP2 profile only."""

        rel = self._relative_path(relative)
        if Path(rel.name).suffix.casefold() != ".fp2":
            raise LibrarySecurityError("Only FP2 profiles may be opened for writing")
        descriptor = self._open_directory(rel.parts[:-1])
        try:
            yield descriptor, rel.name
        finally:
            os.close(descriptor)


def _relative(parent: str, name: str) -> str:
    if parent == ".":
        return name
    return f"{parent}/{name}"


def _frame_id(source_rel: str, authority_rel: str) -> str:
    value = f"{source_rel}\x00{authority_rel}".encode()
    return hashlib.sha256(value).hexdigest()[:24]


def media_identity_version(metadata: os.stat_result) -> str:
    return hashlib.sha256(
        (
            f"{metadata.st_dev}\x00{metadata.st_ino}\x00{metadata.st_size}"
            f"\x00{metadata.st_mtime_ns}\x00{metadata.st_ctime_ns}"
        ).encode()
    ).hexdigest()[:16]


def _source_identity(boundary: LibraryBoundary, relative: str) -> tuple[int, int, str]:
    descriptor, metadata = boundary.open_existing_descriptor(
        relative, RAW_EXTENSIONS | JPEG_EXTENSIONS
    )
    os.close(descriptor)
    return metadata.st_dev, metadata.st_ino, media_identity_version(metadata)


def _preview_dimensions(boundary: LibraryBoundary, relative: str) -> tuple[int, int, bool]:
    suffix = Path(relative).suffix.casefold()
    allowed_suffixes = JPEG_EXTENSIONS if suffix in JPEG_EXTENSIONS else RAW_EXTENSIONS
    descriptor, metadata = boundary.open_existing_descriptor(relative, allowed_suffixes)
    if metadata.st_size > MAX_METADATA_SOURCE_BYTES:
        os.close(descriptor)
        return 3, 2, False
    if suffix in RAW_EXTENSIONS:
        try:
            with rawpy.imread(f"/proc/self/fd/{descriptor}") as raw:
                width = raw.sizes.width
                height = raw.sizes.height
                flip = raw.sizes.flip
        except Exception:
            LOGGER.exception("Preview dimensions could not be read safely for %s", relative)
            return 3, 2, False
        finally:
            os.close(descriptor)
        if flip in {5, 6}:
            width, height = height, width
        if width <= 0 or height <= 0:
            return 3, 2, False
        return width, height, True
    try:
        with os.fdopen(descriptor, "rb") as stream, Image.open(stream) as image:
            width, height = image.size
            orientation = image.getexif().get(274)
    except Exception:
        LOGGER.exception("Preview dimensions could not be read safely for %s", relative)
        return 3, 2, False
    if orientation in {5, 6, 7, 8}:
        width, height = height, width
    if width <= 0 or height <= 0:
        return 3, 2, False
    return width, height, True


def _photo_metadata(
    boundary: LibraryBoundary,
    raw_rel: str | None,
    jpeg_rel: str | None,
) -> PhotoMetadata:
    """Read technical capture metadata from exactly one authoritative media file.

    RAW is authoritative whenever present. JPEG EXIF is read only for standalone JPEG
    frames. Adjacent XMP remains editorial state and is never used as a technical
    fallback.
    """

    rel = raw_rel or jpeg_rel
    if rel is None:
        return PhotoMetadata(status="error", error="unexpected-metadata-error")
    allowed_suffixes = RAW_EXTENSIONS if raw_rel is not None else JPEG_EXTENSIONS
    try:
        descriptor, metadata = boundary.open_existing_descriptor(rel, allowed_suffixes)
        try:
            return extract_photo_metadata(descriptor, rel, metadata.st_size)
        finally:
            os.close(descriptor)
    except Exception:
        LOGGER.exception("Metadata extraction failed safely for %s", rel)
        return PhotoMetadata(status="error", error="unexpected-metadata-error")


def _sidecar_issue(canonical: list[str], legacy: list[str]) -> str | None:
    if len(canonical) > 1:
        return "Multiple canonical XMP sidecars share this basename"
    if legacy and canonical:
        return "Canonical and extension-qualified XMP sidecars both exist"
    if legacy:
        return "Extension-qualified XMP sidecar requires manual migration"
    return None


def scan_library(
    boundary: LibraryBoundary,
    *,
    observer: Callable[[ScanObservation], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> list[PhotoFrame]:
    media: dict[tuple[str, str], dict[str, list[str]]] = defaultdict(
        lambda: {"raw": [], "jpeg": []}
    )
    canonical_xmp: dict[tuple[str, str], list[str]] = defaultdict(list)
    legacy_xmp: dict[tuple[str, str], list[str]] = defaultdict(list)
    media_extensions = RAW_EXTENSIONS | JPEG_EXTENSIONS
    directories_processed = 0
    files_processed = 0

    def check_cancelled() -> None:
        if cancelled is not None and cancelled():
            raise LibraryScanCancelled("Library scan was cancelled by its owner")

    def report(observation: ScanObservation) -> None:
        if observer is not None:
            observer(observation)

    def fail_walk(error: OSError) -> None:
        raise error

    report(ScanObservation("discovering"))
    with boundary.open_pinned_root() as root_descriptor:
        walk = os.fwalk(
            ".",
            topdown=True,
            onerror=fail_walk,
            follow_symlinks=False,
            dir_fd=root_descriptor,
        )
        for current, directories, filenames, current_descriptor in walk:
            check_cancelled()
            relative_parent = PurePosixPath(current).as_posix().removeprefix("./")
            if not relative_parent:
                relative_parent = "."

            safe_directories = []
            for name in sorted(directories):
                if name.startswith("."):
                    continue
                try:
                    metadata = os.stat(
                        name,
                        dir_fd=current_descriptor,
                        follow_symlinks=False,
                    )
                except OSError as exc:
                    raise LibrarySecurityError(
                        "Library changed while it was being scanned"
                    ) from exc
                if stat.S_ISDIR(metadata.st_mode):
                    safe_directories.append(name)
            directories[:] = safe_directories

            directories_processed += 1
            report(
                ScanObservation(
                    "discovering",
                    directories_processed=directories_processed,
                    files_processed=files_processed,
                    current_item=relative_parent,
                )
            )

            for filename in sorted(filenames):
                check_cancelled()
                if filename.startswith("."):
                    continue
                try:
                    metadata = os.stat(
                        filename,
                        dir_fd=current_descriptor,
                        follow_symlinks=False,
                    )
                except OSError as exc:
                    raise LibrarySecurityError(
                        "Library changed while it was being scanned"
                    ) from exc
                if not stat.S_ISREG(metadata.st_mode):
                    continue

                path = Path(filename)
                suffix = path.suffix.casefold()
                relative = _relative(relative_parent, filename)
                files_processed += 1
                report(
                    ScanObservation(
                        "discovering",
                        directories_processed=directories_processed,
                        files_processed=files_processed,
                        current_item=relative,
                    )
                )
                if suffix in RAW_EXTENSIONS:
                    media[(relative_parent, path.stem.casefold())]["raw"].append(relative)
                    continue
                if suffix in JPEG_EXTENSIONS:
                    media[(relative_parent, path.stem.casefold())]["jpeg"].append(relative)
                    continue
                if suffix != XMP_EXTENSION:
                    continue

                inner = Path(path.stem)
                if inner.suffix.casefold() in media_extensions:
                    key = (relative_parent, inner.stem.casefold())
                    legacy_xmp[key].append(relative)
                else:
                    key = (relative_parent, path.stem.casefold())
                    canonical_xmp[key].append(relative)

    photos_total = sum(
        len(group["raw"]) if group["raw"] else len(group["jpeg"]) for group in media.values()
    )
    photos_processed = 0
    metadata_errors = 0
    report(
        ScanObservation(
            "reading_metadata",
            directories_processed=directories_processed,
            files_processed=files_processed,
            photos_processed=0,
            photos_total=photos_total,
            metadata_errors=0,
        )
    )

    def frame_processed(frame: PhotoFrame) -> None:
        nonlocal metadata_errors, photos_processed
        photos_processed += 1
        if frame.metadata.error is not None:
            metadata_errors += 1
        report(
            ScanObservation(
                "reading_metadata",
                directories_processed=directories_processed,
                files_processed=files_processed,
                photos_processed=photos_processed,
                photos_total=photos_total,
                metadata_errors=metadata_errors,
                current_item=frame.preview_rel,
                metadata_error=frame.metadata.error,
            )
        )

    frames: list[PhotoFrame] = []
    for (folder, stem_key), group in sorted(media.items()):
        check_cancelled()
        raws = sorted(group["raw"], key=str.casefold)
        jpegs = sorted(group["jpeg"], key=str.casefold)
        canonical = sorted(canonical_xmp.get((folder, stem_key), []), key=str.casefold)
        legacy = sorted(legacy_xmp.get((folder, stem_key), []), key=str.casefold)
        sidecar_problem = _sidecar_issue(canonical, legacy)

        if raws:
            media_problem = None
            if len(raws) > 1:
                media_problem = "Multiple RAW files share this exact basename"
            elif len(jpegs) > 1:
                media_problem = "Multiple JPEG previews share this exact basename"
            issue = "; ".join(filter(None, (media_problem, sidecar_problem))) or None
            jpeg = jpegs[0] if len(jpegs) == 1 else None
            for raw in raws:
                authority = (
                    canonical[0]
                    if len(canonical) == 1
                    else str(PurePosixPath(raw).with_suffix(XMP_EXTENSION))
                )
                source_device, source_inode, source_version = _source_identity(boundary, raw)
                preview_device, preview_inode, preview_version = _source_identity(
                    boundary, jpeg or raw
                )
                preview_width, preview_height, _dimensions_observed = _preview_dimensions(
                    boundary, jpeg or raw
                )
                photo_metadata = _photo_metadata(boundary, raw, jpeg)
                frame = PhotoFrame(
                    id=_frame_id(raw, authority),
                    folder=folder,
                    stem=PurePosixPath(raw).stem,
                    authority_rel=authority,
                    raw_rel=raw,
                    jpeg_rel=jpeg,
                    source_device=source_device,
                    source_inode=source_inode,
                    source_version=source_version,
                    preview_device=preview_device,
                    preview_inode=preview_inode,
                    preview_version=preview_version,
                    preview_width=preview_width,
                    preview_height=preview_height,
                    metadata=photo_metadata,
                    writable=issue is None,
                    issue=issue,
                )
                frames.append(frame)
                frame_processed(frame)
            continue

        jpeg_problem = (
            "Multiple standalone JPEG files share this exact basename" if len(jpegs) > 1 else None
        )
        issue = "; ".join(filter(None, (jpeg_problem, sidecar_problem))) or None
        for jpeg in jpegs:
            check_cancelled()
            authority = (
                canonical[0]
                if len(canonical) == 1
                else str(PurePosixPath(jpeg).with_suffix(XMP_EXTENSION))
            )
            source_device, source_inode, source_version = _source_identity(boundary, jpeg)
            preview_version = source_version
            preview_width, preview_height, _dimensions_observed = _preview_dimensions(
                boundary, jpeg
            )
            photo_metadata = _photo_metadata(boundary, None, jpeg)
            frame = PhotoFrame(
                id=_frame_id(jpeg, authority),
                folder=folder,
                stem=PurePosixPath(jpeg).stem,
                authority_rel=authority,
                raw_rel=None,
                jpeg_rel=jpeg,
                source_device=source_device,
                source_inode=source_inode,
                source_version=source_version,
                preview_device=source_device,
                preview_inode=source_inode,
                preview_version=preview_version,
                preview_width=preview_width,
                preview_height=preview_height,
                metadata=photo_metadata,
                writable=issue is None,
                issue=issue,
            )
            frames.append(frame)
            frame_processed(frame)

    return sorted(
        frames, key=lambda frame: (frame.folder.casefold(), frame.stem.casefold(), frame.id)
    )


class CacheBoundary:
    def __init__(self, path: Path, descriptor: int):
        self.path = path
        self.descriptor = descriptor

    def __del__(self):
        descriptor = getattr(self, "descriptor", None)
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
            self.descriptor = None

    @property
    def database_path(self) -> Path:
        return Path(f"/proc/self/fd/{self.descriptor}/curation.sqlite3")


def prepare_cache_directory(cache_dir: Path | str, boundary: LibraryBoundary) -> CacheBoundary:
    candidate = Path(cache_dir).expanduser().absolute()
    projected = candidate.resolve(strict=False)
    if projected == boundary.root or projected.is_relative_to(boundary.root):
        raise CacheConfigurationError("Cache directory must be outside the photo library")
    if candidate.exists() and candidate.is_symlink():
        raise CacheConfigurationError("Cache directory may not be a symlink")
    candidate.parent.mkdir(parents=True, exist_ok=True)
    parent = candidate.parent.resolve(strict=True)
    parent_descriptor = os.open(parent, LibraryBoundary._DIRECTORY_FLAGS)
    try:
        actual_parent = Path(os.readlink(f"/proc/self/fd/{parent_descriptor}"))
        actual_candidate = actual_parent / candidate.name
        if actual_candidate == boundary.root or actual_candidate.is_relative_to(boundary.root):
            raise CacheConfigurationError("Cache directory must be outside the photo library")
        try:
            os.mkdir(candidate.name, mode=0o700, dir_fd=parent_descriptor)
        except FileExistsError:
            pass
        descriptor = os.open(
            candidate.name, LibraryBoundary._DIRECTORY_FLAGS, dir_fd=parent_descriptor
        )
    except OSError as exc:
        raise CacheConfigurationError(
            "Could not safely create or open the cache directory"
        ) from exc
    finally:
        os.close(parent_descriptor)
    try:
        actual = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
    except OSError as exc:
        os.close(descriptor)
        raise CacheConfigurationError("Could not verify the pinned cache directory") from exc
    if actual == boundary.root or actual.is_relative_to(boundary.root):
        os.close(descriptor)
        raise CacheConfigurationError("Cache directory must be outside the photo library")
    return CacheBoundary(actual, descriptor)


class CurationIndex:
    _AUXILIARY_SUFFIXES = ("-journal", "-wal", "-shm")
    _FORMAT_VERSION = "4"
    _SUPPORTED_FORMAT_VERSIONS = frozenset({"4"})
    _SYNC_REQUIRED_FORMAT_VERSIONS = frozenset({"2", "3"})
    _FRAME_VALUE_COLUMNS = (
        "id",
        "folder",
        "stem",
        "authority_rel",
        "raw_rel",
        "jpeg_rel",
        "source_device",
        "source_inode",
        "source_version",
        "preview_device",
        "preview_inode",
        "preview_version",
        "preview_width",
        "preview_height",
        "metadata_captured_at",
        "metadata_camera_make",
        "metadata_camera_model",
        "metadata_lens",
        "metadata_focal_length",
        "metadata_aperture",
        "metadata_exposure_seconds",
        "metadata_iso",
        "metadata_latitude",
        "metadata_longitude",
        "metadata_width",
        "metadata_height",
        "metadata_status",
        "metadata_error",
        "editorial_flag",
        "editorial_good",
        "editorial_rating",
        "editorial_label",
        "editorial_version",
        "writable",
        "issue",
    )
    _FRAME_COLUMNS = frozenset(_FRAME_VALUE_COLUMNS)
    _KEYWORD_VALUE_COLUMNS = ("frame_id", "keyword", "keyword_casefold", "ordinal")
    _KEYWORD_COLUMNS = frozenset(_KEYWORD_VALUE_COLUMNS)
    _METADATA_COLUMNS = frozenset({"key", "value"})
    _METADATA_KEYS = frozenset({"library_identity", "format_version", "snapshot_state"})
    _MAX_PATH_CHARACTERS = 4096
    _MAX_NAME_CHARACTERS = 255
    _MAX_METADATA_TEXT_CHARACTERS = 256
    _MAX_KEYWORD_CHARACTERS = 160
    _MAX_KEYWORDS_PER_FRAME = 512
    _MAX_ERROR_CHARACTERS = 1024
    _MAX_ISSUE_CHARACTERS = 512
    _MAX_DIMENSION = 1_000_000
    _HEX_DIGITS = frozenset("0123456789abcdef")
    _METADATA_STATUSES = frozenset({"missing", "available", "partial", "error"})
    _EDITORIAL_FLAGS = frozenset(flag.value for flag in Flag)
    _EDITORIAL_LABELS = frozenset(label for label in SUPPORTED_LABELS if label is not None)

    def __init__(self, database_path: Path, library_identity: str | None = None):
        self.database_path = database_path
        self.library_identity = library_identity
        self.snapshot_state = "missing"
        self.snapshot_photo_count = 0
        self._publication_lock = Lock()
        self._editorial_revision = 0
        self._editorial_updates: dict[str, tuple[int, EditorialState]] = {}
        self._load_existing_snapshot()

    @property
    def snapshot_ready(self) -> bool:
        return self.snapshot_state == "ready"

    @property
    def startup_message(self) -> str:
        if self.snapshot_state == "ready":
            noun = "fotografia" if self.snapshot_photo_count == 1 else "fotografias"
            return (
                f"Snapshot carregado: {self.snapshot_photo_count} {noun}. "
                "Sincronização manual disponível."
            )
        if self.snapshot_state == "missing":
            return "Nenhum snapshot disponível. Sincronize a biblioteca."
        if self.snapshot_state == "wrong-library":
            return (
                "O snapshot pertence a outra biblioteca e não foi carregado. "
                "Sincronize a biblioteca."
            )
        if self.snapshot_state == "sync-required":
            return "Snapshot de uma versão anterior. Sincronize a biblioteca."
        return "Snapshot inválido ou incompatível. Sincronize a biblioteca."

    @staticmethod
    def _validate_index_inode(path: Path, *, required: bool) -> None:
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            if required:
                raise CacheConfigurationError("Index database disappeared unexpectedly") from None
            return
        if not stat.S_ISREG(metadata.st_mode):
            raise CacheConfigurationError("Index files must be regular, non-symlinked files")
        if metadata.st_nlink != 1:
            raise CacheConfigurationError("Index files may not have hard links")

    @classmethod
    def _reject_auxiliary_files(cls, path: Path) -> None:
        for suffix in cls._AUXILIARY_SUFFIXES:
            auxiliary = Path(f"{path}{suffix}")
            try:
                auxiliary.lstat()
            except FileNotFoundError:
                continue
            raise CacheConfigurationError(
                "Index database has an uncommitted journal or WAL companion"
            )

    @staticmethod
    def _reject_unresolved_previous_snapshots(path: Path) -> None:
        for candidate in path.parent.iterdir():
            if candidate.name.startswith(".curation-previous-") and candidate.name.endswith(
                ".sqlite3"
            ):
                raise CacheConfigurationError(
                    "Index cache contains an unresolved previous snapshot"
                )

    @staticmethod
    def _connect_path(path: Path, mode: str) -> sqlite3.Connection:
        uri = f"file:{path}?mode={mode}&nofollow=1"
        connection = sqlite3.connect(uri, timeout=10, uri=True)
        connection.row_factory = sqlite3.Row
        return connection

    def _matches_configured_library(self, connection: sqlite3.Connection) -> bool:
        if self.library_identity is None:
            return True
        row = connection.execute(
            "SELECT value FROM index_metadata WHERE key = 'library_identity'"
        ).fetchone()
        return row is not None and row["value"] == self.library_identity

    @staticmethod
    def _semantic_error(family: str) -> CacheConfigurationError:
        return CacheConfigurationError(f"Index frame violates {family} invariants")

    @classmethod
    def _bounded_text(
        cls,
        value: object,
        *,
        maximum: int,
        optional: bool = False,
    ) -> str | None:
        if value is None and optional:
            return None
        if type(value) is not str or not value or len(value) > maximum or "\x00" in value:
            raise cls._semantic_error("bounded string")
        return value

    @staticmethod
    def _keyword_key(value: str) -> str:
        return unicodedata.normalize("NFC", value.strip()).casefold()

    @classmethod
    def _bounded_keyword(cls, value: object) -> str:
        text = cls._bounded_text(value, maximum=cls._MAX_KEYWORD_CHARACTERS)
        assert text is not None
        if any(unicodedata.category(character).startswith("C") for character in text):
            raise cls._semantic_error("keyword text")
        return text

    @classmethod
    def _relative_snapshot_path(
        cls,
        value: object,
        *,
        suffixes: frozenset[str] | None = None,
    ) -> PurePosixPath:
        text = cls._bounded_text(value, maximum=cls._MAX_PATH_CHARACTERS)
        assert text is not None
        if "\\" in text:
            raise cls._semantic_error("safe relative path")
        path = PurePosixPath(text)
        if (
            path.is_absolute()
            or str(path) != text
            or any(part in {"", ".", ".."} for part in path.parts)
        ):
            raise cls._semantic_error("safe relative path")
        if suffixes is not None and Path(path.name).suffix.casefold() not in suffixes:
            raise cls._semantic_error("expected extension")
        return path

    @classmethod
    def _folder_path(cls, value: object) -> str:
        if value == ".":
            return "."
        return str(cls._relative_snapshot_path(value))

    @classmethod
    def _identity_integer(cls, value: object, *, allow_zero: bool) -> int:
        minimum = 0 if allow_zero else 1
        if type(value) is not int or value < minimum:
            raise cls._semantic_error("required identity")
        return value

    @classmethod
    def _identity_version(cls, value: object) -> str:
        text = cls._bounded_text(value, maximum=16)
        assert text is not None
        if len(text) != 16 or any(character not in cls._HEX_DIGITS for character in text):
            raise cls._semantic_error("required identity")
        return text

    @classmethod
    def _positive_dimension(cls, value: object) -> int:
        if type(value) is not int or not 1 <= value <= cls._MAX_DIMENSION:
            raise cls._semantic_error("positive dimension")
        return value

    @classmethod
    def _optional_number(
        cls,
        value: object,
        *,
        minimum: float,
        maximum: float,
    ) -> float | None:
        if value is None:
            return None
        if type(value) not in {int, float}:
            raise cls._semantic_error("metadata number")
        number = float(value)
        if not math.isfinite(number) or not minimum <= number <= maximum:
            raise cls._semantic_error("metadata number")
        return number

    @classmethod
    def _validate_frame_paths(cls, row: sqlite3.Row) -> None:
        folder = cls._folder_path(row["folder"])
        raw = (
            cls._relative_snapshot_path(row["raw_rel"], suffixes=RAW_EXTENSIONS)
            if row["raw_rel"] is not None
            else None
        )
        jpeg = (
            cls._relative_snapshot_path(row["jpeg_rel"], suffixes=JPEG_EXTENSIONS)
            if row["jpeg_rel"] is not None
            else None
        )
        if raw is None and jpeg is None:
            raise cls._semantic_error("RAW/JPEG combination")
        if (
            raw is not None
            and jpeg is not None
            and (raw.parent != jpeg.parent or raw.stem.casefold() != jpeg.stem.casefold())
        ):
            raise cls._semantic_error("RAW/JPEG combination")

        source = raw or jpeg
        assert source is not None
        authority = cls._relative_snapshot_path(
            row["authority_rel"], suffixes=frozenset({XMP_EXTENSION})
        )
        if (
            str(source.parent) != folder
            or str(authority.parent) != folder
            or authority.stem.casefold() != source.stem.casefold()
        ):
            raise cls._semantic_error("RAW/JPEG authority combination")

        stem = cls._bounded_text(row["stem"], maximum=cls._MAX_NAME_CHARACTERS)
        if stem != source.stem or "/" in stem or "\\" in stem:
            raise cls._semantic_error("frame stem")
        frame_id = cls._bounded_text(row["id"], maximum=24)
        if (
            frame_id != _frame_id(str(source), str(authority))
            or len(frame_id) != 24
            or any(character not in cls._HEX_DIGITS for character in frame_id)
        ):
            raise cls._semantic_error("frame identity")

    @classmethod
    def _validate_frame_metadata(cls, row: sqlite3.Row) -> None:
        captured_at = cls._bounded_text(row["metadata_captured_at"], maximum=64, optional=True)
        if captured_at is not None:
            try:
                datetime.fromisoformat(captured_at)
            except ValueError as exc:
                raise cls._semantic_error("capture timestamp") from exc

        for column in ("metadata_camera_make", "metadata_camera_model", "metadata_lens"):
            cls._bounded_text(
                row[column],
                maximum=cls._MAX_METADATA_TEXT_CHARACTERS,
                optional=True,
            )

        cls._optional_number(row["metadata_focal_length"], minimum=0.01, maximum=10_000)
        cls._optional_number(row["metadata_aperture"], minimum=0.1, maximum=128)
        cls._optional_number(row["metadata_exposure_seconds"], minimum=0.000001, maximum=86_400)
        iso = row["metadata_iso"]
        if iso is not None and (type(iso) is not int or not 1 <= iso <= 10_000_000):
            raise cls._semantic_error("metadata ISO")
        latitude = cls._optional_number(row["metadata_latitude"], minimum=-90, maximum=90)
        longitude = cls._optional_number(row["metadata_longitude"], minimum=-180, maximum=180)
        if (latitude is None) != (longitude is None):
            raise cls._semantic_error("metadata coordinates")

        width = row["metadata_width"]
        height = row["metadata_height"]
        if (width is None) != (height is None):
            raise cls._semantic_error("metadata dimension")
        if width is not None:
            cls._positive_dimension(width)
            cls._positive_dimension(height)

        status = row["metadata_status"]
        if type(status) is not str or status not in cls._METADATA_STATUSES:
            raise cls._semantic_error("metadata status")
        error = cls._bounded_text(
            row["metadata_error"], maximum=cls._MAX_ERROR_CHARACTERS, optional=True
        )
        has_values = any(
            row[column] is not None
            for column in cls._FRAME_VALUE_COLUMNS
            if column.startswith("metadata_")
            and column not in {"metadata_status", "metadata_error"}
        )
        expected_shape = {
            "missing": (False, False),
            "available": (True, False),
            "partial": (True, True),
            "error": (False, True),
        }[status]
        if (has_values, error is not None) != expected_shape:
            raise cls._semantic_error("metadata status")

    @classmethod
    def _validate_frame_editorial(cls, row: sqlite3.Row) -> None:
        flag = row["editorial_flag"]
        if type(flag) is not str or flag not in cls._EDITORIAL_FLAGS:
            raise cls._semantic_error("editorial flag")
        good = row["editorial_good"]
        if good is not None and (type(good) is not int or good not in {0, 1}):
            raise cls._semantic_error("editorial good")
        rating = row["editorial_rating"]
        if type(rating) is not int or rating not in range(6):
            raise cls._semantic_error("editorial rating")
        label = row["editorial_label"]
        if label is not None and (type(label) is not str or label not in cls._EDITORIAL_LABELS):
            raise cls._semantic_error("editorial label")
        cls._bounded_text(row["editorial_version"], maximum=64)

    @classmethod
    def _validate_frame_row(cls, row: sqlite3.Row) -> None:
        cls._validate_frame_paths(row)
        cls._identity_integer(row["source_device"], allow_zero=True)
        cls._identity_integer(row["source_inode"], allow_zero=False)
        cls._identity_version(row["source_version"])
        cls._identity_integer(row["preview_device"], allow_zero=True)
        cls._identity_integer(row["preview_inode"], allow_zero=False)
        cls._identity_version(row["preview_version"])
        if (row["raw_rel"] is None or row["jpeg_rel"] is None) and (
            row["source_device"],
            row["source_inode"],
            row["source_version"],
        ) != (
            row["preview_device"],
            row["preview_inode"],
            row["preview_version"],
        ):
            raise cls._semantic_error("preview identity")
        cls._positive_dimension(row["preview_width"])
        cls._positive_dimension(row["preview_height"])
        cls._validate_frame_metadata(row)
        cls._validate_frame_editorial(row)

        writable = row["writable"]
        if type(writable) is not int or writable not in {0, 1}:
            raise cls._semantic_error("writable domain")
        issue = cls._bounded_text(row["issue"], maximum=cls._MAX_ISSUE_CHARACTERS, optional=True)
        if (writable == 1 and issue is not None) or (writable == 0 and issue is None):
            raise cls._semantic_error("writable issue consistency")

    @classmethod
    def _validate_frame_rows(cls, connection: sqlite3.Connection) -> int:
        columns = ", ".join(cls._FRAME_VALUE_COLUMNS)
        count = 0
        for row in connection.execute(f"SELECT {columns} FROM frames"):
            cls._validate_frame_row(row)
            count += 1
        return count

    @staticmethod
    def _has_keyword_table(connection: sqlite3.Connection) -> bool:
        row = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'frame_keywords'"
        ).fetchone()
        return row is not None

    @classmethod
    def _validate_keyword_rows(cls, connection: sqlite3.Connection) -> None:
        if not cls._has_keyword_table(connection):
            return
        keyword_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(frame_keywords)").fetchall()
        }
        if keyword_columns != cls._KEYWORD_COLUMNS:
            raise CacheConfigurationError("Keyword index schema is incompatible")
        counts: dict[str, int] = defaultdict(int)
        seen: set[tuple[str, str]] = set()
        for row in connection.execute(
            "SELECT frame_id, keyword, keyword_casefold, ordinal FROM frame_keywords "
            "ORDER BY frame_id, ordinal"
        ):
            frame_id = cls._bounded_text(row["frame_id"], maximum=24)
            assert frame_id is not None
            keyword = cls._bounded_keyword(row["keyword"])
            key = cls._bounded_text(row["keyword_casefold"], maximum=cls._MAX_KEYWORD_CHARACTERS)
            if key != cls._keyword_key(keyword):
                raise cls._semantic_error("keyword casefold")
            ordinal = row["ordinal"]
            if type(ordinal) is not int or ordinal < 0:
                raise cls._semantic_error("keyword ordinal")
            identity = (frame_id, key)
            if identity in seen:
                raise cls._semantic_error("keyword duplicate")
            seen.add(identity)
            counts[frame_id] += 1
            if counts[frame_id] > cls._MAX_KEYWORDS_PER_FRAME:
                raise cls._semantic_error("keyword count")

    def _validate_snapshot(self, path: Path, *, allow_legacy: bool) -> int:
        self._validate_index_inode(path, required=True)
        self._reject_auxiliary_files(path)
        connection = self._connect_path(path, "ro")
        try:
            connection.execute("PRAGMA query_only=ON")
            check = [row[0] for row in connection.execute("PRAGMA quick_check").fetchall()]
            if check != ["ok"]:
                raise CacheConfigurationError("Index database failed SQLite quick_check")

            frame_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(frames)").fetchall()
            }
            metadata_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(index_metadata)").fetchall()
            }
            if metadata_columns != self._METADATA_COLUMNS:
                raise CacheConfigurationError("Index schema is incompatible")

            metadata = {
                row["key"]: row["value"]
                for row in connection.execute("SELECT key, value FROM index_metadata").fetchall()
            }
            if not set(metadata).issubset(self._METADATA_KEYS):
                raise CacheConfigurationError("Index metadata contains unsupported keys")
            if (
                self.library_identity is not None
                and metadata.get("library_identity") != self.library_identity
            ):
                raise _WrongLibrarySnapshot("Index belongs to a different library root")

            version = metadata.get("format_version")
            state = metadata.get("snapshot_state")
            has_snapshot_markers = version is not None or state is not None
            if has_snapshot_markers:
                if state != "complete" or version not in (
                    self._SUPPORTED_FORMAT_VERSIONS | self._SYNC_REQUIRED_FORMAT_VERSIONS
                ):
                    raise CacheConfigurationError("Index snapshot is incomplete or unsupported")
                if connection.execute("PRAGMA user_version").fetchone()[0] != int(version):
                    raise CacheConfigurationError("Index user version is incompatible")
                if version in self._SYNC_REQUIRED_FORMAT_VERSIONS:
                    raise _SyncRequiredSnapshot(
                        "Snapshot predates the independent xmpDM:good field"
                    )
                if version not in self._SUPPORTED_FORMAT_VERSIONS:
                    raise CacheConfigurationError("Index snapshot is incomplete or unsupported")
                if not self._has_keyword_table(connection):
                    raise _SyncRequiredSnapshot("Keyword index table is missing")
            elif not allow_legacy:
                raise CacheConfigurationError("New index snapshot is missing completion markers")

            if frame_columns != self._FRAME_COLUMNS:
                raise CacheConfigurationError("Index schema is incompatible")

            frame_count = self._validate_frame_rows(connection)
            self._validate_keyword_rows(connection)
            return frame_count
        finally:
            connection.close()

    def _load_existing_snapshot(self) -> None:
        try:
            self._reject_unresolved_previous_snapshots(self.database_path)
        except (CacheConfigurationError, OSError) as exc:
            self.snapshot_state = "invalid"
            self.snapshot_photo_count = 0
            LOGGER.warning("Photo index snapshot was not loaded: %s", exc)
            return
        try:
            self.database_path.lstat()
        except FileNotFoundError:
            self.snapshot_state = "missing"
            self.snapshot_photo_count = 0
            return

        try:
            photo_count = self._validate_snapshot(self.database_path, allow_legacy=True)
        except _WrongLibrarySnapshot as exc:
            self.snapshot_state = "wrong-library"
            self.snapshot_photo_count = 0
            LOGGER.warning("Photo index snapshot was not loaded: %s", exc)
            return
        except _SyncRequiredSnapshot as exc:
            self.snapshot_state = "sync-required"
            self.snapshot_photo_count = 0
            LOGGER.warning("Photo index snapshot requires synchronization: %s", exc)
            return
        except (CacheConfigurationError, OSError, sqlite3.DatabaseError) as exc:
            self.snapshot_state = "invalid"
            self.snapshot_photo_count = 0
            LOGGER.warning("Photo index snapshot was not loaded: %s", exc)
            return

        self.snapshot_state = "ready"
        self.snapshot_photo_count = photo_count

    def mark_sync_required(self, reason: str) -> None:
        with self._publication_lock:
            self.snapshot_state = "sync-required"
            self.snapshot_photo_count = 0
        LOGGER.warning("Photo index snapshot requires synchronization: %s", reason)

    def _read(
        self,
        operation: Callable[[sqlite3.Connection], _ReadResult],
        default: _ReadResult,
    ) -> _ReadResult:
        if not self.snapshot_ready:
            return default
        with self._publication_lock:
            if not self.snapshot_ready:
                return default
            try:
                self._validate_index_inode(self.database_path, required=True)
                self._reject_auxiliary_files(self.database_path)
                connection = self._connect_path(self.database_path, "ro")
                try:
                    connection.execute("PRAGMA query_only=ON")
                    if not self._matches_configured_library(connection):
                        self.snapshot_state = "wrong-library"
                        self.snapshot_photo_count = 0
                        return default
                    return operation(connection)
                finally:
                    connection.close()
            except (
                CacheConfigurationError,
                OSError,
                sqlite3.DatabaseError,
                TypeError,
                ValueError,
            ) as exc:
                self.snapshot_state = "invalid"
                self.snapshot_photo_count = 0
                LOGGER.warning("Photo index snapshot became unavailable: %s", exc)
                return default

    @classmethod
    def _create_schema(cls, connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            CREATE TABLE frames (
                id TEXT PRIMARY KEY,
                folder TEXT NOT NULL,
                stem TEXT NOT NULL,
                authority_rel TEXT NOT NULL,
                raw_rel TEXT,
                jpeg_rel TEXT,
                source_device INTEGER NOT NULL,
                source_inode INTEGER NOT NULL,
                source_version TEXT NOT NULL,
                preview_device INTEGER NOT NULL,
                preview_inode INTEGER NOT NULL,
                preview_version TEXT NOT NULL,
                preview_width INTEGER NOT NULL DEFAULT 3,
                preview_height INTEGER NOT NULL DEFAULT 2,
                metadata_captured_at TEXT,
                metadata_camera_make TEXT,
                metadata_camera_model TEXT,
                metadata_lens TEXT,
                metadata_focal_length REAL,
                metadata_aperture REAL,
                metadata_exposure_seconds REAL,
                metadata_iso INTEGER,
                metadata_latitude REAL,
                metadata_longitude REAL,
                metadata_width INTEGER,
                metadata_height INTEGER,
                metadata_status TEXT NOT NULL DEFAULT 'missing',
                metadata_error TEXT,
                editorial_flag TEXT NOT NULL DEFAULT 'unflagged',
                editorial_good INTEGER,
                editorial_rating INTEGER NOT NULL DEFAULT 0,
                editorial_label TEXT,
                editorial_version TEXT NOT NULL DEFAULT 'missing',
                writable INTEGER NOT NULL,
                issue TEXT
            )
            """
        )
        connection.execute(
            "CREATE INDEX frames_folder_order ON frames(folder, stem COLLATE NOCASE, id)"
        )
        connection.execute(
            "CREATE INDEX frames_global_order ON frames("
            "metadata_captured_at DESC, folder COLLATE NOCASE DESC, stem COLLATE NOCASE DESC, id DESC)"
        )
        connection.execute(
            "CREATE INDEX frames_editorial_filters ON frames("
            "editorial_flag, editorial_rating, editorial_label)"
        )
        connection.execute(
            "CREATE INDEX frames_metadata_filters ON frames("
            "metadata_camera_make, metadata_camera_model, metadata_lens)"
        )
        connection.execute(
            "CREATE TABLE index_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        cls._create_keyword_schema(connection)

    @classmethod
    def _create_keyword_schema(cls, connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS frame_keywords (
                frame_id TEXT NOT NULL,
                keyword TEXT NOT NULL,
                keyword_casefold TEXT NOT NULL,
                ordinal INTEGER NOT NULL,
                PRIMARY KEY (frame_id, keyword_casefold),
                FOREIGN KEY (frame_id) REFERENCES frames(id) ON DELETE CASCADE
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS frame_keywords_exact ON frame_keywords(keyword)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS frame_keywords_casefold ON frame_keywords(keyword_casefold)"
        )

    @staticmethod
    def _frame_values(frame: PhotoFrame) -> tuple[object, ...]:
        return (
            frame.id,
            frame.folder,
            frame.stem,
            frame.authority_rel,
            frame.raw_rel,
            frame.jpeg_rel,
            frame.source_device,
            frame.source_inode,
            frame.source_version,
            frame.preview_device,
            frame.preview_inode,
            frame.preview_version,
            frame.preview_width,
            frame.preview_height,
            frame.metadata.captured_at,
            frame.metadata.camera_make,
            frame.metadata.camera_model,
            frame.metadata.lens,
            frame.metadata.focal_length,
            frame.metadata.aperture,
            frame.metadata.exposure_seconds,
            frame.metadata.iso,
            frame.metadata.latitude,
            frame.metadata.longitude,
            frame.metadata.width,
            frame.metadata.height,
            frame.metadata.status,
            frame.metadata.error,
            frame.editorial.flag.value,
            None if frame.editorial.good is None else int(frame.editorial.good),
            frame.editorial.rating,
            frame.editorial.label,
            frame.editorial.version,
            int(frame.writable),
            frame.issue,
        )

    @classmethod
    def _keyword_values(cls, frame: PhotoFrame) -> list[tuple[object, ...]]:
        return cls._keyword_rows(frame.id, frame.editorial.keywords)

    @classmethod
    def _keyword_rows(cls, photo_id: str, keywords: tuple[str, ...]) -> list[tuple[object, ...]]:
        rows = []
        seen: set[str] = set()
        for ordinal, keyword in enumerate(keywords):
            key = cls._keyword_key(keyword)
            if key in seen:
                continue
            seen.add(key)
            rows.append((photo_id, keyword, key, ordinal))
        return rows

    def _create_staging_file(self) -> Path:
        flags = (
            os.O_RDWR
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        for _attempt in range(100):
            name = f".curation-{os.getpid()}-{secrets.token_hex(8)}.sqlite3"
            path = self.database_path.with_name(name)
            try:
                descriptor = os.open(path, flags, 0o600)
            except FileExistsError:
                continue
            os.close(descriptor)
            return path
        raise CacheConfigurationError("Could not reserve a unique staging index")

    def _write_staging_snapshot(self, path: Path, frames: list[PhotoFrame]) -> None:
        connection = self._connect_path(path, "rw")
        try:
            connection.execute("PRAGMA journal_mode=DELETE")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("BEGIN IMMEDIATE")
            self._create_schema(connection)
            connection.executemany(
                """
                INSERT INTO frames
                    (id, folder, stem, authority_rel, raw_rel, jpeg_rel,
                     source_device, source_inode, source_version,
                     preview_device, preview_inode, preview_version,
                     preview_width, preview_height,
                     metadata_captured_at, metadata_camera_make, metadata_camera_model,
                     metadata_lens, metadata_focal_length, metadata_aperture,
                     metadata_exposure_seconds, metadata_iso, metadata_latitude,
                     metadata_longitude, metadata_width, metadata_height,
                     metadata_status, metadata_error, editorial_flag, editorial_good,
                     editorial_rating, editorial_label, editorial_version, writable, issue)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [self._frame_values(frame) for frame in frames],
            )
            keyword_rows = [row for frame in frames for row in self._keyword_values(frame)]
            if keyword_rows:
                connection.executemany(
                    """
                    INSERT INTO frame_keywords
                        (frame_id, keyword, keyword_casefold, ordinal)
                    VALUES (?, ?, ?, ?)
                    """,
                    keyword_rows,
                )
            metadata = [
                ("format_version", self._FORMAT_VERSION),
                ("snapshot_state", "complete"),
            ]
            if self.library_identity is not None:
                metadata.append(("library_identity", self.library_identity))
            connection.executemany("INSERT INTO index_metadata(key, value) VALUES(?, ?)", metadata)
            connection.execute(f"PRAGMA user_version={int(self._FORMAT_VERSION)}")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @classmethod
    def _remove_staging_files(cls, path: Path) -> None:
        for candidate in (path, *(Path(f"{path}{suffix}") for suffix in cls._AUXILIARY_SUFFIXES)):
            try:
                metadata = candidate.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1:
                candidate.unlink()
            else:
                LOGGER.error("Refusing to remove unsafe staging artifact %s", candidate)

    @staticmethod
    def _fsync_file(path: Path) -> None:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        descriptor = os.open(path, flags)
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise CacheConfigurationError("Staging index is not a safe regular file")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        if path.parent == Path("/proc/self/fd") and path.name.isdigit():
            descriptor = os.dup(int(path.name))
        else:
            flags = (
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            descriptor = os.open(path, flags)
        try:
            if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
                raise CacheConfigurationError("Index parent is not a pinned directory")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    @staticmethod
    def _remove_previous_alias(alias: _PreviousSnapshotAlias) -> None:
        try:
            metadata = alias.path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISREG(metadata.st_mode) or (metadata.st_dev, metadata.st_ino) != (
            alias.device,
            alias.inode,
        ):
            raise CacheConfigurationError("Previous snapshot alias was replaced unsafely")
        alias.path.unlink()

    def _preserve_previous_snapshot(self) -> _PreviousSnapshotAlias | None:
        try:
            original = self.database_path.lstat()
        except FileNotFoundError:
            return None
        self._validate_index_inode(self.database_path, required=True)

        for _attempt in range(100):
            path = self.database_path.with_name(
                f".curation-previous-{os.getpid()}-{secrets.token_hex(8)}.sqlite3"
            )
            try:
                os.link(self.database_path, path, follow_symlinks=False)
            except FileExistsError:
                continue
            alias = _PreviousSnapshotAlias(path, original.st_dev, original.st_ino)
            try:
                current = self.database_path.lstat()
                preserved = path.lstat()
                expected_identity = (original.st_dev, original.st_ino)
                if (
                    not stat.S_ISREG(preserved.st_mode)
                    or (current.st_dev, current.st_ino) != expected_identity
                    or (preserved.st_dev, preserved.st_ino) != expected_identity
                    or current.st_nlink != 2
                    or preserved.st_nlink != 2
                ):
                    raise CacheConfigurationError(
                        "Previous snapshot could not be preserved with one safe alias"
                    )
                self._fsync_directory(self.database_path.parent)
            except BaseException as exc:
                try:
                    self._remove_previous_alias(alias)
                    self._fsync_directory(self.database_path.parent)
                except (CacheConfigurationError, OSError) as cleanup_error:
                    self.snapshot_state = "invalid"
                    self.snapshot_photo_count = 0
                    exc.add_note(f"Could not clean previous snapshot alias: {cleanup_error}")
                raise
            return alias
        raise CacheConfigurationError("Could not reserve a unique previous snapshot alias")

    def _recover_failed_publication(
        self,
        staging_path: Path,
        previous: _PreviousSnapshotAlias | None,
        publication_error: CacheConfigurationError | OSError,
    ) -> bool:
        recovery_anchor: _PreviousSnapshotAlias | None = None
        try:
            if previous is None:
                os.replace(self.database_path, staging_path)
            else:
                preserved = previous.path.lstat()
                if not stat.S_ISREG(preserved.st_mode) or (preserved.st_dev, preserved.st_ino) != (
                    previous.device,
                    previous.inode,
                ):
                    raise CacheConfigurationError("Previous snapshot alias changed before recovery")
                for _attempt in range(100):
                    anchor_path = self.database_path.with_name(
                        f".curation-previous-recovery-{os.getpid()}-{secrets.token_hex(8)}.sqlite3"
                    )
                    try:
                        os.link(previous.path, anchor_path, follow_symlinks=False)
                    except FileExistsError:
                        continue
                    recovery_anchor = _PreviousSnapshotAlias(
                        anchor_path,
                        previous.device,
                        previous.inode,
                    )
                    break
                if recovery_anchor is None:
                    raise CacheConfigurationError(
                        "Could not reserve a recovery alias for the previous snapshot"
                    )
                self._fsync_directory(self.database_path.parent)
                os.replace(previous.path, self.database_path)
            self._fsync_directory(self.database_path.parent)
        except (CacheConfigurationError, OSError) as recovery_error:
            publication_error.add_note(
                f"Previous snapshot recovery could not be confirmed: {recovery_error}"
            )
            return False
        if recovery_anchor is not None:
            self._discard_confirmed_previous_snapshot(recovery_anchor)
        return True

    def _discard_confirmed_previous_snapshot(self, previous: _PreviousSnapshotAlias) -> None:
        try:
            self._remove_previous_alias(previous)
            self._fsync_directory(self.database_path.parent)
        except (CacheConfigurationError, OSError):
            LOGGER.exception(
                "Published index is durable but its previous snapshot alias was retained"
            )

    @staticmethod
    def _values_version(values: tuple[object, ...]) -> str:
        serialized = json.dumps(values, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(serialized.encode()).hexdigest()

    @classmethod
    def frame_version(cls, frame: PhotoFrame) -> str:
        return cls._values_version(cls._frame_values(frame) + (frame.editorial.keywords,))

    def snapshot_versions(self) -> dict[str, str] | None:
        if not self.snapshot_ready:
            return {} if self.snapshot_state == "missing" else None
        columns = ", ".join(self._FRAME_VALUE_COLUMNS)

        def read(connection: sqlite3.Connection):
            rows = connection.execute(f"SELECT {columns} FROM frames").fetchall()
            keywords = self._keywords_for_ids(connection, [row["id"] for row in rows])
            return rows, keywords

        result = self._read(read, None)
        if result is None:
            return None
        rows, keywords = result
        return {
            row["id"]: self._values_version(
                tuple(row[column] for column in self._FRAME_VALUE_COLUMNS)
                + (keywords.get(row["id"], ()),)
            )
            for row in rows
        }

    def _publish_staging_snapshot(
        self,
        staging_path: Path,
        photo_count: int,
        observer: Callable[[str], None] | None,
    ) -> None:
        previous: _PreviousSnapshotAlias | None = None
        published = False
        try:
            self._validate_index_inode(self.database_path, required=False)
            self._reject_auxiliary_files(self.database_path)
            previous = self._preserve_previous_snapshot()
            if observer is not None:
                observer("publishing")
            os.replace(staging_path, self.database_path)
            published = True
            try:
                self._fsync_directory(self.database_path.parent)
            except (CacheConfigurationError, OSError) as exc:
                if not self._recover_failed_publication(staging_path, previous, exc):
                    self.snapshot_state = "invalid"
                    self.snapshot_photo_count = 0
                raise

            if previous is not None:
                self._discard_confirmed_previous_snapshot(previous)

            self.snapshot_state = "ready"
            self.snapshot_photo_count = photo_count
        except BaseException as exc:
            if previous is not None and not published:
                try:
                    self._remove_previous_alias(previous)
                    self._fsync_directory(self.database_path.parent)
                except (CacheConfigurationError, OSError) as cleanup_error:
                    self.snapshot_state = "invalid"
                    self.snapshot_photo_count = 0
                    exc.add_note(f"Could not clean previous snapshot alias: {cleanup_error}")
            raise

    def rebuild(
        self,
        frames: list[PhotoFrame],
        observer: Callable[[str], None] | None = None,
        *,
        observed_editorial_revision: int | None = None,
    ) -> None:
        self._reject_unresolved_previous_snapshots(self.database_path)
        staging_path = self._create_staging_file()
        try:
            if observer is not None:
                observer("building_snapshot")
            self._write_staging_snapshot(staging_path, frames)
            if observer is not None:
                observer("validating")
            photo_count = self._validate_snapshot(staging_path, allow_legacy=False)
            self._fsync_file(staging_path)
            with self._publication_lock:
                if observed_editorial_revision is not None:
                    self._replay_editorial_updates(
                        staging_path,
                        observed_editorial_revision,
                    )
                self._publish_staging_snapshot(staging_path, photo_count, observer)
        finally:
            self._remove_staging_files(staging_path)

    @staticmethod
    def _to_frame(row: sqlite3.Row, keywords: tuple[str, ...] = ()) -> PhotoFrame:
        return PhotoFrame(
            id=row["id"],
            folder=row["folder"],
            stem=row["stem"],
            authority_rel=row["authority_rel"],
            raw_rel=row["raw_rel"],
            jpeg_rel=row["jpeg_rel"],
            source_device=row["source_device"],
            source_inode=row["source_inode"],
            source_version=row["source_version"],
            preview_device=row["preview_device"],
            preview_inode=row["preview_inode"],
            preview_version=row["preview_version"],
            preview_width=row["preview_width"],
            preview_height=row["preview_height"],
            metadata=PhotoMetadata(
                captured_at=row["metadata_captured_at"],
                camera_make=row["metadata_camera_make"],
                camera_model=row["metadata_camera_model"],
                lens=row["metadata_lens"],
                focal_length=row["metadata_focal_length"],
                aperture=row["metadata_aperture"],
                exposure_seconds=row["metadata_exposure_seconds"],
                iso=row["metadata_iso"],
                latitude=row["metadata_latitude"],
                longitude=row["metadata_longitude"],
                width=row["metadata_width"],
                height=row["metadata_height"],
                status=row["metadata_status"],
                error=row["metadata_error"],
            ),
            editorial=EditorialState(
                flag=Flag(row["editorial_flag"]),
                good=(None if row["editorial_good"] is None else bool(row["editorial_good"])),
                rating=row["editorial_rating"],
                label=row["editorial_label"],
                version=row["editorial_version"],
                keywords=keywords,
            ),
            writable=bool(row["writable"]),
            issue=row["issue"],
        )

    @classmethod
    def _keywords_for_ids(
        cls,
        connection: sqlite3.Connection,
        frame_ids: list[str],
    ) -> dict[str, tuple[str, ...]]:
        if not frame_ids or not cls._has_keyword_table(connection):
            return {}
        grouped: dict[str, list[str]] = defaultdict(list)
        for start in range(0, len(frame_ids), _SQL_ID_CHUNK):
            chunk = frame_ids[start : start + _SQL_ID_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            rows = connection.execute(
                "SELECT frame_id, keyword FROM frame_keywords "
                f"WHERE frame_id IN ({placeholders}) ORDER BY frame_id, ordinal",
                chunk,
            ).fetchall()
            for row in rows:
                grouped[row["frame_id"]].append(row["keyword"])
        return {frame_id: tuple(values) for frame_id, values in grouped.items()}

    @classmethod
    def _rows_with_keywords(
        cls,
        connection: sqlite3.Connection,
        sql: str,
        parameters: tuple[object, ...] | list[object] = (),
    ) -> list[tuple[sqlite3.Row, tuple[str, ...]]]:
        rows = connection.execute(sql, parameters).fetchall()
        keywords = cls._keywords_for_ids(connection, [row["id"] for row in rows])
        return [(row, keywords.get(row["id"], ())) for row in rows]

    @staticmethod
    def _camera_label(make: str | None, model: str | None) -> str | None:
        metadata = PhotoMetadata(camera_make=make, camera_model=model)
        return metadata.camera

    @staticmethod
    def _like_pattern(value: str) -> str:
        escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}%"

    @staticmethod
    def _camera_expression() -> str:
        return (
            "CASE "
            "WHEN metadata_camera_make IS NOT NULL AND metadata_camera_model IS NOT NULL "
            "AND lower(metadata_camera_model) LIKE lower(metadata_camera_make) || '%' "
            "THEN metadata_camera_model "
            "WHEN metadata_camera_make IS NOT NULL AND metadata_camera_model IS NOT NULL "
            "THEN metadata_camera_make || ' ' || metadata_camera_model "
            "ELSE COALESCE(metadata_camera_model, metadata_camera_make) END"
        )

    @classmethod
    def _query_where(cls, query: FrameQuery) -> tuple[str, list[object]]:
        clauses: list[str] = []
        parameters: list[object] = []
        if query.search:
            pattern = cls._like_pattern(query.search)
            clauses.append(
                "(stem LIKE ? ESCAPE '\\' COLLATE NOCASE "
                "OR raw_rel LIKE ? ESCAPE '\\' COLLATE NOCASE "
                "OR jpeg_rel LIKE ? ESCAPE '\\' COLLATE NOCASE "
                "OR metadata_camera_make LIKE ? ESCAPE '\\' COLLATE NOCASE "
                "OR metadata_camera_model LIKE ? ESCAPE '\\' COLLATE NOCASE "
                "OR metadata_lens LIKE ? ESCAPE '\\' COLLATE NOCASE)"
            )
            parameters.extend([pattern] * 6)
        if query.keyword:
            clauses.append(
                "EXISTS (SELECT 1 FROM frame_keywords "
                "WHERE frame_keywords.frame_id = frames.id "
                "AND frame_keywords.keyword_casefold = ?)"
            )
            parameters.append(cls._keyword_key(query.keyword))
        if query.start_date:
            clauses.append(
                "metadata_captured_at IS NOT NULL AND substr(metadata_captured_at, 1, 10) >= ?"
            )
            parameters.append(query.start_date)
        if query.end_date:
            clauses.append(
                "metadata_captured_at IS NOT NULL AND substr(metadata_captured_at, 1, 10) <= ?"
            )
            parameters.append(query.end_date)
        if query.flag:
            clauses.append("editorial_flag = ?")
            parameters.append(query.flag)
        if query.camera:
            clauses.append(f"{cls._camera_expression()} = ?")
            parameters.append(query.camera)
        if query.lens:
            clauses.append("metadata_lens = ?")
            parameters.append(query.lens)
        if query.min_rating is not None:
            clauses.append("editorial_rating >= ?")
            parameters.append(query.min_rating)
        if query.gps == "present":
            clauses.append("metadata_latitude IS NOT NULL AND metadata_longitude IS NOT NULL")
        elif query.gps == "missing":
            clauses.append("metadata_latitude IS NULL AND metadata_longitude IS NULL")
        return (
            (" WHERE " + " AND ".join(f"({clause})" for clause in clauses), parameters)
            if clauses
            else ("", parameters)
        )

    @staticmethod
    def _global_order() -> str:
        return (
            "metadata_captured_at IS NULL, metadata_captured_at DESC, "
            "folder COLLATE NOCASE DESC, stem COLLATE NOCASE DESC, id DESC"
        )

    def query_frames(self, query: FrameQuery, page: int, page_size: int) -> list[PhotoFrame]:
        offset = (page - 1) * page_size
        where, parameters = self._query_where(query)

        def read(connection: sqlite3.Connection):
            if query.keyword and not self._has_keyword_table(connection):
                return []
            return self._rows_with_keywords(
                connection,
                f"SELECT * FROM frames{where} ORDER BY {self._global_order()} LIMIT ? OFFSET ?",
                (*parameters, page_size, offset),
            )

        rows = self._read(read, [])
        return [self._to_frame(row, keywords) for row, keywords in rows]

    def query_count(self, query: FrameQuery) -> int:
        where, parameters = self._query_where(query)

        def read(connection: sqlite3.Connection):
            if query.keyword and not self._has_keyword_table(connection):
                return None
            return connection.execute(
                f"SELECT COUNT(*) AS count FROM frames{where}", parameters
            ).fetchone()

        row = self._read(read, None)
        return 0 if row is None else int(row["count"])

    def query_neighbors(
        self, frame: PhotoFrame, query: FrameQuery
    ) -> tuple[PhotoFrame | None, PhotoFrame | None]:
        where, parameters = self._query_where(query)
        filtered = f"SELECT *, ROW_NUMBER() OVER (ORDER BY {self._global_order()}) AS rn FROM frames{where}"

        def read(connection: sqlite3.Connection):
            if query.keyword and not self._has_keyword_table(connection):
                return None, None
            current = connection.execute(
                f"WITH filtered AS ({filtered}) SELECT rn FROM filtered WHERE id = ?",
                (*parameters, frame.id),
            ).fetchone()
            if current is None:
                return None, None
            previous_rows = self._rows_with_keywords(
                connection,
                f"WITH filtered AS ({filtered}) SELECT * FROM filtered WHERE rn = ? LIMIT 1",
                (*parameters, current["rn"] - 1),
            )
            next_rows = self._rows_with_keywords(
                connection,
                f"WITH filtered AS ({filtered}) SELECT * FROM filtered WHERE rn = ? LIMIT 1",
                (*parameters, current["rn"] + 1),
            )
            return (previous_rows[0] if previous_rows else None), (
                next_rows[0] if next_rows else None
            )

        rows = self._read(read, (None, None))
        previous = self._to_frame(*rows[0]) if rows[0] is not None else None
        following = self._to_frame(*rows[1]) if rows[1] is not None else None
        return previous, following

    def filter_options(self) -> tuple[list[str], list[str]]:
        def read(connection: sqlite3.Connection):
            camera_rows = connection.execute(
                "SELECT metadata_camera_make, metadata_camera_model FROM frames "
                "WHERE metadata_camera_make IS NOT NULL OR metadata_camera_model IS NOT NULL "
                "GROUP BY metadata_camera_make, metadata_camera_model "
                "ORDER BY metadata_camera_make COLLATE NOCASE, metadata_camera_model COLLATE NOCASE "
                "LIMIT 200"
            ).fetchall()
            lens_rows = connection.execute(
                "SELECT metadata_lens FROM frames WHERE metadata_lens IS NOT NULL "
                "GROUP BY metadata_lens ORDER BY metadata_lens COLLATE NOCASE LIMIT 200"
            ).fetchall()
            return camera_rows, lens_rows

        camera_rows, lens_rows = self._read(read, ([], []))
        cameras = sorted(
            {
                label
                for row in camera_rows
                if (
                    label := self._camera_label(
                        row["metadata_camera_make"], row["metadata_camera_model"]
                    )
                )
            },
            key=str.casefold,
        )
        lenses = [row["metadata_lens"] for row in lens_rows]
        return cameras, lenses

    def keyword_options(self, search: str | None = None, limit: int = 200) -> list[str]:
        bounded_limit = max(1, min(500, int(limit)))

        def read(connection: sqlite3.Connection):
            if not self._has_keyword_table(connection):
                return []
            if search:
                key = self._keyword_key(search)
                upper_bound = f"{key}\U0010ffff"
                return connection.execute(
                    "SELECT keyword FROM frame_keywords "
                    "WHERE keyword_casefold >= ? AND keyword_casefold < ? "
                    "GROUP BY keyword_casefold ORDER BY keyword_casefold LIMIT ?",
                    (key, upper_bound, bounded_limit),
                ).fetchall()
            return connection.execute(
                "SELECT keyword FROM frame_keywords GROUP BY keyword_casefold "
                "ORDER BY keyword_casefold LIMIT ?",
                (bounded_limit,),
            ).fetchall()

        rows = self._read(read, [])
        return [row["keyword"] for row in rows]

    def date_filter_options(self) -> DateFilterOptions:
        def read(connection: sqlite3.Connection):
            year_rows = connection.execute(
                "SELECT CAST(substr(metadata_captured_at, 1, 4) AS INTEGER) AS year, "
                "COUNT(*) AS count FROM frames WHERE metadata_captured_at IS NOT NULL "
                "GROUP BY year ORDER BY year DESC LIMIT 200"
            ).fetchall()
            month_rows = connection.execute(
                "SELECT CAST(substr(metadata_captured_at, 1, 4) AS INTEGER) AS year, "
                "CAST(substr(metadata_captured_at, 6, 2) AS INTEGER) AS month, "
                "COUNT(*) AS count FROM frames WHERE metadata_captured_at IS NOT NULL "
                "GROUP BY year, month ORDER BY year DESC, month DESC LIMIT 2400"
            ).fetchall()
            day_rows = connection.execute(
                "SELECT CAST(substr(metadata_captured_at, 1, 4) AS INTEGER) AS year, "
                "CAST(substr(metadata_captured_at, 6, 2) AS INTEGER) AS month, "
                "CAST(substr(metadata_captured_at, 9, 2) AS INTEGER) AS day, "
                "COUNT(*) AS count FROM frames WHERE metadata_captured_at IS NOT NULL "
                "GROUP BY year, month, day ORDER BY year DESC, month DESC, day DESC LIMIT 8000"
            ).fetchall()
            return year_rows, month_rows, day_rows

        year_rows, month_rows, day_rows = self._read(read, ([], [], []))
        months_by_year: dict[int, list[tuple[int, int]]] = defaultdict(list)
        for row in month_rows:
            months_by_year[int(row["year"])].append((int(row["month"]), int(row["count"])))
        days_by_month: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
        for row in day_rows:
            key = (int(row["year"]), int(row["month"]))
            days_by_month[key].append((int(row["day"]), int(row["count"])))
        return DateFilterOptions(
            years=tuple((int(row["year"]), int(row["count"])) for row in year_rows),
            months_by_year={key: tuple(value) for key, value in months_by_year.items()},
            days_by_month={key: tuple(value) for key, value in days_by_month.items()},
        )

    def observe_editorial_revision(self) -> int:
        with self._publication_lock:
            return self._editorial_revision

    @classmethod
    def _write_editorial_state(
        cls,
        connection: sqlite3.Connection,
        photo_id: str,
        state: EditorialState,
    ) -> bool:
        updated = connection.execute(
            "UPDATE frames SET editorial_flag = ?, editorial_good = ?, "
            "editorial_rating = ?, editorial_label = ?, editorial_version = ? WHERE id = ?",
            (
                state.flag.value,
                None if state.good is None else int(state.good),
                state.rating,
                state.label,
                state.version,
                photo_id,
            ),
        )
        if updated.rowcount != 1:
            return False
        connection.execute("DELETE FROM frame_keywords WHERE frame_id = ?", (photo_id,))
        keyword_rows = cls._keyword_rows(photo_id, state.keywords)
        if keyword_rows:
            connection.executemany(
                "INSERT INTO frame_keywords "
                "(frame_id, keyword, keyword_casefold, ordinal) VALUES (?, ?, ?, ?)",
                keyword_rows,
            )
        return True

    def _replay_editorial_updates(self, staging_path: Path, observed_revision: int) -> None:
        updates = [
            (photo_id, state)
            for photo_id, (revision, state) in self._editorial_updates.items()
            if revision > observed_revision
        ]
        if not updates:
            return
        self._validate_index_inode(staging_path, required=True)
        self._reject_auxiliary_files(staging_path)
        connection = self._connect_path(staging_path, "rw")
        try:
            connection.execute("PRAGMA synchronous=FULL")
            self._create_keyword_schema(connection)
            for photo_id, state in updates:
                self._write_editorial_state(connection, photo_id, state)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        self._reject_auxiliary_files(staging_path)
        self._fsync_file(staging_path)

    def update_editorial_state(self, photo_id: str, state: EditorialState) -> None:
        if not self.snapshot_ready:
            raise CacheConfigurationError("Snapshot is not ready for editorial updates")
        with self._publication_lock:
            self._validate_index_inode(self.database_path, required=True)
            self._reject_auxiliary_files(self.database_path)
            connection = self._connect_path(self.database_path, "rw")
            try:
                connection.execute("PRAGMA synchronous=FULL")
                self._create_keyword_schema(connection)
                if not self._write_editorial_state(connection, photo_id, state):
                    raise CacheConfigurationError("Edited frame is missing from the snapshot")
                connection.commit()
                self._editorial_revision += 1
                self._editorial_updates[photo_id] = (self._editorial_revision, state)
            except Exception:
                connection.rollback()
                self.snapshot_state = "sync-required"
                self.snapshot_photo_count = 0
                raise
            finally:
                connection.close()

    def get(self, photo_id: str) -> PhotoFrame | None:
        rows = self._read(
            lambda connection: self._rows_with_keywords(
                connection,
                "SELECT * FROM frames WHERE id = ?",
                (photo_id,),
            ),
            [],
        )
        return self._to_frame(*rows[0]) if rows else None

    def get_many(self, photo_ids: tuple[str, ...]) -> dict[str, PhotoFrame]:
        if not photo_ids:
            return {}
        frames: dict[str, PhotoFrame] = {}
        for start in range(0, len(photo_ids), _SQL_ID_CHUNK):
            chunk = photo_ids[start : start + _SQL_ID_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            rows = self._read(
                lambda connection, chunk=chunk, placeholders=placeholders: self._rows_with_keywords(
                    connection,
                    f"SELECT * FROM frames WHERE id IN ({placeholders})",
                    chunk,
                ),
                [],
            )
            frames.update({row["id"]: self._to_frame(row, keywords) for row, keywords in rows})
        return frames

    def folders(self) -> list[tuple[str, int]]:
        rows = self._read(
            lambda connection: connection.execute(
                "SELECT folder, COUNT(*) AS count FROM frames "
                "GROUP BY folder ORDER BY folder COLLATE NOCASE"
            ).fetchall(),
            [],
        )
        return [(row["folder"], row["count"]) for row in rows]

    def list_frames(self, folder: str, page: int, page_size: int) -> list[PhotoFrame]:
        offset = (page - 1) * page_size
        rows = self._read(
            lambda connection: self._rows_with_keywords(
                connection,
                "SELECT * FROM frames WHERE folder = ? "
                "ORDER BY stem COLLATE NOCASE, id LIMIT ? OFFSET ?",
                (folder, page_size, offset),
            ),
            [],
        )
        return [self._to_frame(row, keywords) for row, keywords in rows]

    def count(self, folder: str) -> int:
        row = self._read(
            lambda connection: connection.execute(
                "SELECT COUNT(*) AS count FROM frames WHERE folder = ?", (folder,)
            ).fetchone(),
            None,
        )
        if row is None:
            return 0
        return int(row["count"])

    def neighbors(self, frame: PhotoFrame) -> tuple[PhotoFrame | None, PhotoFrame | None]:
        def query(connection: sqlite3.Connection):
            previous_rows = self._rows_with_keywords(
                connection,
                """
                SELECT * FROM frames
                WHERE folder = ? AND (stem COLLATE NOCASE < ? COLLATE NOCASE
                    OR (stem COLLATE NOCASE = ? COLLATE NOCASE AND id < ?))
                ORDER BY stem COLLATE NOCASE DESC, id DESC LIMIT 1
                """,
                (frame.folder, frame.stem, frame.stem, frame.id),
            )
            next_rows = self._rows_with_keywords(
                connection,
                """
                SELECT * FROM frames
                WHERE folder = ? AND (stem COLLATE NOCASE > ? COLLATE NOCASE
                    OR (stem COLLATE NOCASE = ? COLLATE NOCASE AND id > ?))
                ORDER BY stem COLLATE NOCASE, id LIMIT 1
                """,
                (frame.folder, frame.stem, frame.stem, frame.id),
            )
            return (previous_rows[0] if previous_rows else None), (
                next_rows[0] if next_rows else None
            )

        rows = self._read(query, (None, None))
        previous = self._to_frame(*rows[0]) if rows[0] is not None else None
        following = self._to_frame(*rows[1]) if rows[1] is not None else None
        return previous, following
