from __future__ import annotations

import json
import tempfile
import threading
import time
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

import uvicorn
from PIL import Image
from playwright.sync_api import sync_playwright

from phototool_curation.library import ScanObservation, scan_library
from phototool_curation.web import create_curation_app

OUTPUT_DIRECTORY = Path.home() / "Downloads"
PORT = 5128
BASE_URL = f"http://127.0.0.1:{PORT}"


def _jpeg(color: str) -> bytes:
    stream = BytesIO()
    Image.new("RGB", (900, 600), color).save(stream, format="JPEG", quality=90)
    return stream.getvalue()


def _wait_for_server(server: uvicorn.Server) -> None:
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("Temporary settings render server did not start")
        time.sleep(0.02)


def _screenshot(page, state: str, viewport: str) -> str:
    path = OUTPUT_DIRECTORY / f"phototool-settings-{state}-{viewport}-verified.png"
    page.screenshot(path=str(path), full_page=False)
    return str(path)


def main() -> None:
    OUTPUT_DIRECTORY.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="phototool-settings-render-") as temporary:
        root = Path(temporary)
        library = root / "library"
        cache = root / "cache"
        library.mkdir()
        cache.mkdir()
        (library / "01-TERRA.JPG").write_bytes(_jpeg("#8b4f38"))
        (library / "02-MATA.JPG").write_bytes(_jpeg("#315d4c"))

        app = create_curation_app(
            library,
            cache,
            csrf_token="settings-render-csrf",
        )
        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning")
        )
        server_thread = threading.Thread(target=server.run, name="settings-render-server")
        server_thread.start()
        _wait_for_server(server)

        evidence: dict[str, object] = {
            "generated_at": datetime.now(UTC).isoformat(),
            "render_command": "uv run --with playwright python tests/render_settings_sync.py",
            "viewports": {
                "desktop": {"width": 1440, "height": 1000},
                "mobile": {"width": 390, "height": 844},
            },
            "screenshots": [],
        }
        release_running = threading.Event()
        running_started = threading.Event()

        def controlled_scan(boundary, *, observer, cancelled):
            observer(
                ScanObservation(
                    "discovering",
                    directories_processed=1,
                    files_processed=2,
                    current_item="01-TERRA.JPG",
                )
            )
            running_started.set()
            assert release_running.wait(timeout=15)
            return scan_library(boundary, observer=observer, cancelled=cancelled)

        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(
                    executable_path="/usr/bin/google-chrome",
                    headless=True,
                    args=["--no-sandbox"],
                )
                desktop_context = browser.new_context(
                    viewport={"width": 1440, "height": 1000},
                    reduced_motion="no-preference",
                )
                mobile_context = browser.new_context(
                    viewport={"width": 390, "height": 844},
                    is_mobile=True,
                    has_touch=True,
                    device_scale_factor=1,
                    reduced_motion="reduce",
                )
                desktop = desktop_context.new_page()
                mobile = mobile_context.new_page()

                desktop.goto(f"{BASE_URL}/settings", wait_until="networkidle")
                mobile.goto(f"{BASE_URL}/settings", wait_until="networkidle")
                evidence["screenshots"].extend(
                    [
                        _screenshot(desktop, "idle", "desktop-1440x1000"),
                        _screenshot(mobile, "idle", "mobile-390x844"),
                    ]
                )

                app.state.index_reconciler.scanner = controlled_scan
                desktop.locator("button.sync-button").click()
                if not running_started.wait(timeout=5):
                    raise RuntimeError("Controlled settings sync did not start")
                desktop.locator(".sync-progress.status-running").wait_for()
                mobile.reload(wait_until="networkidle")
                mobile.locator(".sync-progress.status-running").wait_for()
                evidence["screenshots"].extend(
                    [
                        _screenshot(desktop, "running", "desktop-1440x1000"),
                        _screenshot(mobile, "running", "mobile-390x844"),
                    ]
                )

                release_running.set()
                desktop.locator(".sync-progress.status-complete").wait_for(timeout=15_000)
                mobile.locator(".sync-progress.status-complete").wait_for(timeout=15_000)
                evidence["screenshots"].extend(
                    [
                        _screenshot(desktop, "success", "desktop-1440x1000"),
                        _screenshot(mobile, "success", "mobile-390x844"),
                    ]
                )

                def fail_scan(_boundary):
                    raise OSError("simulated render failure")

                app.state.index_reconciler.scanner = fail_scan
                desktop.locator("button.sync-button").click()
                desktop.locator(".sync-progress.status-failed").wait_for(timeout=10_000)
                mobile.reload(wait_until="networkidle")
                mobile.locator(".sync-progress.status-failed").wait_for()
                evidence["screenshots"].extend(
                    [
                        _screenshot(desktop, "failure", "desktop-1440x1000"),
                        _screenshot(mobile, "failure", "mobile-390x844"),
                    ]
                )

                evidence["final_state"] = app.state.index_reconciler.status.state
                evidence["last_result"] = app.state.index_reconciler.last_result.outcome
                desktop_context.close()
                mobile_context.close()
                browser.close()
        finally:
            release_running.set()
            server.should_exit = True
            server_thread.join(timeout=15)
            if server_thread.is_alive():
                raise RuntimeError("Temporary settings render server did not stop")

        evidence_path = OUTPUT_DIRECTORY / "phototool-settings-sync-render-evidence-verified.json"
        evidence_path.write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(evidence_path)


if __name__ == "__main__":
    main()
