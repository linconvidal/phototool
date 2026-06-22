"""
Test suite for myphotoscript.

Focus: the data-integrity behaviors that matter for a photo-archive tool -
no silent overwrite, conflict-safe naming, real (not mocked) duplicate
detection, atomic+verified copies, correct date routing, single-copy planning,
skip-video handling, and rsync guardrails.

Notes:
- Globals are mutated via `monkeypatch`, which auto-restores them after each
  test (the old suite leaked PHOTO_EXTENSIONS/SIDECAR_EXTENSIONS between tests).
- `quiet_console` swaps in a real (silent) rich Console so Progress works.
"""

import io
import os
import datetime
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest
from rich.console import Console

import myphotoscript


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


@pytest.fixture
def temp_directories(tmp_path):
    """Source and destination directories under pytest's tmp_path."""
    src = tmp_path / "src"
    dest = tmp_path / "dest"
    src.mkdir()
    dest.mkdir()
    return src, dest


@pytest.fixture(autouse=True)
def quiet_console(monkeypatch):
    """Replace the module console with a real but silent one (Progress-safe)."""
    monkeypatch.setattr(
        myphotoscript, "console", Console(file=io.StringIO(), force_terminal=False)
    )


@pytest.fixture(autouse=True)
def reset_dest_locks():
    """Make sure the per-destination lock registry never leaks between tests."""
    with myphotoscript._dest_locks_master:
        myphotoscript._dest_locks.clear()
    yield
    with myphotoscript._dest_locks_master:
        myphotoscript._dest_locks.clear()


def write(path, content=b"data"):
    """Create a file with explicit bytes (so size/checksum are meaningful)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def set_mtime(path, year, month, day=15):
    ts = datetime.datetime(year, month, day, 12, 0, 0).timestamp()
    os.utime(path, (ts, ts))


# --------------------------------------------------------------------------
# files_are_identical (real comparator - the old suite always mocked this)
# --------------------------------------------------------------------------


def test_identical_true_for_same_content(temp_directories):
    src, dest = temp_directories
    a = write(src / "a.raf", b"hello world")
    b = write(dest / "a.raf", b"hello world")
    assert myphotoscript.files_are_identical(a, b) is True


def test_identical_false_for_different_same_size_content(temp_directories):
    """Same byte-length, different bytes -> must NOT be called identical (#2)."""
    src, dest = temp_directories
    a = write(src / "a.raf", b"AAAA")
    b = write(dest / "a.raf", b"BBBB")
    assert myphotoscript.files_are_identical(a, b) is False


def test_identical_false_when_dest_missing(temp_directories):
    src, dest = temp_directories
    a = write(src / "a.raf", b"x")
    assert myphotoscript.files_are_identical(a, dest / "nope.raf") is False


# --------------------------------------------------------------------------
# Atomic + verified copy (#3 / A5)
# --------------------------------------------------------------------------


def test_copy_with_verification_happy_path(temp_directories):
    src, dest = temp_directories
    a = write(src / "a.raf", b"photo-bytes")
    out = dest / "a.raf"
    assert myphotoscript.copy_with_verification(a, out) is True
    assert out.read_bytes() == b"photo-bytes"
    # No leftover .part temp files.
    assert not list(dest.glob("*.part*"))


def test_copy_with_verification_cleans_temp_on_copy_error(temp_directories):
    src, dest = temp_directories
    a = write(src / "a.raf", b"photo-bytes")
    out = dest / "a.raf"
    # Error after the temp file has been written (e.g. fsync fails) must still
    # leave no partial file at the destination.
    with patch("os.fsync", side_effect=OSError("boom")):
        with pytest.raises(OSError):
            myphotoscript.copy_with_verification(a, out)
    assert not out.exists()
    assert not list(dest.glob("*.part*"))


def test_copy_with_verification_detects_checksum_mismatch(temp_directories):
    """If the on-disk copy doesn't hash-match the source, fail closed + clean up."""
    src, dest = temp_directories
    a = write(src / "a.raf", b"photo-bytes")
    out = dest / "a.raf"
    # Source is hashed inline during the copy; force the destination hash to a
    # value that cannot match -> mismatch -> fail closed.
    with patch.object(myphotoscript, "calculate_file_checksum", return_value="0" * 32):
        with pytest.raises(ValueError):
            myphotoscript.copy_with_verification(a, out, verify=True)
    assert not out.exists()
    assert not list(dest.glob("*.part*"))


# --------------------------------------------------------------------------
# Conflict-safe placement (#1 - the warn-then-overwrite data loss)
# --------------------------------------------------------------------------


def test_copy_one_no_conflict(temp_directories):
    src, dest = temp_directories
    a = write(src / "DSC1.raf", b"A")
    status, final = myphotoscript.copy_one(a, dest)
    assert status == "copied"
    assert final == dest / "DSC1.raf"
    assert final.read_bytes() == b"A"


def test_copy_one_skips_identical(temp_directories):
    src, dest = temp_directories
    a = write(src / "DSC1.raf", b"A")
    write(dest / "DSC1.raf", b"A")
    status, final = myphotoscript.copy_one(a, dest)
    assert status == "skipped"
    assert final == dest / "DSC1.raf"


def test_copy_one_renames_on_conflict_never_overwrites(temp_directories):
    """Same name, different content -> keep both; original is NOT clobbered."""
    src, dest = temp_directories
    a = write(src / "DSC1.raf", b"NEW-CONTENT")
    write(dest / "DSC1.raf", b"OLD-CONTENT")
    status, final = myphotoscript.copy_one(a, dest)
    assert status == "copied"
    assert final == dest / "DSC1__dup1.raf"
    assert (dest / "DSC1.raf").read_bytes() == b"OLD-CONTENT"  # preserved
    assert final.read_bytes() == b"NEW-CONTENT"


def test_copy_one_reuses_existing_matching_dup(temp_directories):
    """Re-importing the same conflicting file lands on the existing __dup, not __dup2."""
    src, dest = temp_directories
    a = write(src / "DSC1.raf", b"NEW")
    write(dest / "DSC1.raf", b"OLD")
    write(dest / "DSC1__dup1.raf", b"NEW")  # already imported previously
    status, final = myphotoscript.copy_one(a, dest)
    assert status == "skipped"
    assert final == dest / "DSC1__dup1.raf"
    assert not (dest / "DSC1__dup2.raf").exists()


# --------------------------------------------------------------------------
# Capture-date resolution (#6 / A6)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2025:03:22 10:11:12", ("2025", "03")),
        ("2025-03-22T10:11:12Z", ("2025", "03")),
        ("0000:00:00 00:00:00", ("0000", "00")),
        ("", None),
        (None, None),
        ("garbage", None),
    ],
)
def test_parse_exif_datetime(raw, expected):
    assert myphotoscript.parse_exif_datetime(raw) == expected


@pytest.mark.parametrize(
    "y,m,ok",
    [
        ("2025", "03", True),
        ("0000", "00", False),
        ("2025", "13", False),
        ("1850", "05", False),
        ("notayear", "05", False),
    ],
)
def test_valid_year_month(y, m, ok):
    assert myphotoscript.valid_year_month(y, m) is ok


def test_resolve_capture_date_uses_exif(temp_directories):
    src, _ = temp_directories
    f = write(src / "a.raf", b"x")
    assert myphotoscript.resolve_capture_date(f, "2019:08:14 09:00:00") == (
        "2019",
        "08",
        "exif",
    )


def test_resolve_capture_date_falls_back_to_mtime(temp_directories):
    src, _ = temp_directories
    f = write(src / "a.raf", b"x")
    set_mtime(f, 2019, 8)
    # No EXIF date and an invalid one both fall through to mtime.
    assert myphotoscript.resolve_capture_date(f, None) == ("2019", "08", "mtime")
    assert myphotoscript.resolve_capture_date(f, "0000:00:00 00:00:00") == (
        "2019",
        "08",
        "mtime",
    )


def test_resolve_capture_date_unknown_when_mtime_implausible(temp_directories, monkeypatch):
    src, _ = temp_directories
    f = write(src / "a.raf", b"x")
    # Force an implausible mtime (year 1900) -> unknown.
    monkeypatch.setattr(myphotoscript, "date_from_mtime", lambda p: None)
    assert myphotoscript.resolve_capture_date(f, None) == (None, None, "unknown")


def test_destination_folder_name():
    assert myphotoscript.destination_folder_name("2025", "03", "exif") == "2025.03"
    assert (
        myphotoscript.destination_folder_name(None, None, "unknown")
        == myphotoscript.UNKNOWN_DATE_FOLDER
    )


# --------------------------------------------------------------------------
# Import planning: every physical file copied exactly once (A1 / A2 / A4 / #4)
# --------------------------------------------------------------------------


def make_shoot(src):
    """A realistic shot: RAW + JPEG + XMP sidecar + an edited JPEG + a clip."""
    files = [
        write(src / "DSF1.RAF", b"raf"),
        write(src / "DSF1.JPG", b"jpg"),
        write(src / "DSF1.XMP", b"<xmp/>"),
        write(src / "DSF1-edit.JPG", b"edited"),
        write(src / "CLIP.MOV", b"movie"),
    ]
    return files


def test_plan_each_file_appears_at_most_once(temp_directories):
    src, _ = temp_directories
    make_shoot(src)
    all_files = list(src.iterdir())
    exif = {str(p): "2025:05:10 12:00:00" for p in all_files}
    work, other = myphotoscript.build_import_plan(all_files, skip_mov=False, exif_dates=exif)
    srcs = [str(it["src"]) for it in work] + [str(p) for p, _ in other]
    assert len(srcs) == len(set(srcs)), "a file was planned more than once"
    # RAF, JPG, edited JPG, MOV (media) + XMP (sidecar) = 5 items
    assert len(work) == 5
    assert other == []


def test_plan_skip_mov_excludes_videos_including_companions(temp_directories):
    """skip_mov must drop a companion video too (the Live Photo leak, #4)."""
    src, _ = temp_directories
    write(src / "IMG1.HEIC", b"heic")
    write(src / "IMG1.MOV", b"livephoto")  # same-stem companion video
    all_files = list(src.iterdir())
    exif = {str(p): "2025:05:10 12:00:00" for p in all_files}
    work, other = myphotoscript.build_import_plan(all_files, skip_mov=True, exif_dates=exif)
    labels = {it["src"].name for it in work}
    assert "IMG1.HEIC" in labels
    assert "IMG1.MOV" not in labels
    assert any(p.name == "IMG1.MOV" for p, _ in other)


def test_plan_sidecar_inherits_media_date(temp_directories):
    """An XMP (no EXIF of its own) follows its same-stem photo's date."""
    src, _ = temp_directories
    raf = write(src / "DSF1.RAF", b"raf")
    write(src / "DSF1.XMP", b"<xmp/>")
    exif = {str(raf): "2021:11:02 08:00:00"}  # xmp absent on purpose
    work, _ = myphotoscript.build_import_plan(
        list(src.iterdir()), skip_mov=False, exif_dates=exif
    )
    by_name = {it["src"].name: it for it in work}
    assert by_name["DSF1.RAF"]["folder"] == "2021.11"
    assert by_name["DSF1.XMP"]["folder"] == "2021.11"  # inherited, not "now"


def test_plan_routes_undated_to_unknown(temp_directories, monkeypatch):
    src, _ = temp_directories
    write(src / "SHOT.PNG", b"png")
    monkeypatch.setattr(myphotoscript, "date_from_mtime", lambda p: None)
    work, _ = myphotoscript.build_import_plan(
        list(src.iterdir()), skip_mov=False, exif_dates={}
    )
    assert work[0]["folder"] == myphotoscript.UNKNOWN_DATE_FOLDER
    assert work[0]["source"] == "unknown"


def test_plan_edited_versions_co_file_with_original(temp_directories):
    """Edits (all suffix styles) with DIFFERENT EXIF dates still file with the original."""
    src, _ = temp_directories
    raf = write(src / "DSF7942.RAF", b"raf")
    dash = write(src / "DSF7942-HDR.JPG", b"hdr")
    paren = write(src / "DSF7942(1).PNG", b"p")
    spaced = write(src / "DSF7942 edited.JPG", b"e")
    under = write(src / "DSF7942_v2.JPG", b"u")
    exif = {
        str(raf): "2021:11:02 08:00:00",  # the original
        str(dash): "2026:01:01 10:00:00",  # edited later -> must be ignored for filing
        str(paren): "2026:02:01 10:00:00",
        str(spaced): "2026:03:01 10:00:00",
        str(under): "2026:04:01 10:00:00",
    }
    work, _ = myphotoscript.build_import_plan(
        list(src.iterdir()), skip_mov=False, exif_dates=exif
    )
    folders = {it["src"].name: it["folder"] for it in work}
    assert all(f == "2021.11" for f in folders.values()), folders
    assert len(work) == 5  # each file exactly once


def test_plan_unrelated_prefix_not_grouped(temp_directories):
    """A longer name that merely shares a prefix (no separator) is NOT an edit."""
    src, _ = temp_directories
    a = write(src / "DSF7942.RAF", b"a")
    b = write(src / "DSF79420.RAF", b"b")  # different shot, '0' is not a separator
    exif = {str(a): "2021:11:02 08:00:00", str(b): "2024:06:02 08:00:00"}
    work, _ = myphotoscript.build_import_plan(
        list(src.iterdir()), skip_mov=False, exif_dates=exif
    )
    folders = {it["src"].name: it["folder"] for it in work}
    assert folders["DSF7942.RAF"] == "2021.11"
    assert folders["DSF79420.RAF"] == "2024.06"


def test_plan_skips_hidden_appledouble_files(temp_directories):
    """macOS AppleDouble (._*) and dotfiles must be ignored, not imported as media."""
    src, _ = temp_directories
    real = write(src / "_DSF4072.JPG", b"real-jpeg-bytes")  # Fuji Adobe-RGB original
    write(src / ".__DSF4072.JPG", b"\x00\x05\x16\x07AppleDouble")  # ._ of _DSF4072.JPG
    write(src / "._DSF4072.RAF", b"\x00\x05\x16\x07AppleDouble")
    write(src / ".DS_Store", b"junk")
    exif = {str(real): "2024:06:20 15:17:00"}
    work, other = myphotoscript.build_import_plan(
        list(src.iterdir()), skip_mov=False, exif_dates=exif
    )
    assert {it["src"].name for it in work} == {"_DSF4072.JPG"}
    assert work[0]["folder"] == "2024.06"
    other_names = {p.name for p, _ in other}
    assert ".__DSF4072.JPG" in other_names
    assert "._DSF4072.RAF" in other_names
    assert ".DS_Store" in other_names


def test_import_skips_appledouble_no_conflict_churn(temp_directories, monkeypatch):
    """End-to-end: re-import never creates __dup noise from AppleDouble files."""
    src, dest = temp_directories
    real = write(src / "_DSF4072.JPG", b"real")
    write(src / ".__DSF4072.JPG", b"\x00\x05\x16\x07v1")
    exif = {str(real): "2024:06:20 15:17:00"}
    run_import(src, dest, exif, monkeypatch, skip_mov=False)
    # AppleDouble content changes between imports (volatile xattrs); old tool would
    # conflict-rename it. Now it's skipped entirely.
    (src / ".__DSF4072.JPG").write_bytes(b"\x00\x05\x16\x07v2-different")
    m2 = run_import(src, dest, exif, monkeypatch, skip_mov=False)
    assert m2["renamed"] == 0
    assert not list(dest.rglob(".*"))  # no hidden files copied at all
    assert [p.name for p in (dest / "2024.06").iterdir()] == ["_DSF4072.JPG"]


def test_plan_standalone_edit_without_original_keeps_own_date(temp_directories):
    """If no original is present, an edit-named file files by its own date."""
    src, _ = temp_directories
    only = write(src / "DSF7942-1.JPG", b"x")
    exif = {str(only): "2026:05:09 10:00:00"}
    work, _ = myphotoscript.build_import_plan(
        list(src.iterdir()), skip_mov=False, exif_dates=exif
    )
    assert work[0]["folder"] == "2026.05"


# --------------------------------------------------------------------------
# import_from_sd end-to-end (no real exiftool: read_exif_dates is patched)
# --------------------------------------------------------------------------


def run_import(src, dest, exif_map, monkeypatch, **kwargs):
    monkeypatch.setattr(
        myphotoscript, "read_exif_dates", lambda paths, **k: dict(exif_map)
    )
    kwargs.setdefault("max_workers", 4)
    return myphotoscript.import_from_sd(src, dest, **kwargs)


def test_import_files_sorted_by_date_each_copied_once(temp_directories, monkeypatch):
    src, dest = temp_directories
    raf = write(src / "DSF1.RAF", b"raf-bytes")
    jpg = write(src / "DSF1.JPG", b"jpg-bytes")
    write(src / "DSF1.XMP", b"<xmp/>")
    exif = {str(raf): "2023:07:04 10:00:00", str(jpg): "2023:07:04 10:00:00"}
    run_import(src, dest, exif, monkeypatch, skip_mov=True)

    assert (dest / "2023.07" / "DSF1.RAF").read_bytes() == b"raf-bytes"
    assert (dest / "2023.07" / "DSF1.JPG").read_bytes() == b"jpg-bytes"
    assert (dest / "2023.07" / "DSF1.XMP").read_bytes() == b"<xmp/>"
    # No duplicates / no stray temp files anywhere.
    assert not list(dest.rglob("*.part*"))
    assert len(list(dest.rglob("DSF1.JPG"))) == 1


def test_import_no_overwrite_across_source_subdirs(temp_directories, monkeypatch):
    """Two different DSC0001.RAF from different folders, same month -> keep both."""
    src, dest = temp_directories
    a = write(src / "DCIM/100" / "DSC0001.RAF", b"camera-A")
    b = write(src / "DCIM/101" / "DSC0001.RAF", b"camera-B")
    exif = {
        str(a): "2024:01:09 10:00:00",
        str(b): "2024:01:20 11:00:00",
    }
    run_import(src, dest, exif, monkeypatch, skip_mov=True)
    month = dest / "2024.01"
    # Both originals preserved (one as DSC0001.RAF, one as DSC0001__dup1.RAF).
    got = sorted(p.read_bytes() for p in month.glob("DSC0001*"))
    assert b"camera-A" in got and b"camera-B" in got
    assert len(got) == 2


def test_import_routes_undated_to_unknown_folder(temp_directories, monkeypatch):
    src, dest = temp_directories
    write(src / "SHOT.PNG", b"png-bytes")
    monkeypatch.setattr(myphotoscript, "date_from_mtime", lambda p: None)
    run_import(src, dest, {}, monkeypatch, skip_mov=True)
    assert (dest / myphotoscript.UNKNOWN_DATE_FOLDER / "SHOT.PNG").exists()


def test_import_rerun_is_idempotent(temp_directories, monkeypatch):
    src, dest = temp_directories
    raf = write(src / "DSF1.RAF", b"raf-bytes")
    exif = {str(raf): "2023:07:04 10:00:00"}
    run_import(src, dest, exif, monkeypatch, skip_mov=True)
    run_import(src, dest, exif, monkeypatch, skip_mov=True)  # second pass
    # Still exactly one file, no __dup created.
    assert len(list((dest / "2023.07").iterdir())) == 1


def test_import_edited_versions_land_with_original(temp_directories, monkeypatch):
    """End-to-end: an edit with its own later EXIF date follows the original's folder."""
    src, dest = temp_directories
    raf = write(src / "DSF7942.RAF", b"raw")
    edit = write(src / "DSF7942-HDR.JPG", b"hdr-edit")
    write(src / "DSF7942.XMP", b"<xmp/>")
    exif = {str(raf): "2021:11:02 08:00:00", str(edit): "2026:01:01 09:00:00"}
    run_import(src, dest, exif, monkeypatch, skip_mov=True)
    month = dest / "2021.11"
    assert (month / "DSF7942.RAF").read_bytes() == b"raw"
    assert (month / "DSF7942-HDR.JPG").read_bytes() == b"hdr-edit"
    assert (month / "DSF7942.XMP").exists()
    assert not (dest / "2026.01").exists()  # edit must NOT go to its own EXIF month


# --------------------------------------------------------------------------
# rsync guardrails (A3 / A10 / codex#4 / #5)
# --------------------------------------------------------------------------


def test_video_exclude_patterns_are_case_insensitive():
    pats = myphotoscript._video_exclude_patterns()
    assert "--exclude=*.[mM][oO][vV]" in pats
    assert "--exclude=*.[mM][pP]4" in pats
    assert len(pats) == len(myphotoscript.VIDEO_EXTENSIONS)


def test_rsync_refuses_delete_with_empty_source(temp_directories):
    src, dest = temp_directories  # src is empty
    write(dest / "keep.raf", b"important")
    with patch("subprocess.run") as run:
        myphotoscript.rsync_folders(src, dest, do_delete=True)
        run.assert_not_called()  # never even invoked rsync
    assert (dest / "keep.raf").exists()


def test_rsync_aborts_on_missing_source(tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    with patch("subprocess.run") as run:
        myphotoscript.rsync_folders(tmp_path / "does-not-exist", dest, do_delete=True)
        run.assert_not_called()


def test_rsync_delete_dry_run_then_confirm(temp_directories):
    src, dest = temp_directories
    write(src / "a.raf", b"a")  # non-empty source

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        result = MagicMock()
        result.returncode = 0
        if "--dry-run" in cmd:
            result.stdout = "*deleting old.raf\n>f+++++++++ a.raf\n"
            result.stderr = ""
        else:
            result.stdout = ""
            result.stderr = ""
        return result

    with patch("subprocess.run", side_effect=fake_run):
        myphotoscript.rsync_folders(src, dest, do_delete=True, assume_yes=True)

    assert any("--dry-run" in c for c in calls), "must preview before deleting"
    real = [c for c in calls if "--dry-run" not in c]
    assert real, "must run the real sync after confirmation"
    assert "--delete" in real[0]


def test_rsync_checksum_flag_passed(temp_directories):
    src, dest = temp_directories
    write(src / "a.raf", b"a")
    with patch("subprocess.run") as run:
        run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        myphotoscript.rsync_folders(src, dest, use_checksum=True)
        cmd = run.call_args[0][0]
    assert "--checksum" in cmd


# --------------------------------------------------------------------------
# Regressions found by the adversarial review (concurrency + filesystem edges)
# --------------------------------------------------------------------------


def test_copy_one_concurrent_dup_slot_no_data_loss(temp_directories):
    """
    The race the review reproduced: a source file's plain name collides into a
    __dup slot that ANOTHER source file occupies by its literal name. With the
    base-name lock this silently lost one file; locking the resolved path fixes it.
    """
    import threading

    src, dest = temp_directories
    write(dest / "A.raf", b"OLD")  # destination already holds different content
    a = write(src / "d1" / "A.raf", b"FILE1")  # -> must become A__dupN
    b = write(src / "d2" / "A__dup1.raf", b"FILE2")  # literal __dup1 name

    barrier = threading.Barrier(2)
    results = {}

    def worker(name, path):
        barrier.wait()  # maximize interleaving
        results[name] = myphotoscript.copy_one(path, dest)

    threads = [
        threading.Thread(target=worker, args=("a", a)),
        threading.Thread(target=worker, args=("b", b)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    contents = sorted(p.read_bytes() for p in dest.glob("A*.raf"))
    assert contents == sorted([b"OLD", b"FILE1", b"FILE2"]), (
        f"data lost in concurrent dup race: {contents}"
    )


def test_copy_with_verification_survives_copystat_failure(temp_directories):
    """A byte-verified copy must not be discarded when the FS rejects copystat."""
    src, dest = temp_directories
    a = write(src / "a.raf", b"photo-bytes")
    out = dest / "a.raf"
    with patch("shutil.copystat", side_effect=OSError("exFAT: not permitted")):
        assert myphotoscript.copy_with_verification(a, out) is True
    assert out.read_bytes() == b"photo-bytes"
    assert not list(dest.glob("*.part*"))


def test_build_destination_folder_preserves_disconnect_errno(tmp_path):
    import errno as errno_mod

    with patch.object(
        Path, "mkdir", side_effect=OSError(errno_mod.ENXIO, "Device not configured")
    ):
        with pytest.raises(OSError) as ei:
            myphotoscript.build_destination_folder(tmp_path, "2025.05")
    # errno must survive so is_disconnect_error still recognizes the yank.
    assert ei.value.errno == errno_mod.ENXIO
    assert myphotoscript.is_disconnect_error(ei.value) is True


def test_rerun_provenance_counts_only_copied(temp_directories, monkeypatch):
    src, dest = temp_directories
    raf = write(src / "DSF1.RAF", b"raf-bytes")
    exif = {str(raf): "2023:07:04 10:00:00"}
    m1 = run_import(src, dest, exif, monkeypatch, skip_mov=True)
    m2 = run_import(src, dest, exif, monkeypatch, skip_mov=True)
    assert m1["copied"] == 1 and m1["by_exif"] == 1
    # Second run copies nothing, so provenance counters are all zero.
    assert m2["copied"] == 0
    assert m2["skipped_existing"] == 1
    assert m2["by_exif"] == 0 and m2["by_mtime"] == 0 and m2["unknown_date"] == 0


def test_plan_fullname_xmp_sidecar_attaches_to_media(temp_directories):
    """'DSF1.RAF.xmp' (Lightroom/darktable convention) must follow DSF1.RAF's date."""
    src, _ = temp_directories
    raf = write(src / "DSF1.RAF", b"raf")
    write(src / "DSF1.RAF.xmp", b"<xmp/>")
    exif = {str(raf): "2020:02:09 08:00:00"}
    work, _ = myphotoscript.build_import_plan(
        list(src.iterdir()), skip_mov=False, exif_dates=exif
    )
    by_name = {it["src"].name: it for it in work}
    assert by_name["DSF1.RAF"]["folder"] == "2020.02"
    assert by_name["DSF1.RAF.xmp"]["folder"] == "2020.02"  # inherited, not orphaned


# --------------------------------------------------------------------------
# verify_import (read-only card-vs-archive safety check)
# --------------------------------------------------------------------------


def test_archive_match_key_strips_dup_and_lowercases():
    assert myphotoscript.archive_match_key("DSC1.JPG") == "dsc1.jpg"
    assert myphotoscript.archive_match_key("DSC1__dup1.JPG") == "dsc1.jpg"
    assert myphotoscript.archive_match_key("DSC1__dup12.RAF") == "dsc1.raf"
    # a real "__dup"-looking name without trailing digits is not stripped mid-stem
    assert myphotoscript.archive_match_key("a__dup1b.jpg") == "a__dup1b.jpg"


def test_index_archive_skips_hidden(tmp_path):
    write(tmp_path / "2020.01" / "A.JPG", b"a")
    write(tmp_path / "2020.01" / "._A.JPG", b"junk")
    write(tmp_path / "2020.01" / ".DS_Store", b"junk")
    index, count = myphotoscript.index_archive(tmp_path)
    assert count == 1
    assert "a.jpg" in index


def test_verify_import_all_present_is_safe(temp_directories):
    card, arch = temp_directories
    write(card / "DSC1.JPG", b"photo1")
    write(card / "DSC2.RAF", b"photo2")
    # archive holds identical copies (in date folders, possibly dup-renamed)
    write(arch / "2020.01" / "DSC1.JPG", b"photo1")
    write(arch / "2020.02" / "DSC2__dup1.RAF", b"photo2")
    res = myphotoscript.verify_import(card, arch, verify_checksum=True)
    assert len(res["ok"]) == 2
    assert res["missing"] == [] and res["content_mismatch"] == []
    assert res["safe"] is True


def test_verify_import_flags_missing(temp_directories):
    card, arch = temp_directories
    write(card / "NEW.JPG", b"unimported")
    res = myphotoscript.verify_import(card, arch, verify_checksum=True)
    assert len(res["missing"]) == 1 and res["ok"] == []
    assert res["safe"] is False


def test_verify_import_flags_corruption_checksum_only(temp_directories):
    """Same name + same size + different bytes = caught by checksum, missed by size."""
    card, arch = temp_directories
    write(card / "DSC1.JPG", b"GOODDATA")
    write(arch / "2020.01" / "DSC1.JPG", b"BADDATA!")  # same length, different bytes
    res_sz = myphotoscript.verify_import(card, arch, verify_checksum=False)
    assert res_sz["ok"] == ["%s" % (card / "DSC1.JPG")]  # size-only is fooled
    res_md5 = myphotoscript.verify_import(card, arch, verify_checksum=True)
    assert len(res_md5["content_mismatch"]) == 1 and res_md5["ok"] == []


def test_verify_import_ignores_hidden_card_files(temp_directories):
    card, arch = temp_directories
    write(card / "DSC1.JPG", b"x")
    write(card / "._DSC1.JPG", b"junk")  # AppleDouble - not checked
    write(arch / "2020.01" / "DSC1.JPG", b"x")
    res = myphotoscript.verify_import(card, arch, verify_checksum=True)
    assert len(res["ok"]) == 1 and res["missing"] == []


def test_run_verify_exit_codes(temp_directories):
    card, arch = temp_directories
    write(card / "DSC1.JPG", b"x")
    # not safe yet: card file missing from archive -> exit 1
    assert myphotoscript.run(["verify", str(card), str(arch)]) == 1
    # add identical copy -> safe -> exit 0
    write(arch / "2020.01" / "DSC1.JPG", b"x")
    assert myphotoscript.run(["verify", str(card), str(arch)]) == 0
    # bad usage -> exit 2
    assert myphotoscript.run(["verify"]) == 2
    assert myphotoscript.run(["verify", str(card)]) == 2


if __name__ == "__main__":
    pytest.main(["-v", "test_myphotoscript.py"])
