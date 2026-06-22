#!/usr/bin/env python3

import os
import re
import sys
import errno
import json
import shutil
import subprocess
from pathlib import Path
from collections import defaultdict
import datetime
import hashlib
import concurrent.futures
import threading

import inquirer
from rich.console import Console
from rich.progress import (
    Progress,
    TextColumn,
    BarColumn,
    SpinnerColumn,
    TimeElapsedColumn,
)
from rich.panel import Panel
from rich.table import Table

# Initialize rich console
console = Console()

# Define global constants
# Main photo file extensions (RAW and common formats)
PHOTO_EXTENSIONS = [
    ".raf",  # Fujifilm RAW
    ".cr2",
    ".cr3",  # Canon RAW
    ".nef",  # Nikon RAW
    ".arw",  # Sony RAW
    ".raw",  # Lightroom RAW
    ".dng",  # Digital Negative (Adobe)
    ".rw2",  # Panasonic RAW
    ".orf",  # Olympus RAW
    ".pef",  # Pentax RAW
    ".srw",  # Samsung RAW
    ".jpg",
    ".jpeg",  # JPEG
    ".heic",  # Apple HEIC
    ".png",  # PNG
    ".tif",
    ".tiff",  # TIFF
]

# Video file extensions
VIDEO_EXTENSIONS = [
    ".mov",  # QuickTime
    ".mp4",  # MPEG-4
    ".avi",  # AVI
    ".m4v",  # Apple Video
]

# Sidecar file extensions (metadata, edits, etc.)
SIDECAR_EXTENSIONS = [
    ".xmp",  # Adobe XMP sidecar
    ".photo-edit",  # Photo editing data
    ".fp2",
    ".fp3",  # Other sidecar formats
]

# errno values that mean "the drive went away mid-operation" across platforms.
# macOS yanks raise ENXIO (6); Linux typically raises EIO (5) or ENODEV (19).
DISCONNECT_ERRNOS = {errno.ENXIO, errno.EIO, errno.ENODEV}

# Folder used when no trustworthy capture date can be determined for a file.
UNKNOWN_DATE_FOLDER = "Unknown-Date"
# Suffix used to keep a same-name-but-different-content file instead of overwriting.
CONFLICT_SUFFIX = "__dup"
# Hashing config for integrity verification / duplicate detection.
HASH_ALGORITHM = "md5"
HASH_BUFFER = 1024 * 1024  # 1 MiB

# Per-destination-path locks: serialize the (resolve name -> copy) sequence so two
# workers can never race on the same final path. Created lazily, cleared per import.
_dest_locks = {}
_dest_locks_master = threading.Lock()


def is_disconnect_error(exc):
    """True if exc looks like the storage device was disconnected mid-operation."""
    return isinstance(exc, OSError) and exc.errno in DISCONNECT_ERRNOS


# -----------------------------------------
# 1. EXIF / capture-date functions
# -----------------------------------------


def read_exif_dates(paths, chunk_size=300, timeout=120):
    """
    Batch-read capture-date strings for many files using one exiftool process per
    chunk (instead of spawning exiftool per file). Returns {str(path): date_str|None}.

    Robust by design: a missing exiftool binary, a per-chunk timeout, or a parse
    error simply leaves those paths absent from the result, so callers fall back to
    file mtime rather than crashing or hanging the whole import.
    """
    results = {}
    str_paths = [str(p) for p in paths]
    if not str_paths:
        return results

    date_tags = [
        "-DateTimeOriginal",
        "-CreateDate",
        "-QuickTime:CreateDate",
        "-MediaCreateDate",
    ]

    for i in range(0, len(str_paths), chunk_size):
        chunk = str_paths[i : i + chunk_size]
        # "--" ends option parsing so a filename starting with "-" can't be read
        # as an exiftool option.
        cmd = ["exiftool", "-j", "-n", "-fast2", *date_tags, "--", *chunk]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout
            )
            data = json.loads(proc.stdout) if proc.stdout.strip() else []
        except FileNotFoundError:
            console.print(
                "[bold yellow]WARNING[/] exiftool not found; using file mtime for "
                "all capture dates."
            )
            return results  # empty -> everything falls back to mtime
        except subprocess.TimeoutExpired:
            console.print(
                f"[bold yellow]WARNING[/] exiftool timed out on a chunk of "
                f"{len(chunk)} files; using mtime for those."
            )
            data = []
        except (json.JSONDecodeError, OSError) as e:
            console.print(
                f"[bold yellow]WARNING[/] exiftool read problem ({e}); "
                "using mtime for affected files."
            )
            data = []

        for entry in data:
            source_file = entry.get("SourceFile")
            if source_file is None:
                continue
            date_str = (
                entry.get("DateTimeOriginal")
                or entry.get("CreateDate")
                or entry.get("QuickTime:CreateDate")
                or entry.get("MediaCreateDate")
            )
            results[source_file] = date_str

    return results


def parse_exif_datetime(date_str):
    """
    Parse an EXIF/QuickTime date string into (year, month) strings, or None.
    Accepts both '2025:03:22 10:11:12' and '2025-03-22T10:11:12Z' shapes.
    """
    if not date_str or not isinstance(date_str, str):
        return None
    cleaned = date_str.strip().replace("-", ":").replace("T", " ")
    parts = cleaned.split()
    if not parts:
        return None
    date_part = parts[0].split(":")
    if len(date_part) < 2:
        return None
    return date_part[0], date_part[1]


def valid_year_month(year, month):
    """True only for a plausible calendar year/month (guards against 0000:00, 13, etc.)."""
    try:
        y = int(year)
        m = int(month)
    except (TypeError, ValueError):
        return False
    current_year = datetime.datetime.now().year
    if not (1970 <= y <= current_year + 1):
        return False
    if not (1 <= m <= 12):
        return False
    return True


def date_from_mtime(path):
    """Return (year, month) from the file's mtime if plausible, else None."""
    try:
        ts = Path(path).stat().st_mtime
    except OSError:
        return None
    dt = datetime.datetime.fromtimestamp(ts)
    year, month = dt.strftime("%Y"), dt.strftime("%m")
    if valid_year_month(year, month):
        return year, month
    return None


def resolve_capture_date(path, exif_date_str):
    """
    Decide where a file should be filed by capture date.
    Returns (year, month, source) where source is one of:
      "exif"    - a valid date came from metadata
      "mtime"   - metadata was missing/invalid, used the file's modification time
      "unknown" - no trustworthy date at all (caller routes to Unknown-Date/)
    For "unknown", year and month are None.
    """
    parsed = parse_exif_datetime(exif_date_str)
    if parsed and valid_year_month(*parsed):
        return parsed[0], parsed[1], "exif"

    from_mtime = date_from_mtime(path)
    if from_mtime:
        return from_mtime[0], from_mtime[1], "mtime"

    return None, None, "unknown"


def get_exif_date(path):
    """
    Convenience single-file capture-date lookup.
    Returns (year, month, source) - see resolve_capture_date.
    """
    path = Path(path)
    dates = read_exif_dates([path])
    return resolve_capture_date(path, dates.get(str(path)))


def destination_folder_name(year, month, source):
    """Map a resolved capture date to the folder name to file the item under."""
    if source == "unknown" or year is None or month is None:
        return UNKNOWN_DATE_FOLDER
    return f"{year}.{month}"


# -----------------------------------------
# 2. Integrity helpers (hashing / comparison / atomic copy)
# -----------------------------------------


def calculate_file_checksum(file_path, algorithm=HASH_ALGORITHM, buffer_size=HASH_BUFFER):
    """Calculate a file's checksum. Returns hex digest, or None on read error."""
    if algorithm == "md5":
        hash_obj = hashlib.md5()
    elif algorithm == "sha256":
        hash_obj = hashlib.sha256()
    else:
        raise ValueError(f"Unsupported hash algorithm: {algorithm}")

    try:
        with open(file_path, "rb") as f:
            while True:
                data = f.read(buffer_size)
                if not data:
                    break
                hash_obj.update(data)
        return hash_obj.hexdigest()
    except OSError as e:
        console.print(
            f"[bold red]ERROR[/] Failed to calculate checksum for {file_path}: {str(e)}"
        )
        return None


def files_are_identical(src_path, dest_path):
    """
    True only if dest exists and is byte-for-byte identical to src.
    Fail-closed: a size mismatch returns False fast; if sizes match we compare
    real checksums (never mtime), and any read failure returns False so we never
    treat an unverifiable file as 'already imported'.
    """
    src_path = Path(src_path)
    dest_path = Path(dest_path)
    if not dest_path.exists():
        return False

    try:
        if src_path.stat().st_size != dest_path.stat().st_size:
            return False
    except OSError:
        return False

    src_hash = calculate_file_checksum(src_path)
    dest_hash = calculate_file_checksum(dest_path)
    if src_hash is None or dest_hash is None:
        return False
    return src_hash == dest_hash


def copy_with_verification(src_file, dest_file, verify=True):
    """
    Copy src_file -> dest_file atomically and verified.

    Writes to a temporary '.part' file in the destination directory, fsyncs it,
    checks size (always) and checksum (when verify=True), then os.replace()s it
    into place - which is atomic on the same filesystem. On ANY failure or
    interruption the temp file is removed, so a partial/corrupt file is never left
    at the real destination path (where a later rsync could propagate it).

    Raises OSError on copy failure or ValueError on a verification mismatch.
    """
    src_file = Path(src_file)
    dest_file = Path(dest_file)
    tmp = dest_file.with_name(
        f"{dest_file.name}.part.{os.getpid()}.{threading.get_ident()}"
    )

    try:
        # Stream the copy once, hashing the SOURCE as we read it, so verification
        # doesn't have to read the source a second time (only the destination).
        src_hash_obj = hashlib.new(HASH_ALGORITHM) if verify else None
        with open(src_file, "rb") as fsrc, open(tmp, "wb") as fdst:
            while True:
                chunk = fsrc.read(HASH_BUFFER)
                if not chunk:
                    break
                if src_hash_obj is not None:
                    src_hash_obj.update(chunk)
                fdst.write(chunk)
            fdst.flush()
            os.fsync(fdst.fileno())

        # Preserve metadata (mtime/permissions) like shutil.copy2 did - but
        # best-effort: some destinations (exFAT/SMB) reject chmod/utime, and a
        # byte-verified copy must not be thrown away just because metadata
        # couldn't be applied.
        try:
            shutil.copystat(str(src_file), str(tmp))
        except OSError:
            pass

        # Size check is cheap and always on.
        if tmp.stat().st_size != src_file.stat().st_size:
            raise ValueError(f"size mismatch after copy: {dest_file.name}")

        if verify:
            # Re-read the destination from disk and compare to the source hash
            # computed during the copy above.
            tmp_hash = calculate_file_checksum(tmp)
            if tmp_hash is None or tmp_hash != src_hash_obj.hexdigest():
                raise ValueError(f"checksum mismatch after copy: {dest_file.name}")

        os.replace(str(tmp), str(dest_file))  # atomic on same filesystem
        return True
    except BaseException:
        # Clean up the partial temp file on error OR interrupt (Ctrl-C).
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


# -----------------------------------------
# 3. File placement (conflict-safe, single-copy)
# -----------------------------------------


def build_destination_folder(root_folder, folder_name):
    """
    Create and return a path like /root_folder/2025.03 (or /root_folder/Unknown-Date).
    Returns a Path or raises OSError if the folder cannot be created.
    """
    dest_path = Path(root_folder) / folder_name
    try:
        dest_path.mkdir(parents=True, exist_ok=True)
        return dest_path
    except OSError as e:
        # Preserve the original errno so is_disconnect_error() still recognizes a
        # mid-mkdir device yank downstream.
        if is_disconnect_error(e):
            raise OSError(
                e.errno,
                f"Destination drive disconnected while creating folder {folder_name}",
            ) from e
        raise OSError(e.errno, f"Failed to create folder {dest_path}: {str(e)}") from e


def _dest_lock(path_key):
    """Return the lock guarding a specific final destination path (created lazily)."""
    with _dest_locks_master:
        lock = _dest_locks.get(path_key)
        if lock is None:
            lock = threading.Lock()
            _dest_locks[path_key] = lock
        return lock


def resolve_destination(dest_folder, filename, src_file):
    """
    Decide the final path for src_file inside dest_folder WITHOUT ever overwriting
    different content. Returns (final_path, action):
      ("...", "skip") - an identical file already exists (nothing to do)
      ("...", "copy") - copy here (either the plain name, or a __dupN name when the
                        plain name is taken by genuinely different content)
    Reflects the filesystem at call time; copy_one re-validates the chosen path
    under that path's own lock before writing, so a concurrent claim is caught.
    """
    base = Path(dest_folder) / filename
    if not base.exists():
        return base, "copy"
    if files_are_identical(src_file, base):
        return base, "skip"

    # Name is taken by different content -> find a free __dupN slot (or an
    # existing __dupN that already matches us, e.g. a previous import of this dup).
    stem, suffix = base.stem, base.suffix
    n = 1
    while True:
        candidate = Path(dest_folder) / f"{stem}{CONFLICT_SUFFIX}{n}{suffix}"
        if not candidate.exists():
            return candidate, "copy"
        if files_are_identical(src_file, candidate):
            return candidate, "skip"
        n += 1


def copy_one(src_file, dest_folder, verify=True):
    """
    Copy a single file into dest_folder exactly once: conflict-safe, atomic, verified.
    Returns (status, final_path) where status is "copied" or "skipped".
    Raises on copy/verification failure (caller records it as failed).

    Concurrency: the lock is keyed on the *resolved* destination path (which may be
    a __dupN slot), not the source's base name, and the path is re-checked while
    holding that lock. So two workers whose names land on the same final path -
    including the case where one file's plain name equals another's __dup slot -
    are serialized and can never overwrite each other. If the slot is taken by
    different content between resolving and locking, we re-resolve to the next one.
    """
    src_file = Path(src_file)
    dest_folder = Path(dest_folder)
    while True:
        final_path, action = resolve_destination(dest_folder, src_file.name, src_file)
        if action == "skip":
            return "skipped", final_path
        with _dest_lock(str(final_path)):
            # Re-validate under this exact path's lock (guards the gap between
            # resolve_destination above and acquiring the lock).
            if final_path.exists():
                if files_are_identical(src_file, final_path):
                    return "skipped", final_path
                continue  # slot was just taken by different content -> next slot
            copy_with_verification(src_file, final_path, verify=verify)
            return "copied", final_path


# -----------------------------------------
# 4. Import planning (each physical file -> exactly one work item)
# -----------------------------------------


# Separators that introduce an "edited version" suffix on a base stem, e.g.
# DSF7942-1, DSF7942_edit, "DSF7942 edited", DSF7942(1).
EDIT_SEPARATORS = ("-", "_", " ", "(")


def _group_key(stem_lower, media_stem_set):
    """
    Map a stem to the base stem of its "shot", so edited versions group with their
    original. The base is the SHORTEST present media stem P such that stem == P or
    stem starts with P followed by an edit separator. Pure string ops (no glob, so
    metacharacters in names are safe) and O(len(stem)) with a set lookup (no O(n^2)).

    Examples (media_stem_set = {"dsf7942"}):
      "dsf7942"        -> "dsf7942"   (the original itself)
      "dsf7942-hdr"    -> "dsf7942"   (edited version)
      "dsf7942(1)"     -> "dsf7942"
      "dsf7943"        -> "dsf7943"   (unrelated; no separator boundary)
      "dsf79420"       -> "dsf79420"  ('0' is not a separator -> not grouped)
    """
    for i, ch in enumerate(stem_lower):
        if ch in EDIT_SEPARATORS:
            prefix = stem_lower[:i]
            if prefix and prefix in media_stem_set:
                return prefix  # left-to-right scan yields the shortest present base
    return stem_lower


def _pick_best_date(members):
    """
    From a group's primary media files [(path, kind, (y, m, source)), ...], pick the
    capture date the whole group (original + edits + sidecars) should be filed under.
    Prefer a photo over a video, and a real EXIF date over an mtime guess.
    """
    if not members:
        return None

    def rank(item):
        _, kind, (_, _, source) = item
        kind_rank = 0 if kind == "photo" else 1
        source_rank = {"exif": 0, "mtime": 1, "unknown": 2}.get(source, 3)
        return (kind_rank, source_rank)

    return min(members, key=rank)[2]


def _sidecar_stem_candidates(sidecar_path, media_exts):
    """
    Stems a sidecar might attach to. Handles both 'DSF1.xmp' (stem 'DSF1') and the
    very common '<fullname>.xmp' convention 'DSF1.RAF.xmp' (stem 'DSF1.RAF'), where
    we also try the inner stem 'DSF1' so the sidecar co-files with its RAW.
    """
    stems = [sidecar_path.stem.lower()]
    inner = Path(sidecar_path.stem)
    if inner.suffix.lower() in media_exts:
        stems.append(inner.stem.lower())
    return stems


def build_import_plan(all_files, skip_mov, exif_dates):
    """
    Pure planning step (no IO writes): turn a flat file list into a deduped work
    list where EACH physical file appears at most once.

    Returns (work_items, other_items):
      work_items: list of {"src": Path, "folder": str, "label": str, "source": str}
      other_items: list of (Path, reason) for files we won't import

    Files are grouped into "shots" by base stem (see _group_key): the original
    (e.g. DSF7942.RAF/.JPG), its edited versions (DSF7942-1.JPG, DSF7942-HDR.heic,
    "DSF7942 edited.jpg", DSF7942(1).png) and its sidecars (.xmp, ...) ALL go into
    the SAME date folder - the one derived from the original's capture date. Each
    file is a single work item (no companion is copied twice), so an edit is never
    duplicated across folders and two work items never target the same source file.
    """
    photo_ext = {e.lower() for e in PHOTO_EXTENSIONS}
    video_ext = {e.lower() for e in VIDEO_EXTENSIONS}
    sidecar_ext = {e.lower() for e in SIDECAR_EXTENSIONS}
    media_exts = photo_ext | video_ext

    media_files = []  # (path, kind)
    sidecar_files = []
    other_items = []

    for f in all_files:
        if not f.is_file():
            continue
        # Skip macOS AppleDouble (._FOO -> here ".__FOO" for Fuji's "_FOO" originals),
        # .DS_Store, and any other hidden/system dotfile. A real photo never starts
        # with "." - without this, "._FOO.JPG" is mistaken for a JPEG, filed by mtime,
        # and (on re-import) churns conflict-rename noise.
        if f.name.startswith("."):
            other_items.append((f, "hidden/system file"))
            continue
        ext = f.suffix.lower()
        if ext in photo_ext:
            media_files.append((f, "photo"))
        elif ext in video_ext:
            if skip_mov:
                other_items.append((f, "video file (skip videos enabled)"))
            else:
                media_files.append((f, "video"))
        elif ext in sidecar_ext:
            sidecar_files.append(f)
        else:
            other_items.append((f, "unsupported file type"))

    # Per-directory set of media stems, used to detect edit-version base stems.
    dir_media_stems = defaultdict(set)
    for f, _ in media_files:
        dir_media_stems[str(f.parent)].add(f.stem.lower())

    # Assign each media file to its shot group, and collect the group's "primary"
    # files (those whose stem IS the base) to derive the shot date from.
    media_group = {}  # str(path) -> (dir, base_stem)
    group_primaries = defaultdict(list)  # (dir, base_stem) -> [(path, kind, date)]
    for f, kind in media_files:
        parent = str(f.parent)
        base = _group_key(f.stem.lower(), dir_media_stems[parent])
        group = (parent, base)
        media_group[str(f)] = group
        if f.stem.lower() == base:  # this file is (one of) the original(s)
            own_date = resolve_capture_date(f, exif_dates.get(str(f)))
            group_primaries[group].append((f, kind, own_date))

    # One date per shot, from its original.
    group_date = {g: _pick_best_date(members) for g, members in group_primaries.items()}

    work_items = []
    for f, kind in media_files:
        year, month, source = group_date[media_group[str(f)]]
        work_items.append(
            {
                "src": f,
                "folder": destination_folder_name(year, month, source),
                "label": kind,
                "source": source,
            }
        )

    for sc in sidecar_files:
        parent = str(sc.parent)
        group = None
        for key_stem in _sidecar_stem_candidates(sc, media_exts):
            candidate = (parent, _group_key(key_stem, dir_media_stems[parent]))
            if candidate in group_date:
                group = candidate
                break
        if group is None:
            # Orphan sidecar (no media in its shot here): file by its own mtime.
            year, month, source = resolve_capture_date(sc, None)
        else:
            year, month, source = group_date[group]
        work_items.append(
            {
                "src": sc,
                "folder": destination_folder_name(year, month, source),
                "label": "sidecar",
                "source": source,
            }
        )

    return work_items, other_items


# -----------------------------------------
# 5. "Import from SD" Workflow
# -----------------------------------------


def import_from_sd(
    sd_folder, ssd_root, skip_mov=False, verbose=False, max_workers=4, verify=True
):
    """
    Organize files by YYYY.MM in ssd_root from sd_folder (recursively).
    Copies (never moves) the SD card; each file is copied exactly once, atomically,
    verified by checksum, and never overwrites differing content. Optionally skips
    videos. Uses parallel workers for the copy phase.
    """
    sd_folder = Path(sd_folder)
    ssd_root = Path(ssd_root)

    # Validate source and destination.
    if not sd_folder.is_dir():
        console.print(
            f"\n[bold red]ERROR[/] SD folder '{sd_folder}' does not exist or is not accessible.\n"
        )
        return

    if not ssd_root.exists():
        try:
            ssd_root.mkdir(parents=True, exist_ok=True)
            console.print(f"\n[blue]INFO[/] Created destination folder: {ssd_root}")
        except OSError as e:
            console.print(
                f"\n[bold red]ERROR[/] Cannot create destination folder '{ssd_root}': {str(e)}\n"
            )
            return

    if not ssd_root.is_dir():
        console.print(
            f"\n[bold red]ERROR[/] Destination '{ssd_root}' exists but is not a directory.\n"
        )
        return

    # Reset per-destination locks for this run.
    with _dest_locks_master:
        _dest_locks.clear()

    # Scan the card.
    try:
        console.print("\n")
        console.print(
            Panel(
                "[blue]Scanning SD card for files...[/]", expand=False, padding=(1, 2)
            )
        )
        all_files = [p for p in sd_folder.rglob("*") if p.is_file()]
        console.print(f"[green]Found {len(all_files)} files[/]")
        console.print("\n")
    except OSError as e:
        console.print(f"\n[bold red]ERROR[/] Failed to scan SD card: {str(e)}")
        if is_disconnect_error(e):
            console.print("[bold red]ERROR[/] The SD card appears to be disconnected.")
        return

    # Read capture dates in one batched exiftool pass, then plan the work.
    media_paths = [
        f
        for f in all_files
        if not f.name.startswith(".")
        and f.suffix.lower() in {e.lower() for e in PHOTO_EXTENSIONS + VIDEO_EXTENSIONS}
    ]
    console.print(
        Panel(
            f"[blue]Reading capture dates for [bold]{len(media_paths)}[/] media files...[/]",
            expand=False,
            padding=(1, 2),
        )
    )
    exif_dates = read_exif_dates(media_paths)
    work_items, other_items = build_import_plan(all_files, skip_mov, exif_dates)

    total_files = len(work_items)

    # Thread-safe metrics.
    lock = threading.Lock()
    metrics = {
        "processed": 0,
        "copied": 0,
        "skipped_existing": 0,
        "failed": 0,
        "renamed": 0,
        "sidecars_copied": 0,
        "by_exif": 0,
        "by_mtime": 0,
        "unknown_date": 0,
    }
    skipped_existing_list = []
    failed_files_list = []
    renamed_list = []
    unknown_date_list = []
    mtime_list = []

    console.print(
        Panel(
            f"[blue]Starting parallel import of [bold]{total_files}[/] files "
            f"from [bold]{sd_folder}[/][/]",
            expand=False,
            padding=(1, 2),
        )
    )
    console.print("\n")

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TextColumn("[cyan]{task.completed}/{task.total}[/]"),
        TimeElapsedColumn(),
        console=console,
    ) as progress:

        task_id = progress.add_task("[green]Importing files...", total=total_files)

        def process_item(item):
            src = item["src"]
            try:
                dest_folder = build_destination_folder(ssd_root, item["folder"])
                if verbose:
                    console.print(f"[blue]Processing[/] {src.name} -> {dest_folder}")

                status, final_path = copy_one(src, dest_folder, verify=verify)

                with lock:
                    metrics["processed"] += 1
                    if status == "skipped":
                        metrics["skipped_existing"] += 1
                        skipped_existing_list.append(str(src))
                    else:  # copied
                        metrics["copied"] += 1
                        if item["label"] == "sidecar":
                            metrics["sidecars_copied"] += 1
                        if final_path.name != src.name:
                            metrics["renamed"] += 1
                            renamed_list.append((str(src), str(final_path)))
                        # Date-provenance reflects only what was actually filed now,
                        # so a re-import that skips everything reports zeros here.
                        if item["source"] == "exif":
                            metrics["by_exif"] += 1
                        elif item["source"] == "mtime":
                            metrics["by_mtime"] += 1
                            mtime_list.append((str(src), str(final_path)))
                        else:
                            metrics["unknown_date"] += 1
                            unknown_date_list.append(str(src))
                        if verbose:
                            console.print(
                                f"  [green]Copied[/] {src.name} -> {final_path.name}"
                            )
            except Exception as e:
                with lock:
                    metrics["processed"] += 1
                    metrics["failed"] += 1
                    failed_files_list.append((str(src), str(e)))
                if is_disconnect_error(e):
                    console.print(
                        f"[bold red]ERROR[/] Device disconnected while copying {src.name}"
                    )
                else:
                    console.print(
                        f"[bold red]ERROR[/] Failed to copy {src.name}: {str(e)}"
                    )
            finally:
                # Exactly one advance per work item, on every outcome.
                progress.update(task_id, advance=1)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(process_item, it) for it in work_items]
            concurrent.futures.wait(futures)
            for future in futures:
                if future.exception() is not None:
                    console.print(
                        f"[bold red]ERROR[/] Task failed: {future.exception()}"
                    )

    _print_import_summary(
        ssd_root,
        metrics,
        other_items,
        skipped_existing_list,
        failed_files_list,
        renamed_list,
        unknown_date_list,
        mtime_list,
    )
    return metrics


def _print_import_summary(
    ssd_root,
    metrics,
    other_items,
    skipped_existing_list,
    failed_files_list,
    renamed_list,
    unknown_date_list,
    mtime_list,
):
    """Render the post-import report (summary + detail tables)."""
    table = Table(title="Import Summary")
    table.add_column("Metric", style="cyan")
    table.add_column("Count", style="green")

    table.add_row("Files processed", str(metrics["processed"]))
    table.add_row("Files copied", str(metrics["copied"]))
    table.add_row("  of which sidecars", str(metrics["sidecars_copied"]))
    table.add_row(
        "  conflict-renamed (__dup)", str(metrics["renamed"])
    )
    table.add_row("Skipped (already present)", str(metrics["skipped_existing"]))
    table.add_row("Failed", str(metrics["failed"]))
    table.add_row("Other files ignored", str(len(other_items)))
    table.add_row("Filed by EXIF date", str(metrics["by_exif"]))
    table.add_row("Filed by mtime (no EXIF)", str(metrics["by_mtime"]))
    table.add_row(f"Filed under {UNKNOWN_DATE_FOLDER}", str(metrics["unknown_date"]))
    table.add_row("Destination root", str(ssd_root))

    console.print(Panel.fit(table, title="[bold green]IMPORT COMPLETE[/]"))

    max_display = 50

    def _detail_table(title, columns, rows, style="yellow"):
        if not rows:
            return
        t = Table(title=f"{title} ({len(rows)})")
        for col in columns:
            t.add_column(col, style=style)
        for row in rows[:max_display]:
            t.add_row(*row)
        if len(rows) > max_display:
            t.add_row(*(["..."] + [""] * (len(columns) - 1)))
        console.print(t)

    # Conflicts renamed: important - same name, different content was preserved.
    _detail_table(
        "Conflicts kept as __dup (different content, same name)",
        ["Source", "Saved as"],
        renamed_list,
        style="magenta",
    )
    # Files we could not date from EXIF and routed to Unknown-Date/ - user should review.
    _detail_table(
        f"Routed to {UNKNOWN_DATE_FOLDER} (no usable date)",
        ["File"],
        [[p] for p in unknown_date_list],
    )
    _detail_table(
        "Filed by mtime (EXIF date missing/invalid)",
        ["Source", "Saved as"],
        mtime_list,
    )
    _detail_table(
        "Failed files",
        ["File", "Error"],
        failed_files_list,
        style="red",
    )


# -----------------------------------------
# 6. "Rsync" Workflow
# -----------------------------------------


def _video_exclude_patterns():
    """
    rsync --exclude patterns that match every video extension case-insensitively.
    rsync filters are case-sensitive, so '.mov' becomes '*.[Mm][Oo][Vv]' to catch
    both the lowercase and the (camera-typical) uppercase forms.
    """
    patterns = []
    for ext in VIDEO_EXTENSIONS:
        chars = ext.lstrip(".")
        cls = "".join(
            f"[{c.lower()}{c.upper()}]" if c.isalpha() else c for c in chars
        )
        patterns.append(f"--exclude=*.{cls}")
    return patterns


def _parse_rsync_dry_run(stdout):
    """From an itemized dry-run, return (deletions, changes) line lists."""
    deletions = []
    changes = []
    for line in stdout.splitlines():
        if line.startswith("*deleting"):
            deletions.append(line)
        elif line and not line.startswith(("sending", "sent ", "total ", "cannot")):
            changes.append(line)
    return deletions, changes


def rsync_folders(
    source,
    destination,
    exclude_mov=False,
    do_delete=False,
    use_checksum=False,
    assume_yes=False,
):
    """
    Run rsync with guardrails. Validates that source/destination exist (and that
    source is non-empty before a --delete), previews any deletions via --dry-run
    and requires confirmation before destructive runs, excludes ALL video formats
    (case-insensitively) when asked, and can use --checksum for content-based sync.
    """
    source = Path(source)
    destination = Path(destination)

    if not source.is_dir():
        console.print(
            f"\n[bold red]ERROR[/] Source '{source}' does not exist or is not a directory. Aborting.\n"
        )
        return

    try:
        source_empty = not any(source.iterdir())
    except OSError as e:
        console.print(f"\n[bold red]ERROR[/] Cannot read source '{source}': {str(e)}\n")
        return

    if not destination.exists():
        try:
            destination.mkdir(parents=True, exist_ok=True)
            console.print(f"[blue]INFO[/] Created destination folder: {destination}")
        except OSError as e:
            console.print(
                f"\n[bold red]ERROR[/] Cannot create destination '{destination}': {str(e)}\n"
            )
            return
    if not destination.is_dir():
        console.print(
            f"\n[bold red]ERROR[/] Destination '{destination}' is not a directory. Aborting.\n"
        )
        return

    # The dangerous combination: --delete with an empty/unmounted source would
    # mirror "nothing" and wipe the destination. Refuse outright.
    if do_delete and source_empty:
        console.print(
            "\n[bold red]ABORT[/] Source is empty while [bold]--delete[/] is requested. "
            "This would DELETE the entire destination. Refusing.\n"
            "[yellow]Is the source drive actually mounted?[/]\n"
        )
        return

    base_cmd = ["rsync", "-ah"]
    if use_checksum:
        base_cmd.append("--checksum")
    if exclude_mov:
        base_cmd.extend(_video_exclude_patterns())
    if do_delete:
        base_cmd.append("--delete")

    src_arg = f"{source}/"
    dst_arg = f"{destination}/"

    # Always preview a destructive sync before running it for real.
    if do_delete:
        dry_cmd = base_cmd + ["--dry-run", "-i", "--", src_arg, dst_arg]
        console.print(
            Panel(f"[blue]Dry-run preview:[/] {' '.join(dry_cmd)}", expand=False)
        )
        try:
            dry = subprocess.run(dry_cmd, capture_output=True, text=True, check=True)
        except subprocess.CalledProcessError as e:
            console.print(
                f"[bold red]ERROR[/] rsync dry-run failed with code {e.returncode}."
            )
            if e.stderr:
                console.print(f"[red]{e.stderr}[/]")
            return

        deletions, changes = _parse_rsync_dry_run(dry.stdout)
        console.print(
            f"[yellow]Dry-run:[/] {len(changes)} file(s) would change, "
            f"[bold red]{len(deletions)} would be DELETED[/] from the destination."
        )
        for line in deletions[:50]:
            console.print(f"  [red]{line}[/]")
        if len(deletions) > 50:
            console.print(f"  [red]... and {len(deletions) - 50} more deletions[/]")

        if not assume_yes:
            confirm = inquirer.prompt(
                [
                    inquirer.Confirm(
                        "go",
                        message=f"Proceed and DELETE {len(deletions)} file(s) from the destination?",
                        default=False,
                    )
                ]
            )
            if not confirm or not confirm.get("go"):
                console.print("[blue]INFO[/] Sync cancelled by user.")
                return

    real_cmd = base_cmd + ["--info=progress2", "--", src_arg, dst_arg]
    console.print(Panel(f"[blue]Running:[/] {' '.join(real_cmd)}", expand=False))
    try:
        # No capture_output: let rsync stream its live progress to the terminal.
        subprocess.run(real_cmd, check=True)
        console.print("[bold green]Rsync completed successfully![/]")
    except subprocess.CalledProcessError as e:
        console.print(f"[bold red]ERROR[/] rsync failed with code {e.returncode}.")


# -----------------------------------------
# 7. "Verify" Workflow (card vs archive, read-only)
# -----------------------------------------


def archive_match_key(filename):
    """
    Normalized key for matching a card file to its archive copy: lowercased
    basename with a trailing __dupN stripped, so a card's 'X.JPG' matches both
    'X.JPG' and a conflict-renamed 'X__dup1.JPG' in the archive.
    """
    p = Path(filename)
    stem = re.sub(rf"{re.escape(CONFLICT_SUFFIX)}\d+$", "", p.stem)
    return (stem + p.suffix).lower()


def index_archive(ssd_root):
    """Index every real (non-hidden) archive file: archive_match_key -> [(Path, size)]."""
    index = defaultdict(list)
    count = 0
    for root, _, files in os.walk(ssd_root):
        for fn in files:
            if fn.startswith("."):
                continue
            p = Path(root) / fn
            try:
                size = p.stat().st_size
            except OSError:
                continue
            index[archive_match_key(fn)].append((p, size))
            count += 1
    return index, count


def verify_import(card_folder, ssd_root, verify_checksum=True, max_consecutive_errors=10):
    """
    Read-only safety check before wiping a card: confirm every real file on
    card_folder has a byte-identical copy (or same-size, if verify_checksum=False)
    somewhere under ssd_root. Nothing is written or deleted.

    Each card file is classified ok / missing / size_mismatch / content_mismatch /
    unreadable. Aborts early if the card throws many consecutive read errors (i.e.
    it was unplugged). Returns the results dict and prints a SAFE-TO-WIPE verdict.
    """
    card_folder = Path(card_folder)
    ssd_root = Path(ssd_root)

    if not card_folder.is_dir():
        console.print(f"\n[bold red]ERROR[/] Card folder '{card_folder}' not found.\n")
        return None
    if not ssd_root.is_dir():
        console.print(f"\n[bold red]ERROR[/] Archive root '{ssd_root}' not found.\n")
        return None

    with console.status("[blue]Indexing archive...", spinner="dots"):
        index, indexed = index_archive(ssd_root)
    console.print(f"[green]Indexed {indexed} archive files[/]")

    card_files = [
        p for p in card_folder.rglob("*") if p.is_file() and not p.name.startswith(".")
    ]
    total = len(card_files)
    console.print(
        f"[blue]Verifying {total} card files "
        f"({'checksum' if verify_checksum else 'size only'})...[/]\n"
    )

    results = {
        "ok": [],
        "missing": [],
        "size_mismatch": [],
        "content_mismatch": [],
        "unreadable": [],
    }
    consecutive = 0
    aborted = False

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TextColumn("[cyan]{task.completed}/{task.total}[/]"),
        TimeElapsedColumn(),
        console=console,
    ) as progress:
        task = progress.add_task("[green]Verifying...", total=total)
        for cf in card_files:
            try:
                cands = index.get(archive_match_key(cf.name), [])
                if not cands:
                    results["missing"].append(str(cf))
                else:
                    csize = cf.stat().st_size
                    same_size = [p for p, sz in cands if sz == csize]
                    if not same_size:
                        results["size_mismatch"].append((str(cf), csize))
                    elif verify_checksum:
                        cmd5 = calculate_file_checksum(cf)
                        if cmd5 is None:
                            raise OSError("could not read card file")
                        if any(calculate_file_checksum(p) == cmd5 for p in same_size):
                            results["ok"].append(str(cf))
                        else:
                            results["content_mismatch"].append(
                                (str(cf), [str(p) for p in same_size])
                            )
                    else:
                        results["ok"].append(str(cf))
                consecutive = 0
            except OSError as e:
                results["unreadable"].append((str(cf), str(e)))
                consecutive += 1
                if consecutive >= max_consecutive_errors:
                    console.print(
                        f"\n[bold red]ABORTED[/] {consecutive} consecutive read errors "
                        "— the card looks disconnected. Re-mount it and verify again."
                    )
                    aborted = True
                    break
            finally:
                progress.update(task, advance=1)

    problems = bool(
        results["missing"]
        or results["size_mismatch"]
        or results["content_mismatch"]
        or results["unreadable"]
    )
    results["aborted"] = aborted
    results["safe"] = not problems and not aborted

    _print_verify_summary(card_folder, ssd_root, total, results, verify_checksum)
    return results


def _print_verify_summary(card_folder, ssd_root, total, results, verify_checksum):
    """Render the verification report and the SAFE-TO-WIPE verdict."""
    table = Table(title="Verification Summary")
    table.add_column("Metric", style="cyan")
    table.add_column("Count", style="green")
    table.add_row("Card files checked", str(total))
    table.add_row("OK (identical copy in archive)", str(len(results["ok"])))
    table.add_row("MISSING (not in archive)", str(len(results["missing"])))
    table.add_row("SIZE MISMATCH", str(len(results["size_mismatch"])))
    table.add_row(
        "CONTENT MISMATCH (corrupt/different)", str(len(results["content_mismatch"]))
    )
    table.add_row("UNREADABLE (card read error)", str(len(results["unreadable"])))
    console.print(Panel.fit(table, title="[bold]VERIFY COMPLETE[/]"))

    max_display = 50

    def show(title, rows, fmt, style="yellow"):
        if not rows:
            return
        t = Table(title=f"{title} ({len(rows)})")
        t.add_column("File", style=style)
        for r in rows[:max_display]:
            t.add_row(fmt(r))
        if len(rows) > max_display:
            t.add_row(f"... and {len(rows) - max_display} more")
        console.print(t)

    show("MISSING from archive", results["missing"], lambda r: r, "red")
    show("SIZE MISMATCH", results["size_mismatch"], lambda r: f"{r[0]} ({r[1]} B)")
    show("CONTENT MISMATCH (likely corrupt)", results["content_mismatch"], lambda r: r[0], "red")
    show("UNREADABLE", results["unreadable"], lambda r: f"{r[0]}: {r[1]}", "red")

    if results["safe"]:
        console.print(
            Panel.fit(
                f"[bold green]SAFE TO WIPE[/] — every file on {card_folder} has an "
                f"identical copy under {ssd_root}.",
                border_style="green",
            )
        )
    else:
        console.print(
            Panel.fit(
                "[bold red]NOT SAFE TO WIPE[/] — resolve the items above first.",
                border_style="red",
            )
        )
    if not verify_checksum:
        console.print(
            "[yellow]Note: size-only check — run with checksum to catch silent corruption.[/]"
        )


# -----------------------------------------
# 8. Main Interactive CLI with python-inquirer
# -----------------------------------------


def main_menu():
    """Show the main menu (Import from SD, Sync, Quit)."""
    console.print("\n")
    console.print(
        Panel.fit(
            "[cyan bold]Photo Management Tool[/]", subtitle="v1.0", padding=(1, 2)
        )
    )
    console.print("\n")

    questions = [
        inquirer.List(
            "main_choice",
            message="What do you want to do?",
            choices=[
                "Import from SD card",
                "Sync drives (rsync)",
                "Verify card against archive",
                "Quit",
            ],
        )
    ]
    answers = inquirer.prompt(questions)
    return answers["main_choice"] if answers else "Quit"


def import_menu():
    """Ask user for SD card folder, SSD root, and whether to skip videos."""
    console.print("\n")
    questions = [
        inquirer.Text(
            "sd_folder",
            message="Path to SD card/folder?",
            default="/Volumes/SDCARD/DCIM",
        ),
        inquirer.Text(
            "ssd_root", message="Path to HDD 'imgs' root?", default="/Volumes/hd/imgs"
        ),
        inquirer.Confirm("skip_mov", message="Skip video files?", default=True),
        inquirer.Confirm("verbose", message="Show detailed output?", default=False),
        inquirer.Text(
            "max_workers", message="How many parallel workers to use?", default="8"
        ),
    ]
    return inquirer.prompt(questions)


def rsync_menu():
    """Ask user for source, destination, exclude videos, --checksum, and --delete."""
    console.print("\n")
    questions = [
        inquirer.Text("source", message="Source folder?", default="/Volumes/ssd/imgs"),
        inquirer.Text(
            "destination", message="Destination folder?", default="/Volumes/hdd/imgs"
        ),
        inquirer.Confirm(
            "exclude_mov", message="Exclude ALL video files from syncing?", default=False
        ),
        inquirer.Confirm(
            "use_checksum",
            message="Verify by checksum (slower, repairs corrupted same-size files)?",
            default=False,
        ),
        inquirer.Confirm(
            "do_delete",
            message="Use --delete (remove dest files not in source)? You'll get a dry-run preview first.",
            default=False,
        ),
    ]
    return inquirer.prompt(questions)


def verify_menu():
    """Ask user for the card folder, archive root, and checksum vs size-only."""
    console.print("\n")
    questions = [
        inquirer.Text(
            "card_folder",
            message="Path to card/folder to verify?",
            default="/Volumes/SDCARD/DCIM",
        ),
        inquirer.Text(
            "ssd_root", message="Path to archive root?", default="/Volumes/ssd/imgs"
        ),
        inquirer.Confirm(
            "verify_checksum",
            message="Full checksum verification (slower, catches silent corruption)?",
            default=True,
        ),
    ]
    return inquirer.prompt(questions)


def main():
    console.print("\n")
    console.print(
        Panel.fit(
            "[bold cyan]Photography Management Tool[/]",
            subtitle="Organize and sync your photos with ease",
            padding=(1, 3),
            width=80,
        )
    )

    while True:
        try:
            choice = main_menu()

            if choice == "Import from SD card":
                ans = import_menu()
                if not ans:
                    continue
                try:
                    workers = int(ans["max_workers"])
                    if workers < 1:
                        raise ValueError
                except (ValueError, TypeError):
                    console.print(
                        "[yellow]Invalid worker count; defaulting to 8.[/]"
                    )
                    workers = 8
                try:
                    import_from_sd(
                        sd_folder=ans["sd_folder"],
                        ssd_root=ans["ssd_root"],
                        skip_mov=ans["skip_mov"],
                        verbose=ans["verbose"],
                        max_workers=workers,
                    )
                except Exception as e:
                    console.print(
                        f"\n[bold red]ERROR[/] Import process failed: {str(e)}"
                    )
                    console.print(
                        "[yellow]Please check if all drives are properly connected and try again.[/]"
                    )

            elif choice == "Sync drives (rsync)":
                ans = rsync_menu()
                if not ans:
                    continue
                try:
                    rsync_folders(
                        source=ans["source"],
                        destination=ans["destination"],
                        exclude_mov=ans["exclude_mov"],
                        do_delete=ans["do_delete"],
                        use_checksum=ans["use_checksum"],
                    )
                except Exception as e:
                    console.print(f"\n[bold red]ERROR[/] Sync process failed: {str(e)}")
                    console.print(
                        "[yellow]Please check if all drives are properly connected and try again.[/]"
                    )

            elif choice == "Verify card against archive":
                ans = verify_menu()
                if not ans:
                    continue
                try:
                    verify_import(
                        card_folder=ans["card_folder"],
                        ssd_root=ans["ssd_root"],
                        verify_checksum=ans["verify_checksum"],
                    )
                except Exception as e:
                    console.print(
                        f"\n[bold red]ERROR[/] Verification failed: {str(e)}"
                    )

            elif choice == "Quit":
                console.print("\n[blue]INFO[/] Exiting the tool.\n")
                break

        except KeyboardInterrupt:
            console.print("\n[blue]INFO[/] Process interrupted by user. Exiting.\n")
            break
        except Exception as e:
            console.print(
                f"\n[bold red]ERROR[/] An unexpected error occurred: {str(e)}"
            )
            console.print("[yellow]The tool will restart. Press Ctrl+C to exit.\n")
            continue


def run(argv):
    """
    Entry point. With no args, launch the interactive menu. The non-interactive
    verify mode lets the check run headless / be scripted:

        myphotoscript.py verify <card_folder> <archive_root> [--size-only]

    Returns a process exit code: 0 = safe to wipe, 1 = NOT safe (or error),
    2 = bad usage.
    """
    if argv and argv[0] == "verify":
        rest = argv[1:]
        size_only = "--size-only" in rest
        paths = [a for a in rest if not a.startswith("-")]
        if len(paths) != 2:
            console.print(
                "[red]Usage: myphotoscript.py verify <card_folder> <archive_root> "
                "[--size-only][/]"
            )
            return 2
        results = verify_import(paths[0], paths[1], verify_checksum=not size_only)
        return 0 if (results and results.get("safe")) else 1
    main()
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
