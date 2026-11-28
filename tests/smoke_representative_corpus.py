# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "exifread>=3.0.0",
#     "exiftoolpy==1.8",
#     "httpx>=0.28.1",
#     "lxml>=6.1.1",
#     "pillow>=12.3.0",
#     "playwright>=1.40.0",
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
from pathlib import Path
from typing import Any

import rawpy
import uvicorn
from lxml import etree
from PIL import Image
from starlette.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from phototool_curation.domain import Flag
from phototool_curation.library import FrameQuery
from phototool_curation.metadata import extract_photo_metadata
from phototool_curation.web import create_curation_app

DEFAULT_SAMPLE_ROOT = Path("/tmp/phototool-raw-sample-yt-20260808-123656-765755")
DEFAULT_OUTPUT = Path("/home/linconvidal/git/phototool/runtime_evidence")
RAW_EXTENSIONS = {".cr2", ".cr3", ".dng", ".raf"}
JPEG_EXTENSIONS = {".jpg", ".jpeg"}
XMP_NAMESPACES = {
    "exif": "http://ns.adobe.com/exif/1.0/",
    "tiff": "http://ns.adobe.com/tiff/1.0/",
    "aux": "http://ns.adobe.com/exif/1.0/aux/",
    "dc": "http://purl.org/dc/elements/1.1/",
    "lr": "http://ns.adobe.com/lightroom/1.0/",
    "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sample_files(root: Path, *, include_hidden: bool) -> list[Path]:
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if not include_hidden and any(part.startswith(".") for part in relative.parts):
            continue
        if path.is_symlink():
            raise RuntimeError(f"sample contains a symlink: {path}")
        if path.is_file():
            files.append(path)
    return files


def sample_hashes(root: Path) -> dict[str, dict[str, Any]]:
    return {
        path.relative_to(root).as_posix(): {"bytes": path.stat().st_size, "sha256": sha256(path)}
        for path in sample_files(root, include_hidden=True)
    }


def copy_sample_tree(source: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=False)
    for path in sample_files(source, include_hidden=False):
        relative = path.relative_to(source)
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target, follow_symlinks=False)


def candidate_metadata(path: Path) -> dict[str, Any]:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        metadata = extract_photo_metadata(descriptor, path.name, path.stat().st_size)
    finally:
        os.close(descriptor)
    return {
        "captured_at": metadata.captured_at,
        "camera": metadata.camera,
        "camera_make": metadata.camera_make,
        "camera_model": metadata.camera_model,
        "lens": metadata.lens,
        "focal_length": metadata.focal_length,
        "aperture": metadata.aperture,
        "exposure_seconds": metadata.exposure_seconds,
        "iso": metadata.iso,
        "latitude": metadata.latitude,
        "longitude": metadata.longitude,
        "width": metadata.width,
        "height": metadata.height,
        "status": metadata.status,
        "error": metadata.error,
    }


def exifread_observation(path: Path) -> dict[str, str]:
    try:
        import exifread
    except ImportError:
        return {"status": "exifread-not-installed"}
    keys = [
        "Image Make",
        "Image Model",
        "EXIF LensModel",
        "EXIF FocalLength",
        "EXIF FNumber",
        "EXIF ExposureTime",
        "EXIF ISOSpeedRatings",
        "EXIF DateTimeOriginal",
        "Image ImageWidth",
        "Image ImageLength",
        "EXIF ExifImageWidth",
        "EXIF ExifImageLength",
    ]
    try:
        with path.open("rb") as stream:
            tags = exifread.process_file(stream, details=False)
    except Exception as exc:  # noqa: BLE001 - bounded evidence, not application logic
        return {"status": f"error:{type(exc).__name__}"}
    observed = {key: str(tags[key]) for key in keys if key in tags}
    observed["status"] = "available" if observed else "missing"
    return observed


def rawpy_observation(path: Path) -> dict[str, Any]:
    try:
        with rawpy.imread(str(path)) as raw:
            sizes = raw.sizes
            other = raw.other
            return {
                "status": "available",
                "width": sizes.width,
                "height": sizes.height,
                "raw_width": sizes.raw_width,
                "raw_height": sizes.raw_height,
                "flip": sizes.flip,
                "iso": getattr(other, "iso_speed", None),
                "exposure_seconds": getattr(other, "shutter_speed", None),
                "aperture": getattr(other, "aperture", None),
                "focal_length": getattr(other, "focal_length", None),
                "timestamp": str(getattr(other, "timestamp", None)),
            }
    except Exception as exc:  # noqa: BLE001 - independent comparison evidence
        return {"status": f"error:{type(exc).__name__}"}


def jpeg_observation(path: Path) -> dict[str, Any]:
    try:
        with Image.open(path) as image:
            exif = image.getexif()
            return {
                "status": "available",
                "width": image.size[0],
                "height": image.size[1],
                "make": exif.get(271),
                "model": exif.get(272),
                "datetime_original": exif.get(36867),
                "lens_model": exif.get(42036),
            }
    except Exception as exc:  # noqa: BLE001 - independent comparison evidence
        return {"status": f"error:{type(exc).__name__}"}


def xmp_technical_observation(path: Path) -> dict[str, Any]:
    try:
        tree = etree.parse(path)
    except Exception as exc:  # noqa: BLE001 - independent comparison evidence
        return {"status": f"error:{type(exc).__name__}"}
    values: dict[str, Any] = {"status": "available"}
    for prefix, namespace in XMP_NAMESPACES.items():
        if prefix == "rdf":
            continue
        for element in tree.iter():
            for key, value in element.attrib.items():
                if key.startswith(f"{{{namespace}}}"):
                    values[f"{prefix}:{key.split('}', 1)[1]}"] = value
    for prefix, tag in (("dc", "subject"), ("lr", "hierarchicalSubject")):
        values[f"{prefix}:{tag}"] = [
            item.text or ""
            for item in tree.findall(
                f".//{{{XMP_NAMESPACES[prefix]}}}{tag}/{{{XMP_NAMESPACES['rdf']}}}Bag/{{{XMP_NAMESPACES['rdf']}}}li"
            )
        ]
    return values


def companion_paths(raw: Path) -> dict[str, list[Path]]:
    parent = raw.parent
    stem = raw.stem.casefold()
    companions = {"jpeg": [], "xmp": []}
    for candidate in parent.iterdir():
        if candidate == raw or not candidate.is_file():
            continue
        suffix = candidate.suffix.casefold()
        if candidate.stem.casefold() == stem and suffix in JPEG_EXTENSIONS:
            companions["jpeg"].append(candidate)
        if candidate.stem.casefold() == stem and suffix == ".xmp":
            companions["xmp"].append(candidate)
    return companions


def wait_for_server(server: uvicorn.Server) -> None:
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("Representative corpus render server did not start")
        time.sleep(0.02)


def render_screenshots(app, frames: list[Any], output_dir: Path, evidence: dict[str, Any]) -> None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        evidence["render_status"] = "playwright-not-installed"
        return

    port = 5136
    base_url = f"http://127.0.0.1:{port}"
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, name="phototool-representative-render")
    thread.start()
    wait_for_server(server)
    try:
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(
                    executable_path="/usr/bin/google-chrome",
                    headless=True,
                    args=["--no-sandbox"],
                )
                page = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True)
                gallery_path = output_dir / "phototool-representative-gallery-mobile.png"
                detail_path = output_dir / "phototool-representative-detail-mobile.png"
                page.goto(f"{base_url}/?flag=reject&min_rating=4", wait_until="networkidle")
                page.screenshot(path=str(gallery_path), full_page=False)
                page.goto(
                    f"{base_url}/photo/{frames[0].id}?q={frames[0].stem}",
                    wait_until="networkidle",
                )
                page.screenshot(path=str(detail_path), full_page=False)
                browser.close()
                evidence["render_status"] = "available"
                evidence["screenshots"] = [str(gallery_path), str(detail_path)]
        except Exception as exc:  # noqa: BLE001 - browser availability is environment evidence
            evidence["render_status"] = f"unavailable:{type(exc).__name__}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        if thread.is_alive():
            raise RuntimeError("Representative corpus render server did not stop")


def main() -> None:
    sample_root = Path(os.environ.get("PHOTOTOOL_SAMPLE_ROOT", DEFAULT_SAMPLE_ROOT))
    output_dir = Path(os.environ.get("PHOTOTOOL_EVIDENCE_DIR", DEFAULT_OUTPUT))
    output_dir.mkdir(parents=True, exist_ok=True)
    if not sample_root.is_dir():
        raise SystemExit(f"sample root not found: {sample_root}")
    base_hashes_before = sample_hashes(sample_root)

    raw_files = sorted(
        path
        for path in sample_files(sample_root, include_hidden=False)
        if path.suffix.casefold() in RAW_EXTENSIONS
    )
    if not raw_files:
        raise SystemExit(f"no RAW files found under {sample_root}")

    comparisons = []
    for raw in raw_files:
        companions = companion_paths(raw)
        comparisons.append(
            {
                "raw": str(raw),
                "bytes": raw.stat().st_size,
                "sha256": sha256(raw),
                "candidate_exiftool_metadata": candidate_metadata(raw),
                "independent_rawpy_observation": rawpy_observation(raw),
                "independent_exifread_observation": exifread_observation(raw),
                "jpeg_companions": [
                    {
                        "path": str(path),
                        "sha256": sha256(path),
                        "observation": jpeg_observation(path),
                    }
                    for path in companions["jpeg"]
                ],
                "xmp_companions": [
                    {
                        "path": str(path),
                        "sha256": sha256(path),
                        "technical_observation_not_authority": xmp_technical_observation(path),
                    }
                    for path in companions["xmp"]
                ],
            }
        )

    with (
        tempfile.TemporaryDirectory(prefix="phototool-representative-library-") as library_dir,
        tempfile.TemporaryDirectory(prefix="phototool-representative-cache-") as cache_dir,
    ):
        mutable_sample_root = Path(library_dir) / "library"
        copy_sample_tree(sample_root, mutable_sample_root)
        app = create_curation_app(
            mutable_sample_root,
            Path(cache_dir),
            write_enabled=True,
            csrf_token="representative-smoke-csrf",
        )
        status = app.state.index_reconciler.reconcile()
        if status.state != "complete":
            raise RuntimeError(status.message)
        frames = app.state.curation_index.query_frames(FrameQuery(), 1, 100)
        mutation_target = None
        mutation_errors = []
        for frame in frames:
            try:
                app.state.xmp_store.mutate(frame, "flag", Flag.REJECT)
                app.state.xmp_store.mutate(frame, "rating", 4)
                app.state.xmp_store.mutate(frame, "label", "Green")
                app.state.xmp_store.mutate(frame, "keyword_add", "representative|smoke")
                mutation_target = frame
                break
            except Exception as exc:  # noqa: BLE001 - smoke must try the next copied frame
                mutation_errors.append({"frame": frame.display_name, "error": str(exc)})
        if mutation_target is None:
            raise RuntimeError(f"No representative copy accepted XMP mutation: {mutation_errors}")
        status = app.state.index_reconciler.reconcile()
        if status.state != "complete":
            raise RuntimeError(status.message)

        client = TestClient(app)
        filter_response = client.get(
            "/", params={"flag": "reject", "min_rating": "4", "keyword": "representative|smoke"}
        )
        if mutation_target.display_name not in filter_response.text:
            raise RuntimeError(
                "Rejected/rating/keyword filter did not expose the mutated representative copy"
            )

        detail_checks = []
        for frame in app.state.curation_index.query_frames(FrameQuery(), 1, 100):
            detail = client.get(f"/photo/{frame.id}?q={frame.stem}")
            html_path = output_dir / f"phototool-detail-{frame.stem}.html"
            html_path.write_text(detail.text, encoding="utf-8")
            expected = []
            if frame.metadata.camera:
                expected.append(frame.metadata.camera)
            if frame.metadata.width and frame.metadata.height:
                expected.append(f"{frame.metadata.width} × {frame.metadata.height}")
            if frame.metadata.iso:
                expected.append(str(frame.metadata.iso))
            missing = [value for value in expected if value not in detail.text]
            if missing:
                raise RuntimeError(f"Detail page for {frame.display_name} missed {missing}")
            detail_checks.append(
                {
                    "frame": frame.display_name,
                    "detail_html": str(html_path),
                    "metadata_status": frame.metadata.status,
                    "expected_values_rendered": expected,
                }
            )

        evidence: dict[str, Any] = {
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "sample_root": str(sample_root),
            "mutable_sample_root": str(mutable_sample_root),
            "mutations_confined_to_temporary_copy": True,
            "extractor_authority": "vendored ExifTool from exiftoolpy, invoked once for RAW technical metadata",
            "no_raw_technical_fallbacks": [
                "no JPEG fill for RAW pairs",
                "no technical XMP sidecar fill",
                "no rawpy-to-Pillow cascade",
            ],
            "comparisons": comparisons,
            "snapshot_photo_count": len(frames),
            "mutated_copy_for_editorial_filter": mutation_target.display_name,
            "mutated_keyword_for_filter": "representative|smoke",
            "mutation_errors_before_success": mutation_errors,
            "filter_smoke_status": filter_response.status_code,
            "detail_checks": detail_checks,
        }
        render_screenshots(app, frames, output_dir, evidence)

    base_hashes_after = sample_hashes(sample_root)
    if base_hashes_after != base_hashes_before:
        raise RuntimeError("Representative sample base changed during smoke run")
    evidence["sample_base_hashes_before"] = base_hashes_before
    evidence["sample_base_hashes_after"] = base_hashes_after

    evidence_path = output_dir / "20260808_representative_corpus_smoke.json"
    evidence_path.write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(evidence_path)


if __name__ == "__main__":
    main()
