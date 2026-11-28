from __future__ import annotations

import errno
import os
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PIL import Image

from phototool_curation.domain import EditorialState, Flag
from phototool_curation.library import (
    CacheConfigurationError,
    CurationIndex,
    FrameQuery,
    LibraryBoundary,
    LibrarySecurityError,
    prepare_cache_directory,
    scan_library,
)


class _RawDimensions:
    def __init__(self, width: int, height: int, flip: int = 0):
        self.sizes = SimpleNamespace(width=width, height=height, flip=flip)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None


@pytest.mark.parametrize("raw_extension", ["CR2", "CR3", "RAF", "DNG"])
def test_exact_stem_raw_and_jpeg_pair_with_canonical_sidecar(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes, raw_extension: str
):
    library, _ = library_paths
    month = library / "2025.08"
    month.mkdir()
    (month / f"IMG_1234.{raw_extension}").write_bytes(b"raw")
    (month / "IMG_1234.JPG").write_bytes(jpeg_bytes)

    frames = scan_library(LibraryBoundary(library))

    assert len(frames) == 1
    frame = frames[0]
    assert frame.raw_rel == f"2025.08/IMG_1234.{raw_extension}"
    assert frame.jpeg_rel == "2025.08/IMG_1234.JPG"
    assert frame.preview_rel == frame.jpeg_rel
    assert frame.authority_rel == "2025.08/IMG_1234.xmp"
    assert frame.writable is True


def test_pairing_is_directory_local_and_does_not_collapse_edited_variants(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, _ = library_paths
    first = library / "2025.08"
    second = library / "2025.09"
    first.mkdir()
    second.mkdir()
    (first / "IMG_1234.RAF").write_bytes(b"raw-one")
    (first / "IMG_1234.JPG").write_bytes(jpeg_bytes)
    (first / "IMG_1234(1).jpg").write_bytes(jpeg_bytes)
    (first / "IMG_1234-Pano.dng").write_bytes(b"dng")
    (second / "IMG_1234.JPG").write_bytes(jpeg_bytes)

    frames = scan_library(LibraryBoundary(library))
    by_source = {frame.raw_rel or frame.jpeg_rel: frame for frame in frames}

    assert len(frames) == 4
    assert by_source["2025.08/IMG_1234.RAF"].jpeg_rel == "2025.08/IMG_1234.JPG"
    assert by_source["2025.08/IMG_1234(1).jpg"].raw_rel is None
    assert by_source["2025.08/IMG_1234-Pano.dng"].jpeg_rel is None
    assert by_source["2025.09/IMG_1234.JPG"].raw_rel is None


def test_future_duplicate_exact_candidates_are_non_writable(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, _ = library_paths
    month = library / "2025.08"
    month.mkdir()
    (month / "IMG_1234.CR2").write_bytes(b"cr2")
    (month / "IMG_1234.DNG").write_bytes(b"dng")
    (month / "IMG_1234.JPG").write_bytes(jpeg_bytes)

    frames = scan_library(LibraryBoundary(library))

    assert len(frames) == 2
    assert all(not frame.writable for frame in frames)
    assert all("Multiple RAW" in (frame.issue or "") for frame in frames)


def test_extension_qualified_or_dual_sidecars_fail_closed(library_paths: tuple[Path, Path]):
    library, _ = library_paths
    month = library / "2025.08"
    month.mkdir()
    (month / "IMG_1234.RAF").write_bytes(b"raw")
    (month / "IMG_1234.RAF.xmp").write_text("<legacy/>")

    legacy_frame = scan_library(LibraryBoundary(library))[0]
    assert legacy_frame.writable is False
    assert legacy_frame.authority_rel == "2025.08/IMG_1234.xmp"
    assert "manual migration" in (legacy_frame.issue or "")

    (month / "IMG_1234.xmp").write_text("<canonical/>")
    dual_frame = scan_library(LibraryBoundary(library))[0]
    assert dual_frame.writable is False
    assert "both exist" in (dual_frame.issue or "")


def test_existing_uppercase_canonical_sidecar_is_authority(library_paths: tuple[Path, Path]):
    library, _ = library_paths
    month = library / "2025.08"
    month.mkdir()
    (month / "IMG_1234.CR2").write_bytes(b"raw")
    (month / "IMG_1234.XMP").write_text("<x:xmpmeta xmlns:x='adobe:ns:meta/'/>")

    frame = scan_library(LibraryBoundary(library))[0]

    assert frame.authority_rel == "2025.08/IMG_1234.XMP"


def test_hidden_directories_and_symlinked_media_are_not_indexed(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes, tmp_path: Path
):
    library, _ = library_paths
    hidden = library / ".git"
    hidden.mkdir()
    (hidden / "SECRET.JPG").write_bytes(jpeg_bytes)
    outside = tmp_path / "outside.JPG"
    outside.write_bytes(jpeg_bytes)
    (library / "ESCAPE.JPG").symlink_to(outside)

    assert scan_library(LibraryBoundary(library)) == []


def test_scan_discovers_only_the_tree_held_by_the_pinned_root_descriptor(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes, tmp_path: Path
):
    library, _ = library_paths
    month = library / "2026.07"
    month.mkdir()
    (month / "PINNED.JPG").write_bytes(jpeg_bytes)
    boundary = LibraryBoundary(library)

    moved_library = tmp_path / "moved-pinned-library"
    library.rename(moved_library)
    library.mkdir()
    (library / "PATHNAME-DECOY.JPG").write_bytes(jpeg_bytes)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "SYMLINK-ESCAPE.JPG").write_bytes(jpeg_bytes)
    (moved_library / "escape").symlink_to(outside, target_is_directory=True)

    with patch(
        "phototool_curation.library.os.walk",
        side_effect=AssertionError("scan must not reopen the configured root pathname"),
    ) as pathname_walk:
        frames = scan_library(boundary)

    pathname_walk.assert_not_called()
    assert [frame.display_name for frame in frames] == ["PINNED.JPG"]
    assert frames[0].jpeg_rel == "2026.07/PINNED.JPG"


@pytest.mark.parametrize(
    "relative", ["../outside.JPG", "/tmp/outside.JPG", "a/../../b.JPG", "a\\..\\b.JPG"]
)
def test_boundary_rejects_traversal(library_paths: tuple[Path, Path], relative: str):
    library, _ = library_paths
    boundary = LibraryBoundary(library)

    with pytest.raises(LibrarySecurityError):
        boundary.resolve_existing(relative)


def test_boundary_rejects_symlink_escape(
    library_paths: tuple[Path, Path], tmp_path: Path, jpeg_bytes: bytes
):
    library, _ = library_paths
    outside = tmp_path / "outside.JPG"
    outside.write_bytes(jpeg_bytes)
    (library / "linked.JPG").symlink_to(outside)

    with pytest.raises(LibrarySecurityError):
        LibraryBoundary(library).resolve_existing("linked.JPG")


def test_component_wise_open_rejects_symlinked_ancestor(
    library_paths: tuple[Path, Path], tmp_path: Path, jpeg_bytes: bytes
):
    library, _ = library_paths
    outside = tmp_path / "outside-directory"
    outside.mkdir()
    (outside / "IMG_0001.JPG").write_bytes(jpeg_bytes)
    (library / "month").symlink_to(outside, target_is_directory=True)
    boundary = LibraryBoundary(library)

    with pytest.raises(LibrarySecurityError):
        boundary.open_existing_descriptor("month/IMG_0001.JPG")


def test_pinned_media_descriptor_survives_name_swap_without_reading_replacement(
    library_paths: tuple[Path, Path], tmp_path: Path
):
    library, _ = library_paths
    media = library / "IMG_0001.JPG"
    media.write_bytes(b"original-media")
    replacement = tmp_path / "replacement.JPG"
    replacement.write_bytes(b"outside-replacement")
    boundary = LibraryBoundary(library)
    descriptor, _ = boundary.open_existing_descriptor("IMG_0001.JPG")

    moved = library / "original-moved.JPG"
    media.rename(moved)
    media.symlink_to(replacement)
    try:
        assert os.read(descriptor, 100) == b"original-media"
    finally:
        os.close(descriptor)


def test_cache_inside_library_is_rejected_without_creating_it(library_paths: tuple[Path, Path]):
    library, _ = library_paths
    candidate = library / "new-cache"

    with pytest.raises(CacheConfigurationError):
        prepare_cache_directory(candidate, LibraryBoundary(library))

    assert not candidate.exists()


def test_pinned_cache_descriptor_prevents_post_validation_symlink_escape(
    library_paths: tuple[Path, Path], tmp_path: Path
):
    library, cache = library_paths
    boundary = LibraryBoundary(library)
    pinned = prepare_cache_directory(cache, boundary)
    moved_cache = tmp_path / "moved-cache"
    cache.rename(moved_cache)
    cache.symlink_to(library, target_is_directory=True)

    index = CurationIndex(pinned.database_path)
    index.rebuild([])

    assert (moved_cache / "curation.sqlite3").exists()
    assert not (library / "curation.sqlite3").exists()


def test_hard_linked_index_database_is_rejected_without_modifying_library_file(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    protected = library / "IMG_0001.JPG"
    protected.write_bytes(jpeg_bytes)
    before = protected.read_bytes()
    os.link(protected, cache / "curation.sqlite3")

    index = CurationIndex(cache / "curation.sqlite3")

    assert index.snapshot_state == "invalid"
    assert index.folders() == []
    assert protected.read_bytes() == before


def test_sqlite_index_is_fully_rebuildable_without_stale_frames(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    photo = library / "IMG_0001.JPG"
    photo.write_bytes(jpeg_bytes)
    boundary = LibraryBoundary(library)
    index = CurationIndex(cache / "curation.sqlite3")
    index.rebuild(scan_library(boundary))
    assert index.count(".") == 1

    photo.rename(library / "IMG_0002.JPG")
    index.rebuild(scan_library(boundary))

    frames = index.list_frames(".", 1, 24)
    assert len(frames) == 1
    assert frames[0].display_name == "IMG_0002.JPG"


def test_index_neighbors_follow_real_order_and_stop_at_folder_boundaries(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    first_folder = library / "2026.06"
    second_folder = library / "2026.07"
    first_folder.mkdir()
    second_folder.mkdir()
    for name in ("A.JPG", "B.JPG", "C.JPG"):
        (first_folder / name).write_bytes(jpeg_bytes)
    (second_folder / "D.JPG").write_bytes(jpeg_bytes)
    boundary = LibraryBoundary(library)
    index = CurationIndex(cache / "curation.sqlite3")
    index.rebuild(scan_library(boundary))
    frames = index.list_frames("2026.06", 1, 24)
    other = index.list_frames("2026.07", 1, 24)[0]

    assert index.neighbors(frames[0]) == (None, frames[1])
    assert index.neighbors(frames[1]) == (frames[0], frames[2])
    assert index.neighbors(frames[2]) == (frames[1], None)
    assert index.neighbors(other) == (None, None)


def test_failed_index_rebuild_rolls_back_to_previous_snapshot(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    photo = library / "IMG_0001.JPG"
    photo.write_bytes(jpeg_bytes)
    boundary = LibraryBoundary(library)
    index = CurationIndex(cache / "curation.sqlite3")
    original = scan_library(boundary)
    index.rebuild(original)
    database = cache / "curation.sqlite3"
    before = database.read_bytes()

    with pytest.raises(sqlite3.IntegrityError):
        index.rebuild([original[0], original[0]])

    preserved = index.list_frames(".", 1, 24)
    assert preserved == original
    assert database.read_bytes() == before
    assert list(cache.glob(".curation-*.sqlite3*")) == []


def test_rebuild_reports_staged_validation_before_atomic_publication(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    (library / "IMG_0001.JPG").write_bytes(jpeg_bytes)
    boundary = LibraryBoundary(library)
    frames = scan_library(boundary)
    index = CurationIndex(cache / "curation.sqlite3", library_identity=boundary.identity)
    phases = []

    index.rebuild(frames, observer=phases.append)

    assert phases == ["building_snapshot", "validating", "publishing"]
    assert index.snapshot_ready
    assert index.list_frames(".", 1, 24) == frames


def test_keyword_index_uses_normalized_table_and_composes_with_filters(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    old = library / "OLD.JPG"
    plain = library / "PLAIN.JPG"
    old.write_bytes(jpeg_bytes)
    plain.write_bytes(jpeg_bytes)
    boundary = LibraryBoundary(library)
    frames = scan_library(boundary)
    old_frame = next(frame for frame in frames if frame.stem == "OLD")
    plain_frame = next(frame for frame in frames if frame.stem == "PLAIN")
    frames = [
        old_frame.__class__(
            **{
                **{field: getattr(old_frame, field) for field in old_frame.__dataclass_fields__},
                "editorial": EditorialState(
                    flag=old_frame.editorial.flag,
                    rating=2,
                    label=None,
                    version="keyword-test",
                    keywords=("old-cars", "Projetos|Carros antigos"),
                ),
            }
        ),
        plain_frame,
    ]
    index = CurationIndex(cache / "curation.sqlite3", library_identity=boundary.identity)

    index.rebuild(frames)

    by_keyword = index.query_frames(FrameQuery(keyword="old-cars", min_rating=2), 1, 24)
    by_casefold_keyword = index.query_frames(FrameQuery(keyword="OLD-CARS", min_rating=2), 1, 24)
    assert [frame.display_name for frame in by_keyword] == ["OLD.JPG"]
    assert [frame.display_name for frame in by_casefold_keyword] == ["OLD.JPG"]
    assert by_keyword[0].editorial.keywords == ("old-cars", "Projetos|Carros antigos")
    assert index.keyword_options() == ["old-cars", "Projetos|Carros antigos"]
    assert index.keyword_options(search="pro") == ["Projetos|Carros antigos"]
    assert index.keyword_options(search="z") == []
    with sqlite3.connect(cache / "curation.sqlite3") as connection:
        connection.row_factory = sqlite3.Row
        plan_rows = connection.execute(
            "EXPLAIN QUERY PLAN SELECT frame_id FROM frame_keywords WHERE keyword_casefold = ?",
            ("old-cars",),
        ).fetchall()
    assert any("frame_keywords_casefold" in row["detail"] for row in plan_rows)


def test_index_resolves_selections_wider_than_one_sql_chunk(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    (library / "FIRST.JPG").write_bytes(jpeg_bytes)
    (library / "SECOND.JPG").write_bytes(jpeg_bytes)
    boundary = LibraryBoundary(library)
    frames = scan_library(boundary)
    index = CurationIndex(cache / "curation.sqlite3", library_identity=boundary.identity)

    index.rebuild(frames)

    real_ids = [frame.id for frame in frames]
    selection = tuple([f"{value:024x}" for value in range(900)] + real_ids)
    found = index.get_many(selection)

    assert sorted(found) == sorted(real_ids)


def test_index_preserves_good_independently_and_flag_filters_use_only_pick(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    for stem in ("GOOD_FALSE", "GOOD_TRUE", "PICK", "REJECT"):
        (library / f"{stem}.JPG").write_bytes(jpeg_bytes)
    boundary = LibraryBoundary(library)
    by_stem = {frame.stem: frame for frame in scan_library(boundary)}
    frames = [
        replace(
            by_stem["GOOD_FALSE"],
            editorial=EditorialState(flag=Flag.UNFLAGGED, good=False),
        ),
        replace(
            by_stem["GOOD_TRUE"],
            editorial=EditorialState(flag=Flag.UNFLAGGED, good=True),
        ),
        replace(
            by_stem["PICK"],
            editorial=EditorialState(flag=Flag.PICK, good=False),
        ),
        replace(
            by_stem["REJECT"],
            editorial=EditorialState(flag=Flag.REJECT, good=True),
        ),
    ]
    index = CurationIndex(cache / "curation.sqlite3", library_identity=boundary.identity)

    index.rebuild(frames)

    stored = {frame.stem: frame for frame in index.query_frames(FrameQuery(), 1, 24)}
    assert stored["GOOD_FALSE"].editorial.good is False
    assert stored["GOOD_TRUE"].editorial.good is True
    assert stored["PICK"].editorial.good is False
    assert stored["REJECT"].editorial.good is True
    assert {frame.stem for frame in index.query_frames(FrameQuery(flag="pick"), 1, 24)} == {"PICK"}
    assert {frame.stem for frame in index.query_frames(FrameQuery(flag="reject"), 1, 24)} == {
        "REJECT"
    }
    assert {frame.stem for frame in index.query_frames(FrameQuery(flag="unflagged"), 1, 24)} == {
        "GOOD_FALSE",
        "GOOD_TRUE",
    }


def test_v2_snapshot_without_keyword_table_is_sync_required_without_stale_ready_state(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    (library / "LEGACY.JPG").write_bytes(jpeg_bytes)
    boundary = LibraryBoundary(library)
    index = CurationIndex(cache / "curation.sqlite3", library_identity=boundary.identity)
    index.rebuild(scan_library(boundary))
    database = cache / "curation.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("DROP TABLE frame_keywords")
        connection.execute("PRAGMA user_version=2")
        connection.execute("UPDATE index_metadata SET value='2' WHERE key='format_version'")

    legacy = CurationIndex(database, library_identity=boundary.identity)

    assert not legacy.snapshot_ready
    assert legacy.snapshot_state == "sync-required"
    assert legacy.snapshot_photo_count == 0
    assert legacy.list_frames(".", 1, 24) == []
    assert legacy.query_frames(FrameQuery(keyword="old-cars"), 1, 24) == []
    assert "versão anterior" in legacy.startup_message
    assert "Sincronize a biblioteca" in legacy.startup_message


def test_rebuild_orders_validation_staging_fsync_publication_and_directory_fsync(
    library_paths: tuple[Path, Path],
    jpeg_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
):
    library, cache = library_paths
    (library / "ORDERED.JPG").write_bytes(jpeg_bytes)
    boundary = LibraryBoundary(library)
    frames = scan_library(boundary)
    index = CurationIndex(cache / "curation.sqlite3", library_identity=boundary.identity)
    events = []
    real_validate = index._validate_snapshot
    real_fsync_file = index._fsync_file
    real_replace = os.replace
    real_fsync_directory = index._fsync_directory

    def validate(path: Path, *, allow_legacy: bool):
        events.append("validate")
        return real_validate(path, allow_legacy=allow_legacy)

    def fsync_file(path: Path):
        events.append("fsync-staging")
        return real_fsync_file(path)

    def publish(source: Path, destination: Path):
        events.append("publish")
        return real_replace(source, destination)

    def fsync_directory(path: Path):
        events.append("fsync-directory")
        return real_fsync_directory(path)

    monkeypatch.setattr(index, "_validate_snapshot", validate)
    monkeypatch.setattr(index, "_fsync_file", fsync_file)
    monkeypatch.setattr("phototool_curation.library.os.replace", publish)
    monkeypatch.setattr(index, "_fsync_directory", fsync_directory)

    index.rebuild(frames)

    assert events == ["validate", "fsync-staging", "publish", "fsync-directory"]
    assert index.snapshot_ready
    assert index.list_frames(".", 1, 24) == frames


def test_directory_fsync_failure_after_publication_restores_previous_snapshot(
    library_paths: tuple[Path, Path],
    jpeg_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
):
    library, cache = library_paths
    first = library / "A.JPG"
    first.write_bytes(jpeg_bytes)
    boundary = LibraryBoundary(library)
    index = CurationIndex(cache / "curation.sqlite3", library_identity=boundary.identity)
    original = scan_library(boundary)
    index.rebuild(original)
    database = cache / "curation.sqlite3"
    before = database.read_bytes()

    first.rename(library / "B.JPG")
    replacement = scan_library(boundary)
    real_fsync_directory = index._fsync_directory
    fsync_calls = 0

    def fail_post_publication_fsync(path: Path):
        nonlocal fsync_calls
        fsync_calls += 1
        if fsync_calls == 2:
            raise OSError(errno.EIO, "simulated post-publication directory fsync failure")
        return real_fsync_directory(path)

    monkeypatch.setattr(index, "_fsync_directory", fail_post_publication_fsync)

    with pytest.raises(OSError, match="post-publication directory fsync failure") as raised:
        index.rebuild(replacement)

    assert raised.value.errno == errno.EIO
    assert fsync_calls == 5
    assert database.read_bytes() == before
    assert index.snapshot_ready
    assert index.list_frames(".", 1, 24) == original
    assert [frame.display_name for frame in index.list_frames(".", 1, 24)] == ["A.JPG"]
    assert list(cache.glob(".curation-*.sqlite3*")) == []


def test_unconfirmed_recovery_keeps_previous_alias_and_cold_start_fails_closed(
    library_paths: tuple[Path, Path],
    jpeg_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
):
    library, cache = library_paths
    first = library / "A.JPG"
    first.write_bytes(jpeg_bytes)
    boundary = LibraryBoundary(library)
    index = CurationIndex(cache / "curation.sqlite3", library_identity=boundary.identity)
    original = scan_library(boundary)
    index.rebuild(original)
    before = (cache / "curation.sqlite3").read_bytes()
    first.rename(library / "B.JPG")
    replacement = scan_library(boundary)
    real_fsync_directory = index._fsync_directory
    fsync_calls = 0

    def fail_publication_and_recovery_fsync(path: Path):
        nonlocal fsync_calls
        fsync_calls += 1
        if fsync_calls in {2, 4}:
            raise OSError(errno.EIO, "simulated unconfirmed directory state")
        return real_fsync_directory(path)

    monkeypatch.setattr(index, "_fsync_directory", fail_publication_and_recovery_fsync)

    with pytest.raises(OSError, match="unconfirmed directory state"):
        index.rebuild(replacement)

    aliases = list(cache.glob(".curation-previous-*.sqlite3"))
    assert fsync_calls == 4
    assert index.snapshot_state == "invalid"
    assert len(aliases) == 1
    assert aliases[0].read_bytes() == before
    cold = CurationIndex(
        cache / "curation.sqlite3",
        library_identity=boundary.identity,
    )
    assert cold.snapshot_state == "invalid"
    assert cold.folders() == []


def test_previous_snapshot_preservation_io_error_is_not_treated_as_capability_fallback(
    library_paths: tuple[Path, Path],
    jpeg_bytes: bytes,
):
    library, cache = library_paths
    (library / "A.JPG").write_bytes(jpeg_bytes)
    boundary = LibraryBoundary(library)
    index = CurationIndex(cache / "curation.sqlite3", library_identity=boundary.identity)
    original = scan_library(boundary)
    index.rebuild(original)
    database = cache / "curation.sqlite3"
    before = database.read_bytes()

    with (
        patch(
            "phototool_curation.library.os.link",
            side_effect=PermissionError(errno.EACCES, "simulated alias permission failure"),
        ),
        patch("phototool_curation.library.os.replace") as publication,
        pytest.raises(PermissionError) as raised,
    ):
        index.rebuild(original)

    assert raised.value.errno == errno.EACCES
    publication.assert_not_called()
    assert database.read_bytes() == before
    assert index.list_frames(".", 1, 24) == original
    assert list(cache.glob(".curation-*.sqlite3*")) == []


def test_publication_failure_keeps_previous_snapshot_bytes_and_rows(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes, monkeypatch: pytest.MonkeyPatch
):
    library, cache = library_paths
    first = library / "IMG_0001.JPG"
    first.write_bytes(jpeg_bytes)
    boundary = LibraryBoundary(library)
    index = CurationIndex(cache / "curation.sqlite3")
    original = scan_library(boundary)
    index.rebuild(original)
    database = cache / "curation.sqlite3"
    before = database.read_bytes()

    first.rename(library / "IMG_0002.JPG")
    replacement = scan_library(boundary)

    def fail_replace(_source, _destination):
        raise OSError("simulated atomic publication failure")

    monkeypatch.setattr("phototool_curation.library.os.replace", fail_replace)

    with pytest.raises(OSError, match="publication failure"):
        index.rebuild(replacement)

    assert database.read_bytes() == before
    assert index.list_frames(".", 1, 24) == original
    assert list(cache.glob(".curation-*.sqlite3*")) == []


def test_root_bound_legacy_snapshot_without_markers_remains_readable(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    (library / "LEGACY.JPG").write_bytes(jpeg_bytes)
    boundary = LibraryBoundary(library)
    database = cache / "curation.sqlite3"
    index = CurationIndex(database, library_identity=boundary.identity)
    frames = scan_library(boundary)
    index.rebuild(frames)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "DELETE FROM index_metadata WHERE key IN ('format_version', 'snapshot_state')"
        )
        connection.execute("PRAGMA user_version=0")

    legacy = CurationIndex(database, library_identity=boundary.identity)

    assert legacy.snapshot_ready
    assert legacy.list_frames(".", 1, 24) == frames


@pytest.mark.parametrize(
    ("size", "orientation"),
    [
        ((600, 900), "portrait"),
        ((900, 600), "landscape"),
        ((700, 700), "square"),
        ((1600, 600), "panorama"),
    ],
)
def test_index_records_jpeg_dimensions_for_stable_proportional_layout(
    library_paths: tuple[Path, Path], size: tuple[int, int], orientation: str
):
    library, _ = library_paths
    photo = library / "IMG_0001.JPG"
    Image.new("RGB", size, "#75503c").save(photo, format="JPEG")

    frame = scan_library(LibraryBoundary(library))[0]

    assert (frame.preview_width, frame.preview_height) == size
    assert frame.preview_orientation == orientation


def test_index_uses_raw_dimensions_and_orientation_without_decoding_pixels(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    raw = library / "IMG_0001.RAF"
    raw.write_bytes(b"fixture-raw")

    with patch(
        "phototool_curation.library.rawpy.imread",
        return_value=_RawDimensions(900, 600, flip=6),
    ):
        frame = scan_library(LibraryBoundary(library))[0]

    assert (frame.preview_width, frame.preview_height) == (600, 900)
    assert frame.preview_orientation == "portrait"
