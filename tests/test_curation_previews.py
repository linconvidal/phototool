from __future__ import annotations

import hashlib
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import rawpy

from phototool_curation.library import (
    LibraryBoundary,
    LibrarySecurityError,
    prepare_cache_directory,
    scan_library,
)
from phototool_curation.previews import PreviewError, PreviewService


class _FakeRaw:
    def __init__(self, jpeg: bytes):
        self.jpeg = jpeg

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def extract_thumb(self):
        return SimpleNamespace(format=rawpy.ThumbFormat.JPEG, data=self.jpeg)


class _FakeOversizedBitmapRaw:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def extract_thumb(self):
        bitmap = SimpleNamespace(shape=(65_535, 65_535, 3))
        return SimpleNamespace(format=rawpy.ThumbFormat.BITMAP, data=bitmap)


def _raw_frame(library: Path):
    month = library / "2025.08"
    month.mkdir()
    raw = month / "IMG_1234.CR2"
    raw.write_bytes(b"fake-raw-original")
    return scan_library(LibraryBoundary(library))[0], raw


def _cache_name(raw: Path, relative: str) -> str:
    metadata = raw.stat()
    digest = hashlib.sha256(
        (
            f"raw-thumb-v2\x00{relative}\x00{metadata.st_dev}\x00{metadata.st_ino}"
            f"\x00{metadata.st_size}\x00{metadata.st_mtime_ns}\x00{metadata.st_ctime_ns}"
        ).encode()
    ).hexdigest()
    return f"{digest}.jpg"


def test_raw_only_frame_extracts_embedded_jpeg_to_rebuildable_cache(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    frame, raw = _raw_frame(library)
    before = raw.read_bytes()
    boundary = LibraryBoundary(library)
    service = PreviewService(boundary, prepare_cache_directory(cache, boundary))

    with patch("phototool_curation.previews.rawpy.imread", return_value=_FakeRaw(jpeg_bytes)):
        preview = service.open_preview(frame)

    with os.fdopen(preview.descriptor, "rb") as stream:
        preview_bytes = stream.read()
    assert preview.media_type == "image/jpeg"
    assert preview.cache_path.parent == (cache / "previews").resolve()
    assert preview_bytes == jpeg_bytes
    assert raw.read_bytes() == before


def test_excessive_bitmap_dimensions_are_rejected_before_cache_publication(
    library_paths: tuple[Path, Path],
):
    library, cache = library_paths
    frame, _raw = _raw_frame(library)
    boundary = LibraryBoundary(library)
    service = PreviewService(boundary, prepare_cache_directory(cache, boundary))

    with (
        patch(
            "phototool_curation.previews.rawpy.imread",
            return_value=_FakeOversizedBitmapRaw(),
        ),
        pytest.raises(PreviewError, match="dimensions exceed"),
    ):
        service.open_preview(frame)

    assert list(service.preview_directory.iterdir()) == []


def test_in_place_raw_change_is_rejected_until_index_rebuild(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    frame, raw = _raw_frame(library)
    boundary = LibraryBoundary(library)
    service = PreviewService(boundary, prepare_cache_directory(cache, boundary))

    with patch(
        "phototool_curation.previews.rawpy.imread", return_value=_FakeRaw(jpeg_bytes)
    ) as imread:
        first = service.open_preview(frame)
        os.close(first.descriptor)
        raw.write_bytes(b"fake-raw-original-with-new-version")
        with pytest.raises(LibrarySecurityError, match="changed after indexing"):
            service.open_preview(frame)

    assert imread.call_count == 1


def test_raw_cache_invalidates_same_size_preserved_mtime_replacement_across_runs(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    frame, raw = _raw_frame(library)
    old_mtime = raw.stat().st_mtime_ns
    boundary = LibraryBoundary(library)
    first_service = PreviewService(boundary, prepare_cache_directory(cache, boundary))
    with patch("phototool_curation.previews.rawpy.imread", return_value=_FakeRaw(jpeg_bytes)):
        first = first_service.open_preview(frame)
    os.close(first.descriptor)

    replacement = raw.with_name("replacement.CR2")
    replacement.write_bytes(b"X" * raw.stat().st_size)
    os.replace(replacement, raw)
    os.utime(raw, ns=(old_mtime, old_mtime))
    new_boundary = LibraryBoundary(library)
    new_frame = scan_library(new_boundary)[0]
    second_service = PreviewService(new_boundary, prepare_cache_directory(cache, new_boundary))
    with patch("phototool_curation.previews.rawpy.imread", return_value=_FakeRaw(jpeg_bytes)):
        second = second_service.open_preview(new_frame)
    os.close(second.descriptor)

    assert first.cache_path != second.cache_path


def test_preview_rejects_same_name_media_replaced_after_indexing(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    photo = library / "IMG_1234.JPG"
    photo.write_bytes(jpeg_bytes)
    boundary = LibraryBoundary(library)
    frame = scan_library(boundary)[0]
    replacement = library / "replacement.JPG"
    replacement.write_bytes(b"different-file-same-name")
    os.replace(replacement, photo)
    service = PreviewService(boundary, prepare_cache_directory(cache, boundary))

    with pytest.raises(LibrarySecurityError, match="changed after indexing"):
        service.open_preview(frame)


def test_symlinked_cache_entry_is_replaced_without_touching_target(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes, tmp_path: Path
):
    library, cache = library_paths
    frame, raw = _raw_frame(library)
    boundary = LibraryBoundary(library)
    service = PreviewService(boundary, prepare_cache_directory(cache, boundary))
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"outside-sentinel")
    cache_entry = service.preview_directory / _cache_name(raw, frame.raw_rel)
    cache_entry.symlink_to(outside)

    with patch("phototool_curation.previews.rawpy.imread", return_value=_FakeRaw(jpeg_bytes)):
        preview = service.open_preview(frame)

    with os.fdopen(preview.descriptor, "rb") as stream:
        preview_bytes = stream.read()
    assert preview.cache_path == cache_entry
    assert not cache_entry.is_symlink()
    assert preview_bytes == jpeg_bytes
    assert outside.read_bytes() == b"outside-sentinel"
