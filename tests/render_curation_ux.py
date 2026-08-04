from __future__ import annotations

import json
import tempfile
import threading
import time
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

import uvicorn
from PIL import Image, ImageDraw
from PIL.TiffImagePlugin import IFDRational
from playwright.sync_api import sync_playwright

from phototool_curation.domain import Flag
from phototool_curation.web import create_curation_app

OUTPUT_DIRECTORY = Path.home() / "Downloads"
PORT = 5127
BASE_URL = f"http://127.0.0.1:{PORT}"


def _photo_bytes(size: tuple[int, int], background: str, name: str, *, metadata: bool) -> bytes:
    image = Image.new("RGB", size, background)
    draw = ImageDraw.Draw(image)
    width, height = size
    draw.rectangle(
        (width * 0.08, height * 0.12, width * 0.92, height * 0.88), outline="#f3dfbd", width=8
    )
    draw.text((width * 0.12, height * 0.72), name, fill="#fff4df", stroke_width=1)
    exif = Image.Exif()
    if metadata:
        exif[271] = "FUJIFILM"
        exif[272] = "X-T5"
        exif[36867] = "2026:07:14 09:08:07"
        exif[36881] = "-03:00"
        exif[42036] = "XF33mmF1.4 R LM WR"
        exif[37386] = IFDRational(33, 1)
        exif[33437] = IFDRational(14, 10)
        exif[33434] = IFDRational(1, 250)
        exif[34855] = 640
        exif[34853] = {
            1: "S",
            2: (IFDRational(23, 1), IFDRational(33, 1), IFDRational(0, 1)),
            3: "W",
            4: (IFDRational(46, 1), IFDRational(38, 1), IFDRational(0, 1)),
        }
    stream = BytesIO()
    image.save(stream, format="JPEG", quality=92, exif=exif)
    return stream.getvalue()


def _wait_for_server(server: uvicorn.Server) -> None:
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("Temporary render server did not start")
        time.sleep(0.02)


def _screenshot(page, name: str) -> str:
    path = OUTPUT_DIRECTORY / name
    page.screenshot(path=str(path), full_page=False)
    return str(path)


def main() -> None:
    OUTPUT_DIRECTORY.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="phototool-render-") as temporary:
        root = Path(temporary)
        library = root / "library"
        cache = root / "cache"
        month = library / "2026.07"
        month.mkdir(parents=True)
        cache.mkdir()
        fixtures = (
            ("01_EMPTY.JPG", (900, 600), "#385d62", False),
            ("02_PICK.JPG", (600, 900), "#a45f39", False),
            ("03_REJECT.JPG", (900, 600), "#725247", False),
            ("04_METADATA.JPG", (900, 600), "#3f6551", True),
        )
        for name, size, color, with_metadata in fixtures:
            (month / name).write_bytes(
                _photo_bytes(size, color, name.removesuffix(".JPG"), metadata=with_metadata)
            )

        app = create_curation_app(
            library,
            cache,
            write_enabled=True,
            csrf_token="render-fixture-csrf",
        )
        status = app.state.index_reconciler.reconcile()
        if status.state != "complete":
            raise RuntimeError(status.message)
        frames = {
            frame.stem: frame for frame in app.state.curation_index.list_frames("2026.07", 1, 24)
        }
        app.state.xmp_store.mutate(frames["02_PICK"], "flag", Flag.PICK)
        app.state.xmp_store.mutate(frames["03_REJECT"], "flag", Flag.REJECT)
        app.state.xmp_store.mutate(frames["04_METADATA"], "rating", 4)
        app.state.xmp_store.mutate(frames["04_METADATA"], "label", "Green")

        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning")
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        _wait_for_server(server)

        evidence: dict[str, object] = {
            "generated_at": datetime.now(UTC).isoformat(),
            "render_command": "uv run --with playwright python tests/render_curation_ux.py",
            "screenshots": [],
        }
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(
                    executable_path="/usr/bin/google-chrome",
                    headless=True,
                    args=["--no-sandbox"],
                )
                desktop = browser.new_context(
                    viewport={"width": 1440, "height": 1000},
                    reduced_motion="no-preference",
                )
                page = desktop.new_page()
                page.goto(f"{BASE_URL}/?folder=2026.07", wait_until="networkidle")
                evidence["screenshots"].append(
                    _screenshot(page, "phototool-gallery-desktop-normal-verified.png")
                )
                page.locator(f"#photo-card-{frames['02_PICK'].id}").hover()
                evidence["screenshots"].append(
                    _screenshot(page, "phototool-gallery-desktop-hover-verified.png")
                )

                first_url = f"{BASE_URL}/photo/{frames['01_EMPTY'].id}"
                right_url = f"{BASE_URL}/photo/{frames['02_PICK'].id}"
                page.goto(first_url, wait_until="networkidle")
                page.keyboard.press("ArrowRight")
                page.wait_for_url(right_url)
                after_right = page.url
                evidence["screenshots"].append(
                    _screenshot(page, "phototool-detail-arrow-right-verified.png")
                )
                page.keyboard.press("ArrowLeft")
                page.wait_for_url(first_url)
                after_left = page.url
                evidence["screenshots"].append(
                    _screenshot(page, "phototool-detail-arrow-left-verified.png")
                )
                evidence["keyboard_navigation"] = {
                    "initial_url": first_url,
                    "after_arrow_right": after_right,
                    "expected_after_arrow_right": right_url,
                    "after_arrow_left": after_left,
                    "expected_after_arrow_left": first_url,
                }

                page.goto(
                    f"{BASE_URL}/photo/{frames['04_METADATA'].id}",
                    wait_until="networkidle",
                )
                evidence["screenshots"].append(
                    _screenshot(page, "phototool-detail-metadata-verified.png")
                )
                desktop.close()

                mobile = browser.new_context(
                    viewport={"width": 390, "height": 844},
                    is_mobile=True,
                    has_touch=True,
                    device_scale_factor=1,
                    reduced_motion="reduce",
                )
                page = mobile.new_page()
                gallery_url = f"{BASE_URL}/?folder=2026.07"
                page.goto(gallery_url, wait_until="networkidle")
                evidence["screenshots"].append(
                    _screenshot(page, "phototool-gallery-mobile-normal-verified.png")
                )
                empty_card = page.locator(f"#photo-card-{frames['01_EMPTY'].id}")
                url_before_quick = page.url
                empty_card.locator("[data-quick-toggle]").click()
                assert page.url == url_before_quick
                evidence["mobile_quick_layout"] = empty_card.evaluate(
                    """card => ({
                        classes: card.className,
                        flexBasis: getComputedStyle(card).flexBasis,
                        maxWidth: getComputedStyle(card).maxWidth,
                        width: getComputedStyle(card).width,
                        box: card.getBoundingClientRect().toJSON(),
                        nextBox: card.nextElementSibling.getBoundingClientRect().toJSON(),
                        buttonBoxes: [...card.querySelectorAll('.quick-control-row button')]
                            .map(button => button.getBoundingClientRect().toJSON()),
                        hoverNone: matchMedia('(hover: none)').matches
                    })"""
                )
                page.evaluate(
                    """() => new Promise(resolve => requestAnimationFrame(
                        () => requestAnimationFrame(resolve)
                    ))"""
                )
                evidence["screenshots"].append(
                    _screenshot(page, "phototool-gallery-mobile-quick-editor-verified.png")
                )
                page.keyboard.press("Escape")
                escape_closed = empty_card.evaluate(
                    """card => !card.classList.contains('is-quick-open') &&
                        getComputedStyle(card.querySelector('.quick-editor')).display === 'none'"""
                )
                assert escape_closed
                evidence["mobile_quick_escape_closed"] = escape_closed
                empty_card.locator("[data-quick-toggle]").click()
                empty_card.locator("button[aria-label='3 estrelas']").click()
                page.locator(
                    f"#photo-card-{frames['01_EMPTY'].id} .quick-message.status-success"
                ).wait_for()
                url_after_quick = page.url
                assert url_after_quick == url_before_quick
                page.reload(wait_until="networkidle")
                persisted_stars = page.locator(
                    f"#photo-card-{frames['01_EMPTY'].id} .card-state .star.is-filled"
                ).count()
                assert persisted_stars == 3
                evidence["quick_action"] = {
                    "url_before": url_before_quick,
                    "url_after_rating": url_after_quick,
                    "persisted_rating_after_reload": persisted_stars,
                    "opened_detail": False,
                }
                mobile.close()
                browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            if thread.is_alive():
                raise RuntimeError("Temporary render server did not stop")

        evidence_path = OUTPUT_DIRECTORY / "phototool-gallery-ux-render-evidence-verified.json"
        evidence_path.write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(evidence_path)


if __name__ == "__main__":
    main()
