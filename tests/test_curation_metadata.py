from __future__ import annotations

import os
import sqlite3
from datetime import datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from PIL.TiffImagePlugin import IFDRational

from phototool_curation.library import CurationIndex, LibraryBoundary, scan_library


def _metadata_jpeg(
    *,
    capture_time: str = "2026:07:14 09:08:07",
    offset: str | None = "-03:00",
    gps: bool = True,
    latitude: tuple[int, int, float] = (23, 33, 12.34),
    longitude: tuple[int, int, float] = (46, 38, 56.78),
) -> bytes:
    exif = Image.Exif()
    exif[271] = "FUJIFILM"
    exif[272] = "X-T5"
    exif[36867] = capture_time
    if offset is not None:
        exif[36881] = offset
    exif[42036] = "XF33mmF1.4 R LM WR"
    exif[37386] = IFDRational(33, 1)
    exif[33437] = IFDRational(14, 10)
    exif[33434] = IFDRational(1, 250)
    exif[34855] = 640
    if gps:
        exif[34853] = {
            1: "S",
            2: tuple(IFDRational(value) for value in latitude),
            3: "W",
            4: tuple(IFDRational(value) for value in longitude),
        }
    stream = BytesIO()
    Image.new("RGB", (120, 80), "#76503d").save(stream, format="JPEG", exif=exif)
    return stream.getvalue()


def test_jpeg_metadata_extracts_capture_gps_camera_lens_and_exposure(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    (library / "OBSERVED.JPG").write_bytes(_metadata_jpeg())

    frame = scan_library(LibraryBoundary(library))[0]
    metadata = frame.metadata

    assert metadata.status == "available"
    assert metadata.error is None
    assert metadata.captured_at == "2026-07-14T09:08:07-03:00"
    assert metadata.camera_make == "FUJIFILM"
    assert metadata.camera_model == "X-T5"
    assert metadata.camera == "FUJIFILM X-T5"
    assert metadata.lens == "XF33mmF1.4 R LM WR"
    assert metadata.focal_length == 33
    assert metadata.aperture == 1.4
    assert metadata.exposure_seconds == 0.004
    assert metadata.iso == 640
    assert metadata.latitude == -23.5534278
    assert metadata.longitude == -46.6491056
    assert (metadata.width, metadata.height) == (120, 80)


def test_capture_without_exif_offset_does_not_invent_timezone(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    (library / "LOCAL-TIME.JPG").write_bytes(_metadata_jpeg(offset=None, gps=False))

    captured_at = scan_library(LibraryBoundary(library))[0].metadata.captured_at

    assert captured_at == "2026-07-14T09:08:07"
    assert not captured_at.endswith("Z")
    assert "+" not in captured_at


def test_out_of_range_gps_minutes_are_omitted_and_recorded(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    (library / "INVALID-GPS.JPG").write_bytes(
        _metadata_jpeg(latitude=(90, 1, 0), longitude=(46, 38, 0))
    )

    metadata = scan_library(LibraryBoundary(library))[0].metadata

    assert metadata.status == "partial"
    assert metadata.latitude is None
    assert metadata.longitude is None
    assert "invalid-gps-latitude" in (metadata.error or "")


def test_jpeg_without_exif_keeps_only_observed_dimensions(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, _ = library_paths
    (library / "NO-EXIF.JPG").write_bytes(jpeg_bytes)

    metadata = scan_library(LibraryBoundary(library))[0].metadata

    assert metadata.status == "available"
    assert metadata.captured_at is None
    assert metadata.camera is None
    assert metadata.latitude is None
    assert metadata.longitude is None
    assert (metadata.width, metadata.height) == (64, 48)


def test_malformed_metadata_is_recorded_without_dropping_frame(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    (library / "BAD-DATE.JPG").write_bytes(
        _metadata_jpeg(capture_time="not-an-exif-date", gps=False)
    )
    (library / "BROKEN.JPG").write_bytes(b"not-a-jpeg")

    frames = {frame.display_name: frame for frame in scan_library(LibraryBoundary(library))}

    assert set(frames) == {"BAD-DATE.JPG", "BROKEN.JPG"}
    bad_date = frames["BAD-DATE.JPG"].metadata
    assert bad_date.status == "partial"
    assert bad_date.captured_at is None
    assert "invalid-capture-time" in (bad_date.error or "")
    broken = frames["BROKEN.JPG"].metadata
    assert broken.status == "error"
    assert broken.error == "unreadable-image-metadata"


def test_metadata_source_size_limit_fails_safely_without_dropping_frame(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    oversized = library / "OVERSIZED.JPG"
    with oversized.open("wb") as stream:
        stream.truncate(1024 * 1024 * 1024 + 1)

    with patch("phototool_curation.library.Image.open") as image_open:
        frame = scan_library(LibraryBoundary(library))[0]

    image_open.assert_not_called()
    assert frame.display_name == "OVERSIZED.JPG"
    assert (frame.preview_width, frame.preview_height) == (3, 2)
    assert frame.metadata.status == "error"
    assert frame.metadata.error == "metadata-source-too-large"


def test_decompression_bomb_is_a_bounded_per_frame_error(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, _ = library_paths
    (library / "BOMB.JPG").write_bytes(jpeg_bytes)

    with patch(
        "phototool_curation.library.Image.open",
        side_effect=Image.DecompressionBombError("simulated decompression bomb"),
    ):
        frame = scan_library(LibraryBoundary(library))[0]

    assert frame.display_name == "BOMB.JPG"
    assert (frame.preview_width, frame.preview_height) == (3, 2)
    assert frame.metadata.status == "error"
    assert frame.metadata.error == "decompression-bomb-metadata"


def test_unexpected_decoder_error_does_not_abort_other_files(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, _ = library_paths
    (library / "BROKEN-DECODER.JPG").write_bytes(jpeg_bytes)
    (library / "HEALTHY.JPG").write_bytes(jpeg_bytes)
    image_open = Image.open

    def decoder(stream, *args, **kwargs):
        source = os.readlink(f"/proc/self/fd/{stream.fileno()}")
        if source.endswith("BROKEN-DECODER.JPG"):
            raise RuntimeError("simulated decoder defect with private details")
        return image_open(stream, *args, **kwargs)

    with patch("phototool_curation.library.Image.open", side_effect=decoder):
        frames = {frame.display_name: frame for frame in scan_library(LibraryBoundary(library))}

    assert set(frames) == {"BROKEN-DECODER.JPG", "HEALTHY.JPG"}
    assert frames["BROKEN-DECODER.JPG"].metadata.status == "error"
    assert frames["BROKEN-DECODER.JPG"].metadata.error == "unexpected-metadata-error"
    assert frames["HEALTHY.JPG"].metadata.status == "available"


def test_unexpected_preview_parser_error_keeps_frame_with_bounded_metadata_error(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, _ = library_paths
    (library / "PARSER-ERROR.JPG").write_bytes(jpeg_bytes)

    with patch(
        "phototool_curation.library.Image.open",
        side_effect=RuntimeError("simulated parser defect"),
    ):
        frame = scan_library(LibraryBoundary(library))[0]

    assert frame.display_name == "PARSER-ERROR.JPG"
    assert (frame.preview_width, frame.preview_height) == (3, 2)
    assert frame.metadata.status == "error"
    assert frame.metadata.error == "unexpected-metadata-error"


def test_raw_jpeg_pair_uses_jpeg_metadata_once_without_duplicate_frame(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    (library / "PAIR.RAF").write_bytes(b"raw-fixture")
    (library / "PAIR.JPG").write_bytes(_metadata_jpeg())

    frames = scan_library(LibraryBoundary(library))

    assert len(frames) == 1
    assert frames[0].raw_rel == "PAIR.RAF"
    assert frames[0].jpeg_rel == "PAIR.JPG"
    assert frames[0].metadata.camera == "FUJIFILM X-T5"


def test_metadata_roundtrips_through_rebuildable_sqlite_cache(
    library_paths: tuple[Path, Path],
):
    library, cache = library_paths
    (library / "CACHED.JPG").write_bytes(_metadata_jpeg())
    boundary = LibraryBoundary(library)
    frame = scan_library(boundary)[0]
    index = CurationIndex(cache / "curation.sqlite3")

    index.rebuild([frame])
    cached = index.get(frame.id)

    assert cached is not None
    assert cached.metadata == frame.metadata
    assert cached.metadata.latitude == -23.5534278


def test_incompatible_index_is_not_migrated_during_startup(tmp_path: Path):
    database = tmp_path / "curation.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            CREATE TABLE frames (
                id TEXT PRIMARY KEY, folder TEXT NOT NULL, stem TEXT NOT NULL,
                authority_rel TEXT NOT NULL, raw_rel TEXT, jpeg_rel TEXT,
                source_device INTEGER NOT NULL, source_inode INTEGER NOT NULL,
                source_version TEXT NOT NULL, preview_device INTEGER NOT NULL,
                preview_inode INTEGER NOT NULL, preview_version TEXT NOT NULL,
                preview_width INTEGER NOT NULL DEFAULT 3,
                preview_height INTEGER NOT NULL DEFAULT 2,
                writable INTEGER NOT NULL, issue TEXT
            )
            """
        )

    before = database.read_bytes()
    index = CurationIndex(database)

    with sqlite3.connect(database) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(frames)")}
    assert index.snapshot_state == "invalid"
    assert database.read_bytes() == before
    assert "metadata_captured_at" not in columns

    index.rebuild([])

    with sqlite3.connect(database) as connection:
        rebuilt_columns = {row[1] for row in connection.execute("PRAGMA table_info(frames)")}
        metadata = dict(connection.execute("SELECT key, value FROM index_metadata"))
    assert index.snapshot_state == "ready"
    assert "metadata_captured_at" in rebuilt_columns
    assert "metadata_latitude" in rebuilt_columns
    assert "metadata_status" in rebuilt_columns
    assert metadata["snapshot_state"] == "complete"


class _RawWithMetadata:
    def __init__(self):
        self.sizes = SimpleNamespace(width=6000, height=4000, flip=0)
        self.other = SimpleNamespace(
            iso_speed=800,
            shutter_speed=1 / 125,
            aperture=2.8,
            focal_length=50,
            timestamp=datetime(2026, 7, 15, 12, 30, 45, tzinfo=None),  # noqa: DTZ001
        )
        self.lens = SimpleNamespace(model="Observed 50mm")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None


def test_raw_only_metadata_uses_libraw_observations_without_timezone(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    (library / "RAW-ONLY.DNG").write_bytes(b"raw-fixture")

    with patch(
        "phototool_curation.library.rawpy.imread",
        side_effect=[_RawWithMetadata(), _RawWithMetadata()],
    ):
        frame = scan_library(LibraryBoundary(library))[0]

    metadata = frame.metadata
    assert metadata.captured_at == "2026-07-15T12:30:45"
    assert metadata.lens == "Observed 50mm"
    assert metadata.focal_length == 50
    assert metadata.aperture == 2.8
    assert metadata.exposure_seconds == 1 / 125
    assert metadata.iso == 800
    assert (metadata.width, metadata.height) == (6000, 4000)


def test_merge_metadata_prioritizes_raw_over_xmp_and_jpeg():
    from phototool_curation.domain import PhotoMetadata
    from phototool_curation.metadata import merge_metadata

    raw = PhotoMetadata(camera_make="RAW_MAKE", width=1000)
    xmp = PhotoMetadata(camera_model="XMP_MODEL", width=2000, iso=100)
    jpeg = PhotoMetadata(camera_make="JPEG_MAKE", iso=200, aperture=2.8)

    merged = merge_metadata(raw, xmp, jpeg)
    assert merged.camera_make == "RAW_MAKE"
    assert merged.camera_model == "XMP_MODEL"
    assert merged.iso == 100
    assert merged.aperture == 2.8
    assert merged.width == 1000
    assert merged.status == "available"


def test_xmp_metadata_extraction(library_paths: tuple[Path, Path]):
    from phototool_curation.metadata import extract_photo_metadata

    library, _ = library_paths

    xmp_bytes = b"""<?xml version="1.0" encoding="UTF-8"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="XMP Core 6.0.0">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about=""
    xmlns:exif="http://ns.adobe.com/exif/1.0/"
    xmlns:xmp="http://ns.adobe.com/xap/1.0/"
    xmlns:tiff="http://ns.adobe.com/tiff/1.0/"
    xmlns:aux="http://ns.adobe.com/exif/1.0/aux/"
   exif:DateTimeOriginal="2017-06-14T17:43:15.850"
   exif:FocalLength="35/1"
   exif:FNumber="14/5"
   exif:ExposureTime="1/250"
   tiff:Make="Canon"
   tiff:Model="Canon EOS REBEL T2i"
   aux:Lens="35mm">
   <exif:ISOSpeedRatings>
    <rdf:Seq>
     <rdf:li>800</rdf:li>
    </rdf:Seq>
   </exif:ISOSpeedRatings>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>"""
    xmp_file = library / "test.xmp"
    xmp_file.write_bytes(xmp_bytes)

    import os

    fd = os.open(str(xmp_file), os.O_RDONLY)
    metadata = extract_photo_metadata(fd, "test.xmp", len(xmp_bytes))
    os.close(fd)

    assert metadata.captured_at == "2017-06-14T17-43-15"
    assert metadata.focal_length == 35.0
    assert metadata.aperture == 2.8
    assert metadata.exposure_seconds == 1 / 250
    assert metadata.camera_make == "Canon"
    assert metadata.camera_model == "Canon EOS REBEL T2i"
    assert metadata.lens == "35mm"
    assert metadata.iso == 800
