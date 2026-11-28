# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "exiftoolpy==1.8",
#     "lxml>=6.1.1",
#     "pillow>=12.3.0",
#     "playwright==1.49.1",
#     "python-fasthtml>=0.14.11",
#     "rawpy>=0.27.0",
#     "uvicorn[standard]>=0.30.0",
# ]
# ///
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import uvicorn
from PIL import Image, ImageDraw, ImageOps
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from phototool_curation.domain import (
    JPEG_EXTENSIONS,
    RAW_EXTENSIONS,
    Flag,
    PhotoFrame,
    PhotoMetadata,
)
from phototool_curation.library import LibraryBoundary, media_identity_version
from phototool_curation.web import create_curation_app

PORT = 5142
BASE_URL = f"http://127.0.0.1:{PORT}"
OUTPUT_DIRECTORY = Path(
    os.environ.get(
        "PHOTOTOOL_EVIDENCE_DIR",
        "runtime_evidence/20260809_detail_inspector_prumo_apple",
    )
)
REJECTED_CANDIDATE_DIRECTORY = Path("runtime_evidence/20260808_card_icon_fix")
WEBKIT_BUILD = Path.home() / ".cache/ms-playwright/webkit-2104/minibrowser-wpe"
SAMPLE_ROOT = Path("/tmp/phototool-raw-sample-yt-20260808-123656-765755")
CANONICAL_RAF_SOURCE = Path("/media/linconvidal/8BEB9CFB5BCD4471/imgs/2026.07/_DSF6135.RAF")
CANONICAL_JPEG_SOURCE = Path("/media/linconvidal/8BEB9CFB5BCD4471/imgs/2026.07/_DSF6135.JPG")
FUJI_FP2_FIXTURE = PROJECT_ROOT / "tests/fixtures/xpro2-editable.FP2"
TASK_STATIC_SCREENSHOTS = {
    "detail_inspector_rejected": Path(
        "/media/linconvidal/8BEB9CFB5BCD4471/vault/1. projects/yoda/static/photo_AQADegxrG043yEd-.jpg"
    ),
    "detail_portrait_rejected": Path(
        "/media/linconvidal/8BEB9CFB5BCD4471/vault/1. projects/yoda/static/photo_AQADRA1rG043wEd-.jpg"
    ),
    "gallery_masonry_rejected": Path(
        "/media/linconvidal/8BEB9CFB5BCD4471/vault/1. projects/yoda/static/photo_AQADRQ1rG043wEd-.jpg"
    ),
    "reject_frame_rejected": Path(
        "/media/linconvidal/8BEB9CFB5BCD4471/vault/1. projects/yoda/static/photo_AQADRg1rG043wEd-.jpg"
    ),
}


def sha_id(source_rel: str, authority_rel: str) -> str:
    return hashlib.sha256(f"{source_rel}\x00{authority_rel}".encode()).hexdigest()[:24]


def image_bytes(size: tuple[int, int], color: str, label: str) -> bytes:
    image = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(image)
    width, height = size
    draw.rectangle(
        (width * 0.08, height * 0.12, width * 0.92, height * 0.88),
        outline="#f3dfbd",
        width=8,
    )
    draw.text((width * 0.12, height * 0.72), label, fill="#fff4df", stroke_width=1)
    stream = BytesIO()
    image.save(stream, format="JPEG", quality=92)
    return stream.getvalue()


def file_identity(
    boundary: LibraryBoundary, relative: str, suffixes: frozenset[str]
) -> tuple[int, int, str]:
    descriptor, metadata = boundary.open_existing_descriptor(relative, suffixes)
    os.close(descriptor)
    return metadata.st_dev, metadata.st_ino, media_identity_version(metadata)


def make_frame(
    boundary: LibraryBoundary,
    *,
    folder: str,
    stem: str,
    raw_rel: str | None,
    jpeg_rel: str | None,
    width: int,
    height: int,
    metadata: PhotoMetadata,
    writable: bool = True,
    issue: str | None = None,
) -> PhotoFrame:
    source_rel = raw_rel or jpeg_rel
    preview_rel = jpeg_rel or raw_rel
    if source_rel is None or preview_rel is None:
        raise ValueError("Frame must have a media source")
    source_device, source_inode, source_version = file_identity(
        boundary,
        source_rel,
        RAW_EXTENSIONS if raw_rel else JPEG_EXTENSIONS,
    )
    preview_device, preview_inode, preview_version = file_identity(
        boundary,
        preview_rel,
        JPEG_EXTENSIONS if jpeg_rel else RAW_EXTENSIONS,
    )
    authority_rel = f"{folder}/{stem}.xmp"
    return PhotoFrame(
        id=sha_id(source_rel, authority_rel),
        folder=folder,
        stem=stem,
        authority_rel=authority_rel,
        raw_rel=raw_rel,
        jpeg_rel=jpeg_rel,
        source_device=source_device,
        source_inode=source_inode,
        source_version=source_version,
        preview_device=preview_device,
        preview_inode=preview_inode,
        preview_version=preview_version,
        preview_width=width,
        preview_height=height,
        metadata=metadata,
        writable=writable,
        issue=issue,
    )


def write_fixture_library(library: Path) -> None:
    month = library / "2026.07"
    month.mkdir(parents=True)
    sample_pair_raw = CANONICAL_RAF_SOURCE
    sample_pair_jpeg = CANONICAL_JPEG_SOURCE
    if not sample_pair_raw.exists() or not sample_pair_jpeg.exists():
        sample_pair_raw = SAMPLE_ROOT / "fuji-raf-pair-xmp-2026/2026.03/_DSF2884.RAF"
        sample_pair_jpeg = SAMPLE_ROOT / "fuji-raf-pair-xmp-2026/2026.03/_DSF2884.JPG"
    sample_raw_only = SAMPLE_ROOT / "canon-cr2-xmp-2018/2018.01/_MG_4990.CR2"
    if sample_pair_raw.exists() and sample_pair_jpeg.exists():
        shutil.copy2(sample_pair_raw, month / "_DSF6135.RAF")
        shutil.copy2(sample_pair_jpeg, month / "_DSF6135.JPG")
    else:
        (month / "_DSF6135.RAF").write_bytes(b"raw-pair-fixture")
        (month / "_DSF6135.JPG").write_bytes(image_bytes((900, 600), "#45695c", "RAW+JPEG"))
    if sample_raw_only.exists():
        shutil.copy2(sample_raw_only, month / "RAW_ONLY.CR2")
    else:
        (month / "RAW_ONLY.DNG").write_bytes(b"raw-only-fixture")
    (month / "EDIT-Edit.JPG").write_bytes(image_bytes((640, 920), "#a45f39", "EDIT"))
    (month / "ERROR.JPG").write_bytes(image_bytes((740, 740), "#694147", "ERRO"))
    (month / "ERROR.xmp").write_text("<x:xmpmeta><broken>", encoding="utf-8")
    (month / "PANO.JPG").write_bytes(image_bytes((1420, 520), "#3b536c", "PANO"))
    (month / "LONG_METADATA.JPG").write_bytes(image_bytes((860, 620), "#4f4638", "METADATA"))
    extra_specs = [
        ((520, 780), "#7b4a32", "R"),
        ((900, 600), "#586d4a", "L"),
        ((680, 680), "#6a5840", "Q"),
        ((1380, 480), "#354d62", "P"),
    ]
    for index in range(24):
        size, color, label = extra_specs[index % len(extra_specs)]
        (month / f"EXTRA_{index:02d}.JPG").write_bytes(
            image_bytes(size, color, f"{label}{index:02d}")
        )


def build_app(library: Path, cache: Path):
    app = create_curation_app(library, cache, write_enabled=True, csrf_token="hit-target-csrf")
    boundary = app.state.library_boundary
    raw_only_rel = (
        "2026.07/RAW_ONLY.CR2"
        if (library / "2026.07/RAW_ONLY.CR2").exists()
        else "2026.07/RAW_ONLY.DNG"
    )
    frame_specs = [
        {
            "kind": "raw_jpeg_pair",
            "frame": make_frame(
                boundary,
                folder="2026.07",
                stem="_DSF6135",
                raw_rel="2026.07/_DSF6135.RAF",
                jpeg_rel="2026.07/_DSF6135.JPG",
                width=6000,
                height=4000,
                metadata=PhotoMetadata(
                    captured_at="2026-07-25T17:19:47-03:00",
                    camera_make="FUJIFILM",
                    camera_model="X-Pro2",
                    lens="XF70-300mmF4-5.6 R LM OIS WR",
                    focal_length=300,
                    aperture=5.6,
                    exposure_seconds=0.008,
                    iso=2000,
                    width=6000,
                    height=4000,
                    status="available",
                ),
            ),
        },
        {
            "kind": "raw_only",
            "frame": make_frame(
                boundary,
                folder="2026.07",
                stem="RAW_ONLY",
                raw_rel=raw_only_rel,
                jpeg_rel=None,
                width=620,
                height=930,
                metadata=PhotoMetadata(
                    captured_at="2026-07-13T08:00:00-03:00",
                    camera_make="Leica",
                    camera_model="Q3",
                    lens="Summilux 28mm",
                    width=620,
                    height=930,
                    status="available",
                ),
            ),
        },
        {
            "kind": "edit_jpeg",
            "frame": make_frame(
                boundary,
                folder="2026.07",
                stem="EDIT-Edit",
                raw_rel=None,
                jpeg_rel="2026.07/EDIT-Edit.JPG",
                width=640,
                height=920,
                metadata=PhotoMetadata(
                    captured_at="2026-07-12T07:00:00-03:00",
                    camera_make="Canon",
                    camera_model="EOS R6",
                    lens="RF 50mm F1.8",
                    width=640,
                    height=920,
                    status="available",
                ),
            ),
        },
        {
            "kind": "error_xmp",
            "frame": make_frame(
                boundary,
                folder="2026.07",
                stem="ERROR",
                raw_rel=None,
                jpeg_rel="2026.07/ERROR.JPG",
                width=740,
                height=740,
                metadata=PhotoMetadata(
                    captured_at="2026-07-11T05:30:00-03:00",
                    status="partial",
                    error="fixture-metadata-error",
                ),
                writable=False,
                issue="Sidecar inválido",
            ),
        },
        {
            "kind": "panorama_jpeg",
            "frame": make_frame(
                boundary,
                folder="2026.07",
                stem="PANO",
                raw_rel=None,
                jpeg_rel="2026.07/PANO.JPG",
                width=1420,
                height=520,
                metadata=PhotoMetadata(
                    captured_at="2026-07-11T06:00:00-03:00",
                    camera_make="Sony",
                    camera_model="A7C II",
                    lens="FE 24-70mm F2.8",
                    width=1420,
                    height=520,
                    status="available",
                ),
            ),
        },
        {
            "kind": "long_metadata",
            "frame": make_frame(
                boundary,
                folder="2026.07",
                stem="LONG_METADATA",
                raw_rel=None,
                jpeg_rel="2026.07/LONG_METADATA.JPG",
                width=860,
                height=620,
                metadata=PhotoMetadata(
                    captured_at="2026-07-10T22:15:09-03:00",
                    camera_make="Fabricante Com Nome Muito Longo para Inspector",
                    camera_model="Modelo Profissional de Corpo com Identificador Extenso 2026",
                    lens="Lente Super Teleobjetiva XF70-300mmF4-5.6 R LM OIS WR com descrição longa",
                    focal_length=300,
                    aperture=5.6,
                    exposure_seconds=1 / 125,
                    iso=1600,
                    width=860,
                    height=620,
                    status="available",
                ),
            ),
        },
    ]
    extra_dimensions = [
        (520, 780),
        (900, 600),
        (680, 680),
        (1380, 480),
    ]
    for index, (width, height) in enumerate(extra_dimensions * 6):
        frame_specs.append(
            {
                "kind": "masonry_extra",
                "frame": make_frame(
                    boundary,
                    folder="2026.07",
                    stem=f"EXTRA_{index:02d}",
                    raw_rel=None,
                    jpeg_rel=f"2026.07/EXTRA_{index:02d}.JPG",
                    width=width,
                    height=height,
                    metadata=PhotoMetadata(
                        captured_at=f"2026-07-{10 - (index // 4):02d}T{index % 24:02d}:00:00-03:00",
                        camera_make="Fixture",
                        camera_model="Masonry",
                        lens="Mixed ratios",
                        width=width,
                        height=height,
                        status="available",
                    ),
                ),
            }
        )
    frames = [spec["frame"] for spec in frame_specs]
    app.state.curation_index.rebuild(frames)
    pair = frame_specs[0]["frame"]
    pair_state = app.state.xmp_store.mutate(pair, "flag", Flag.PICK.value)
    pair_state = app.state.xmp_store.mutate(pair, "rating", "3")
    pair_state = app.state.xmp_store.mutate(pair, "label", "Green")
    for keyword in (
        "old-cars",
        "São Paulo",
        "floresta urbana",
        "memória-urbana-" * 6 + "fim",
    ):
        pair_state = app.state.xmp_store.mutate(pair, "keyword_add", keyword)
    app.state.curation_index.update_editorial_state(pair.id, pair_state)
    edit = frame_specs[2]["frame"]
    edit_state = app.state.xmp_store.mutate(edit, "flag", Flag.REJECT.value)
    edit_state = app.state.xmp_store.mutate(edit, "rating", "5")
    app.state.curation_index.update_editorial_state(edit.id, edit_state)
    return app, {spec["frame"].id: spec["kind"] for spec in frame_specs}


def wait_for_server(server: uvicorn.Server) -> None:
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("Temporary browser evidence server did not start")
        time.sleep(0.02)


def screenshot(page, path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(path), full_page=False)
    return str(path)


def file_evidence(path: Path) -> dict[str, Any]:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    metadata = path.stat()
    return {
        "path": str(path),
        "size": metadata.st_size,
        "mtimeNs": metadata.st_mtime_ns,
        "sha256": digest.hexdigest(),
    }


def file_set_evidence(paths: tuple[Path, ...]) -> list[dict[str, Any]]:
    return [file_evidence(path) for path in paths if path.exists()]


def make_full_tree_contact_sheet(output: Path, screenshots: list[dict[str, str]]) -> str:
    tile_width = 650
    tile_height = 700
    label_height = 38
    gutter = 16
    rows = len(screenshots) // 2
    canvas = Image.new(
        "RGB",
        (
            tile_width * 2 + gutter * 3,
            (tile_height + label_height) * rows + gutter * (rows + 1),
        ),
        "#171512",
    )
    draw = ImageDraw.Draw(canvas)
    for index, item in enumerate(screenshots):
        row, column = divmod(index, 2)
        left = gutter + column * (tile_width + gutter)
        top = gutter + row * (tile_height + label_height + gutter)
        draw.text((left + 8, top + 10), item["label"], fill="#f4eadc")
        source = Image.open(item["path"]).convert("RGB")
        contained = ImageOps.contain(source, (tile_width, tile_height))
        image_left = left + (tile_width - contained.width) // 2
        image_top = top + label_height + (tile_height - contained.height) // 2
        canvas.paste(contained, (image_left, image_top))
    path = output / "full-tree-contact-sheet.png"
    canvas.save(path)
    return str(path)


def create_webkit_shims(output: Path) -> dict[str, str]:
    libdir = output / "playwright-libs"
    libdir.mkdir(parents=True, exist_ok=True)
    links = {
        "libevent-2.1.so.7": "/home/linconvidal/.local/share/flatpak/app/org.openshot.OpenShot/x86_64/stable/5d740025879716d68049040b344b692f88b4b4d6de52898e6d4b8a0530028e96/files/lib/libevent-2.1.so.7",
        "libavif.so.16": "/home/linconvidal/.local/share/flatpak/runtime/org.freedesktop.Platform/x86_64/24.08/05aa33f18efa68ba3e24757e8353fedd204e023ec567bbf3b6e29ea6283ee241/files/lib/x86_64-linux-gnu/libavif.so.16",
        "libSvtAv1Enc.so.2": "/home/linconvidal/.local/share/flatpak/runtime/org.freedesktop.Platform/x86_64/24.08/05aa33f18efa68ba3e24757e8353fedd204e023ec567bbf3b6e29ea6283ee241/files/lib/x86_64-linux-gnu/libSvtAv1Enc.so.2",
        "libwoff2dec.so.1.0.2": "/home/linconvidal/.local/share/flatpak/runtime/org.gnome.Platform/x86_64/48/c7cdf5b885ebc70910207b6a4d62ffca3458036edc14d0972ca090b3797b52c3/files/lib/x86_64-linux-gnu/libwoff2dec.so.1.0.2",
        "libwoff2common.so.1.0.2": "/home/linconvidal/.local/share/flatpak/runtime/org.gnome.Platform/x86_64/48/c7cdf5b885ebc70910207b6a4d62ffca3458036edc14d0972ca090b3797b52c3/files/lib/x86_64-linux-gnu/libwoff2common.so.1.0.2",
        "libjxl.so.0.8": "/lib/x86_64-linux-gnu/libjxl.so.0.7",
    }
    for name, target in links.items():
        path = libdir / name
        if path.exists() or path.is_symlink():
            continue
        if Path(target).exists():
            path.symlink_to(target)
    return {
        "LD_LIBRARY_PATH": f"{libdir.resolve()}:{WEBKIT_BUILD / 'lib'}:{WEBKIT_BUILD / 'sys/lib'}",
        "WEBKIT_EXEC_PATH": str(WEBKIT_BUILD / "bin"),
        "WEBKIT_INJECTED_BUNDLE_PATH": str(WEBKIT_BUILD / "lib"),
        "WEBKIT_INSPECTOR_RESOURCES_PATH": str(WEBKIT_BUILD / "share"),
        "WEBKIT_SKIA_ENABLE_CPU_RENDERING": "1",
        "WEBKIT_FORCE_COMPLEX_TEXT": "1",
    }


def launch_browser(playwright, engine: str, output: Path):
    if engine == "webkit-mobile":
        return playwright.webkit.launch(
            executable_path=str(WEBKIT_BUILD / "bin/MiniBrowser"),
            headless=True,
            env=create_webkit_shims(output),
        )
    return playwright.chromium.launch(
        executable_path="/usr/bin/google-chrome",
        headless=True,
        args=["--no-sandbox"],
    )


VIEW_TRANSITION_PROBE_SCRIPT = r"""
(() => {
  const key = "phototool:vt-probe-log";
  const read = () => {
    try { return JSON.parse(sessionStorage.getItem(key) || "[]"); }
    catch (_error) { return []; }
  };
  const namedPhotos = () => [...document.querySelectorAll("[data-transition-photo='true']")]
    .map((element) => ({
      photoId: element.dataset.photoId || null,
      active: element.dataset.viewTransitionActive === "true",
      name: getComputedStyle(element).viewTransitionName,
    }))
    .filter((item) => item.name && item.name !== "none");
  const append = (entry) => {
    const entries = read();
    entries.push({
      path: location.pathname + location.search,
      reducedMotion: matchMedia("(prefers-reduced-motion: reduce)").matches,
      ...entry,
    });
    try { sessionStorage.setItem(key, JSON.stringify(entries)); }
    catch (_error) {}
  };
  const transitionSnapshot = (eventName, event) => {
    queueMicrotask(() => append({
      event: eventName,
      hasViewTransition: Boolean(event.viewTransition),
      hasTypesApi: Boolean(event.viewTransition?.types?.add),
      types: event.viewTransition?.types ? Array.from(event.viewTransition.types) : [],
      storedIntent: sessionStorage.getItem('phototool:photo-transition'),
      namedPhotos: namedPhotos(),
    }));
  };
  document.addEventListener("phototool:view-transition", (event) => append({
    event: "phototool:view-transition",
    detail: event.detail,
    namedPhotos: namedPhotos(),
  }));
  window.addEventListener("pageswap", (event) => transitionSnapshot("pageswap", event));
  window.addEventListener("pagereveal", (event) => transitionSnapshot("pagereveal", event));
  window.addEventListener("pageshow", (event) => queueMicrotask(() => append({
    event: "pageshow",
    persisted: event.persisted,
    namedPhotos: namedPhotos(),
    activeNamedCount: document.querySelectorAll("[data-view-transition-active='true']").length,
  })));
})();
"""


def view_transition_support(page) -> dict[str, Any]:
    return page.evaluate(
        """() => ({
          startViewTransition: typeof document.startViewTransition === 'function',
          pageswap: 'onpageswap' in window,
          pagereveal: 'onpagereveal' in window,
          navigationActivation: 'navigation' in window,
          cssViewTransitionName: CSS.supports('view-transition-name: active-photo'),
          typedSelector: CSS.supports('selector(html:active-view-transition-type(photo-next))'),
          reducedMotion: matchMedia('(prefers-reduced-motion: reduce)').matches,
        })"""
    )


def view_transition_logs(page) -> list[dict[str, Any]]:
    return page.evaluate(
        """() => {
          try { return JSON.parse(sessionStorage.getItem('phototool:vt-probe-log') || '[]'); }
          catch (_error) { return []; }
        }"""
    )


def active_transition_names(page) -> list[dict[str, Any]]:
    return page.evaluate(
        """() => [...document.querySelectorAll("[data-transition-photo='true']")]
          .map((element) => ({
            photoId: element.dataset.photoId || null,
            active: element.dataset.viewTransitionActive === 'true',
            name: getComputedStyle(element).viewTransitionName,
          }))
          .filter((item) => item.active || (item.name && item.name !== 'none'))"""
    )


def run_view_transition_probe(
    playwright,
    engine: str,
    kinds_by_id: dict[str, str],
    output: Path,
    *,
    reduced_motion: bool = False,
) -> dict[str, Any]:
    browser = launch_browser(playwright, engine, output)
    context = browser.new_context(
        viewport={"width": 390, "height": 844},
        is_mobile=True,
        has_touch=True,
        device_scale_factor=3,
        reduced_motion="reduce" if reduced_motion else "no-preference",
        user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/127.0.0.0 Mobile/15E148 Safari/604.1",
    )
    context.add_init_script(VIEW_TRANSITION_PROBE_SCRIPT)
    page = context.new_page()
    failures: list[dict[str, Any]] = []
    checks: dict[str, Any] = {}
    try:
        page.goto(BASE_URL, wait_until="networkidle")
        wait_for_masonry(page)
        support = view_transition_support(page)
        candidate_ids = [
            photo_id for photo_id, kind in kinds_by_id.items() if kind != "masonry_extra"
        ]
        first_photo_id = candidate_ids[0]
        first_card = f"photo-card-{first_photo_id}"
        page.locator(f"#{first_card}").evaluate(
            "element => element.scrollIntoView({block: 'center', inline: 'nearest'})"
        )
        candidate_points = [
            inspect_point(page, first_card, "fast-card-tap", 0.5, 0.5),
            inspect_point(page, first_card, "fast-card-lower-left", 0.24, 0.78),
            inspect_point(page, first_card, "fast-card-left-mid", 0.24, 0.52),
        ]
        point = next(
            (
                candidate
                for candidate in candidate_points
                if candidate.get("linkHref") and candidate.get("control") is None
            ),
            None,
        )
        if point is not None:
            page.touchscreen.tap(point["x"], point["y"])
            try:
                page.wait_for_url("**/photo/**", timeout=10_000)
            except PlaywrightTimeoutError:
                page.locator(f"#{first_card} a[href^='/photo/']").click()
                page.wait_for_url("**/photo/**", timeout=10_000)
        else:
            failures.append(
                {"reason": "no-free-card-point-for-transition-probe", "points": candidate_points}
            )
            page.locator(f"#{first_card} a[href^='/photo/']").click()
            page.wait_for_url("**/photo/**", timeout=10_000)
        first_detail_url = page.url
        if f"/photo/{first_photo_id}" not in first_detail_url:
            failures.append({"reason": "card-to-detail-url-mismatch", "url": first_detail_url})
        after_arrival_names = active_transition_names(page)
        if after_arrival_names:
            failures.append(
                {"reason": "names-not-cleaned-after-card-detail", "names": after_arrival_names}
            )

        pinch_before = page.locator("[data-review-image='true']").bounding_box()
        page.evaluate("window.visualViewport?.dispatchEvent(new Event('resize'))")
        page.wait_for_timeout(80)
        pinch_after = page.locator("[data-review-image='true']").bounding_box()
        if pinch_before and pinch_after and abs(pinch_before["height"] - pinch_after["height"]) > 1:
            failures.append(
                {
                    "reason": "visual-viewport-resize-changed-detail-image",
                    "before": pinch_before,
                    "after": pinch_after,
                }
            )

        page.go_back(wait_until="networkidle", timeout=10_000)
        wait_for_masonry(page)
        if urlparse(page.url).path != "/":
            failures.append({"reason": "browser-back-did-not-return-gallery", "url": page.url})
        after_back_names = active_transition_names(page)
        if after_back_names:
            failures.append({"reason": "names-not-cleaned-after-back", "names": after_back_names})
        if page.locator(f"#{first_card} a[href^='/photo/']").count() != 1:
            failures.append({"reason": "target-card-missing-after-back", "card": first_card})

        page.locator(f"#{first_card} a[href^='/photo/']").click()
        page.wait_for_url("**/photo/**", timeout=10_000)
        next_link = page.locator("a.nav-button[data-photo-nav='next']")
        previous_link = page.locator("a.nav-button[data-photo-nav='previous']")
        if next_link.count():
            next_link.click()
            page.wait_for_url("**/photo/**", timeout=10_000)
            checks["detailStepDirection"] = "next"
        elif previous_link.count():
            previous_link.click()
            page.wait_for_url("**/photo/**", timeout=10_000)
            checks["detailStepDirection"] = "previous"
        else:
            failures.append({"reason": "no-detail-neighbor-link"})
        if active_transition_names(page):
            failures.append(
                {
                    "reason": "names-not-cleaned-after-detail-step",
                    "names": active_transition_names(page),
                }
            )

        page.go_back(wait_until="networkidle", timeout=10_000)
        page.locator("a.review-title").click()
        page.wait_for_load_state("networkidle")
        if urlparse(page.url).path != "/":
            failures.append({"reason": "review-title-did-not-return-gallery", "url": page.url})
        query_after_return = parse_qs(urlparse(page.url).query)
        checks["queryAfterReturn"] = query_after_return
        logs = view_transition_logs(page)

        named_failures = [entry for entry in logs if len(entry.get("namedPhotos", [])) > 1]
        if named_failures:
            failures.append({"reason": "more-than-one-photo-named", "entries": named_failures})
        cleanup_failures = [
            entry
            for entry in logs
            if entry.get("event") == "pageshow" and entry.get("activeNamedCount", 0) != 0
        ]
        if cleanup_failures:
            failures.append(
                {"reason": "pageshow-cleanup-left-active-name", "entries": cleanup_failures}
            )
        if reduced_motion:
            reduced_named = [entry for entry in logs if entry.get("namedPhotos")]
            if reduced_named:
                failures.append({"reason": "reduced-motion-named-photo", "entries": reduced_named})
        else:
            has_cross_doc_support = all(
                support.get(key)
                for key in (
                    "pageswap",
                    "pagereveal",
                    "navigationActivation",
                    "cssViewTransitionName",
                )
            )
            if has_cross_doc_support:
                named_entries = [entry for entry in logs if entry.get("namedPhotos")]
                app_named_events = [
                    entry
                    for entry in logs
                    if entry.get("event") == "phototool:view-transition"
                    and entry.get("detail", {}).get("named") is True
                ]
                if not named_entries and not app_named_events:
                    failures.append(
                        {
                            "reason": "supported-cross-document-transition-did-not-name-active-photo",
                            "logs": logs,
                        }
                    )
                invalid_names = [
                    {"entry": entry, "named": named}
                    for entry in named_entries
                    for named in entry.get("namedPhotos", [])
                    if named.get("photoId") not in set(candidate_ids)
                ]
                if invalid_names:
                    failures.append(
                        {"reason": "transition-named-unknown-photo", "entries": invalid_names}
                    )
                typed_entries = [
                    entry
                    for entry in logs
                    if (
                        entry.get("hasTypesApi")
                        and any(
                            item in entry.get("types", [])
                            for item in ("photo-next", "photo-previous")
                        )
                    )
                    or (
                        entry.get("event") == "phototool:view-transition"
                        and entry.get("detail", {}).get("typed") is True
                        and entry.get("detail", {}).get("type") in {"photo-next", "photo-previous"}
                    )
                ]
                has_types_api = any(entry.get("hasTypesApi") for entry in logs)
                if (
                    support.get("typedSelector")
                    and has_types_api
                    and not typed_entries
                    and checks.get("detailStepDirection")
                ):
                    failures.append({"reason": "typed-detail-step-not-observed", "logs": logs})

        checks.update(
            {
                "support": support,
                "firstPhotoId": first_photo_id,
                "firstDetailUrl": first_detail_url,
                "pinchBefore": pinch_before,
                "pinchAfter": pinch_after,
                "logs": logs,
            }
        )
        return {
            "engine": engine,
            "reducedMotion": reduced_motion,
            "checks": checks,
            "failures": failures,
        }
    finally:
        context.close()
        browser.close()


def visible_card_context_controls(page) -> list[dict[str, Any]]:
    return page.evaluate(
        """() => [...document.querySelectorAll('.photo-card [data-quick-toggle]')]
          .map((element) => {
            const box = element.getBoundingClientRect();
            const style = getComputedStyle(element);
            return {
              cardId: element.closest('.photo-card')?.id || null,
              className: element.className?.toString() || '',
              ariaLabel: element.getAttribute('aria-label'),
              visible: style.display !== 'none' && style.visibility !== 'hidden' &&
                style.opacity !== '0' && style.pointerEvents !== 'none' &&
                box.width > 0 && box.height > 0,
              width: box.width,
              height: box.height,
              opacity: style.opacity,
              pointerEvents: style.pointerEvents,
            };
          })
          .filter((item) => item.visible)"""
    )


def inspect_point(page, card_id: str, name: str, px: float, py: float) -> dict[str, Any]:
    return page.evaluate(
        """({cardId, name, px, py}) => {
          const card = document.getElementById(cardId);
          const box = card.getBoundingClientRect();
          const x = box.left + box.width * px;
          const y = box.top + box.height * py;
          const el = document.elementFromPoint(x, y);
          const link = el?.closest?.('a[href^="/photo/"]');
          const control = el?.closest?.('button,input,select,textarea,summary,[data-quick-toggle],[data-quick-close]');
          return {
            name, x, y,
            tag: el?.tagName || null,
            className: el?.className?.toString() || null,
            linkHref: link?.href || null,
            control: control ? {
              tag: control.tagName,
              className: control.className?.toString() || null,
              ariaLabel: control.getAttribute('aria-label'),
            } : null,
          };
        }""",
        {"cardId": card_id, "name": name, "px": px, "py": py},
    )


def click_point(page, point: dict[str, Any], expected_href: str) -> dict[str, Any]:
    try:
        page.touchscreen.tap(point["x"], point["y"])
        try:
            page.wait_for_url("**/photo/**", timeout=900)
        except PlaywrightTimeoutError:
            pass
        after = page.url
        ok = after.split("?")[0] == expected_href.split("?")[0]
        result = {"point": point["name"], "after": after, "expected": expected_href, "ok": ok}
        if "/photo/" in after:
            page.go_back(wait_until="networkidle", timeout=10_000)
        return result
    except Exception as exc:  # noqa: BLE001 - evidence should record browser failures
        return {
            "point": point["name"],
            "expected": expected_href,
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
        }


def contextual_control_probe(page, card_id: str) -> dict[str, Any]:
    before = page.url
    page.locator(f"#{card_id} a[href^='/photo/']").focus()
    page.wait_for_timeout(180)
    wait_for_masonry(page)
    visible_controls = page.evaluate(
        """(cardId) => [...document.querySelectorAll(`#${cardId} .quick-editor button`)]
          .map((element) => {
            const box = element.getBoundingClientRect();
            const style = getComputedStyle(element);
            return {
              ariaLabel: element.getAttribute('aria-label'),
              disabled: element.disabled,
              visible: style.display !== 'none' && style.visibility !== 'hidden' &&
                box.width >= 44 && box.height >= 44,
              width: box.width,
              height: box.height,
            };
          })""",
        card_id,
    )
    visible_count = sum(1 for control in visible_controls if control["visible"])
    close = page.locator(f"#{card_id} [data-quick-close]")
    close.scroll_into_view_if_needed(timeout=10_000)
    page.wait_for_timeout(80)
    close.evaluate("button => button.click()")
    page.wait_for_timeout(80)
    after = page.url
    return {
        "cardId": card_id,
        "visibleControlCountAfterFocus": visible_count,
        "controls": visible_controls,
        "before": before,
        "afterCloseClick": after,
        "closeStayedOnGallery": after == before,
        "editorOpenAfterClose": page.locator(f"#{card_id}").get_attribute("data-editor-open"),
    }


def run_hit_invariants(
    playwright, engine: str, kinds_by_id: dict[str, str], output: Path
) -> dict[str, Any]:
    browser = launch_browser(playwright, engine, output)
    context = browser.new_context(
        viewport={"width": 390, "height": 844},
        is_mobile=True,
        has_touch=True,
        device_scale_factor=3,
        user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/127.0.0.0 Mobile/15E148 Safari/604.1",
    )
    page = context.new_page()
    page.goto(BASE_URL, wait_until="networkidle")
    permanent_affordances = visible_card_context_controls(page)
    card_ids = page.evaluate(
        "() => [...document.querySelectorAll('.photo-card')].map(card => card.id)"
    )
    card_ids = [
        card_id
        for card_id in card_ids
        if kinds_by_id.get(card_id.removeprefix("photo-card-")) != "masonry_extra"
    ]
    cards = []
    for card_id in card_ids:
        page.locator(f"#{card_id}").scroll_into_view_if_needed(timeout=10_000)
        page.wait_for_timeout(60)
        href = page.locator(f"#{card_id} a[href^='/photo/']").get_attribute("href")
        expected_href = f"{BASE_URL}{href}"
        free_specs = (
            ("center", 0.5, 0.5),
            ("left-mid", 0.24, 0.52),
            ("lower-left", 0.24, 0.78),
            ("former-slider-corner", 0.88, 0.18),
        )
        clicks = []
        free_points = []
        for spec in free_specs:
            page.evaluate("document.activeElement?.blur?.()")
            page.locator(f"#{card_id}").scroll_into_view_if_needed(timeout=10_000)
            page.wait_for_timeout(60)
            point = inspect_point(page, card_id, *spec)
            free_points.append(point)
            if point["control"] is not None or not point["linkHref"]:
                clicks.append(
                    {
                        "point": point["name"],
                        "ok": False,
                        "reason": "not-a-free-link",
                        "pointState": point,
                    }
                )
                continue
            clicks.append(click_point(page, point, expected_href))
            page.locator(f"#{card_id}").scroll_into_view_if_needed(timeout=10_000)
            page.wait_for_timeout(60)
        context_probe = contextual_control_probe(page, card_id)
        cards.append(
            {
                "cardId": card_id,
                "kind": kinds_by_id[card_id.removeprefix("photo-card-")],
                "className": page.locator(f"#{card_id}").get_attribute("class"),
                "freePoints": free_points,
                "clicks": clicks,
                "contextualControlProbe": context_probe,
            }
        )
    batch_mode_probe: dict[str, Any] = {
        "modeToggleCount": page.locator("[data-batch-mode-toggle='true']").count(),
        "visibleSelectorsBeforeMode": page.locator("[data-batch-toggle='true']:visible").count(),
    }
    if batch_mode_probe["modeToggleCount"] == 1:
        mode_toggle = page.locator("[data-batch-mode-toggle='true']")
        mode_toggle.tap()
        page.wait_for_timeout(80)
        visible_in_mode = page.locator("[data-batch-toggle='true']:visible")
        batch_mode_probe["visibleSelectorsInMode"] = visible_in_mode.count()
        if visible_in_mode.count():
            first_selector = visible_in_mode.first
            url_before_selection = page.url
            first_selector.tap()
            page.wait_for_timeout(80)
            batch_mode_probe["selectionStayedOnGallery"] = page.url == url_before_selection
            batch_mode_probe["selectedAriaPressed"] = first_selector.get_attribute("aria-pressed")
            selected_remove = page.locator(".batch-selected-chip button").first
            batch_mode_probe["selectedPhotoRemoveTarget"] = selected_remove.evaluate(
                """(button) => {
                  const box = button.getBoundingClientRect();
                  return {
                    width: box.width,
                    height: box.height,
                    ariaLabel: button.getAttribute('aria-label'),
                  };
                }"""
            )
            page.locator("[data-batch-editor='true'] > summary").tap()
            keyword_mode = page.locator(
                "label.batch-mode-choice:has(input[name='keywords_mode'][value='set'])"
            )
            keyword_mode.tap()
            keyword_input = page.locator("[data-batch-keyword-input='true']")
            keyword_input.fill(f"{engine}-batch-keyword")
            page.locator("[data-batch-keyword-add='true']").tap()
            keyword_remove = page.locator(".batch-keyword-draft-chip button").first
            batch_mode_probe["keywordRemoveTarget"] = keyword_remove.evaluate(
                """(button) => {
                  const box = button.getBoundingClientRect();
                  return {
                    width: box.width,
                    height: box.height,
                    ariaLabel: button.getAttribute('aria-label'),
                  };
                }"""
            )
        else:
            batch_mode_probe["selectionStayedOnGallery"] = False
            batch_mode_probe["selectedAriaPressed"] = None
            batch_mode_probe["selectedPhotoRemoveTarget"] = None
            batch_mode_probe["keywordRemoveTarget"] = None
        mode_toggle.evaluate("(button) => button.click()")
        page.wait_for_timeout(80)
        batch_mode_probe["visibleSelectorsAfterExit"] = page.locator(
            "[data-batch-toggle='true']:visible"
        ).count()
    else:
        batch_mode_probe.update(
            {
                "visibleSelectorsInMode": 0,
                "selectionStayedOnGallery": False,
                "selectedAriaPressed": None,
                "selectedPhotoRemoveTarget": None,
                "keywordRemoveTarget": None,
                "visibleSelectorsAfterExit": 0,
            }
        )
    context.close()
    browser.close()
    click_failures = [
        {"cardId": card["cardId"], "kind": card["kind"], "click": click}
        for card in cards
        for click in card["clicks"]
        if not click.get("ok")
    ]
    context_failures = [
        {
            "cardId": card["cardId"],
            "kind": card["kind"],
            "probe": card["contextualControlProbe"],
        }
        for card in cards
        if card["contextualControlProbe"]["visibleControlCountAfterFocus"] == 0
        or not card["contextualControlProbe"]["closeStayedOnGallery"]
    ]
    permanent_failures = [
        {"reason": "permanent-card-curation-affordance", **affordance}
        for affordance in permanent_affordances
    ]
    batch_mode_failures = []
    if batch_mode_probe["modeToggleCount"] != 1:
        batch_mode_failures.append({"reason": "batch-mode-toggle-count", "probe": batch_mode_probe})
    if batch_mode_probe["visibleSelectorsBeforeMode"] != 0:
        batch_mode_failures.append(
            {"reason": "batch-selector-visible-outside-mode", "probe": batch_mode_probe}
        )
    if batch_mode_probe["visibleSelectorsInMode"] == 0:
        batch_mode_failures.append(
            {"reason": "batch-selector-missing-in-explicit-mode", "probe": batch_mode_probe}
        )
    if not batch_mode_probe["selectionStayedOnGallery"]:
        batch_mode_failures.append(
            {"reason": "batch-selector-navigated-card", "probe": batch_mode_probe}
        )
    if batch_mode_probe["selectedAriaPressed"] != "true":
        batch_mode_failures.append(
            {"reason": "batch-selector-did-not-select", "probe": batch_mode_probe}
        )
    for target_name, reason in (
        ("selectedPhotoRemoveTarget", "batch-selected-photo-remove-target-too-small"),
        ("keywordRemoveTarget", "batch-keyword-remove-target-too-small"),
    ):
        target = batch_mode_probe.get(target_name)
        if target is None or target["width"] < 44 or target["height"] < 44:
            batch_mode_failures.append({"reason": reason, "target": target})
    if batch_mode_probe["visibleSelectorsAfterExit"] != 0:
        batch_mode_failures.append(
            {"reason": "batch-selector-remained-after-mode-exit", "probe": batch_mode_probe}
        )
    failures = [
        *permanent_failures,
        *click_failures,
        *context_failures,
        *batch_mode_failures,
    ]
    return {
        "engine": engine,
        "permanentCardAffordancesWhenFiltersClosed": permanent_affordances,
        "batchModeProbe": batch_mode_probe,
        "cards": cards,
        "failures": failures,
    }


def panel_shape_assessment(page, mode: str) -> dict[str, Any]:
    return page.evaluate(
        """(mode) => {
          const visible = (element) => {
            const box = element.getBoundingClientRect();
            const style = getComputedStyle(element);
            return style.display !== 'none' && style.visibility !== 'hidden' &&
              box.width > 0 && box.height > 0;
          };
          const panel = document.querySelector('.filter-panel');
          const visiblePanels = [...panel.querySelectorAll('.filter-mode-panel')]
            .filter(visible)
            .map((element) => element.className);
          const visibleGroups = [...panel.querySelectorAll('fieldset')]
            .filter(visible)
            .map((element) => element.textContent.trim());
          const visibleNativeInputs = [...panel.querySelectorAll('input[type="date"], input[type="search"], select')]
            .filter(visible)
            .map((element) => ({name: element.name, type: element.type}));
          return {mode, visiblePanels, visibleGroups, visibleNativeInputs};
        }""",
        mode,
    )


def comparison_source_for(new_path: Path, viewport_label: str) -> Path | None:
    name = new_path.name
    if name.startswith(("filters-closed", "heterogeneous-cards")):
        return REJECTED_CANDIDATE_DIRECTORY / f"filters-closed-{viewport_label}.png"
    if name.startswith("mode-"):
        return REJECTED_CANDIDATE_DIRECTORY / f"filters-panel-open-{viewport_label}.png"
    if name.startswith("states-active"):
        return REJECTED_CANDIDATE_DIRECTORY / f"filters-icon-groups-active-{viewport_label}.png"
    if name.startswith("camera-lens-progressive"):
        return REJECTED_CANDIDATE_DIRECTORY / f"camera-lens-pickers-open-{viewport_label}.png"
    if name.startswith("detail-opened"):
        return REJECTED_CANDIDATE_DIRECTORY / f"detail-opened-by-card-click-{viewport_label}.png"
    return None


def make_comparison(old_path: Path, new_path: Path, output: Path) -> str | None:
    if not old_path.exists() or not new_path.exists():
        return None
    old = Image.open(old_path).convert("RGB")
    new = Image.open(new_path).convert("RGB")
    target_height = min(max(old.height, new.height), 1100)

    def resized(image: Image.Image) -> Image.Image:
        ratio = target_height / image.height
        return image.resize((max(1, int(image.width * ratio)), target_height))

    old_r = resized(old)
    new_r = resized(new)
    gutter = 18
    label_height = 34
    canvas = Image.new(
        "RGB",
        (old_r.width + new_r.width + gutter, target_height + label_height),
        "#171512",
    )
    draw = ImageDraw.Draw(canvas)
    draw.text((8, 9), "candidato rejeitado", fill="#f4eadc")
    draw.text((old_r.width + gutter + 8, 9), "novo candidato", fill="#f4eadc")
    canvas.paste(old_r, (0, label_height))
    canvas.paste(new_r, (old_r.width + gutter, label_height))
    comparison_path = output / f"comparison-{new_path.name}"
    canvas.save(comparison_path)
    return str(comparison_path)


def render_states(playwright, output: Path) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    screenshots: list[str] = []
    comparisons: list[str] = []
    panel_assessments: list[dict[str, Any]] = []
    active_query = (
        "?flag=pick&min_rating=3&gps=present&start=2026-01-01&end=2026-12-31"
        "&camera=FUJIFILM+X-T5&lens=XF33mmF1.4+R+LM+WR"
    )
    modes = ("editorial", "stars", "gps", "keywords", "date", "equipment")
    for label, viewport, is_mobile in (
        ("desktop", {"width": 1440, "height": 1000}, False),
        ("iphone", {"width": 390, "height": 844}, True),
    ):
        browser = playwright.chromium.launch(
            executable_path="/usr/bin/google-chrome", headless=True, args=["--no-sandbox"]
        )
        context = browser.new_context(
            viewport=viewport,
            is_mobile=is_mobile,
            has_touch=is_mobile,
            device_scale_factor=3 if is_mobile else 1,
        )
        page = context.new_page()
        page.goto(BASE_URL, wait_until="networkidle")
        path = Path(screenshot(page, output / f"filters-closed-{label}.png"))
        screenshots.append(str(path))
        if label == "iphone":
            comparison = make_comparison(
                TASK_STATIC_SCREENSHOTS["reject_frame_rejected"], path, output
            )
            if comparison:
                comparisons.append(comparison)
        source = comparison_source_for(path, label)
        if source:
            comparison = make_comparison(source, path, output)
            if comparison:
                comparisons.append(comparison)
        path = Path(screenshot(page, output / f"heterogeneous-cards-{label}.png"))
        screenshots.append(str(path))
        if label == "iphone":
            comparison = make_comparison(
                TASK_STATIC_SCREENSHOTS["gallery_masonry_rejected"], path, output
            )
            if comparison:
                comparisons.append(comparison)

        page.locator("summary.filter-toggle").click()
        page.wait_for_timeout(180)
        for mode in modes:
            page.locator(f"label[for='filter-mode-{mode}']").click()
            page.wait_for_timeout(140)
            panel_assessments.append(panel_shape_assessment(page, mode))
            path = Path(screenshot(page, output / f"mode-{mode}-open-{label}.png"))
            screenshots.append(str(path))
            source = comparison_source_for(path, label)
            if source:
                comparison = make_comparison(source, path, output)
                if comparison:
                    comparisons.append(comparison)
            if mode == "date":
                path = Path(screenshot(page, output / f"date-year-level-{label}.png"))
                screenshots.append(str(path))
                page.locator('[data-date-choice="true"][data-date-level="year"]').first.click()
                page.wait_for_timeout(120)
                path = Path(screenshot(page, output / f"date-month-level-{label}.png"))
                screenshots.append(str(path))
                page.locator('[data-date-choice="true"][data-date-level="month"]').first.click()
                page.wait_for_timeout(120)
                path = Path(screenshot(page, output / f"date-day-level-{label}.png"))
                screenshots.append(str(path))
                page.locator(".filter-date-popover summary").click()
                page.wait_for_timeout(120)
                path = Path(screenshot(page, output / f"date-interval-open-{label}.png"))
                screenshots.append(str(path))

        page.goto(f"{BASE_URL}/{active_query}", wait_until="networkidle")
        path = Path(screenshot(page, output / f"states-active-{label}.png"))
        screenshots.append(str(path))
        source = comparison_source_for(path, label)
        if source:
            comparison = make_comparison(source, path, output)
            if comparison:
                comparisons.append(comparison)
        page.locator("summary.filter-toggle").click()
        page.wait_for_timeout(160)
        page.locator("label[for='filter-mode-equipment']").click()
        page.locator(".mode-equipment-panel .filter-picker summary").nth(0).click()
        page.locator(".mode-equipment-panel .filter-picker summary").nth(1).click()
        page.wait_for_timeout(140)
        path = Path(screenshot(page, output / f"camera-lens-progressive-{label}.png"))
        screenshots.append(str(path))
        source = comparison_source_for(path, label)
        if source:
            comparison = make_comparison(source, path, output)
            if comparison:
                comparisons.append(comparison)

        page.goto(BASE_URL, wait_until="networkidle")
        first_card = page.locator(".photo-card").first
        before = page.url
        first_card.locator("a[href^='/photo/']").click()
        page.wait_for_url("**/photo/**")
        detail_opened = page.url != before and "/photo/" in page.url
        if not detail_opened:
            raise RuntimeError("Detail did not open by card link click")
        path = Path(screenshot(page, output / f"detail-opened-by-card-click-{label}.png"))
        screenshots.append(str(path))
        source = comparison_source_for(path, label)
        if source:
            comparison = make_comparison(source, path, output)
            if comparison:
                comparisons.append(comparison)
        context.close()
        browser.close()
    return screenshots, comparisons, panel_assessments


def detail_inspector_metrics(page, state_label: str) -> dict[str, Any]:
    return page.evaluate(
        """(stateLabel) => {
          const boxFor = (element) => {
            const box = element?.getBoundingClientRect?.();
            return box ? {width: box.width, height: box.height, left: box.left, right: box.right} : null;
          };
          const visible = (element) => {
            if (!element) return false;
            const box = element.getBoundingClientRect();
            const style = getComputedStyle(element);
            return style.display !== 'none' && style.visibility !== 'hidden' && box.width > 0 && box.height > 0;
          };
          const inspector = document.querySelector('[data-detail-inspector="true"]');
          const keywordPanel = document.querySelector('#keyword-panel');
          const reviewStage = document.querySelector('[data-review-stage="true"]');
          const metadata = document.querySelector('.photo-metadata');
          const addButton = document.querySelector('.keyword-add-button');
          const addButtonBox = boxFor(addButton);
          const addButtonVisibleText = [...(addButton?.children || [])]
            .filter((child) => !child.classList.contains('sr-only'))
            .map((child) => child.textContent.trim()).join('').trim();
          const groups = [...document.querySelectorAll('[data-inspector-group]')].map((group) => {
            const buttons = [...group.querySelectorAll('button')];
            return {
              label: group.getAttribute('aria-label'),
              count: buttons.length,
              selectedCount: buttons.filter((button) => button.getAttribute('aria-pressed') === 'true').length,
              scrollWidth: group.scrollWidth,
              clientWidth: group.clientWidth,
              activeCheckContent: buttons
                .filter((button) => button.getAttribute('aria-pressed') === 'true')
                .map((button) => getComputedStyle(button, '::after').content),
            };
          });
          const targets = [...document.querySelectorAll('[data-detail-inspector="true"] button, #keyword-panel button')]
            .filter(visible)
            .map((element) => ({
              className: element.className?.toString() || '',
              ariaLabel: element.getAttribute('aria-label'),
              ...boxFor(element),
            }));
          const footprints = [
            ...document.querySelectorAll('[data-detail-inspector="true"] button .icon, [data-detail-inspector="true"] button .swatch, .keyword-add-button .icon')
          ].filter(visible).map((element) => ({
            className: element.className?.toString() || element.tagName,
            ...boxFor(element),
          }));
          const chipLabels = [...document.querySelectorAll('.keyword-chip-label')].map((element) => {
            const style = getComputedStyle(element);
            return {
              text: element.textContent,
              title: element.getAttribute('title'),
              box: boxFor(element),
              scrollWidth: element.scrollWidth,
              clientWidth: element.clientWidth,
              whiteSpace: style.whiteSpace,
              overflowWrap: style.overflowWrap,
            };
          });
          return {
            stateLabel,
            viewport: {width: innerWidth, height: innerHeight},
            reviewStage: boxFor(reviewStage),
            inspector: boxFor(inspector),
            keywordPanel: boxFor(keywordPanel),
            metadata: boxFor(metadata),
            addButton: {
              ariaLabel: addButton?.getAttribute('aria-label'),
              title: addButton?.getAttribute('title'),
              visibleText: addButtonVisibleText,
              ...addButtonBox,
            },
            groups,
            targets,
            footprints,
            chipLabels,
            emptyText: document.querySelector('.keyword-empty')?.textContent.trim() || null,
            keywordMessage: document.querySelector('.keyword-message')?.textContent.trim() || '',
            photoTouchAction: getComputedStyle(document.querySelector('[data-review-image="true"]')).touchAction,
          };
        }""",
        state_label,
    )


def detail_inspector_failures(metrics: dict[str, Any]) -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    inspector_height = (metrics.get("inspector") or {}).get("height") or 0
    keyword_height = (metrics.get("keywordPanel") or {}).get("height") or 0
    label = metrics.get("stateLabel", "detail")
    if inspector_height > 196:
        failures.append(
            {
                "reason": "detail-editorial-rails-too-tall",
                "height": inspector_height,
                "state": label,
            }
        )
    if keyword_height > 230:
        failures.append(
            {"reason": "keyword-panel-too-tall", "height": keyword_height, "state": label}
        )
    add_button = metrics.get("addButton") or {}
    if (add_button.get("width") or 0) < 44 or (add_button.get("height") or 0) < 44:
        failures.append(
            {"reason": "keyword-add-hitbox-too-small", "button": add_button, "state": label}
        )
    if (add_button.get("width") or 0) > 56 or add_button.get("visibleText"):
        failures.append(
            {"reason": "keyword-add-still-dominates", "button": add_button, "state": label}
        )
    if add_button.get("ariaLabel") != "Adicionar keyword" or add_button.get("title") != "Adicionar":
        failures.append(
            {"reason": "keyword-add-label-or-title", "button": add_button, "state": label}
        )
    for group in metrics.get("groups", []):
        if group.get("selectedCount") != 1:
            failures.append(
                {"reason": "detail-group-selected-count", "group": group, "state": label}
            )
        if group.get("scrollWidth", 0) > group.get("clientWidth", 0) + 1:
            failures.append(
                {"reason": "detail-rail-horizontal-overflow", "group": group, "state": label}
            )
        if not all(content == '"✓"' for content in group.get("activeCheckContent", [])):
            failures.append(
                {"reason": "detail-selected-without-shape-marker", "group": group, "state": label}
            )
    for target in metrics.get("targets", []):
        if target.get("width", 0) < 44 or target.get("height", 0) < 44:
            failures.append({"reason": "detail-hitbox-too-small", "target": target, "state": label})
    for footprint in metrics.get("footprints", []):
        if footprint.get("width", 0) > 24 or footprint.get("height", 0) > 24:
            failures.append(
                {
                    "reason": "detail-visual-footprint-too-large",
                    "footprint": footprint,
                    "state": label,
                }
            )
    for label_state in metrics.get("chipLabels", []):
        if label_state.get("scrollWidth", 0) > label_state.get("clientWidth", 0) + 1:
            failures.append(
                {"reason": "keyword-chip-label-overflows", "chip": label_state, "state": label}
            )
        if (
            label_state.get("whiteSpace") != "normal"
            or label_state.get("overflowWrap") != "anywhere"
        ):
            failures.append(
                {"reason": "keyword-chip-wrap-not-controlled", "chip": label_state, "state": label}
            )
    return failures


def render_detail_inspector_states(
    playwright,
    output: Path,
    kinds_by_id: dict[str, str],
) -> dict[str, Any]:
    ids_by_kind = {kind: photo_id for photo_id, kind in kinds_by_id.items()}
    state_specs = (
        ("sem-keywords", ids_by_kind["raw_only"], None),
        ("varias-keywords", ids_by_kind["raw_jpeg_pair"], None),
        ("erro-keywords", ids_by_kind["error_xmp"], None),
        ("press-foco", ids_by_kind["raw_jpeg_pair"], "press-focus"),
        ("metadata-longa", ids_by_kind["long_metadata"], None),
    )
    screenshots: list[str] = []
    comparisons: list[str] = []
    metrics: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for viewport_label, viewport, is_mobile in (
        ("desktop", {"width": 1440, "height": 1000}, False),
        ("iphone", {"width": 390, "height": 844}, True),
    ):
        browser = playwright.chromium.launch(
            executable_path="/usr/bin/google-chrome",
            headless=True,
            args=["--no-sandbox"],
        )
        context = browser.new_context(
            viewport=viewport,
            is_mobile=is_mobile,
            has_touch=is_mobile,
            device_scale_factor=3 if is_mobile else 1,
        )
        page = context.new_page()
        try:
            for state_name, photo_id, modifier in state_specs:
                page.goto(f"{BASE_URL}/photo/{photo_id}", wait_until="networkidle")
                page.wait_for_function(
                    "document.querySelector('[data-review-stage=\"true\"]')?.dataset.reviewLayout === 'ready'",
                    timeout=10_000,
                )
                if modifier == "press-focus":
                    page.locator(".keyword-add-form input[name='keyword']").focus()
                    page.locator(".keyword-add-button").evaluate(
                        "button => button.classList.add('is-pressed')"
                    )
                    page.locator("#control-rating-3").evaluate(
                        "button => button.classList.add('is-pressed')"
                    )
                    page.wait_for_timeout(120)
                state_label = f"{state_name}-{viewport_label}"
                measured = detail_inspector_metrics(page, state_label)
                metrics.append(measured)
                failures.extend(detail_inspector_failures(measured))
                path = Path(screenshot(page, output / f"detail-inspector-{state_label}.png"))
                screenshots.append(str(path))
                comparison = make_comparison(
                    TASK_STATIC_SCREENSHOTS["detail_inspector_rejected"], path, output
                )
                if comparison:
                    comparisons.append(comparison)
        finally:
            context.close()
            browser.close()
    return {
        "screenshots": screenshots,
        "comparisons": comparisons,
        "metrics": metrics,
        "failures": failures,
    }


def wait_for_review_layout(page) -> None:
    page.wait_for_function(
        "document.querySelector('[data-review-stage=\"true\"]')?.dataset.reviewLayout === 'ready'",
        timeout=10_000,
    )


def open_recipe_disclosure(page, channel: str | None = None) -> None:
    panel = page.locator("#recipe-panel")
    if panel.get_attribute("open") is None:
        panel.locator(":scope > summary").click()
    if channel is not None:
        disclosure = page.locator(f"[data-recipe-channel='{channel}']")
        if disclosure.get_attribute("open") is None:
            disclosure.locator(":scope > summary").click()
    page.wait_for_timeout(120)


def close_recipe_disclosure(page) -> None:
    panel = page.locator("#recipe-panel")
    if panel.get_attribute("open") is not None:
        panel.locator(":scope > summary").click()
        page.wait_for_timeout(100)


def position_full_tree_composition(page, *, expanded: bool, is_mobile: bool) -> None:
    if expanded:
        page.evaluate(
            """() => {
              const panel = document.querySelector('#recipe-panel');
              window.scrollTo(0, Math.max(0, panel.offsetTop - 300));
            }"""
        )
    elif is_mobile:
        page.evaluate("window.scrollTo(0, 0)")
    else:
        page.evaluate(
            """() => {
              const inspector = document.querySelector('[data-detail-inspector="true"]');
              window.scrollTo(0, Math.max(0, inspector.offsetTop - 250));
            }"""
        )
    page.wait_for_timeout(120)


def full_tree_recipe_metrics(page, label: str) -> dict[str, Any]:
    return page.evaluate(
        """(label) => {
          const visible = (element) => {
            if (!element) return false;
            for (const details of element.closest?.('details:not([open])')
              ? [...document.querySelectorAll('details:not([open])')].filter((item) => item.contains(element))
              : []) {
              const disclosureSummary = details.querySelector(':scope > summary');
              if (!disclosureSummary?.contains(element)) return false;
            }
            const box = element.getBoundingClientRect();
            const style = getComputedStyle(element);
            return style.display !== 'none' && style.visibility !== 'hidden' &&
              box.width > 0 && box.height > 0;
          };
          const boxFor = (element) => {
            const box = element?.getBoundingClientRect?.();
            if (!box) return null;
            return {top: box.top, bottom: box.bottom, width: box.width, height: box.height};
          };
          const panel = document.querySelector('#recipe-panel');
          const summary = panel?.querySelector(':scope > summary');
          const photograph = document.querySelector('[data-review-image="true"]');
          const topbar = document.querySelector('.review-topbar');
          const keywords = document.querySelector('#keyword-panel');
          const metadata = document.querySelector('.photo-metadata');
          const visibleHeight = (element) => {
            const box = element?.getBoundingClientRect?.();
            if (!box) return 0;
            return Math.max(0, Math.min(innerHeight, box.bottom) - Math.max(0, box.top));
          };
          const topbarStyle = topbar ? getComputedStyle(topbar) : null;
          const targets = [...panel.querySelectorAll('summary, button, select, input:not([type="hidden"])')]
            .filter(visible)
            .map((element) => ({
              tag: element.tagName,
              name: element.getAttribute('name'),
              className: element.className?.toString() || '',
              text: element.textContent.trim().slice(0, 80),
              ...boxFor(element),
            }));
          const visibleFormControls = targets.filter((target) =>
            ['BUTTON', 'SELECT', 'INPUT'].includes(target.tag)
          );
          return {
            label,
            viewport: {width: innerWidth, height: innerHeight},
            panelOpen: panel?.open === true,
            summaryText: summary?.textContent.trim() || '',
            summary: boxFor(summary),
            photograph: boxFor(photograph),
            photographVisibleHeight: visibleHeight(photograph),
            topbarStyle: topbarStyle ? {
              backgroundColor: topbarStyle.backgroundColor,
              backdropFilter: topbarStyle.backdropFilter,
            } : null,
            keywords: boxFor(keywords),
            metadata: boxFor(metadata),
            visibleChannels: [...panel.querySelectorAll('[data-recipe-channel][open]')]
              .filter(visible).map((channel) => channel.dataset.recipeChannel),
            visibleFormControls,
            targets,
          };
        }""",
        label,
    )


def full_tree_recipe_failures(
    metrics: dict[str, Any], *, composition: bool
) -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    label = metrics["label"]
    if (metrics.get("summary") or {}).get("height", 0) < 44:
        failures.append({"reason": "recipe-summary-hitbox-too-small", "state": label})
    if len(metrics.get("visibleChannels", [])) > 1:
        failures.append(
            {
                "reason": "multiple-recipe-channels-open",
                "state": label,
                "channels": metrics["visibleChannels"],
            }
        )
    topbar_style = metrics.get("topbarStyle") or {}
    if topbar_style.get("backdropFilter") not in (None, "none"):
        failures.append(
            {
                "reason": "detail-topbar-uses-glass-blur",
                "state": label,
                "backdropFilter": topbar_style["backdropFilter"],
            }
        )
    if topbar_style.get("backgroundColor", "").startswith("rgba("):
        failures.append(
            {
                "reason": "detail-topbar-is-translucent",
                "state": label,
                "backgroundColor": topbar_style["backgroundColor"],
            }
        )
    for target in metrics.get("targets", []):
        if target.get("height", 0) < 44 or target.get("width", 0) < 44:
            failures.append(
                {"reason": "recipe-hit-target-too-small", "state": label, "target": target}
            )
    if composition:
        if metrics.get("panelOpen"):
            failures.append({"reason": "recipe-not-collapsed-in-composition", "state": label})
        if metrics.get("visibleFormControls"):
            failures.append(
                {
                    "reason": "recipe-controls-visible-while-collapsed",
                    "state": label,
                    "controls": metrics["visibleFormControls"],
                }
            )
        viewport_height = metrics["viewport"]["height"]
        if metrics.get("photographVisibleHeight", 0) < 96:
            failures.append({"reason": "photograph-not-present-in-composition", "state": label})
        if (metrics.get("keywords") or {}).get("top", viewport_height) >= viewport_height:
            failures.append({"reason": "keywords-buried-by-recipe", "state": label})
        if (metrics.get("metadata") or {}).get("top", viewport_height) >= viewport_height:
            failures.append({"reason": "metadata-start-not-visible", "state": label})
    return failures


def capture_full_tree_state(
    playwright,
    output: Path,
    photo_id: str,
    *,
    state: str,
    channel: str | None,
) -> tuple[list[dict[str, str]], list[dict[str, Any]], list[dict[str, Any]]]:
    screenshots: list[dict[str, str]] = []
    metrics: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for viewport_label, viewport, is_mobile in (
        ("iphone", {"width": 390, "height": 844}, True),
        ("desktop", {"width": 1440, "height": 1000}, False),
    ):
        browser = playwright.chromium.launch(
            executable_path="/usr/bin/google-chrome",
            headless=True,
            args=["--no-sandbox"],
        )
        context = browser.new_context(
            viewport=viewport,
            is_mobile=is_mobile,
            has_touch=is_mobile,
            device_scale_factor=3 if is_mobile else 1,
        )
        page = context.new_page()
        try:
            page.goto(f"{BASE_URL}/photo/{photo_id}", wait_until="networkidle")
            wait_for_review_layout(page)
            if channel is None:
                close_recipe_disclosure(page)
            else:
                open_recipe_disclosure(page, channel)
            if state == "detail" and channel is None and not is_mobile:
                initial = full_tree_recipe_metrics(page, "detail-desktop-initial")
                metrics.append(initial)
                failures.extend(full_tree_recipe_failures(initial, composition=False))
                if initial.get("photographVisibleHeight", 0) < viewport["height"] * 0.75:
                    failures.append(
                        {
                            "reason": "photograph-not-dominant-in-initial-desktop-viewport",
                            "state": initial["label"],
                            "photographVisibleHeight": initial.get("photographVisibleHeight", 0),
                        }
                    )
                initial_path = output / "full-tree-detail-desktop-initial.png"
                screenshot(page, initial_path)
                screenshots.append(
                    {
                        "label": "detail · desktop · initial viewport",
                        "path": str(initial_path),
                    }
                )
            position_full_tree_composition(page, expanded=channel is not None, is_mobile=is_mobile)
            measured = full_tree_recipe_metrics(page, f"{state}-{viewport_label}")
            metrics.append(measured)
            failures.extend(full_tree_recipe_failures(measured, composition=channel is None))
            path = output / f"full-tree-{state}-{viewport_label}.png"
            screenshot(page, path)
            screenshots.append(
                {
                    "label": f"{state} · {viewport_label}",
                    "path": str(path),
                }
            )
        finally:
            context.close()
            browser.close()
    return screenshots, metrics, failures


def exercise_recipe_route(
    playwright,
    photo_id: str,
    *,
    channel: str,
) -> dict[str, Any]:
    browser = playwright.chromium.launch(
        executable_path="/usr/bin/google-chrome",
        headless=True,
        args=["--no-sandbox"],
    )
    context = browser.new_context(
        viewport={"width": 390, "height": 844},
        is_mobile=True,
        has_touch=True,
        device_scale_factor=3,
    )
    page = context.new_page()
    try:
        page.goto(f"{BASE_URL}/photo/{photo_id}", wait_until="networkidle")
        wait_for_review_layout(page)
        open_recipe_disclosure(page, channel)
        if channel == "hdr":
            page.locator("[data-recipe-channel='hdr'] select[name='hdr_enabled']").select_option(
                "1"
            )
        route = f"/recipe/{channel}"
        with page.expect_response(
            lambda response: route in response.url and response.request.method == "POST"
        ) as response_info:
            submit = page.locator(f"#recipe-{channel}-submit")
            submit.focus()
            submit.press("Enter")
        response = response_info.value
        page.locator(".recipe-message.status-success").wait_for(state="visible")
        return {
            "route": route,
            "status": response.status,
            "message": page.locator(".recipe-message.status-success").inner_text(),
            "panelOpen": page.locator("#recipe-panel").get_attribute("open") is not None,
            "channelOpen": page.locator(f"[data-recipe-channel='{channel}']").get_attribute("open")
            is not None,
            "focusAfterSwap": page.evaluate(
                "channel => document.activeElement?.id === `recipe-${channel}-submit`", channel
            ),
        }
    finally:
        context.close()
        browser.close()


def render_full_tree_recipe_states(
    playwright,
    output: Path,
    kinds_by_id: dict[str, str],
    library: Path,
) -> dict[str, Any]:
    ids_by_kind = {kind: photo_id for photo_id, kind in kinds_by_id.items()}
    photo_id = ids_by_kind["raw_jpeg_pair"]
    protected_media = (
        library / "2026.07/_DSF6135.RAF",
        library / "2026.07/_DSF6135.JPG",
    )
    protected_before = file_set_evidence(protected_media)
    screenshots: list[dict[str, str]] = []
    metrics: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []

    state_screenshots, state_metrics, state_failures = capture_full_tree_state(
        playwright,
        output,
        photo_id,
        state="neutral",
        channel=None,
    )
    screenshots.extend(state_screenshots)
    metrics.extend(state_metrics)
    failures.extend(state_failures)

    fp2_path = library / "2026.07/_DSF6135.FP2"
    shutil.copy2(FUJI_FP2_FIXTURE, fp2_path)
    route_mutations = [exercise_recipe_route(playwright, photo_id, channel="fuji")]
    state_screenshots, state_metrics, state_failures = capture_full_tree_state(
        playwright,
        output,
        photo_id,
        state="fuji",
        channel="fuji",
    )
    screenshots.extend(state_screenshots)
    metrics.extend(state_metrics)
    failures.extend(state_failures)

    route_mutations.append(exercise_recipe_route(playwright, photo_id, channel="hdr"))
    state_screenshots, state_metrics, state_failures = capture_full_tree_state(
        playwright,
        output,
        photo_id,
        state="hdr",
        channel="hdr",
    )
    screenshots.extend(state_screenshots)
    metrics.extend(state_metrics)
    failures.extend(state_failures)

    main_screenshots, main_metrics, main_failures = capture_full_tree_state(
        playwright,
        output,
        photo_id,
        state="detail",
        channel=None,
    )
    screenshots.extend(main_screenshots)
    metrics.extend(main_metrics)
    failures.extend(main_failures)

    protected_after = file_set_evidence(protected_media)
    protected_unchanged = protected_before == protected_after
    if not protected_unchanged:
        failures.append({"reason": "raw-or-jpeg-mutated-in-disposable-library"})
    if not all(item["status"] == 200 for item in route_mutations):
        failures.append({"reason": "recipe-route-mutation-failed", "routes": route_mutations})
    if not all(item["panelOpen"] and item["channelOpen"] for item in route_mutations):
        failures.append(
            {"reason": "recipe-success-did-not-preserve-context", "routes": route_mutations}
        )
    if not all(item["focusAfterSwap"] for item in route_mutations):
        failures.append(
            {"reason": "recipe-success-did-not-restore-keyboard-focus", "routes": route_mutations}
        )

    contact_order = [
        next(item for item in screenshots if item["label"] == "detail · iphone"),
        next(item for item in screenshots if item["label"] == "detail · desktop"),
        next(item for item in screenshots if item["label"] == "neutral · iphone"),
        next(item for item in screenshots if item["label"] == "neutral · desktop"),
        next(item for item in screenshots if item["label"] == "fuji · iphone"),
        next(item for item in screenshots if item["label"] == "fuji · desktop"),
        next(item for item in screenshots if item["label"] == "hdr · iphone"),
        next(item for item in screenshots if item["label"] == "hdr · desktop"),
    ]
    contact_sheet = make_full_tree_contact_sheet(output, contact_order)
    return {
        "photoId": photo_id,
        "screenshots": screenshots,
        "contactSheet": contact_sheet,
        "metrics": metrics,
        "routeMutations": route_mutations,
        "disposableProtectedMediaBefore": protected_before,
        "disposableProtectedMediaAfter": protected_after,
        "disposableProtectedMediaUnchanged": protected_unchanged,
        "fp2After": file_evidence(fp2_path),
        "xmpAfter": file_evidence(library / "2026.07/_DSF6135.xmp"),
        "failures": failures,
    }


def measure_filter_targets(playwright) -> dict[str, Any]:
    active_query = (
        "?flag=pick&min_rating=3&gps=present&start=2026-01-01&end=2026-12-31"
        "&camera=FUJIFILM+X-T5&lens=XF33mmF1.4+R+LM+WR"
    )
    measurements: dict[str, Any] = {}
    for label, viewport, is_mobile in (
        ("desktop", {"width": 1440, "height": 1000}, False),
        ("iphone", {"width": 390, "height": 844}, True),
    ):
        browser = playwright.chromium.launch(
            executable_path="/usr/bin/google-chrome",
            headless=True,
            args=["--no-sandbox"],
        )
        context = browser.new_context(
            viewport=viewport,
            is_mobile=is_mobile,
            has_touch=is_mobile,
            device_scale_factor=3 if is_mobile else 1,
        )
        page = context.new_page()
        page.goto(f"{BASE_URL}/{active_query}", wait_until="networkidle")
        measurements[label] = page.evaluate(
            """() => [...document.querySelectorAll('.active-filter-chip, .active-filters-clear, .filter-clear-compact, .filter-mode-tab, .filter-choice, .date-choice, .date-breadcrumb-step')]
              .map((element) => {
                const box = element.getBoundingClientRect();
                const style = getComputedStyle(element);
                return {
                  className: element.className?.toString() || '',
                  text: element.textContent.trim(),
                  visible: style.display !== 'none' && style.visibility !== 'hidden' && box.width > 0 && box.height > 0,
                  width: box.width,
                  height: box.height,
                  outlineOffset: style.outlineOffset,
                };
              })"""
        )
        context.close()
        browser.close()
    failures = [
        {"surface": surface, **target}
        for surface, targets in measurements.items()
        for target in targets
        if target["visible"] and (target["width"] < 44 or target["height"] < 44)
    ]
    measurements["failures"] = failures
    return measurements


def wait_for_masonry(page, expected_count: int | None = None) -> None:
    page.wait_for_function(
        """(expectedCount) => {
          const gallery = document.querySelector('[data-masonry-gallery="true"]');
          if (!gallery || gallery.dataset.masonryLayout !== 'ready') return false;
          if (expectedCount === null) return true;
          return gallery.dataset.masonryCount === String(expectedCount);
        }""",
        arg=expected_count,
        timeout=10_000,
    )


def collect_masonry_geometry(page, label: str) -> dict[str, Any]:
    return page.evaluate(
        """(label) => {
          const gallery = document.querySelector('[data-masonry-gallery="true"]');
          const galleryBox = gallery.getBoundingClientRect();
          const style = getComputedStyle(gallery);
          const gap = Number.parseFloat(gallery.dataset.masonryGap || style.rowGap || style.gap || '0') || 0;
          const cards = [...gallery.querySelectorAll(':scope > .photo-card')].map((card, index) => {
            const box = card.getBoundingClientRect();
            const link = card.querySelector('a[href^="/photo/"]');
            return {
              index,
              id: card.id,
              href: link?.getAttribute('href') || '',
              text: link?.textContent.trim() || '',
              left: box.left - galleryBox.left,
              right: box.right - galleryBox.left,
              top: box.top - galleryBox.top,
              bottom: box.bottom - galleryBox.top,
              width: box.width,
              height: box.height,
              column: Number.parseInt(card.dataset.masonryColumn || '0', 10),
            };
          });
          const failures = [];
          for (let first = 0; first < cards.length; first += 1) {
            for (let second = first + 1; second < cards.length; second += 1) {
              const a = cards[first];
              const b = cards[second];
              const overlapX = a.left < b.right - 0.5 && b.left < a.right - 0.5;
              const overlapY = a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5;
              if (overlapX && overlapY) failures.push({reason: 'overlap', first: a.id, second: b.id});
            }
          }
          const maxBottom = cards.reduce((value, card) => Math.max(value, card.bottom), 0);
          if (galleryBox.height + 0.5 < maxBottom) {
            failures.push({reason: 'container-too-short', containerHeight: galleryBox.height, maxBottom});
          }
          const columns = [...new Set(cards.map((card) => Math.round(card.left)))].sort((a, b) => a - b);
          const columnBottoms = new Map(columns.map((left) => [left, 0]));
          for (const card of cards) {
            const expectedTop = Math.min(...columnBottoms.values());
            if (card.top - expectedTop > gap + 1.5) {
              failures.push({
                reason: 'fillable-vertical-hole',
                card: card.id,
                top: card.top,
                expectedTop,
                gap,
              });
            }
            const columnLeft = columns.reduce((best, left) => (
              Math.abs(left - card.left) < Math.abs(best - card.left) ? left : best
            ), columns[0] || 0);
            columnBottoms.set(columnLeft, card.bottom + gap);
          }
          return {
            label,
            layout: gallery.dataset.masonryLayout,
            columns: Number.parseInt(gallery.dataset.masonryColumns || '0', 10),
            gap,
            gallery: {width: galleryBox.width, height: galleryBox.height},
            domOrder: cards.map((card) => card.id),
            hrefs: cards.map((card) => card.href),
            cards,
            failures,
          };
        }""",
        label,
    )


def measure_masonry_geometry(playwright) -> dict[str, Any]:
    snapshots: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for label, viewport, is_mobile in (
        ("desktop", {"width": 1440, "height": 1000}, False),
        ("iphone", {"width": 390, "height": 844}, True),
    ):
        browser = playwright.chromium.launch(
            executable_path="/usr/bin/google-chrome",
            headless=True,
            args=["--no-sandbox"],
        )
        context = browser.new_context(
            viewport=viewport,
            is_mobile=is_mobile,
            has_touch=is_mobile,
            device_scale_factor=3 if is_mobile else 1,
        )
        page = context.new_page()
        try:
            page.goto(BASE_URL, wait_until="networkidle")
            wait_for_masonry(page)
            first = collect_masonry_geometry(page, f"{label}-initial")
            snapshots.append(first)
            failures.extend({"surface": first["label"], **failure} for failure in first["failures"])

            initial_count = len(first["cards"])
            page.locator(".page-sentinel").scroll_into_view_if_needed(timeout=10_000)
            page.wait_for_function(
                "count => document.querySelectorAll('.photo-card').length > count",
                arg=initial_count,
                timeout=10_000,
            )
            appended_count = page.locator(".photo-card").count()
            wait_for_masonry(page, appended_count)
            appended = collect_masonry_geometry(page, f"{label}-after-htmx-append")
            snapshots.append(appended)
            failures.extend(
                {"surface": appended["label"], **failure} for failure in appended["failures"]
            )
            if appended["domOrder"][: len(first["domOrder"])] != first["domOrder"]:
                failures.append(
                    {
                        "surface": appended["label"],
                        "reason": "dom-order-changed-after-append",
                        "before": first["domOrder"],
                        "after": appended["domOrder"],
                    }
                )
            if appended["hrefs"][: len(first["hrefs"])] != first["hrefs"]:
                failures.append(
                    {
                        "surface": appended["label"],
                        "reason": "hrefs-changed-after-append",
                        "before": first["hrefs"],
                        "after": appended["hrefs"],
                    }
                )

            page.set_viewport_size(
                {"width": 820 if is_mobile else 1180, "height": viewport["height"]}
            )
            wait_for_masonry(page, appended_count)
            resized = collect_masonry_geometry(page, f"{label}-after-resize")
            snapshots.append(resized)
            failures.extend(
                {"surface": resized["label"], **failure} for failure in resized["failures"]
            )
        finally:
            context.close()
            browser.close()
    return {"snapshots": snapshots, "failures": failures}


def measure_detail_geometry(page, kind: str, photo_id: str) -> dict[str, Any]:
    page.goto(f"{BASE_URL}/photo/{photo_id}", wait_until="networkidle")
    page.wait_for_function(
        """() => {
          const stage = document.querySelector('[data-review-stage="true"]');
          return stage && stage.dataset.reviewLayout === 'ready';
        }""",
        timeout=10_000,
    )
    return page.evaluate(
        """(kind) => {
          const stage = document.querySelector('[data-review-stage="true"]');
          const image = stage.querySelector('[data-review-image="true"]');
          const topbar = document.querySelector('.review-topbar');
          const stageBox = stage.getBoundingClientRect();
          const imageBox = image.getBoundingClientRect();
          const topbarBox = topbar.getBoundingClientRect();
          const aspect = Number(image.getAttribute('width')) / Number(image.getAttribute('height'));
          const maxHeight = window.innerHeight - topbarBox.height;
          const widthFirstHeight = stageBox.width / aspect;
          const heightLimited = widthFirstHeight > maxHeight + 1;
          const failures = [];
          if (!heightLimited && Math.abs(imageBox.width - stageBox.width) > 1.5) {
            failures.push({reason: 'image-did-not-use-full-width', imageWidth: imageBox.width, stageWidth: stageBox.width});
          }
          if (heightLimited && Math.abs(imageBox.height - maxHeight) > 2) {
            failures.push({reason: 'height-limited-image-did-not-fill-useful-height', imageHeight: imageBox.height, maxHeight});
          }
          const renderedAspect = imageBox.width / imageBox.height;
          if (Math.abs(renderedAspect - aspect) > 0.01) {
            failures.push({reason: 'aspect-ratio-not-preserved', renderedAspect, aspect});
          }
          if (imageBox.width - stageBox.width > 1 || imageBox.height - maxHeight > 2) {
            failures.push({reason: 'image-overflowed-stage-or-viewport'});
          }
          return {
            kind,
            stage: {width: stageBox.width, height: stageBox.height},
            image: {width: imageBox.width, height: imageBox.height},
            aspect,
            maxHeight,
            heightLimited,
            failures,
          };
        }""",
        kind,
    )


def render_detail_orientations(
    playwright,
    output: Path,
    kinds_by_id: dict[str, str],
) -> dict[str, Any]:
    target_kinds = {
        "landscape": "raw_jpeg_pair",
        "portrait": "edit_jpeg",
        "panorama": "panorama_jpeg",
    }
    ids_by_kind = {kind: photo_id for photo_id, kind in kinds_by_id.items()}
    screenshots: list[str] = []
    comparisons: list[str] = []
    measurements: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for viewport_label, viewport, is_mobile in (
        ("desktop", {"width": 1440, "height": 1000}, False),
        ("iphone", {"width": 390, "height": 844}, True),
    ):
        browser = playwright.chromium.launch(
            executable_path="/usr/bin/google-chrome",
            headless=True,
            args=["--no-sandbox"],
        )
        context = browser.new_context(
            viewport=viewport,
            is_mobile=is_mobile,
            has_touch=is_mobile,
            device_scale_factor=3 if is_mobile else 1,
        )
        page = context.new_page()
        try:
            for orientation, kind in target_kinds.items():
                photo_id = ids_by_kind[kind]
                measurement = measure_detail_geometry(
                    page, f"{orientation}-{viewport_label}", photo_id
                )
                measurements.append(measurement)
                failures.extend(
                    {"surface": measurement["kind"], **failure}
                    for failure in measurement["failures"]
                )
                path = Path(screenshot(page, output / f"detail-{orientation}-{viewport_label}.png"))
                screenshots.append(str(path))
                if orientation == "portrait" and viewport_label == "iphone":
                    comparison = make_comparison(
                        TASK_STATIC_SCREENSHOTS["detail_portrait_rejected"], path, output
                    )
                    if comparison:
                        comparisons.append(comparison)
        finally:
            context.close()
            browser.close()
    return {
        "screenshots": screenshots,
        "comparisons": comparisons,
        "measurements": measurements,
        "failures": failures,
    }


def check_filter_composition(playwright) -> dict[str, Any]:
    browser = playwright.chromium.launch(
        executable_path="/usr/bin/google-chrome",
        headless=True,
        args=["--no-sandbox"],
    )
    context = browser.new_context(
        viewport={"width": 390, "height": 844},
        is_mobile=True,
        has_touch=True,
        device_scale_factor=3,
    )
    page = context.new_page()
    failures: list[dict[str, Any]] = []
    try:
        page.goto(BASE_URL, wait_until="networkidle")
        if page.locator("summary.filter-toggle").count() != 1:
            page.reload(wait_until="networkidle")
        if page.locator("summary.filter-toggle").count() != 1:
            return {
                "initialUrl": page.url,
                "draftUrl": page.url,
                "draftState": {},
                "appliedUrl": page.url,
                "postApplyDraftUrl": page.url,
                "postApplyDraftState": {},
                "failures": [
                    {
                        "reason": "filter-toggle-missing-before-composition-check",
                        "url": page.url,
                        "body": page.locator("body").inner_text(timeout=2_000)[:500],
                    }
                ],
            }
        page.locator("summary.filter-toggle").click()
        initial_url = page.url
        page.locator("label.filter-choice:has(input[name='flag'][value='pick'])").click()
        page.locator("label[for='filter-mode-stars']").click()
        page.locator("label.filter-choice:has(input[name='min_rating'][value='3'])").click()
        page.locator("label[for='filter-mode-gps']").click()
        page.locator("label.filter-choice:has(input[name='gps'][value='present'])").click()
        draft_url = page.url
        draft_state = page.evaluate(
            """() => ({
              panelOpen: document.querySelector('.filter-disclosure')?.open === true,
              selected: [...document.querySelectorAll('.filter-choice[data-selected="true"] input')]
                .map((input) => [input.name, input.value]),
            })"""
        )
        if draft_url != initial_url:
            failures.append({"reason": "filter-choice-navigated-before-apply", "url": draft_url})
        expected_draft = [["flag", "pick"], ["min_rating", "3"], ["gps", "present"]]
        if not draft_state["panelOpen"]:
            failures.append({"reason": "filter-panel-closed-before-apply"})
        if draft_state["selected"] != expected_draft:
            failures.append(
                {
                    "reason": "draft-selected-state-mismatch",
                    "expected": expected_draft,
                    "actual": draft_state["selected"],
                }
            )
        page.locator("button.filter-submit").click()
        page.wait_for_load_state("networkidle")
        applied_url = page.url
        applied_query = parse_qs(urlparse(page.url).query)
        for name, value in expected_draft:
            if applied_query.get(name) != [value]:
                failures.append(
                    {
                        "reason": "applied-query-missing-draft",
                        "name": name,
                        "expected": value,
                        "actual": applied_query.get(name),
                    }
                )
        page.locator("summary.filter-toggle").click()
        page.locator("label[for='filter-mode-editorial']").click()
        page.locator("label.filter-choice:has(input[name='flag'][value='reject'])").click()
        post_apply_draft_url = page.url
        post_apply_draft_state = page.evaluate(
            """() => ({
              panelOpen: document.querySelector('.filter-disclosure')?.open === true,
              selected: [...document.querySelectorAll('.filter-choice[data-selected="true"] input')]
                .map((input) => [input.name, input.value]),
            })"""
        )
        if post_apply_draft_url != applied_url:
            failures.append(
                {
                    "reason": "post-apply-draft-navigated-before-apply",
                    "before": applied_url,
                    "after": post_apply_draft_url,
                }
            )
        if not post_apply_draft_state["panelOpen"]:
            failures.append({"reason": "post-apply-draft-panel-closed"})
        if ["flag", "reject"] not in post_apply_draft_state["selected"]:
            failures.append(
                {
                    "reason": "post-apply-draft-selected-state-mismatch",
                    "actual": post_apply_draft_state["selected"],
                }
            )
        return {
            "initialUrl": initial_url,
            "draftUrl": draft_url,
            "draftState": draft_state,
            "appliedUrl": applied_url,
            "postApplyDraftUrl": post_apply_draft_url,
            "postApplyDraftState": post_apply_draft_state,
            "failures": failures,
        }
    finally:
        context.close()
        browser.close()


def run_keyword_editor_and_filter_probe(playwright, engine: str, output: Path) -> dict[str, Any]:
    browser = launch_browser(playwright, engine, output)
    context = browser.new_context(
        viewport={"width": 390, "height": 844},
        is_mobile=True,
        has_touch=True,
        device_scale_factor=3,
    )
    page = context.new_page()
    failures: list[dict[str, Any]] = []
    try:
        page.goto(BASE_URL, wait_until="networkidle")
        page.locator("summary.filter-toggle").click()
        page.locator("label[for='filter-mode-keywords']").click()
        page.locator(".mode-keywords-panel .filter-picker summary").click()
        keyword_input = page.locator("#keyword-filter-input")
        keyword_input.fill("old-cars")
        draft_url = page.url
        trigger_value = page.locator(".mode-keywords-panel .filter-trigger-value").first
        if trigger_value.text_content() != "old-cars":
            failures.append(
                {
                    "reason": "keyword-draft-trigger-not-updated",
                    "value": trigger_value.text_content(),
                }
            )
        if draft_url != f"{BASE_URL}/":
            failures.append({"reason": "keyword-filter-navigated-before-apply", "url": draft_url})
        page.locator("button.filter-submit").click()
        page.wait_for_load_state("networkidle")
        filtered_query = parse_qs(urlparse(page.url).query)
        filtered_count = page.locator(".result-count-number").first.text_content()
        if filtered_query.get("keyword") != ["old-cars"]:
            failures.append({"reason": "keyword-query-not-applied", "query": filtered_query})
        if filtered_count != "1":
            failures.append({"reason": "keyword-filter-count", "count": filtered_count})

        page.goto(BASE_URL, wait_until="networkidle")
        pano_link = page.locator(".photo-card a", has_text="PANO.JPG").first
        pano_link.click()
        page.wait_for_load_state("networkidle")
        add_button_state = page.locator(".keyword-add-button").evaluate(
            """(button) => {
              const box = button.getBoundingClientRect();
              const visibleText = [...button.children]
                .filter((child) => !child.classList.contains('sr-only'))
                .map((child) => child.textContent.trim()).join('').trim();
              return {
                ariaLabel: button.getAttribute('aria-label'),
                title: button.getAttribute('title'),
                width: box.width,
                height: box.height,
                visibleText,
              };
            }"""
        )
        if add_button_state["width"] < 44 or add_button_state["height"] < 44:
            failures.append({"reason": "keyword-add-target-too-small", "state": add_button_state})
        if add_button_state["width"] > 56 or add_button_state["visibleText"]:
            failures.append({"reason": "keyword-add-action-dominates", "state": add_button_state})
        if (
            add_button_state["ariaLabel"] != "Adicionar keyword"
            or add_button_state["title"] != "Adicionar"
        ):
            failures.append({"reason": "keyword-add-accessible-name", "state": add_button_state})

        enter_keyword = f"{engine}-beaches"
        trailing_keyword = f"{engine}-trailing-action"
        keyword_input = page.locator(".keyword-add-form input[name='keyword']")
        keyword_input.fill(enter_keyword)
        keyword_input.press("Enter")
        page.wait_for_selector(f".keyword-chip:has-text('{enter_keyword}')", timeout=10_000)
        enter_added_state = page.evaluate(
            """(keyword) => {
              const chip = [...document.querySelectorAll('.keyword-chip')]
                .find((element) => element.textContent.includes(keyword));
              const button = chip?.querySelector('button');
              const box = button?.getBoundingClientRect();
              return {
                chipText: chip?.textContent.trim() || null,
                removeWidth: box?.width || 0,
                removeHeight: box?.height || 0,
                message: document.querySelector('.keyword-message')?.textContent.trim() || '',
              };
            }""",
            enter_keyword,
        )
        if enter_added_state["removeWidth"] < 44 or enter_added_state["removeHeight"] < 44:
            failures.append(
                {"reason": "keyword-remove-target-too-small", "state": enter_added_state}
            )
        if "Keyword adicionada" not in enter_added_state["message"]:
            failures.append(
                {"reason": "keyword-enter-add-success-message", "state": enter_added_state}
            )
        page.locator(f".keyword-chip:has-text('{enter_keyword}') button").click()
        page.wait_for_function(
            "keyword => !([...document.querySelectorAll('.keyword-chip')]"
            ".some((chip) => chip.textContent.includes(keyword)))",
            arg=enter_keyword,
        )
        removed_count = page.locator(f".keyword-chip:has-text('{enter_keyword}')").count()
        if removed_count != 0:
            failures.append({"reason": "keyword-chip-still-present-after-remove"})

        keyword_input.fill(trailing_keyword)
        page.locator(".keyword-add-button").click()
        page.wait_for_selector(f".keyword-chip:has-text('{trailing_keyword}')", timeout=10_000)
        trailing_added_state = page.evaluate(
            """(keyword) => ({
              chipPresent: [...document.querySelectorAll('.keyword-chip')]
                .some((chip) => chip.textContent.includes(keyword)),
              message: document.querySelector('.keyword-message')?.textContent.trim() || '',
            })""",
            trailing_keyword,
        )
        if not trailing_added_state["chipPresent"]:
            failures.append({"reason": "keyword-trailing-action-did-not-add"})
        if "Keyword adicionada" not in trailing_added_state["message"]:
            failures.append(
                {"reason": "keyword-trailing-add-success-message", "state": trailing_added_state}
            )
        return {
            "engine": engine,
            "filteredQuery": filtered_query,
            "filteredResultCount": filtered_count,
            "addButtonState": add_button_state,
            "enterAddedState": enter_added_state,
            "trailingAddedState": trailing_added_state,
            "removedCount": removed_count,
            "failures": failures,
        }
    finally:
        context.close()
        browser.close()


def run_applied_filter_chip_probe(playwright, engine: str, output: Path) -> dict[str, Any]:
    browser = launch_browser(playwright, engine, output)
    context = browser.new_context(
        viewport={"width": 390, "height": 844},
        is_mobile=True,
        has_touch=True,
        device_scale_factor=3,
        user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/127.0.0.0 Mobile/15E148 Safari/604.1",
    )
    page = context.new_page()
    failures: list[dict[str, Any]] = []
    initial_path = "/?start=2026-07-12&end=2026-07-12&flag=pick&min_rating=5&gps=missing"
    expected_final_url = f"{BASE_URL}/?start=2026-07-12&end=2026-07-12&min_rating=5&gps=missing"
    try:
        page.goto(f"{BASE_URL}{initial_path}", wait_until="networkidle")
        initial_url = page.url
        initial_count = page.locator(".result-count-number").first.text_content()
        if initial_count != "0":
            failures.append({"reason": "data-pick-initial-result-not-zero", "count": initial_count})

        pick_chip = page.locator(".active-filter-chip").filter(has_text="Pick").first
        if pick_chip.count() != 1:
            failures.append({"reason": "pick-active-chip-missing", "count": pick_chip.count()})
            return {
                "engine": engine,
                "initialUrl": initial_url,
                "failures": failures,
            }
        chip_state = pick_chip.evaluate(
            """(element) => {
              const box = element.getBoundingClientRect();
              const x = box.right - Math.min(22, Math.max(1, box.width / 2));
              const y = box.top + box.height / 2;
              const hit = document.elementFromPoint(x, y);
              const style = getComputedStyle(element);
              return {
                text: element.textContent.trim(),
                attributeHref: element.getAttribute('href'),
                href: element.href,
                dataAppliedClearQuery: element.getAttribute('data-applied-clear-query'),
                dataClearQuery: element.getAttribute('data-clear-query'),
                ariaLabel: element.getAttribute('aria-label'),
                width: box.width,
                height: box.height,
                tapPoint: {x, y},
                pointerEvents: style.pointerEvents,
                centerHitsChip: hit?.closest?.('.active-filter-chip') === element,
                hitTag: hit?.tagName || null,
                hitClass: hit?.className?.toString() || null,
                coveredByPanel: Boolean(hit?.closest?.('.filter-panel')),
              };
            }"""
        )
        if chip_state["href"] != expected_final_url:
            failures.append(
                {
                    "reason": "applied-chip-href-not-exact-final-url",
                    "expected": expected_final_url,
                    "actual": chip_state["href"],
                }
            )
        if chip_state["dataAppliedClearQuery"] != "flag":
            failures.append(
                {"reason": "applied-chip-missing-applied-query-marker", "chip": chip_state}
            )
        if chip_state["dataClearQuery"] is not None:
            failures.append(
                {"reason": "applied-chip-still-uses-draft-clear-marker", "chip": chip_state}
            )
        if chip_state["width"] < 44 or chip_state["height"] < 44:
            failures.append({"reason": "applied-chip-target-too-small", "chip": chip_state})
        if not chip_state["centerHitsChip"] or chip_state["coveredByPanel"]:
            failures.append({"reason": "applied-chip-hitbox-obstructed", "chip": chip_state})

        page.evaluate(
            """() => {
              sessionStorage.setItem('phototool:applied-chip-clicks', '0');
              document.addEventListener('click', (event) => {
                if (event.target.closest('.active-filter-chip[data-applied-clear-query="flag"]')) {
                  const current = Number(sessionStorage.getItem('phototool:applied-chip-clicks') || '0');
                  sessionStorage.setItem('phototool:applied-chip-clicks', String(current + 1));
                }
              }, true);
            }"""
        )
        page.touchscreen.tap(chip_state["tapPoint"]["x"], chip_state["tapPoint"]["y"])
        try:
            page.wait_for_url(expected_final_url, timeout=10_000)
        except PlaywrightTimeoutError:
            failures.append(
                {
                    "reason": "applied-chip-one-tap-did-not-reach-final-url",
                    "expected": expected_final_url,
                    "actual": page.url,
                }
            )
        page.wait_for_load_state("networkidle")
        final_url = page.url
        final_query = parse_qs(urlparse(final_url).query)
        final_count = page.locator(".result-count-number").first.text_content()
        click_count = page.evaluate(
            "sessionStorage.getItem('phototool:applied-chip-clicks') || '0'"
        )
        if click_count != "1":
            failures.append({"reason": "applied-chip-click-count-not-one", "count": click_count})
        if final_query != {
            "start": ["2026-07-12"],
            "end": ["2026-07-12"],
            "min_rating": ["5"],
            "gps": ["missing"],
        }:
            failures.append({"reason": "remaining-parameters-not-preserved", "query": final_query})
        if "flag" in final_query:
            failures.append({"reason": "cleared-flag-still-present", "query": final_query})
        if final_count != "1":
            failures.append(
                {"reason": "result-count-did-not-update-after-clear", "count": final_count}
            )

        page.locator("summary.filter-toggle").click()
        page.locator("label[for='filter-mode-editorial']").click()
        page.locator("label.filter-choice:has(input[name='flag'][value='reject'])").click()
        draft_after_clear = page.evaluate(
            """() => ({
              url: window.location.href,
              panelOpen: document.querySelector('.filter-disclosure')?.open === true,
              selected: [...document.querySelectorAll('.filter-choice[data-selected="true"] input')]
                .map((input) => [input.name, input.value]),
            })"""
        )
        if draft_after_clear["url"] != final_url:
            failures.append(
                {
                    "reason": "draft-control-navigated-after-applied-clear",
                    "draft": draft_after_clear,
                }
            )
        if not draft_after_clear["panelOpen"]:
            failures.append(
                {"reason": "draft-panel-closed-after-local-choice", "draft": draft_after_clear}
            )
        if ["flag", "reject"] not in draft_after_clear["selected"]:
            failures.append({"reason": "draft-selected-regressed", "draft": draft_after_clear})

        return {
            "engine": engine,
            "initialUrl": initial_url,
            "initialResultCount": initial_count,
            "chipState": chip_state,
            "finalUrl": final_url,
            "finalQuery": final_query,
            "finalResultCount": final_count,
            "clickCount": click_count,
            "draftAfterAppliedClear": draft_after_clear,
            "failures": failures,
        }
    finally:
        context.close()
        browser.close()


def check_date_drilldown(playwright) -> dict[str, Any]:
    browser = playwright.chromium.launch(
        executable_path="/usr/bin/google-chrome",
        headless=True,
        args=["--no-sandbox"],
    )
    context = browser.new_context(
        viewport={"width": 390, "height": 844},
        is_mobile=True,
        has_touch=True,
        device_scale_factor=3,
    )
    page = context.new_page()
    failures: list[dict[str, Any]] = []

    def open_date_mode() -> str:
        page.goto(BASE_URL, wait_until="networkidle")
        page.locator("summary.filter-toggle").click()
        page.locator("label[for='filter-mode-date']").click()
        page.wait_for_timeout(120)
        return page.url

    def draft_state() -> dict[str, Any]:
        return page.evaluate(
            """() => {
              const panel = document.querySelector('.filter-panel');
              const box = panel.getBoundingClientRect();
              const activeByLevel = {};
              for (const button of document.querySelectorAll('.date-choice.is-active')) {
                const level = button.dataset.dateLevel;
                activeByLevel[level] = (activeByLevel[level] || 0) + 1;
              }
              return {
                start: document.querySelector('[data-date-bound="start"]')?.value || '',
                end: document.querySelector('[data-date-bound="end"]')?.value || '',
                url: window.location.href,
                panelOpen: document.querySelector('.filter-disclosure')?.open === true,
                activeByLevel,
                visibleDateTargets: [...document.querySelectorAll('.date-choice, .date-breadcrumb-step')]
                  .filter((element) => {
                    const targetBox = element.getBoundingClientRect();
                    const style = getComputedStyle(element);
                    return style.display !== 'none' && style.visibility !== 'hidden' &&
                      targetBox.width > 0 && targetBox.height > 0;
                  })
                  .map((element) => {
                    const targetBox = element.getBoundingClientRect();
                    return {text: element.textContent.trim(), width: targetBox.width, height: targetBox.height};
                  }),
                panelBox: {left: box.left, right: box.right, top: box.top, bottom: box.bottom},
                viewport: {width: window.innerWidth, height: window.innerHeight},
              };
            }"""
        )

    def assert_local_draft(
        name: str, state: dict[str, Any], expected: tuple[str, str], before: str
    ):
        if state["url"] != before:
            failures.append({"reason": f"{name}-navigated-before-apply", "state": state})
        if (state["start"], state["end"]) != expected:
            failures.append(
                {"reason": f"{name}-range-mismatch", "expected": expected, "state": state}
            )
        if not state["panelOpen"]:
            failures.append({"reason": f"{name}-panel-closed", "state": state})
        for target in state["visibleDateTargets"]:
            if target["width"] < 44 or target["height"] < 44:
                failures.append({"reason": f"{name}-date-target-too-small", "target": target})
        box = state["panelBox"]
        viewport = state["viewport"]
        if box["left"] < -1 or box["right"] > viewport["width"] + 1:
            failures.append({"reason": f"{name}-panel-horizontal-clipping", "state": state})

    results: dict[str, Any] = {}
    try:
        before = open_date_mode()
        page.locator('[data-date-choice="true"][data-date-level="year"]').first.click()
        year_state = draft_state()
        assert_local_draft("year", year_state, ("2026-01-01", "2026-12-31"), before)
        if year_state["activeByLevel"].get("year") != 1:
            failures.append({"reason": "year-selected-count", "state": year_state})
        page.locator("button.filter-submit").click()
        page.wait_for_load_state("networkidle")
        year_query = parse_qs(urlparse(page.url).query)
        if year_query.get("start") != ["2026-01-01"] or year_query.get("end") != ["2026-12-31"]:
            failures.append({"reason": "year-applied-query", "query": year_query})

        before = open_date_mode()
        page.locator('[data-date-choice="true"][data-date-level="year"]').first.click()
        page.locator('[data-date-choice="true"][data-date-level="month"]').first.click()
        month_state = draft_state()
        assert_local_draft("month", month_state, ("2026-07-01", "2026-07-31"), before)
        if (
            month_state["activeByLevel"].get("year") != 1
            or month_state["activeByLevel"].get("month") != 1
        ):
            failures.append({"reason": "month-selected-count", "state": month_state})
        page.locator("button.filter-submit").click()
        page.wait_for_load_state("networkidle")
        month_query = parse_qs(urlparse(page.url).query)
        if month_query.get("start") != ["2026-07-01"] or month_query.get("end") != ["2026-07-31"]:
            failures.append({"reason": "month-applied-query", "query": month_query})

        before = open_date_mode()
        page.locator('[data-date-choice="true"][data-date-level="year"]').first.click()
        page.locator('[data-date-choice="true"][data-date-level="month"]').first.click()
        day_choice = page.locator('[data-date-choice="true"][data-date-level="day"]').first
        selected_day = day_choice.get_attribute("data-date-start")
        day_choice.click()
        day_state = draft_state()
        assert_local_draft("day", day_state, (selected_day, selected_day), before)
        if (
            day_state["activeByLevel"].get("year") != 1
            or day_state["activeByLevel"].get("month") != 1
            or day_state["activeByLevel"].get("day") != 1
        ):
            failures.append({"reason": "day-selected-count", "state": day_state})
        page.locator("button.filter-submit").click()
        page.wait_for_load_state("networkidle")
        day_query = parse_qs(urlparse(page.url).query)
        if day_query.get("start") != [selected_day] or day_query.get("end") != [selected_day]:
            failures.append({"reason": "day-applied-query", "query": day_query})

        before = open_date_mode()
        page.locator(".filter-date-popover summary").click()
        page.locator('[data-date-bound="start"]').fill("2026-07-01")
        page.locator('[data-date-bound="end"]').fill("2026-08-03")
        interval_state = draft_state()
        assert_local_draft("interval", interval_state, ("2026-07-01", "2026-08-03"), before)
        page.locator("button.filter-submit").click()
        page.wait_for_load_state("networkidle")
        interval_query = parse_qs(urlparse(page.url).query)
        if interval_query.get("start") != ["2026-07-01"] or interval_query.get("end") != [
            "2026-08-03"
        ]:
            failures.append({"reason": "interval-applied-query", "query": interval_query})

        results = {
            "yearState": year_state,
            "monthState": month_state,
            "dayState": day_state,
            "intervalState": interval_state,
            "yearAppliedQuery": year_query,
            "monthAppliedQuery": month_query,
            "dayAppliedQuery": day_query,
            "intervalAppliedQuery": interval_query,
        }
    finally:
        context.close()
        browser.close()
    results["failures"] = failures
    return results


def log_stage(stage: str) -> None:
    print(f"[render-harness] {stage}", flush=True)


def form_criterion_assessment(panel_assessments: list[dict[str, Any]]) -> dict[str, Any]:
    multiple_panels = [item for item in panel_assessments if len(item["visiblePanels"]) != 1]
    overloaded_modes = [
        item
        for item in panel_assessments
        if item["mode"] in {"editorial", "stars", "gps"} and len(item["visibleGroups"]) != 1
    ]
    permanent_native_inputs = [
        item
        for item in panel_assessments
        if item["mode"] in {"editorial", "stars", "gps"} and item["visibleNativeInputs"]
    ]
    passed = not multiple_panels and not overloaded_modes and not permanent_native_inputs
    return {
        "criterion": "A tela aberta não pode ser descrita como formulário extenso de grupos e campos.",
        "binaryVerdict": "pass" if passed else "fail",
        "reason": (
            "Um único modo fica visível por vez; editorial, estrelas e GPS expõem apenas escolhas iconográficas, "
            "e data/equipamento revelam inputs somente sob demanda."
            if passed
            else "O painel ainda expõe múltiplos painéis, grupos simultâneos ou inputs permanentes demais."
        ),
        "panelAssessments": panel_assessments,
        "failures": {
            "multiplePanels": multiple_panels,
            "overloadedModes": overloaded_modes,
            "permanentNativeInputs": permanent_native_inputs,
        },
    }


def main() -> None:
    output = OUTPUT_DIRECTORY
    output.mkdir(parents=True, exist_ok=True)
    canonical_sources = tuple(
        path for path in (CANONICAL_RAF_SOURCE, CANONICAL_JPEG_SOURCE) if path.exists()
    )
    canonical_before = file_set_evidence(canonical_sources)
    with (
        tempfile.TemporaryDirectory(prefix="phototool-hit-library-") as library_dir,
        tempfile.TemporaryDirectory(prefix="phototool-hit-cache-") as cache_dir,
    ):
        library = Path(library_dir) / "library"
        cache = Path(cache_dir)
        write_fixture_library(library)
        app, kinds_by_id = build_app(library, cache)
        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning")
        )
        thread = threading.Thread(target=server.run, name="phototool-hit-target-render")
        thread.start()
        wait_for_server(server)
        try:
            with sync_playwright() as playwright:
                log_stage("rendering full-tree recipe states")
                full_tree_recipe_check = render_full_tree_recipe_states(
                    playwright,
                    output,
                    kinds_by_id,
                    library,
                )
                log_stage("rendering gallery/filter states")
                screenshots, comparisons, panel_assessments = render_states(playwright, output)
                log_stage("rendering detail inspector states")
                detail_inspector_check = render_detail_inspector_states(
                    playwright,
                    output,
                    kinds_by_id,
                )
                log_stage("measuring masonry geometry")
                masonry_check = measure_masonry_geometry(playwright)
                log_stage("rendering detail orientation states")
                detail_orientation_check = render_detail_orientations(
                    playwright, output, kinds_by_id
                )
                log_stage("measuring filter targets")
                filter_target_checks = measure_filter_targets(playwright)
                log_stage("checking filter composition")
                filter_composition_check = check_filter_composition(playwright)
                log_stage("checking applied filter chips")
                applied_filter_chip_checks = [
                    run_applied_filter_chip_probe(playwright, "webkit-mobile", output),
                    run_applied_filter_chip_probe(playwright, "chromium-mobile", output),
                ]
                log_stage("checking keyword editor and keyword filter")
                keyword_checks = [
                    run_keyword_editor_and_filter_probe(playwright, "webkit-mobile", output),
                    run_keyword_editor_and_filter_probe(playwright, "chromium-mobile", output),
                ]
                log_stage("checking date drilldown")
                date_drilldown_check = check_date_drilldown(playwright)
                log_stage("checking hit invariants")
                hit_results = [
                    run_hit_invariants(playwright, "webkit-mobile", kinds_by_id, output),
                    run_hit_invariants(playwright, "chromium-mobile", kinds_by_id, output),
                ]
                log_stage("checking view transitions")
                view_transition_results = [
                    run_view_transition_probe(playwright, "webkit-mobile", kinds_by_id, output),
                    run_view_transition_probe(playwright, "chromium-mobile", kinds_by_id, output),
                    run_view_transition_probe(
                        playwright,
                        "webkit-mobile",
                        kinds_by_id,
                        output,
                        reduced_motion=True,
                    ),
                    run_view_transition_probe(
                        playwright,
                        "chromium-mobile",
                        kinds_by_id,
                        output,
                        reduced_motion=True,
                    ),
                ]
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            if thread.is_alive():
                raise RuntimeError("Temporary browser evidence server did not stop")

    canonical_after = file_set_evidence(canonical_sources)
    canonical_sources_unchanged = canonical_before == canonical_after
    canonical_source_failures = (
        []
        if canonical_sources_unchanged
        else [{"reason": "canonical-source-media-changed-during-render-harness"}]
    )

    form_assessment = form_criterion_assessment(panel_assessments)
    hit_target_failures = [failure for result in hit_results for failure in result["failures"]]
    view_transition_failures = [
        {"engine": result["engine"], "reducedMotion": result["reducedMotion"], **failure}
        for result in view_transition_results
        for failure in result["failures"]
    ]
    target_size_failures = filter_target_checks["failures"]
    masonry_failures = masonry_check["failures"]
    detail_orientation_failures = detail_orientation_check["failures"]
    detail_inspector_failures_list = detail_inspector_check["failures"]
    full_tree_recipe_failures = full_tree_recipe_check["failures"]
    form_failures = []
    if form_assessment["failures"]["multiplePanels"]:
        form_failures.append(
            {
                "reason": "multiple-filter-mode-panels-visible",
                "failures": form_assessment["failures"]["multiplePanels"],
            }
        )
    if form_assessment["failures"]["permanentNativeInputs"]:
        form_failures.append(
            {
                "reason": "permanent-native-input-visible-in-iconic-mode",
                "failures": form_assessment["failures"]["permanentNativeInputs"],
            }
        )
    if form_assessment["failures"]["overloadedModes"]:
        form_failures.append(
            {
                "reason": "filter-mode-shows-more-than-one-primary-group",
                "failures": form_assessment["failures"]["overloadedModes"],
            }
        )
    if form_assessment["binaryVerdict"] != "pass" and not form_failures:
        form_failures.append({"reason": "form-criterion-failed", "assessment": form_assessment})
    composition_failures = filter_composition_check["failures"]
    applied_filter_chip_failures = [
        {"engine": result["engine"], **failure}
        for result in applied_filter_chip_checks
        for failure in result["failures"]
    ]
    keyword_failures = [
        {"engine": result["engine"], **failure}
        for result in keyword_checks
        for failure in result["failures"]
    ]
    date_drilldown_failures = date_drilldown_check["failures"]
    gate_failures = [
        *hit_target_failures,
        *view_transition_failures,
        *target_size_failures,
        *form_failures,
        *composition_failures,
        *applied_filter_chip_failures,
        *keyword_failures,
        *date_drilldown_failures,
        *masonry_failures,
        *detail_orientation_failures,
        *detail_inspector_failures_list,
        *full_tree_recipe_failures,
        *canonical_source_failures,
    ]
    evidence = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "base_url": BASE_URL,
        "fixture_card_kinds": kinds_by_id,
        "screenshots": screenshots,
        "detailInspectorScreenshots": detail_inspector_check["screenshots"],
        "fullTreeRecipeScreenshots": full_tree_recipe_check["screenshots"],
        "fullTreeContactSheet": full_tree_recipe_check["contactSheet"],
        "detailOrientationScreenshots": detail_orientation_check["screenshots"],
        "sideBySideComparisonsWithRejectedCandidate": [
            *comparisons,
            *detail_inspector_check["comparisons"],
            *detail_orientation_check["comparisons"],
        ],
        "masonryGeometryCheck": masonry_check,
        "detailInspectorCheck": detail_inspector_check,
        "fullTreeRecipeCheck": full_tree_recipe_check,
        "detailOrientationGeometryCheck": detail_orientation_check,
        "filterTargetChecks": filter_target_checks,
        "filterCompositionCheck": filter_composition_check,
        "appliedFilterChipClearChecks": applied_filter_chip_checks,
        "keywordEditorAndFilterChecks": keyword_checks,
        "dateDrilldownCheck": date_drilldown_check,
        "formCriterionSelfAssessment": form_assessment,
        "hitTargetInvariant": hit_results,
        "viewTransitionNavigation": view_transition_results,
        "view_transition_failure_count": len(view_transition_failures),
        "hit_target_failure_count": len(hit_target_failures),
        "gate_failure_count": len(gate_failures),
        "gateFailures": gate_failures,
        "canonicalSourceMediaSafety": {
            "before": canonical_before,
            "after": canonical_after,
            "unchanged": canonical_sources_unchanged,
            "note": "The harness only copied these source media into its disposable library.",
        },
        "webkit_note": "Uses Playwright WebKit mobile via the local WPE MiniBrowser because real Chrome iOS is not automatable from this Linux host.",
    }
    evidence_path = output / "browser_hit_targets_and_renders.json"
    evidence_path.write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(evidence_path)
    if evidence["hit_target_failure_count"] != 0 or gate_failures:
        raise SystemExit(f"Browser/render gate failed: {gate_failures}")


if __name__ == "__main__":
    main()
