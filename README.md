# PhotoTool

PhotoTool contains two independent interfaces:

1. The existing command-line workflow for importing, synchronizing, and verifying a photo archive.
2. A local FastHTML curator that groups exact RAW/JPEG pairs and writes editorial state to adjacent XMP sidecars.

## Install

Python 3.12 or newer and `uv` are required.

```bash
uv sync
```

The import and verification CLI also expects ExifTool and rsync when their respective workflows are used. The web curator extracts embedded RAW thumbnails with `rawpy`; it does not call ExifTool. It reads JPEG EXIF with Pillow and RAW-only exposure, lens, timestamp, and dimensions with LibRaw through the existing `rawpy` dependency. This keeps the curator operational without an ExifTool executable or another metadata package.

## Existing archive CLI

Run the interactive CLI without arguments:

```bash
uv run myphotoscript.py
```

The existing behaviors remain unchanged:

- Import copies files from a card into `YYYY.MM` folders.
- EXIF capture date is preferred, then file mtime, then `Unknown-Date/`.
- Copies are checksum-verified and atomically renamed into place.
- A different file with the same name is preserved as `name__dup1.ext`.
- Edited derivatives and sidecars are filed with the original during import.
- The read-only verify mode checks that every card file has an identical archive copy.
- Rsync refuses a destructive sync from an empty source and previews deletions.

Headless verification returns `0` when every card file is safe, `1` for a failed verification, and `2` for invalid usage:

```bash
uv run myphotoscript.py verify /Volumes/SDCARD/DCIM /Volumes/ssd/imgs
uv run myphotoscript.py verify /Volumes/SDCARD/DCIM /Volumes/ssd/imgs --size-only
```

## FastHTML curator

### Safety defaults

The curator requires an explicit library root. It binds to `127.0.0.1` and starts in read-only mode unless `--enable-write` is supplied.

Start against a copied test library first:

```bash
uv run phototool-curate \
  --library /path/to/copied-photo-library \
  --cache-dir ~/.cache/phototool-test
```

After checking the gallery and XMP fixtures, opt into sidecar writes for that configured copy:

```bash
uv run phototool-curate \
  --library /path/to/copied-photo-library \
  --cache-dir ~/.cache/phototool-test \
  --enable-write
```

The application never modifies RAW or JPEG bytes. Its durable library mutations are the canonical adjacent `.xmp` sidecar and hidden `.previous` or `.conflict` recovery artifacts retained by conflict-safe replacement. The SQLite index and extracted RAW previews live in the configured cache directory, which must resolve outside the photo library.

### Pairing and authority rules

- Supported media in this slice: CR2, CR3, RAF, DNG, JPG, and JPEG.
- Pairing is limited to the same directory and exact case-insensitive stem. `IMG_1234.CR2` and `IMG_1234.JPG` become one frame.
- An edited name such as `IMG_1234-Edit.JPG`, `IMG_1234(1).jpg`, or `IMG_1234-Pano.dng` remains a separate frame.
- The exact-stem camera JPEG is the preview source when present.
- A RAW without an exact JPEG uses its embedded thumbnail, extracted read-only into the rebuildable cache.
- The canonical sidecar follows the media basename: `IMG_1234.CR2` uses `IMG_1234.xmp`.
- Symlinked media and hidden control directories are omitted from the index. Multiple exact-stem RAWs, multiple exact JPEG candidates, and extension-qualified sidecars such as `IMG_1234.CR2.xmp` are shown as non-writable ambiguities. They require manual review rather than an inferred migration.

### XMP contract

The sidecar stores editorial fields in Adobe namespaces:

- Pick: `xmpDM:pick="1"` and `xmpDM:good="True"`.
- Unflagged: `xmpDM:pick="0"` with `xmpDM:good` removed.
- Reject: `xmpDM:pick="-1"` and `xmpDM:good="False"`.
- Rating: independent `xmp:Rating` from `0` through `5`.
- Label: independent `xmp:Label`, using no value, `Red`, `Yellow`, or `Green` as required by this first-slice contract. The UI maps them to the editorial operations vermelho/atenção, amarelo/editar, and verde/master.

`xmpDM` is `http://ns.adobe.com/xmp/1.0/DynamicMedia/`. `xmp` is `http://ns.adobe.com/xap/1.0/`.

Existing XML is parsed without network access or entity expansion. Attribute-form and element-form managed properties are updated consistently. Unknown namespaces, fields, comments, and Camera Raw develop settings stay in the document. Malformed, oversized, conflicting, or ambiguous sidecars fail closed and retain their original bytes.

A field value that is already represented, including an absent zero rating or absent label, does not rewrite the file. Other updates use an exclusive same-directory temporary file, file `fsync`, conflict verification, and directory `fsync`. Linux filesystems with `renameat2` support use atomic no-replace/exchange operations. When a filesystem reports `EINVAL`, `ENOSYS`, or `EOPNOTSUPP` for those flags, new sidecars use an atomic no-replace hard link. Replacement first moves the old inode to a durable hidden `.previous` artifact and then publishes the prepared inode without replacing anything that appeared concurrently. This fallback avoids silent data loss but has a short interval in which the canonical name is absent; a leftover recovery artifact blocks later writes for manual review. A writer holding an older file descriptor therefore keeps writing to a reachable inode. Detected concurrent bytes use a distinct hidden `.conflict` artifact and return an error. Media and sidecar paths are resolved from opaque indexed IDs; direct client paths are never accepted.

These rules prove the stated XMP contract. They do not prove acceptance by a running Lightroom installation. Lightroom runtime compatibility must be tested separately before enabling writes on the canonical archive.

### Interface

The gallery is server-rendered and pages lazily through HTMX fragments. Startup never scans photo media. It opens the existing SQLite snapshot read-only, checks its schema and SQLite integrity, and verifies that its pinned library identity matches the configured root before exposing any rows. The current root-bound schema without completion markers remains readable as a legacy snapshot, so upgrading does not force a full scan before HTTP starts. Startup does not migrate or rewrite that file.

Missing, corrupt, incompatible, incomplete, wrong-root, symlinked, or hard-linked cache files are not accepted. The server still starts with an empty view and a specific status beside the refresh action. A committed empty snapshot is reported separately from a missing or rejected snapshot.

The gallery header has a 44-pixel settings control. `/settings` contains the explicit **Sincronizar biblioteca** action and all synchronization diagnostics; the gallery stays focused on photographs. The action is a bounded same-origin form POST protected by the same exact Host, Origin, CSRF, content-type, and request-size checks used by XMP mutations. Application construction and server startup never start a scan.

A sync request reserves one process-owned worker and returns immediately. A second request while that worker is active reports the existing run and cannot start another scan. The settings fragment polls only while work is active. It shows the observed phase, elapsed time, directories and files inspected, logical photographs processed, metadata errors, and a bounded current filename. Before discovery establishes a logical total, the progress element is indeterminate. Once a total is observed, the element becomes determinate. Leaving and reopening settings reads the same in-memory process state.

The scan and metadata extraction complete before publication. A new SQLite database is built in an exclusive same-directory staging file with a full rollback journal and completion markers. The staging file is synced and validated through the same read-only loader before `os.replace` publishes it atomically; the pinned cache directory is then synced. Requests continue reading the previous snapshot while scanning. A scan, insertion, validation, or pre-publication failure removes only the staging artifact and leaves the previous snapshot bytes readable. SQLite journal or WAL companions on the live name fail closed instead of being applied to another snapshot.

The application owns the non-daemon worker, requests cancellation during ASGI shutdown, and joins it before shutdown completes. The scanner checks cancellation between directories and files; it cannot become an orphaned startup task. The CLI runs one Uvicorn process and does not configure multiple workers.

Cached rows remain bound to the configured library identity, so a shared cache cannot expose a snapshot from another root after a failed scan. Database and SQLite auxiliary files with symlinks or hard links are rejected before SQLite opens them. The latest completed or failed result is stored as a bounded JSON summary in the pinned cache directory. It contains timestamps, duration, available old/new and delta counts, and bounded metadata error codes. It never stores library paths, current filenames, or exception text. Unsafe symlinked or hard-linked summary files are not read or replaced.

Gallery JPEGs carry their indexed intrinsic width and height. RAW-only frames use LibRaw's header dimensions and orientation without decoding image pixels. Portrait, landscape, square, and panoramic compositions therefore reserve their own proportions before lazy loading. Images remain fully visible; the interface does not crop them to uniform tiles.

The rebuild stores observed capture metadata with each frame in SQLite. An exact RAW/JPEG pair uses the camera JPEG as its single metadata source, matching the preview and avoiding duplicate frames. The index records original capture time with an EXIF offset only when the file provides one, decimal GPS coordinates, camera, lens, focal length, aperture, exposure time, ISO, and dimensions when available. RAW-only files use the subset exposed by LibRaw. Missing fields are omitted. Parse errors become bounded status codes in the rebuildable cache and do not remove the frame or disable XMP curation. Requests read this cached observation instead of reopening the media. GPS coordinates link explicitly to OpenStreetMap with no reverse geocoding or background network request.

Gallery cards keep their normal state quiet. An unflagged, zero-star, unlabelled frame has no persistent editorial badge. Pick, Reject, ratings, and labels render only their selected marks. Reject also darkens and desaturates the image while leaving the quick editor and error state legible. Pointer devices reveal the editor on hover or focus. Touch devices retain one 44-pixel quick-editor button, and the editor closes through its close button or Escape. The forms are siblings of the photo link, so changing XMP does not activate detail navigation. Each card reports pending, persisted, or failed writes and is replaced only after XMP readback.

The review view keeps the image and navigation mounted while HTMX replaces only the controls. Flag state uses flag forms, ratings use stars, and labels use color swatches with accessible names and keyboard focus. Controls respond on pointer-down and use the Vibration API only after checking browser support. Vibration is optional and is not described as iPhone Safari haptic support. Pending, persisted, and failed changes have causal visual states, with static equivalents under reduced-motion preferences.

The review view provides these keyboard shortcuts:

- Navigation: `ArrowLeft` previous photograph and `ArrowRight` next photograph, stopping at the real index boundaries.
- Flags: `P` Pick, `U` unflagged, `X` Reject.
- Ratings: `0` through `5`.
- Labels: `N` no label, `R` Red, `Y` Yellow, `G` Green.

Every successful action replaces only the controls fragment with state read back from the sidecar. Normal links and POST forms still provide non-SPA navigation and fallback behavior.

Arrow navigation changes `window.location` to the indexed neighbor URL. It ignores composing input, modifier combinations, handled events, editable content, and events from buttons, inputs, selects, or textareas. The visible previous and next links remain available with accessible labels.

Index reconciliation is also a same-origin POST protected by the process CSRF token, exact Host validation, form content-type, and the small request-body limit. It accepts no library path from the client.

### Tailscale access

Do not bind to `0.0.0.0`. Obtain this machine's numeric Tailscale address and pass it explicitly:

```bash
tailscale ip -4
uv run phototool-curate \
  --library /path/to/photo-library \
  --cache-dir ~/.cache/phototool \
  --host 100.x.y.z \
  --enable-write
```

The CLI accepts only loopback addresses or addresses in Tailscale's IPv4 and IPv6 ranges. If the browser uses an exact MagicDNS hostname rather than the numeric address, add it to Host validation:

```bash
uv run phototool-curate \
  --library /path/to/photo-library \
  --host 100.x.y.z \
  --allowed-host machine-name.tailnet-name.ts.net
```

Keep Tailscale Funnel disabled. Tailnet ACLs remain the network authorization boundary. The application also requires POST, an exact Host, same-origin browser context when Origin is present, a per-process CSRF token, a small form body, and an allowed enum value for every mutation.

## Tests and lint

```bash
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
git diff --check
```

The curation tests cover pairing, canonical sidecar paths, all flag states, ratings, labels, exact no-op bytes, unknown metadata, malformed XML, traversal, symlink escape, atomic failure, concurrent updates, route security, HTMX fragments, persisted reload, unchanged media bytes, cold starts without scans, background single-flight sync, observed progress, atomic snapshot publication, delta summaries, failure persistence, decompression bombs, and worker shutdown.
