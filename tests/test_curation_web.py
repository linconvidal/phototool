from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

import pytest
import rawpy
from lxml import etree
from lxml import html as lxml_html
from PIL import Image
from PIL.TiffImagePlugin import IFDRational
from starlette.testclient import TestClient

from phototool_curation.domain import Flag
from phototool_curation.library import (
    CurationIndex,
    FrameQuery,
    LibraryBoundary,
    ScanObservation,
    scan_library,
)
from phototool_curation.reconciliation import IndexReconciler
from phototool_curation.web import MAX_BATCH_BODY_BYTES, MAX_GALLERY_PAGE, _asset_digest
from phototool_curation.web import create_curation_app as create_cold_start_app
from phototool_curation.xmp import HIERARCHICAL_SUBJECT, SUBJECT, XMPStore

CSRF = "route-test-csrf-token"


def _summary_with_5000_digit_integer() -> bytes:
    oversized_integer = b"9" * 5000
    return (
        b'{"version":1,"result":{"outcome":"success",'
        b'"started_at":"2026-08-03T12:00:00+00:00",'
        b'"finished_at":"2026-08-03T12:00:01+00:00",'
        b'"duration_seconds":'
        + oversized_integer
        + b',"old_photo_count":0,"new_photo_count":0,"added_count":0,'
        b'"updated_count":0,"removed_count":0,"metadata_error_count":0,'
        b'"metadata_errors":[]}}'
    )


def _summary_with_4000_digit_duration() -> bytes:
    extreme_integer = b"9" * 4000
    return (
        b'{"version":1,"result":{"outcome":"success",'
        b'"started_at":"2026-08-03T12:00:00+00:00",'
        b'"finished_at":"2026-08-03T12:00:01+00:00",'
        b'"duration_seconds":'
        + extreme_integer
        + b',"old_photo_count":0,"new_photo_count":0,"added_count":0,'
        b'"updated_count":0,"removed_count":0,"metadata_error_count":0,'
        b'"metadata_errors":[]}}'
    )


def _deeply_nested_summary() -> bytes:
    return b"[" * 5000 + b"0" + b"]" * 5000


def _parser_configuration(expected_rejection: type[Exception]):
    if expected_rejection is not RecursionError:
        return nullcontext()
    # Exercise the recursive stdlib fallback, not only CPython's iterative C scanner.
    with patch.object(json.scanner, "make_scanner", json.scanner.py_make_scanner):
        recursion_limited_decoder = json.JSONDecoder()
    return patch.object(json, "_default_decoder", recursion_limited_decoder)


@pytest.fixture(
    params=(
        pytest.param((_summary_with_5000_digit_integer(), ValueError), id="5000-digit-integer"),
        pytest.param((_deeply_nested_summary(), RecursionError), id="deeply-nested-json"),
    )
)
def unsafe_sync_summary(request):
    summary, expected_rejection = request.param
    assert len(summary) < 16 * 1024
    return summary, expected_rejection


def create_curation_app(*args, **kwargs):
    """Create an indexed app for route tests that are not about cold start."""
    app = create_cold_start_app(*args, **kwargs)
    status = app.state.index_reconciler.reconcile()
    assert status.state == "complete"
    return app


def _jpeg(size: tuple[int, int], color: str) -> bytes:
    stream = BytesIO()
    Image.new("RGB", size, color).save(stream, format="JPEG")
    return stream.getvalue()


def _metadata_jpeg(captured_at: str = "2026:07:14 09:08:07") -> bytes:
    exif = Image.Exif()
    exif[271] = "FUJIFILM"
    exif[272] = "X-T5"
    exif[36867] = captured_at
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
    Image.new("RGB", (120, 80), "#76503d").save(stream, format="JPEG", exif=exif)
    return stream.getvalue()


def _xmp_array_values(path: Path, qname: str) -> list[str]:
    document = etree.fromstring(path.read_bytes())
    return [
        item.text or ""
        for item in document.findall(
            f".//{qname}/{{http://www.w3.org/1999/02/22-rdf-syntax-ns#}}Bag/"
            "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}li"
        )
    ]


def _invalid_keyword_xmp(value: str = "old,cars") -> bytes:
    return f"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:xmpDM="http://ns.adobe.com/xmp/1.0/DynamicMedia/"
   xmlns:dc="http://purl.org/dc/elements/1.1/" xmpDM:pick="0">
   <dc:subject><rdf:Bag><rdf:li>{value}</rdf:li></rdf:Bag></dc:subject>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>""".encode()


def _partial_flag_xmp(pick: str | None, good: str | None) -> bytes:
    flag_attributes = []
    if pick is not None:
        flag_attributes.append(f'xmpDM:pick="{pick}"')
    if good is not None:
        flag_attributes.append(f'xmpDM:good="{good}"')
    return f"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/"
   xmlns:xmpDM="http://ns.adobe.com/xmp/1.0/DynamicMedia/"
   xmlns:dc="http://purl.org/dc/elements/1.1/"
   xmlns:custom="https://example.test/custom/" custom:keep="unchanged"
   xmp:Rating="4" xmp:Label="Green" {" ".join(flag_attributes)}>
   <!--preserve-web-partial-flag-comment-->
   <dc:subject><rdf:Bag><rdf:li>existing-keyword</rdf:li></rdf:Bag></dc:subject>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>""".encode()


class _EmbeddedJpegRaw:
    def __init__(self, data: bytes):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def extract_thumb(self):
        return SimpleNamespace(format=rawpy.ThumbFormat.JPEG, data=self.data)


def _client_with_frame(
    library: Path,
    cache: Path,
    jpeg_bytes: bytes,
    *,
    write_enabled: bool = True,
    sidecar: bytes | None = None,
) -> tuple[TestClient, object, Path]:
    month = library / "2025.08"
    month.mkdir(exist_ok=True)
    (month / "IMG_1234.RAF").write_bytes(b"raw-bytes-must-not-change")
    (month / "IMG_1234.JPG").write_bytes(jpeg_bytes)
    sidecar_path = month / "IMG_1234.xmp"
    if sidecar is not None:
        sidecar_path.write_bytes(sidecar)
    app = create_curation_app(
        library,
        cache,
        write_enabled=write_enabled,
        csrf_token=CSRF,
    )
    frame = app.state.curation_index.list_frames("2025.08", 1, 24)[0]
    return TestClient(app), frame, sidecar_path


def _batch_hdr_form_data(photo_id: str, rating_value: int) -> dict[str, str]:
    return {
        "csrf": CSRF,
        "photo_ids": json.dumps([photo_id]),
        "flag_mode": "keep",
        "rating_mode": "set",
        "rating_value": str(rating_value),
        "label_mode": "keep",
        "keywords_mode": "keep",
        "fuji_mode": "keep",
        "hdr_mode": "set",
        "hdr_max_value": "4.00",
        "sdr_brightness": "0",
        "sdr_contrast": "0",
        "sdr_clarity": "0",
        "sdr_highlights": "0",
        "sdr_shadows": "0",
        "sdr_whites": "0",
        "sdr_blend": "0",
    }


def _post(client: TestClient, frame, suffix: str, **headers: str):
    request_headers = {"HX-Request": "true", "Origin": "http://testserver", **headers}
    return client.post(
        f"/photo/{frame.id}/{suffix}",
        data={"csrf": CSRF},
        headers=request_headers,
    )


def _post_card(client: TestClient, frame, suffix: str, **headers: str):
    request_headers = {"HX-Request": "true", "Origin": "http://testserver", **headers}
    return client.post(
        f"/card/{frame.id}/{suffix}",
        data={"csrf": CSRF},
        headers=request_headers,
    )


def _start_sync(client: TestClient):
    return client.post(
        "/settings/sync",
        data={"csrf": CSRF},
        headers={"HX-Request": "true", "Origin": "http://testserver"},
    )


def _wait_for_sync(app, timeout: float = 5):
    deadline = time.monotonic() + timeout
    while True:
        worker = app.state.index_reconciler.worker
        if worker is None:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError("sync worker did not finish")
        worker.join(timeout=min(remaining, 0.05))
    return app.state.index_reconciler.status


def test_gallery_and_review_are_server_rendered_with_local_htmx_and_shortcuts(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, _ = _client_with_frame(library, cache, jpeg_bytes)

    gallery = client.get("/")
    review = client.get(f"/photo/{frame.id}")
    css = client.get("/asset/style")
    behavior = client.get("/asset/app")

    assert gallery.status_code == 200
    assert f'href="/photo/{frame.id}"' in gallery.text
    assert 'href="/settings"' in gallery.text
    assert 'aria-label="Abrir configurações"' in gallery.text
    assert 'src="/asset/htmx"' in gallery.text
    assert 'src="/asset/app?v=' in gallery.text
    assert 'href="/asset/style?v=' in gallery.text
    assert "cdn.jsdelivr" not in gallery.text
    assert "U 0" not in gallery.text
    assert 'class="card-meta"' not in gallery.text
    assert 'data-quick-toggle="true"' in gallery.text
    assert 'data-masonry-gallery="true"' in gallery.text
    assert 'data-masonry-item="true"' in gallery.text
    assert f'data-photo-id="{frame.id}"' in gallery.text
    assert 'data-transition-photo="true"' in gallery.text
    assert "view-transition-name" not in gallery.text
    assert f'hx-target="#photo-card-{frame.id}"' in gallery.text
    assert 'hx-swap="outerHTML transition:true"' not in gallery.text
    assert "Salvando no XMP" in gallery.text
    assert 'width="64" height="48"' in gallery.text
    assert review.status_code == 200
    assert "hx-post" in review.text
    assert 'hx-target="#review-controls"' in review.text
    assert 'hx-swap="outerHTML transition:true"' in review.text
    assert 'data-review-stage="true"' in review.text
    assert 'data-review-image="true"' in review.text
    assert f'data-photo-id="{frame.id}"' in review.text
    assert 'data-photo-nav="gallery"' in review.text
    assert "keyup[key==" in review.text
    assert "Pick" in review.text and "Sem flag" in review.text and "Reject" in review.text
    assert "Vermelho" in review.text and "Amarelo" in review.text and "Verde" in review.text
    assert "<h1>IMG_1234.RAF</h1>" in review.text
    assert 'href="#"' not in review.text
    assert 'aria-label="Marcar como Pick"' in review.text
    assert "<svg" in review.text
    assert css.status_code == 200
    assert "min-height: 44px" in css.text
    assert "object-fit: cover" not in css.text
    assert "env(safe-area-inset-left)" in css.text
    assert "prefers-reduced-motion: reduce" in css.text
    assert "@view-transition" in css.text
    assert "navigation: auto" in css.text
    assert "::view-transition-group(active-photo)" in css.text
    assert "html:active-view-transition-type(photo-next)" in css.text
    assert "html.is-review-controls-transition #review-controls" in css.text
    assert behavior.status_code == 200
    assert '"pointerdown"' in behavior.text
    assert '"a.review-title"' in behavior.text
    assert ".review-title {" in css.text
    assert ".header-nav-button {" in css.text
    assert "min-height: 44px" in css.text
    assert "is-pressed" in css.text
    assert 'typeof navigator.vibrate === "function"' in behavior.text
    assert '"ArrowLeft"' in behavior.text and '"ArrowRight"' in behavior.text
    assert "event.isComposing" in behavior.text
    assert "window.location.assign(url)" in behavior.text
    assert ".photo-card.is-rejected img" in css.text
    assert "brightness(0.38)" in css.text
    assert "saturate(0.18)" in css.text
    assert ".photo-card.is-rejected::after" in css.text
    assert "border: 2px solid rgba(189, 76, 66" not in css.text
    assert ".photo-card > a.is-pressed" in css.text
    assert ".gallery.is-masonry-layout" in css.text
    assert "--masonry-column-width" in css.text
    assert "dataset.masonryLayout" in behavior.text
    assert "ResizeObserver" in behavior.text
    assert '"load"' in behavior.text and '"error"' in behavior.text
    assert '"pageshow"' in behavior.text
    assert '"pageswap"' in behavior.text
    assert '"pagereveal"' in behavior.text
    assert "applyPhotoTransitionName" in behavior.text
    assert "cleanupViewTransitionState" in behavior.text
    assert "phototool:view-transition" in behavior.text
    assert "htmx:beforeTransition" in behavior.text
    assert "htmx:afterSettle" in behavior.text
    assert "dataset.reviewLayout" in behavior.text
    assert "measureReviewImageSize" in behavior.text
    assert "transform: none" in css.text
    assert "pointer-events: none" in css.text
    assert "@media (hover: hover) and (pointer: fine)" in css.text
    assert "@media (hover: none)" in css.text
    assert ".photo-card:has(:focus-visible) .quick-editor" in css.text
    assert ".photo-card.htmx-request .quick-message-pending" in css.text
    assert "filter-choice" in gallery.text
    assert "filter-popover" in gallery.text
    assert 'list="camera-filter-options"' in gallery.text
    assert "date-drilldown" in gallery.text
    assert "Intervalo específico" in gallery.text
    photo_card_rule = css.text.split(".photo-card {", 1)[1].split("}", 1)[0]
    review_image_rule = css.text.split(".review-image {", 1)[1].split("}", 1)[0]
    assert "border-radius" not in photo_card_rule
    assert "border-radius" not in review_image_rule


def test_gallery_lazy_page_returns_only_server_fragment(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    month = library / "2025.08"
    month.mkdir()
    for number in range(25):
        (month / f"IMG_{number:04}.JPG").write_bytes(jpeg_bytes)
    app = create_curation_app(library, cache, write_enabled=True, csrf_token=CSRF)
    client = TestClient(app)

    first = client.get("/?folder=2025.08")
    second = client.get("/gallery?folder=2025.08&page=2", headers={"HX-Request": "true"})

    assert first.status_code == 200
    assert 'hx-trigger="revealed"' in first.text
    assert "page-2" in first.text
    assert second.status_code == 200
    assert "<!doctype html>" not in second.text.lower()
    assert second.text.count('class="photo-card ') == 1


def test_global_gallery_filters_search_editorial_metadata_and_gps(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    rejected = library / "REJECTED.JPG"
    observed = library / "OBSERVED.JPG"
    plain = library / "PLAIN.JPG"
    rejected.write_bytes(_metadata_jpeg())
    observed.write_bytes(_metadata_jpeg())
    plain.write_bytes(jpeg_bytes)
    rejected.with_suffix(".xmp").write_bytes(
        b"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/"
   xmlns:xmpDM="http://ns.adobe.com/xmp/1.0/DynamicMedia/"
   xmpDM:pick="-1" xmpDM:good="False" xmp:Rating="4" xmp:Label="Green"/>
 </rdf:RDF>
</x:xmpmeta>"""
    )
    client = TestClient(create_curation_app(library, cache, csrf_token=CSRF))

    response = client.get(
        "/?q=FUJIFILM&camera=FUJIFILM+X-T5&lens=XF33mmF1.4+R+LM+WR"
        "&start=2026-07-01&end=2026-07-31&flag=reject&min_rating=4&gps=present"
    )

    assert response.status_code == 200
    assert "REJECTED.JPG" in response.text
    assert "OBSERVED.JPG" not in response.text
    assert "PLAIN.JPG" not in response.text
    assert "Filtros ativos" in response.text
    assert "mais recentes primeiro" in response.text


def test_keyword_filter_composes_with_flag_rating_url_detail_and_chip(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    old_cars = library / "OLD-CARS.JPG"
    beach = library / "BEACH.JPG"
    old_cars.write_bytes(_metadata_jpeg())
    beach.write_bytes(_metadata_jpeg())
    old_cars.with_suffix(".xmp").write_bytes(
        b"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/"
   xmlns:xmpDM="http://ns.adobe.com/xmp/1.0/DynamicMedia/"
   xmlns:dc="http://purl.org/dc/elements/1.1/"
   xmlns:lr="http://ns.adobe.com/lightroom/1.0/"
   xmpDM:pick="1" xmpDM:good="True" xmp:Rating="2">
   <dc:subject><rdf:Bag><rdf:li>old-cars</rdf:li></rdf:Bag></dc:subject>
   <lr:hierarchicalSubject><rdf:Bag><rdf:li>old-cars</rdf:li></rdf:Bag></lr:hierarchicalSubject>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>"""
    )
    client = TestClient(create_curation_app(library, cache, csrf_token=CSRF))

    response = client.get("/?keyword=old-cars&flag=pick&min_rating=2")

    assert response.status_code == 200
    assert "OLD-CARS.JPG" in response.text
    assert "BEACH.JPG" not in response.text
    assert "Keyword · old-cars" in response.text
    assert 'name="keyword"' in response.text
    assert 'value="old-cars"' in response.text
    document = lxml_html.fromstring(response.text)
    frame_link = document.xpath("//a[contains(@href, '/photo/')]")[0]
    assert "keyword=old-cars" in frame_link.get("href")
    keyword_chip = document.xpath(
        "//a[contains(@class, 'active-filter-chip')][.//span[normalize-space()='Keyword · old-cars']]"
    )[0]
    assert keyword_chip.get("href") == "/?flag=pick&min_rating=2"
    detail = client.get(frame_link.get("href"))
    assert detail.status_code == 200
    assert 'href="/?keyword=old-cars&amp;flag=pick&amp;min_rating=2"' in detail.text

    zero = client.get("/?keyword=missing-keyword&flag=pick&min_rating=2")
    assert zero.status_code == 200
    assert "Nenhuma fotografia encontrada" in zero.text


def test_detail_keyword_add_remove_updates_xmp_and_index_immediately(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, sidecar = _client_with_frame(library, cache, jpeg_bytes)
    raw = library / "2025.08/IMG_1234.RAF"
    jpeg = library / "2025.08/IMG_1234.JPG"
    media_before = (raw.read_bytes(), jpeg.read_bytes())

    add = client.post(
        f"/photo/{frame.id}/keyword/add?flag=pick",
        data={"csrf": CSRF, "keyword": "old-cars"},
        headers={"HX-Request": "true", "Origin": "http://testserver"},
    )
    filtered_after_add = client.get("/?keyword=old-cars")

    assert add.status_code == 200
    assert "Keyword adicionada: old-cars." in add.text
    assert 'id="keyword-panel"' in add.text
    assert _xmp_array_values(sidecar, SUBJECT) == ["old-cars"]
    assert _xmp_array_values(sidecar, HIERARCHICAL_SUBJECT) == ["old-cars"]
    assert frame.display_name in filtered_after_add.text
    assert (app_frame := client.app.state.curation_index.get(frame.id))
    assert app_frame.editorial.keywords == ("old-cars",)

    remove = client.post(
        f"/photo/{frame.id}/keyword/remove?flag=pick",
        data={"csrf": CSRF, "keyword": "old-cars"},
        headers={"HX-Request": "true", "Origin": "http://testserver"},
    )
    filtered_after_remove = client.get("/?keyword=old-cars")

    assert remove.status_code == 200
    assert "Keyword removida: old-cars." in remove.text
    assert _xmp_array_values(sidecar, SUBJECT) == []
    assert _xmp_array_values(sidecar, HIERARCHICAL_SUBJECT) == []
    assert frame.display_name not in filtered_after_remove.text
    assert (raw.read_bytes(), jpeg.read_bytes()) == media_before


def test_batch_apply_route_publishes_real_xmp_reads_back_and_updates_sqlite(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, sidecar = _client_with_frame(
        library,
        cache,
        jpeg_bytes,
        sidecar=_partial_flag_xmp("1", "False"),
    )
    raw = library / "2025.08/IMG_1234.RAF"
    jpeg = library / "2025.08/IMG_1234.JPG"
    sidecar_before = sidecar.read_bytes()
    media_before = (raw.read_bytes(), jpeg.read_bytes())

    response = client.post(
        "/batch/apply",
        data={
            "csrf": CSRF,
            "photo_ids": json.dumps([frame.id]),
            "flag_mode": "keep",
            "rating_mode": "set",
            "rating_value": "5",
            "label_mode": "keep",
            "keywords_mode": "set",
            "keyword_action": "add",
            "keyword": "old-cars",
            "fuji_mode": "keep",
            "hdr_mode": "keep",
        },
        headers={"Origin": "http://testserver"},
    )

    assert response.status_code == 200
    document = lxml_html.fromstring(response.text)
    operation = document.xpath("//*[@data-batch-result='true']")[0]
    photo = document.xpath(f"//*[@data-batch-result-photo='{frame.id}']")[0]
    channels = photo.xpath(".//*[contains(@class, 'batch-channel')]")
    assert operation.get("data-batch-outcome") == "success"
    assert photo.get("data-batch-outcome") == "success"
    assert [
        (channel.get("class"), " ".join(channel.text_content().split())) for channel in channels
    ] == [
        (
            "batch-channel batch-channel-success",
            "XMPXMP: metadata editorial publicada atomicamente.",
        )
    ]

    published = sidecar.read_bytes()
    readback = client.app.state.xmp_store.read(frame)
    indexed = client.app.state.curation_index.get(frame.id)
    assert published != sidecar_before
    assert b'custom:keep="unchanged"' in published
    assert b"preserve-web-partial-flag-comment" in published
    assert readback.flag is Flag.PICK
    assert readback.good is False
    assert readback.rating == 5
    assert readback.label == "Green"
    assert readback.keywords == ("existing-keyword", "old-cars")
    assert indexed is not None
    assert indexed.editorial == readback
    assert _xmp_array_values(sidecar, SUBJECT) == ["existing-keyword", "old-cars"]
    assert _xmp_array_values(sidecar, HIERARCHICAL_SUBJECT) == ["old-cars"]
    assert (raw.read_bytes(), jpeg.read_bytes()) == media_before


def test_batch_combined_apply_reports_editorial_noop_when_only_hdr_changes(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, sidecar = _client_with_frame(
        library,
        cache,
        jpeg_bytes,
        sidecar=_partial_flag_xmp("1", "False"),
    )
    raw = library / "2025.08/IMG_1234.RAF"
    jpeg = library / "2025.08/IMG_1234.JPG"
    sidecar_before = sidecar.read_bytes()
    media_before = (raw.read_bytes(), jpeg.read_bytes())

    response = client.post(
        "/batch/apply",
        data=_batch_hdr_form_data(frame.id, rating_value=4),
        headers={"Origin": "http://testserver"},
    )

    assert response.status_code == 200
    document = lxml_html.fromstring(response.text)
    photo = document.xpath(f"//*[@data-batch-result-photo='{frame.id}']")[0]
    channels = photo.xpath(".//*[contains(@class, 'batch-channel')]")
    assert [" ".join(channel.text_content().split()) for channel in channels] == [
        "XMPXMP: o estado editorial já estava satisfeito; nenhuma alteração foi necessária.",
        "Lightroom HDRLightroom HDR: valores escolhidos publicados atomicamente no XMP.",
    ]
    assert sidecar.read_bytes() != sidecar_before
    assert b'custom:keep="unchanged"' in sidecar.read_bytes()
    assert client.app.state.xmp_store.read(frame).rating == 4
    develop = client.app.state.xmp_store.read_develop(frame)
    assert develop.hdr_enabled is True
    assert develop.hdr_max_value == "4.00"
    assert develop.sdr_brightness == 0
    assert client.app.state.curation_index.get(frame.id).editorial.rating == 4
    assert (raw.read_bytes(), jpeg.read_bytes()) == media_before


def test_batch_combined_apply_reports_hdr_noop_when_only_editorial_changes(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, sidecar = _client_with_frame(
        library,
        cache,
        jpeg_bytes,
        sidecar=_partial_flag_xmp("1", "False"),
    )
    hdr_updates = {
        "HDREditMode": "1",
        "HDRMaxValue": "4.00",
        "SDRBrightness": "0",
        "SDRContrast": "0",
        "SDRClarity": "0",
        "SDRHighlights": "0",
        "SDRShadows": "0",
        "SDRWhites": "0",
        "SDRBlend": "0",
    }
    client.app.state.xmp_store.mutate_develop(frame, hdr_updates)
    raw = library / "2025.08/IMG_1234.RAF"
    jpeg = library / "2025.08/IMG_1234.JPG"
    sidecar_before = sidecar.read_bytes()
    develop_before = client.app.state.xmp_store.read_develop(frame)
    media_before = (raw.read_bytes(), jpeg.read_bytes())

    response = client.post(
        "/batch/apply",
        data=_batch_hdr_form_data(frame.id, rating_value=5),
        headers={"Origin": "http://testserver"},
    )

    assert response.status_code == 200
    document = lxml_html.fromstring(response.text)
    photo = document.xpath(f"//*[@data-batch-result-photo='{frame.id}']")[0]
    channels = photo.xpath(".//*[contains(@class, 'batch-channel')]")
    assert [" ".join(channel.text_content().split()) for channel in channels] == [
        "XMPXMP: metadata editorial publicada atomicamente.",
        (
            "Lightroom HDRLightroom HDR: os valores escolhidos já estavam satisfeitos; nenhuma "
            "alteração foi necessária."
        ),
    ]
    assert sidecar.read_bytes() != sidecar_before
    assert b'custom:keep="unchanged"' in sidecar.read_bytes()
    assert client.app.state.xmp_store.read(frame).rating == 5
    develop = client.app.state.xmp_store.read_develop(frame)
    assert develop.hdr_enabled is True
    assert develop.hdr_max_value == develop_before.hdr_max_value == "4.00"
    assert develop.sdr_brightness == develop_before.sdr_brightness == 0
    assert client.app.state.curation_index.get(frame.id).editorial.rating == 5
    assert (raw.read_bytes(), jpeg.read_bytes()) == media_before


def test_concurrent_sync_replays_batch_state_read_after_its_stale_xmp_observation(
    library_paths: tuple[Path, Path],
    jpeg_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
):
    library, cache = library_paths
    initial_sidecar = _partial_flag_xmp("1", "False").replace(b'xmp:Rating="4"', b'xmp:Rating="2"')
    client, frame, sidecar = _client_with_frame(
        library,
        cache,
        jpeg_bytes,
        sidecar=initial_sidecar,
    )
    raw = library / "2025.08/IMG_1234.RAF"
    jpeg = library / "2025.08/IMG_1234.JPG"
    media_before = (raw.read_bytes(), jpeg.read_bytes())
    stale_xmp_read = Event()
    release_sync = Event()
    real_read = XMPStore.read

    def read_then_pause(store: XMPStore, observed_frame):
        state = real_read(store, observed_frame)
        if observed_frame.id == frame.id and not stale_xmp_read.is_set():
            assert state.rating == 2
            stale_xmp_read.set()
            assert release_sync.wait(timeout=5)
        return state

    monkeypatch.setattr(XMPStore, "read", read_then_pause)

    started = _start_sync(client)
    assert started.status_code == 200
    assert stale_xmp_read.wait(timeout=5)

    try:
        response = client.post(
            "/batch/apply",
            data={
                "csrf": CSRF,
                "photo_ids": json.dumps([frame.id]),
                "flag_mode": "keep",
                "rating_mode": "set",
                "rating_value": "5",
                "label_mode": "keep",
                "keywords_mode": "keep",
                "fuji_mode": "keep",
                "hdr_mode": "keep",
            },
            headers={"Origin": "http://testserver"},
        )
        assert response.status_code == 200
        assert (indexed_after_batch := client.app.state.curation_index.get(frame.id))
        assert indexed_after_batch.editorial.rating == 5
    finally:
        release_sync.set()

    status = _wait_for_sync(client.app)
    indexed_after_sync = client.app.state.curation_index.get(frame.id)
    readback = real_read(client.app.state.xmp_store, frame)

    assert status.state == "complete"
    assert indexed_after_sync is not None
    assert indexed_after_sync.editorial.rating == 5
    assert readback.rating == 5
    assert sidecar.exists()
    assert (raw.read_bytes(), jpeg.read_bytes()) == media_before
    assert client.app.state.index_reconciler.last_result is not None
    assert client.app.state.index_reconciler.last_result.updated_count == 1


def test_batch_continues_selected_photos_after_first_sqlite_update_failure(
    library_paths: tuple[Path, Path],
    jpeg_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
):
    library, cache = library_paths
    for name in ("FIRST.JPG", "SECOND.JPG"):
        (library / name).write_bytes(jpeg_bytes)
    app = create_curation_app(library, cache, write_enabled=True, csrf_token=CSRF)
    client = TestClient(app)
    frames = tuple(app.state.curation_index.query_frames(FrameQuery(), 1, 24))
    photo_ids = tuple(frame.id for frame in frames)
    media_before = {frame.jpeg_rel: (library / frame.jpeg_rel).read_bytes() for frame in frames}
    real_update = app.state.curation_index.update_editorial_state
    update_attempts: list[str] = []

    def fail_first_update_with_wal(photo_id, state):
        update_attempts.append(photo_id)
        if len(update_attempts) == 1:
            Path(f"{app.state.curation_index.database_path}-wal").write_bytes(
                b"injected uncommitted WAL companion"
            )
        return real_update(photo_id, state)

    monkeypatch.setattr(
        app.state.curation_index,
        "update_editorial_state",
        fail_first_update_with_wal,
    )

    response = client.post(
        "/batch/apply",
        data={
            "csrf": CSRF,
            "photo_ids": json.dumps(photo_ids),
            "flag_mode": "keep",
            "rating_mode": "set",
            "rating_value": "5",
            "label_mode": "keep",
            "keywords_mode": "keep",
            "fuji_mode": "keep",
            "hdr_mode": "keep",
        },
        headers={"Origin": "http://testserver"},
    )

    assert response.status_code == 200
    document = lxml_html.fromstring(response.text)
    operation = document.xpath("//*[@data-batch-result='true']")[0]
    items = document.xpath("//*[@data-batch-result-photo]")
    assert operation.get("data-batch-outcome") == "partial"
    assert [item.get("data-batch-result-photo") for item in items] == list(photo_ids)
    assert [item.get("data-batch-outcome") for item in items] == ["partial", "partial"]
    assert update_attempts == list(photo_ids)
    assert "não existe mais no snapshot" not in response.text
    assert response.text.count("sidecar publicado, mas o índice SQLite exige sincronização") == 2
    assert app.state.curation_index.snapshot_state == "sync-required"
    for frame in frames:
        assert app.state.xmp_store.read(frame).rating == 5
        assert (library / frame.authority_rel).exists()
        assert (library / frame.jpeg_rel).read_bytes() == media_before[frame.jpeg_rel]


def test_batch_noop_reports_no_change_and_preserves_sidecar_hash_and_mtime(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, sidecar = _client_with_frame(
        library,
        cache,
        jpeg_bytes,
        sidecar=_partial_flag_xmp("1", "False"),
    )
    before_hash = hashlib.sha256(sidecar.read_bytes()).hexdigest()
    before_mtime_ns = sidecar.stat().st_mtime_ns

    response = client.post(
        "/batch/apply",
        data={
            "csrf": CSRF,
            "photo_ids": json.dumps([frame.id]),
            "flag_mode": "keep",
            "rating_mode": "set",
            "rating_value": "4",
            "label_mode": "keep",
            "keywords_mode": "keep",
            "fuji_mode": "keep",
            "hdr_mode": "keep",
        },
        headers={"Origin": "http://testserver"},
    )

    assert response.status_code == 200
    document = lxml_html.fromstring(response.text)
    operation = document.xpath("//*[@data-batch-result='true']")[0]
    photo = document.xpath(f"//*[@data-batch-result-photo='{frame.id}']")[0]
    assert operation.get("data-batch-outcome") == "success"
    assert photo.get("data-batch-outcome") == "success"
    assert "o estado editorial já estava satisfeito" in response.text
    assert "nenhuma alteração foi necessária" in response.text
    assert "metadata editorial publicada atomicamente" not in response.text
    assert hashlib.sha256(sidecar.read_bytes()).hexdigest() == before_hash
    assert sidecar.stat().st_mtime_ns == before_mtime_ns


def _batch_rating_form_data(photo_ids: list[str], rating_value: int = 4) -> dict[str, str]:
    return {
        "csrf": CSRF,
        "photo_ids": json.dumps(photo_ids),
        "flag_mode": "keep",
        "rating_mode": "set",
        "rating_value": str(rating_value),
        "label_mode": "keep",
        "keywords_mode": "keep",
        "fuji_mode": "keep",
        "hdr_mode": "keep",
    }


def test_batch_apply_route_accepts_selection_above_the_removed_hundred_photo_ceiling(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    for index in range(250):
        (library / f"IMG_{index:04d}.JPG").write_bytes(jpeg_bytes)
    app = create_curation_app(library, cache, write_enabled=True, csrf_token=CSRF)
    client = TestClient(app)
    frames = tuple(app.state.curation_index.query_frames(FrameQuery(), 1, 1000))
    selected = frames[:160]
    untouched = frames[160:]
    before = {frame.id: app.state.curation_index.get(frame.id).editorial for frame in frames}
    media_before = {
        frame.jpeg_rel: (library / frame.jpeg_rel).read_bytes() for frame in frames
    }
    form_data = _batch_rating_form_data([frame.id for frame in selected])

    assert len(frames) == 250
    assert len(form_data["photo_ids"]) > 4096

    response = client.post(
        "/batch/apply",
        data=form_data,
        headers={"Origin": "http://testserver"},
    )

    assert response.status_code == 200
    document = lxml_html.fromstring(response.text)
    items = document.xpath("//*[@data-batch-result-photo]")
    assert [item.get("data-batch-result-photo") for item in items] == [
        frame.id for frame in selected
    ]
    assert {item.get("data-batch-outcome") for item in items} == {"success"}
    for frame in selected:
        assert app.state.xmp_store.read(frame).rating == 4
        assert app.state.curation_index.get(frame.id).editorial.rating == 4
    for frame in untouched:
        assert not (library / frame.authority_rel).exists()
        assert app.state.curation_index.get(frame.id).editorial == before[frame.id]
    for frame in frames:
        assert (library / frame.jpeg_rel).read_bytes() == media_before[frame.jpeg_rel]


def test_batch_route_accepts_a_form_body_above_the_previous_transport_ceiling(
    library_paths: tuple[Path, Path],
):
    library, cache = library_paths
    app = create_curation_app(library, cache, write_enabled=True, csrf_token=CSRF)
    client = TestClient(app)
    photo_ids = [f"{index:024x}" for index in range(1500)]
    form_data = _batch_rating_form_data(photo_ids)

    assert len(form_data["photo_ids"]) > 16 * 1024

    response = client.post(
        "/batch/apply",
        data=form_data,
        headers={"Origin": "http://testserver"},
    )

    assert response.status_code == 200
    document = lxml_html.fromstring(response.text)
    items = document.xpath("//*[@data-batch-result-photo]")
    assert [item.get("data-batch-result-photo") for item in items] == photo_ids
    assert {item.get("data-batch-outcome") for item in items} == {"failed"}


def test_batch_body_cap_is_sixteen_mebibytes():
    assert MAX_BATCH_BODY_BYTES == 16 * 1024 * 1024


def test_batch_route_accepts_a_body_above_the_previous_four_mebibyte_cap(
    library_paths: tuple[Path, Path],
):
    library, cache = library_paths
    app = create_curation_app(library, cache, write_enabled=True, csrf_token=CSRF)
    client = TestClient(app)
    # One id repeated: this pins the transport cap, not the fan-out into the result panel.
    photo_ids = ["0" * 24] * (4 * 1024 * 1024 // 27 + 2048)
    body = urlencode(_batch_rating_form_data(photo_ids))

    assert len(body) > 4 * 1024 * 1024
    assert len(body) < 16 * 1024 * 1024

    response = client.post(
        "/batch/apply",
        content=body.encode(),
        headers={
            "Origin": "http://testserver",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )

    assert response.status_code == 200


def test_batch_route_rejects_a_body_above_sixteen_mebibytes(
    library_paths: tuple[Path, Path],
):
    library, cache = library_paths
    app = create_curation_app(library, cache, write_enabled=True, csrf_token=CSRF)
    client = TestClient(app)
    oversized_count = 16 * 1024 * 1024 // 27 + 2048
    oversized_selection = json.dumps(["0" * 24] * oversized_count)
    body = f"csrf={CSRF}&photo_ids={oversized_selection}"

    assert len(body) > 16 * 1024 * 1024

    response = client.post(
        "/batch/apply",
        content=body.encode(),
        headers={
            "Origin": "http://testserver",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )

    assert response.status_code == 413


def test_other_routes_keep_the_default_bounded_form_body(library_paths: tuple[Path, Path]):
    library, cache = library_paths
    app = create_curation_app(library, cache, csrf_token=CSRF)
    client = TestClient(app)

    response = client.post(
        "/settings/sync",
        content=("csrf=" + CSRF + "x" * (4096 + 1024)).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    assert response.status_code == 413


def test_detail_ui_and_gallery_index_show_flat_and_same_leaf_hierarchy(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    sidecar = b"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/"
   xmlns:xmpDM="http://ns.adobe.com/xmp/1.0/DynamicMedia/"
   xmlns:dc="http://purl.org/dc/elements/1.1/"
   xmlns:lr="http://ns.adobe.com/lightroom/1.0/"
   xmpDM:pick="0">
   <dc:subject><rdf:Bag><rdf:li>2025</rdf:li></rdf:Bag></dc:subject>
   <lr:hierarchicalSubject><rdf:Bag><rdf:li>contexto|2025</rdf:li></rdf:Bag></lr:hierarchicalSubject>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>"""
    client, frame, xmp_path = _client_with_frame(library, cache, jpeg_bytes, sidecar=sidecar)

    detail = client.get(f"/photo/{frame.id}")
    flat_filter = client.get("/?keyword=2025")
    hierarchy_filter = client.get("/?keyword=CONTEXTO|2025")

    assert detail.status_code == 200
    document = lxml_html.fromstring(detail.text)
    chips = [
        " ".join(node.text_content().split())
        for node in document.xpath(
            "//*[contains(concat(' ', normalize-space(@class), ' '), ' keyword-chip-label ')]"
        )
    ]
    assert chips == ["2025", "contexto › 2025"]
    assert frame.display_name in flat_filter.text
    assert frame.display_name in hierarchy_filter.text
    assert client.app.state.curation_index.get(frame.id).editorial.keywords == (
        "2025",
        "contexto|2025",
    )

    remove_hierarchy = client.post(
        f"/photo/{frame.id}/keyword/remove",
        data={"csrf": CSRF, "keyword": "contexto|2025"},
        headers={"HX-Request": "true", "Origin": "http://testserver"},
    )

    assert remove_hierarchy.status_code == 200
    assert _xmp_array_values(xmp_path, SUBJECT) == ["2025"]
    assert _xmp_array_values(xmp_path, HIERARCHICAL_SUBJECT) == []
    assert client.app.state.curation_index.get(frame.id).editorial.keywords == ("2025",)


def test_gallery_and_detail_bound_invalid_existing_keyword_sidecar(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, sidecar = _client_with_frame(library, cache, jpeg_bytes)
    sidecar.write_bytes(_invalid_keyword_xmp())
    client = TestClient(client.app, raise_server_exceptions=False)

    gallery = client.get("/")
    detail = client.get(f"/photo/{frame.id}")

    assert gallery.status_code == 200
    assert detail.status_code == 200
    assert "erro de leitura do XMP" in gallery.text
    assert "XMP não pôde ser lido" in detail.text
    assert "Keywords indisponíveis" in detail.text


def test_sync_bounds_invalid_existing_keyword_to_photo_without_failing_snapshot(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, sidecar = _client_with_frame(library, cache, jpeg_bytes)
    sidecar.write_bytes(_invalid_keyword_xmp())
    before = sidecar.read_bytes()

    started = _start_sync(client)
    status = _wait_for_sync(client.app)

    assert started.status_code == 200
    assert status.state == "complete"
    assert client.app.state.curation_index.get(frame.id).editorial.keywords == ()
    assert sidecar.read_bytes() == before


def test_cross_field_flag_values_use_pick_without_blocking_other_editorial_fields(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, sidecar = _client_with_frame(
        library,
        cache,
        jpeg_bytes,
        sidecar=_partial_flag_xmp("1", "False"),
    )
    before = sidecar.read_bytes()

    gallery = client.get("/")
    detail = client.get(f"/photo/{frame.id}")

    assert gallery.status_code == 200
    assert "erro de leitura do XMP" not in gallery.text
    assert "card-state-error" not in gallery.text
    assert 'class="card-error"' not in gallery.text
    assert detail.status_code == 200
    assert "XMP não pôde ser lido" not in detail.text
    assert "Keywords indisponíveis" not in detail.text
    document = lxml_html.fromstring(detail.text)
    flag_group = document.xpath("//*[@data-inspector-group='flag']")[0]
    rating_group = document.xpath("//*[@data-inspector-group='rating']")[0]
    label_group = document.xpath("//*[@data-inspector-group='label']")[0]
    assert not document.xpath(
        "//*[contains(concat(' ', normalize-space(@class), ' '), ' flag-field-message ')]"
    )
    assert len(flag_group.xpath(".//button[not(@disabled)]")) == 3
    assert flag_group.xpath(".//button[@aria-pressed='true' and @aria-label='Marcar como Pick']")
    assert len(rating_group.xpath(".//button[not(@disabled)]")) == 6
    assert len(label_group.xpath(".//button[not(@disabled)]")) == 4
    assert rating_group.xpath(".//button[@aria-pressed='true' and @aria-label='4 estrelas']")
    assert label_group.xpath(".//button[@aria-pressed='true' and @aria-label='Verde']")
    assert document.xpath("//input[@name='keyword' and not(@disabled)]")
    assert "existing-keyword" in detail.text

    added = client.post(
        f"/photo/{frame.id}/keyword/add",
        data={"csrf": CSRF, "keyword": "old-cars"},
        headers={"HX-Request": "true", "Origin": "http://testserver"},
    )
    updated = sidecar.read_bytes()

    assert added.status_code == 200
    assert "Keyword adicionada: old-cars." in added.text
    assert _xmp_array_values(sidecar, SUBJECT) == ["existing-keyword", "old-cars"]
    assert b'xmpDM:pick="1"' in updated
    assert b'xmpDM:good="False"' in updated
    assert b'custom:keep="unchanged"' in updated
    assert b"preserve-web-partial-flag-comment" in updated
    assert before != updated
    indexed = client.app.state.curation_index.get(frame.id)
    assert indexed is not None
    assert indexed.editorial.flag is Flag.PICK
    assert indexed.editorial.good is False
    assert indexed.editorial.rating == 4
    assert indexed.editorial.label == "Green"
    assert indexed.editorial.keywords == ("existing-keyword", "old-cars")


def test_good_only_is_independent_in_ui_index_and_flag_filters(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, sidecar = _client_with_frame(
        library,
        cache,
        jpeg_bytes,
        sidecar=_partial_flag_xmp(None, "False"),
    )

    gallery = client.get("/")
    detail = client.get(f"/photo/{frame.id}")
    document = lxml_html.fromstring(detail.text)
    flag_group = document.xpath("//*[@data-inspector-group='flag']")[0]
    gallery_document = lxml_html.fromstring(gallery.text)
    card = gallery_document.get_element_by_id(f"photo-card-{frame.id}")
    indexed = client.app.state.curation_index.get(frame.id)

    assert gallery.status_code == 200
    assert "is-rejected" not in card.get("class", "").split()
    assert card.xpath("./a[contains(@title, 'Sem flag')]")
    assert detail.status_code == 200
    assert flag_group.xpath(".//button[@aria-label='Remover flag' and @aria-pressed='true']")
    assert not flag_group.xpath(
        ".//button[@aria-label='Marcar como Reject' and @aria-pressed='true']"
    )
    assert document.xpath("//input[@name='keyword' and not(@disabled)]")
    assert "XMP não pôde ser lido" not in detail.text
    assert indexed is not None
    assert indexed.editorial.flag is Flag.UNFLAGGED
    assert indexed.editorial.good is False
    assert client.app.state.curation_index.query_count(FrameQuery(flag="reject")) == 0
    assert client.app.state.curation_index.query_count(FrameQuery(flag="unflagged")) == 1
    assert b"xmpDM:pick=" not in sidecar.read_bytes()
    assert b'xmpDM:good="False"' in sidecar.read_bytes()


def test_gallery_exposes_batch_selectors_only_after_an_explicit_accessible_mode(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, _ = _client_with_frame(library, cache, jpeg_bytes)

    gallery = client.get("/")
    document = lxml_html.fromstring(gallery.text)
    mode_buttons = document.xpath("//button[@data-batch-mode-toggle='true']")
    selectors = document.xpath(
        f"//*[@id='photo-card-{frame.id}']//button[@data-batch-toggle='true']"
    )

    assert gallery.status_code == 200
    assert len(mode_buttons) == 1
    assert mode_buttons[0].get("aria-pressed") == "false"
    assert mode_buttons[0].get("aria-label") == "Entrar no modo de seleção em lote"
    assert len(selectors) == 1
    assert selectors[0].get("hidden") is not None


def test_detail_ui_rejects_new_hierarchical_keyword_without_mutating_xmp(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, sidecar = _client_with_frame(library, cache, jpeg_bytes)
    assert not sidecar.exists()

    add = client.post(
        f"/photo/{frame.id}/keyword/add",
        data={"csrf": CSRF, "keyword": "contexto|2025"},
        headers={"HX-Request": "true", "Origin": "http://testserver"},
    )

    assert add.status_code == 200
    assert add.headers["X-PhotoTool-Error-Status"] == "400"
    assert "somente keywords planas" in add.text
    assert not sidecar.exists()
    assert client.app.state.curation_index.get(frame.id).editorial.keywords == ()


def test_detail_inspector_uses_compact_rails_and_trailing_keyword_action(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    long_keyword = "São Paulo — carros antigos — " + "memória-urbana-" * 5 + "fim"
    sidecar = f"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/"
   xmlns:xmpDM="http://ns.adobe.com/xmp/1.0/DynamicMedia/"
   xmlns:dc="http://purl.org/dc/elements/1.1/"
   xmlns:lr="http://ns.adobe.com/lightroom/1.0/"
   xmpDM:pick="1" xmpDM:good="True" xmp:Rating="3" xmp:Label="Yellow">
   <dc:subject><rdf:Bag><rdf:li>{long_keyword}</rdf:li><rdf:li>ação</rdf:li></rdf:Bag></dc:subject>
   <lr:hierarchicalSubject><rdf:Bag><rdf:li>projetos|{long_keyword}</rdf:li></rdf:Bag></lr:hierarchicalSubject>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>""".encode()
    client, frame, _ = _client_with_frame(library, cache, jpeg_bytes, sidecar=sidecar)

    detail = client.get(f"/photo/{frame.id}")
    css = client.get("/asset/style?v=" + client.app.state.asset_versions["style"])

    assert detail.status_code == 200
    document = lxml_html.fromstring(detail.text)
    for group_label, expected_count in (("Flag", 3), ("Estrelas", 6), ("Cor", 4)):
        group = document.xpath(
            f"//*[@role='group' and @aria-label='{group_label}' and @data-inspector-group]"
        )[0]
        buttons = group.xpath(".//button")
        selected = group.xpath(".//button[@aria-pressed='true']")
        assert len(buttons) == expected_count
        assert len(selected) == 1

    keyword_form = document.xpath("//form[contains(@class, 'keyword-add-form')]")[0]
    keyword_input = keyword_form.xpath(".//input[@type='search' and @name='keyword']")[0]
    keyword_button = keyword_form.xpath(".//button[contains(@class, 'keyword-add-button')]")[0]
    assert keyword_input.get("aria-label") == "Nova keyword"
    assert keyword_button.get("aria-label") == "Adicionar keyword"
    assert keyword_button.get("title") == "Adicionar"
    assert keyword_button.xpath(
        ".//span[contains(@class, 'sr-only')][normalize-space()='Adicionar keyword']"
    )
    assert not keyword_button.xpath(".//span[not(contains(@class, 'sr-only'))]")
    assert "Adicionar</span>" not in etree.tostring(keyword_form, encoding="unicode")
    assert "0 keywords" not in detail.text
    assert "2 keywords" not in detail.text
    chip_labels = document.xpath(
        "//*[contains(concat(' ', normalize-space(@class), ' '), ' keyword-chip-label ')]"
    )
    assert any("São Paulo" in label.text_content() for label in chip_labels)
    assert any(
        label.get("title") and "memória-urbana" in label.get("title") for label in chip_labels
    )

    assert "grid-template-columns: minmax(0, 1fr) 44px" in css.text
    assert ".keyword-add-button" in css.text
    assert "width: 44px" in css.text
    assert "overflow-wrap: anywhere" in css.text
    assert "white-space: normal" in css.text
    assert ".control-row button.active::after" in css.text
    assert 'content: "✓"' in css.text


def test_keyword_xmp_write_reports_sync_required_when_index_update_fails(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes, monkeypatch: pytest.MonkeyPatch
):
    library, cache = library_paths
    client, frame, sidecar = _client_with_frame(library, cache, jpeg_bytes)

    def fail_index_update(_photo_id, _state):
        raise sqlite3.OperationalError("injected stale keyword index")

    monkeypatch.setattr(
        client.app.state.curation_index, "update_editorial_state", fail_index_update
    )

    add = client.post(
        f"/photo/{frame.id}/keyword/add?flag=pick",
        data={"csrf": CSRF, "keyword": "stale-index"},
        headers={"HX-Request": "true", "Origin": "http://testserver"},
    )
    filtered_after_add = client.get("/?keyword=stale-index")

    assert add.status_code == 200
    assert add.headers["X-PhotoTool-Error-Status"] == "503"
    assert "Keyword adicionada" not in add.text
    assert "XMP foi atualizado" in add.text
    assert "índice" in add.text
    assert "Sincronize a biblioteca" in add.text
    assert _xmp_array_values(sidecar, SUBJECT) == ["stale-index"]
    assert _xmp_array_values(sidecar, HIERARCHICAL_SUBJECT) == ["stale-index"]
    assert frame.display_name not in filtered_after_add.text
    assert client.app.state.curation_index.snapshot_state == "sync-required"


def test_asset_urls_are_content_versioned_and_cache_coherent(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes, tmp_path: Path
):
    library, cache = library_paths
    (library / "ASSET.JPG").write_bytes(jpeg_bytes)
    app = create_curation_app(library, cache, csrf_token=CSRF)
    client = TestClient(app)
    style_version = app.state.asset_versions["style"]
    app_version = app.state.asset_versions["app"]

    gallery = client.get("/")
    error_page = client.get(f"/?page={MAX_GALLERY_PAGE + 1}")
    style = client.get(f"/asset/style?v={style_version}")
    stale_style = client.get("/asset/style?v=stale")
    app_asset = client.get(f"/asset/app?v={app_version}")

    assert f"/asset/style?v={style_version}" in gallery.text
    assert f"/asset/app?v={app_version}" in gallery.text
    assert f"/asset/style?v={style_version}" in error_page.text
    assert f"/asset/app?v={app_version}" in error_page.text
    assert style.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert app_asset.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert stale_style.headers["cache-control"] == "no-cache, max-age=0, must-revalidate"
    assert style.headers["etag"] == f'"{style_version}"'

    scratch = tmp_path / "asset.txt"
    scratch.write_text("primeira geração", encoding="utf-8")
    first = _asset_digest(scratch)
    scratch.write_text("segunda geração", encoding="utf-8")
    assert _asset_digest(scratch) != first


def test_date_filter_options_are_bounded_to_observed_capture_dates(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    (library / "JULY.JPG").write_bytes(_metadata_jpeg("2026:07:14 09:08:07"))
    (library / "JULY-LATER.JPG").write_bytes(_metadata_jpeg("2026:07:20 10:11:12"))
    (library / "MARCH.JPG").write_bytes(_metadata_jpeg("2025:03:02 03:04:05"))
    (library / "NO-DATE.JPG").write_bytes(jpeg_bytes)
    app = create_curation_app(library, cache, csrf_token=CSRF)

    options = app.state.curation_index.date_filter_options()
    no_filter = app.state.curation_index.query_frames(FrameQuery(), 1, 10)
    july_filter = app.state.curation_index.query_frames(
        FrameQuery(start_date="2026-07-01", end_date="2026-07-31"), 1, 10
    )

    assert options.years == ((2026, 2), (2025, 1))
    assert options.months_for(2026) == ((7, 2),)
    assert options.days_for(2026, 7) == ((20, 1), (14, 1))
    assert {frame.display_name for frame in no_filter} == {
        "JULY.JPG",
        "JULY-LATER.JPG",
        "MARCH.JPG",
        "NO-DATE.JPG",
    }
    assert {frame.display_name for frame in july_filter} == {"JULY.JPG", "JULY-LATER.JPG"}


def test_date_drilldown_html_uses_start_end_without_extra_query_semantics(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    (library / "JULY.JPG").write_bytes(_metadata_jpeg("2026:07:14 09:08:07"))
    (library / "AUGUST.JPG").write_bytes(_metadata_jpeg("2026:08:03 09:08:07"))
    (library / "OLD.JPG").write_bytes(_metadata_jpeg("2025:01:02 09:08:07"))
    client = TestClient(create_curation_app(library, cache, csrf_token=CSRF))

    gallery = client.get("/")
    selected_year = client.get("/?start=2026-01-01&end=2026-12-31")
    selected_month = client.get("/?start=2026-07-01&end=2026-07-31")
    selected_day = client.get("/?start=2026-07-14&end=2026-07-14")

    assert gallery.status_code == 200
    assert 'data-date-choice="true"' in gallery.text
    assert 'data-date-level="year"' in gallery.text
    assert 'data-date-start="2026-01-01"' in gallery.text
    assert 'data-date-end="2026-12-31"' in gallery.text
    assert 'name="start"' in gallery.text
    assert 'name="end"' in gallery.text
    assert 'name="date_year"' not in gallery.text
    assert 'name="date_month"' not in gallery.text
    assert "Intervalo específico" in gallery.text
    assert "Sem JavaScript, use Intervalo específico e pressione Aplicar." in gallery.text
    assert 'type="button"' in gallery.text
    assert 'data-date-choice="true"' in gallery.text

    assert 'data-date-level="month"' in selected_year.text
    assert "jul" in selected_year.text
    assert "ago" in selected_year.text
    assert 'data-date-start="2026-07-01"' in selected_year.text
    assert 'data-date-end="2026-07-31"' in selected_year.text
    assert 'class="date-choice date-choice-year is-active"' in selected_year.text
    assert 'data-date-level-panel="month" data-date-year="2026"' in selected_year.text

    assert 'data-date-level="day"' in selected_month.text
    assert 'data-date-start="2026-07-14"' in selected_month.text
    assert 'data-date-end="2026-07-14"' in selected_month.text
    assert 'class="date-choice date-choice-month is-active"' in selected_month.text

    assert 'class="date-choice date-choice-day is-active"' in selected_day.text
    assert 'value="2026-07-14" data-date-bound="start"' in selected_day.text
    assert 'value="2026-07-14" data-date-bound="end"' in selected_day.text


def test_query_state_is_preserved_in_pagination_detail_navigation_and_return(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    for number in range(25):
        (library / f"IMG_{number:04}.JPG").write_bytes(jpeg_bytes)
    app = create_curation_app(library, cache, write_enabled=True, csrf_token=CSRF)
    client = TestClient(app)
    query = FrameQuery(search="IMG", min_rating=0, gps="missing")
    frame = app.state.curation_index.query_frames(query, 2, 24)[0]

    gallery = client.get("/?q=IMG&min_rating=0&gps=missing&page=2")
    detail_url = f"/photo/{frame.id}?q=IMG&min_rating=0&gps=missing&page=2"
    detail = client.get(detail_url)

    assert gallery.status_code == 200
    assert (
        f'href="/photo/{frame.id}?q=IMG&amp;min_rating=0&amp;gps=missing&amp;page=2"'
        in gallery.text
    )
    assert detail.status_code == 200
    assert 'href="/?q=IMG&amp;min_rating=0&amp;gps=missing&amp;page=2"' in detail.text
    assert "?q=IMG&amp;min_rating=0&amp;gps=missing&amp;page=2" in detail.text
    assert (
        f'action="/photo/{frame.id}/flag/pick?q=IMG&amp;min_rating=0&amp;gps=missing&amp;page=2"'
        in detail.text
    )


def test_applied_filter_chips_use_href_navigation_not_draft_clear_controls(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    (library / "FILTERED.JPG").write_bytes(jpeg_bytes)
    client = TestClient(create_curation_app(library, cache, csrf_token=CSRF))

    response = client.get("/?start=2026-07-12&end=2026-07-12&flag=pick&min_rating=5&gps=missing")

    assert response.status_code == 200
    document = lxml_html.fromstring(response.text)
    pick_chip = document.xpath(
        "//a[contains(concat(' ', normalize-space(@class), ' '), ' active-filter-chip ')][.//span[normalize-space()='Pick']]"
    )[0]
    assert pick_chip.get("href") == "/?start=2026-07-12&end=2026-07-12&min_rating=5&gps=missing"
    assert pick_chip.get("data-applied-clear-query") == "flag"
    assert pick_chip.get("data-clear-query") is None
    assert pick_chip.get("aria-label") == "Remover filtro aplicado Pick"
    assert not document.xpath("//*[@data-clear-query]")
    assert document.xpath("//button[@type='button' and @data-date-clear='true']")

    equipment_document = lxml_html.fromstring(client.get("/?camera=FUJIFILM+X-T5").text)
    assert equipment_document.xpath("//button[@type='button' and @data-clear-filter]")


def test_gallery_page_parameter_has_an_explicit_upper_bound(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    (library / "PAGED.JPG").write_bytes(jpeg_bytes)
    app = create_curation_app(library, cache, write_enabled=True, csrf_token=CSRF)
    frame = app.state.curation_index.query_frames(FrameQuery(), 1, 24)[0]
    client = TestClient(app)
    huge_page = "9" * 100

    assert client.get(f"/?page={MAX_GALLERY_PAGE}").status_code == 200
    for path in (
        f"/?page={MAX_GALLERY_PAGE + 1}",
        f"/?page={huge_page}",
        f"/gallery?page={huge_page}",
        f"/photo/{frame.id}?page={huge_page}",
    ):
        response = client.get(path)
        assert response.status_code == 400
        if path.startswith("/gallery"):
            assert response.text == "Invalid page"
        else:
            assert "Filtro inválido" in response.text
            assert "Invalid page" in response.text
            assert "Limpar filtros" in response.text


def test_gallery_keyword_filter_rejects_oversized_values_without_truncating(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    (library / "KEYWORD.JPG").write_bytes(jpeg_bytes)
    client = TestClient(create_curation_app(library, cache, csrf_token=CSRF))

    response = client.get("/", params={"keyword": "x" * 161})

    assert response.status_code == 400
    assert "Filtro inválido" in response.text
    assert "Invalid keyword filter" in response.text


def test_min_rating_zero_filter_label_states_zero_or_more(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    (library / "ZERO-PLUS.JPG").write_bytes(jpeg_bytes)
    client = TestClient(create_curation_app(library, cache, csrf_token=CSRF))

    response = client.get("/?min_rating=0")

    assert response.status_code == 200
    document = lxml_html.fromstring(response.text)
    selected_zero = document.xpath(
        "//input[@type='radio' and @name='min_rating' and @value='0' and @checked]"
    )
    assert len(selected_zero) == 1
    selected_label = selected_zero[0].getparent()
    assert "is-active" in selected_label.get("class", "").split()
    assert selected_label.get("data-selected") == "true"
    assert selected_label.xpath(".//span[contains(@class, 'filter-choice-selected')]")
    assert document.xpath(
        "//label[contains(@class, 'filter-mode-tab-stars') and @aria-selected='true']"
    )
    assert " ".join(selected_label.text_content().split()).count("0+") == 1
    assert not document.xpath("//select[@name='min_rating']/option[text()='Sem estrelas']")

    any_document = lxml_html.fromstring(client.get("/").text)
    selected_any = any_document.xpath(
        "//input[@type='radio' and @name='min_rating' and @value='' and @checked]"
    )[0].getparent()
    assert " ".join(selected_any.text_content().split()).count("Qualquer") == 1
    assert "data-auto-submit" not in response.text
    assert document.xpath("//button[@type='submit']//span[text()='Aplicar']")


def test_gallery_preserves_portrait_landscape_square_and_panorama_dimensions(
    library_paths: tuple[Path, Path],
):
    library, cache = library_paths
    month = library / "2026.07"
    month.mkdir()
    examples = {
        "PORTRAIT.JPG": ((600, 900), "portrait"),
        "LANDSCAPE.JPG": ((900, 600), "landscape"),
        "SQUARE.JPG": ((700, 700), "square"),
        "PANORAMA.JPG": ((1600, 600), "panorama"),
    }
    for filename, (size, _) in examples.items():
        (month / filename).write_bytes(_jpeg(size, "#79523d"))
    client = TestClient(create_curation_app(library, cache, csrf_token=CSRF))

    response = client.get("/?folder=2026.07")

    assert response.status_code == 200
    for filename, (size, orientation) in examples.items():
        assert filename in response.text
        assert f'width="{size[0]}" height="{size[1]}"' in response.text
        assert f'class="photo-card {orientation}"' in response.text


def test_cold_start_serves_valid_snapshot_without_calling_scanner(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    photo = library / "CACHED.JPG"
    photo.write_bytes(jpeg_bytes)
    seeded = create_curation_app(library, cache, csrf_token=CSRF)
    frame = seeded.state.curation_index.list_frames(".", 1, 24)[0]
    database = cache / "curation.sqlite3"
    database_before = (database.read_bytes(), database.stat().st_mtime_ns)
    photo_before = (photo.read_bytes(), photo.stat().st_mtime_ns)

    with (
        patch.object(
            IndexReconciler,
            "_scan",
            side_effect=AssertionError("cold start must not scan"),
        ),
        patch(
            "phototool_curation.library.os.fwalk",
            side_effect=AssertionError("cold start must not traverse the library"),
        ) as forbidden_walk,
    ):
        started_at = time.perf_counter()
        app = create_cold_start_app(library, cache, csrf_token=CSRF)
        construction_seconds = time.perf_counter() - started_at

    client = TestClient(app)
    response = client.get("/")
    settings = client.get("/settings")

    assert response.status_code == 200
    assert frame.display_name in response.text
    assert "Snapshot carregado: 1 fotografia." in settings.text
    assert construction_seconds < 0.5
    forbidden_walk.assert_not_called()
    assert (database.read_bytes(), database.stat().st_mtime_ns) == database_before
    assert (photo.read_bytes(), photo.stat().st_mtime_ns) == photo_before


def test_cold_start_refuses_v2_snapshot_without_keyword_table_as_sync_required(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    photo = library / "LEGACY-KEYWORDS.JPG"
    photo.write_bytes(jpeg_bytes)
    create_curation_app(library, cache, csrf_token=CSRF)
    database = cache / "curation.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("DROP TABLE frame_keywords")
        connection.execute("PRAGMA user_version=2")
        connection.execute("UPDATE index_metadata SET value='2' WHERE key='format_version'")
    database_before = (database.read_bytes(), database.stat().st_mtime_ns)

    with patch.object(
        IndexReconciler,
        "_scan",
        side_effect=AssertionError("cold start must not scan v2 keyword-incomplete snapshot"),
    ) as forbidden_scan:
        app = create_cold_start_app(library, cache, csrf_token=CSRF)
        client = TestClient(app)
        gallery = client.get("/")
        filtered = client.get("/?keyword=old-cars")
        settings = client.get("/settings")

    assert gallery.status_code == 200
    assert filtered.status_code == 200
    assert settings.status_code == 200
    assert app.state.curation_index.snapshot_state == "sync-required"
    assert "LEGACY-KEYWORDS.JPG" not in gallery.text
    assert "LEGACY-KEYWORDS.JPG" not in filtered.text
    assert "Snapshot de uma versão anterior" in settings.text
    assert "Sincronize a biblioteca" in settings.text
    forbidden_scan.assert_not_called()
    assert (database.read_bytes(), database.stat().st_mtime_ns) == database_before


def test_valid_snapshot_serves_root_and_settings_without_first_request_directory_scan(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    month = library / "2026.07"
    month.mkdir()
    photos = []
    for number in range(24):
        photo = month / f"IMG_{number:04}.JPG"
        photo.write_bytes(jpeg_bytes)
        photos.append(photo)

    create_curation_app(library, cache, csrf_token=CSRF)
    database = cache / "curation.sqlite3"
    database_before = (database.read_bytes(), database.stat().st_mtime_ns)
    photos_before = [(photo.read_bytes(), photo.stat().st_mtime_ns) for photo in photos]

    with (
        patch.object(
            IndexReconciler,
            "_scan",
            side_effect=AssertionError("snapshot requests must not scan the library"),
        ) as forbidden_scan,
        patch.object(
            XMPStore,
            "_validate_topology",
            side_effect=AssertionError("snapshot reads must not enumerate photo directories"),
        ) as forbidden_topology_scan,
        patch(
            "phototool_curation.library.os.fwalk",
            side_effect=AssertionError("snapshot requests must not traverse the library"),
        ) as forbidden_walk,
        patch(
            "phototool_curation.library.extract_photo_metadata",
            side_effect=AssertionError("snapshot requests must not extract metadata"),
        ) as forbidden_metadata,
    ):
        app = create_cold_start_app(library, cache, csrf_token=CSRF)
        assert app.state.curation_index.snapshot_ready
        client = TestClient(app)
        root = client.get("/?folder=2026.07")
        settings = client.get("/settings")
        request_paths = ["/?folder=2026.07", "/settings"] * 8
        with ThreadPoolExecutor(max_workers=8) as executor:
            repeated = list(executor.map(client.get, request_paths))

    assert settings.status_code == 200
    assert root.status_code == 200
    assert root.text.count('class="photo-card ') == 24
    assert all(response.status_code == 200 for response in repeated)
    assert all(
        response.text.count('class="photo-card ') == 24
        for path, response in zip(request_paths, repeated, strict=True)
        if path.startswith("/") and not path.startswith("/settings")
    )
    forbidden_scan.assert_not_called()
    forbidden_topology_scan.assert_not_called()
    forbidden_walk.assert_not_called()
    forbidden_metadata.assert_not_called()
    assert (database.read_bytes(), database.stat().st_mtime_ns) == database_before
    assert [(photo.read_bytes(), photo.stat().st_mtime_ns) for photo in photos] == photos_before


def test_unsafe_bounded_sync_summary_is_ignored_during_cold_start(
    library_paths: tuple[Path, Path],
    unsafe_sync_summary: tuple[bytes, type[Exception]],
    caplog,
):
    library, cache = library_paths
    summary, expected_rejection = unsafe_sync_summary
    summary_path = cache / "sync-summary.json"
    summary_path.write_bytes(summary)
    summary_before = summary_path.read_bytes()
    metadata_before = summary_path.stat()

    with _parser_configuration(expected_rejection):
        with pytest.raises(expected_rejection) as parser_rejection:
            json.loads(summary_before)
        assert type(parser_rejection.value) is expected_rejection

        with (
            caplog.at_level(logging.ERROR, logger="phototool_curation.reconciliation"),
            patch.object(
                IndexReconciler,
                "_scan",
                side_effect=AssertionError("cold start must not scan"),
            ) as forbidden_scan,
        ):
            app = create_cold_start_app(library, cache, csrf_token=CSRF)
            settings = TestClient(app).get("/settings")

    assert settings.status_code == 200
    assert app.state.index_reconciler.status.state == "idle"
    assert app.state.index_reconciler.worker is None
    assert not forbidden_scan.called
    assert any(
        record.getMessage() == "Persisted sync summary was ignored safely"
        for record in caplog.records
    )
    assert summary_path.exists()
    assert summary_path.read_bytes() == summary_before
    metadata_after = summary_path.stat()
    assert (
        metadata_after.st_ino,
        metadata_after.st_size,
        metadata_after.st_mtime_ns,
    ) == (
        metadata_before.st_ino,
        metadata_before.st_size,
        metadata_before.st_mtime_ns,
    )


def test_extreme_bounded_numeric_summary_is_ignored_during_cold_start(
    library_paths: tuple[Path, Path],
    caplog,
):
    library, cache = library_paths
    summary = _summary_with_4000_digit_duration()
    assert len(summary) < 16 * 1024
    parsed_duration = json.loads(summary)["result"]["duration_seconds"]
    assert type(parsed_duration) is int
    with pytest.raises(OverflowError):
        float(parsed_duration)

    summary_path = cache / "sync-summary.json"
    summary_path.write_bytes(summary)
    summary_before = summary_path.read_bytes()
    metadata_before = summary_path.stat()

    with (
        caplog.at_level(logging.ERROR, logger="phototool_curation.reconciliation"),
        patch.object(
            IndexReconciler,
            "_scan",
            side_effect=AssertionError("cold start must not scan"),
        ) as forbidden_scan,
    ):
        app = create_cold_start_app(library, cache, csrf_token=CSRF)
        settings = TestClient(app).get("/settings")

    assert settings.status_code == 200
    assert app.state.index_reconciler.status.state == "idle"
    assert app.state.index_reconciler.worker is None
    forbidden_scan.assert_not_called()
    assert any(
        record.getMessage() == "Persisted sync summary was ignored safely"
        for record in caplog.records
    )
    assert summary_path.read_bytes() == summary_before
    metadata_after = summary_path.stat()
    assert (
        metadata_after.st_ino,
        metadata_after.st_size,
        metadata_after.st_mtime_ns,
    ) == (
        metadata_before.st_ino,
        metadata_before.st_size,
        metadata_before.st_mtime_ns,
    )


def test_cold_start_without_cache_opens_http_and_builds_only_after_explicit_post(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    (library / "WAITING.JPG").write_bytes(jpeg_bytes)
    database = cache / "curation.sqlite3"

    app = create_cold_start_app(library, cache, csrf_token=CSRF)
    client = TestClient(app)
    cold = client.get("/")
    settings = client.get("/settings")

    assert cold.status_code == 200
    assert "Nenhum snapshot disponível. Sincronize a biblioteca." in settings.text
    assert "WAITING.JPG" not in cold.text
    assert not database.exists()

    started = _start_sync(client)
    status = _wait_for_sync(app)

    assert started.status_code == 200
    assert started.headers["x-phototool-sync"] == "started"
    assert status.state == "complete"
    assert "WAITING.JPG" in client.get("/").text
    assert database.exists()
    assert app.state.curation_index.snapshot_ready


def test_committed_empty_snapshot_is_distinct_from_missing_cache(library_paths: tuple[Path, Path]):
    library, cache = library_paths
    boundary = LibraryBoundary(library)
    index = CurationIndex(cache / "curation.sqlite3", library_identity=boundary.identity)
    index.rebuild([])

    app = create_cold_start_app(library, cache, csrf_token=CSRF)
    response = TestClient(app).get("/settings")

    assert response.status_code == 200
    assert "Snapshot carregado: 0 fotografias." in response.text
    assert "Nenhum snapshot disponível" not in response.text


@pytest.mark.parametrize("invalid_kind", ["corrupt", "incompatible", "incomplete"])
def test_invalid_cache_opens_http_and_failed_refresh_preserves_its_bytes(
    tmp_path: Path, jpeg_bytes: bytes, invalid_kind: str
):
    library = tmp_path / "library"
    cache = tmp_path / "cache"
    library.mkdir()
    cache.mkdir()
    (library / "RECOVERABLE.JPG").write_bytes(jpeg_bytes)
    database = cache / "curation.sqlite3"
    if invalid_kind == "corrupt":
        database.write_bytes(b"not-a-sqlite-snapshot")
    elif invalid_kind == "incompatible":
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE incompatible(value TEXT)")
    else:
        boundary = LibraryBoundary(library)
        CurationIndex(database, library_identity=boundary.identity).rebuild([])
        with sqlite3.connect(database) as connection:
            connection.execute(
                "UPDATE index_metadata SET value = 'building' WHERE key = 'snapshot_state'"
            )
    invalid_bytes = database.read_bytes()

    app = create_cold_start_app(library, cache, csrf_token=CSRF)
    client = TestClient(app)
    cold = client.get("/")
    settings = client.get("/settings")

    assert cold.status_code == 200
    assert "Snapshot inválido ou incompatível. Sincronize a biblioteca." in settings.text
    assert "RECOVERABLE.JPG" not in cold.text
    assert database.read_bytes() == invalid_bytes

    def fail_scan(_boundary):
        raise OSError("simulated rebuild failure")

    app.state.index_reconciler.scanner = fail_scan
    failed = _start_sync(client)
    failed_status = _wait_for_sync(app)

    assert failed.status_code == 200
    assert failed_status.state == "failed"
    assert "snapshot anterior foi preservado" in client.get("/settings").text
    assert database.read_bytes() == invalid_bytes

    app.state.index_reconciler.scanner = scan_library
    recovered = _start_sync(client)
    recovered_status = _wait_for_sync(app)

    assert recovered.status_code == 200
    assert recovered_status.state == "complete"
    assert "RECOVERABLE.JPG" in client.get("/").text
    assert database.read_bytes() != invalid_bytes


@pytest.mark.parametrize(
    ("family", "updates"),
    [
        pytest.param("positive-dimensions", {"preview_height": 0}, id="preview-height-zero"),
        pytest.param("safe-relative-paths", {"jpeg_rel": "../ESCAPE.JPG"}, id="path-traversal"),
        pytest.param("raw-jpeg-combination", {"jpeg_rel": None}, id="missing-media"),
        pytest.param("expected-extensions", {"jpeg_rel": "INVALID.PNG"}, id="jpeg-extension"),
        pytest.param("required-identities", {"source_inode": 0}, id="missing-identity"),
        pytest.param(
            "bounded-strings",
            {"metadata_camera_make": "x" * 257},
            id="oversized-string",
        ),
        pytest.param("writable-domain", {"writable": 2}, id="writable-out-of-domain"),
    ],
)
def test_semantically_invalid_snapshot_is_hidden_without_library_scan(
    library_paths: tuple[Path, Path],
    jpeg_bytes: bytes,
    family: str,
    updates: dict[str, object],
):
    library, cache = library_paths
    (library / "SEMANTIC.JPG").write_bytes(jpeg_bytes)
    seeded = create_curation_app(library, cache, csrf_token=CSRF)
    frame = seeded.state.curation_index.list_frames(".", 1, 24)[0]
    database = cache / "curation.sqlite3"
    assignments = ", ".join(f"{column} = ?" for column in updates)
    with sqlite3.connect(database) as connection:
        connection.execute(
            f"UPDATE frames SET {assignments}",
            tuple(updates.values()),
        )
    invalid_before = (database.read_bytes(), database.stat())

    with (
        patch.object(
            IndexReconciler,
            "_scan",
            side_effect=AssertionError("invalid cold start must not scan"),
        ) as forbidden_scan,
        patch(
            "phototool_curation.library.os.fwalk",
            side_effect=AssertionError("invalid cold start must not traverse the library"),
        ) as forbidden_walk,
    ):
        app = create_cold_start_app(library, cache, csrf_token=CSRF)
        client = TestClient(app)
        gallery = client.get("/")
        settings = client.get("/settings")

    assert family
    assert gallery.status_code == 200
    assert settings.status_code == 200
    assert "SEMANTIC.JPG" not in gallery.text
    assert "Snapshot inválido ou incompatível" in settings.text
    assert app.state.curation_index.snapshot_state == "invalid"
    assert app.state.curation_index.get(frame.id) is None
    forbidden_scan.assert_not_called()
    forbidden_walk.assert_not_called()
    invalid_after = (database.read_bytes(), database.stat())
    assert invalid_after[0] == invalid_before[0]
    assert (
        invalid_after[1].st_ino,
        invalid_after[1].st_size,
        invalid_after[1].st_mtime_ns,
    ) == (
        invalid_before[1].st_ino,
        invalid_before[1].st_size,
        invalid_before[1].st_mtime_ns,
    )


def test_cache_from_another_root_is_hidden_and_unchanged_during_cold_start(
    tmp_path: Path, jpeg_bytes: bytes
):
    library_a = tmp_path / "library-a"
    library_b = tmp_path / "library-b"
    cache = tmp_path / "cache"
    library_a.mkdir()
    library_b.mkdir()
    cache.mkdir()
    (library_a / "PRIVATE-A.JPG").write_bytes(jpeg_bytes)
    (library_b / "PHOTO-B.JPG").write_bytes(jpeg_bytes)
    create_curation_app(library_a, cache, csrf_token=CSRF)
    database = cache / "curation.sqlite3"
    before = (database.read_bytes(), database.stat().st_mtime_ns)

    app = create_cold_start_app(library_b, cache, csrf_token=CSRF)
    client = TestClient(app)
    response = client.get("/")

    assert response.status_code == 200
    assert "O snapshot pertence a outra biblioteca" in client.get("/settings").text
    assert "PRIVATE-A.JPG" not in response.text
    assert "PHOTO-B.JPG" not in response.text
    assert (database.read_bytes(), database.stat().st_mtime_ns) == before


def test_month_added_after_startup_appears_after_read_only_reconciliation(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    june = library / "2026.06"
    june.mkdir()
    june_photo = june / "IMG_0601.JPG"
    june_photo.write_bytes(jpeg_bytes)
    app = create_curation_app(
        library,
        cache,
        write_enabled=False,
        csrf_token=CSRF,
    )
    client = TestClient(app)
    june_before = (june_photo.read_bytes(), june_photo.stat().st_mtime_ns)
    assert "2026.07" not in client.get("/").text

    july = library / "2026.07"
    july.mkdir()
    july_photo = july / "IMG_0701.JPG"
    july_photo.write_bytes(jpeg_bytes)
    july_before = (july_photo.read_bytes(), july_photo.stat().st_mtime_ns)
    response = _start_sync(client)
    status = _wait_for_sync(app)
    refreshed_gallery = client.get("/")

    assert response.status_code == 200
    assert status.state == "complete"
    assert "Sincronização concluída e snapshot publicado." in client.get("/settings").text
    assert "2 fotografias · mais recentes primeiro" in refreshed_gallery.text
    assert "IMG_0701.JPG" in refreshed_gallery.text
    assert "IMG_0601.JPG" in refreshed_gallery.text
    assert client.get("/?q=IMG_0701").status_code == 200
    assert "IMG_0701.JPG" in client.get("/?q=IMG_0701").text
    assert (june_photo.read_bytes(), june_photo.stat().st_mtime_ns) == june_before
    assert (july_photo.read_bytes(), july_photo.stat().st_mtime_ns) == july_before


def test_failed_reconciliation_renders_error_and_preserves_previous_index(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    june = library / "2026.06"
    june.mkdir()
    (june / "IMG_0601.JPG").write_bytes(jpeg_bytes)
    app = create_curation_app(library, cache, csrf_token=CSRF)
    client = TestClient(app)
    original_frame = app.state.curation_index.list_frames("2026.06", 1, 24)[0]

    def fail_scan(_boundary):
        raise OSError("simulated rebuild failure")

    app.state.index_reconciler.scanner = fail_scan
    response = _start_sync(client)
    status = _wait_for_sync(app)

    assert response.status_code == 200
    assert status.state == "failed"
    assert (
        "Falha na sincronização. O snapshot anterior foi preservado."
        in client.get("/settings").text
    )
    assert app.state.curation_index.get(original_frame.id) == original_frame
    assert client.get(f"/photo/{original_frame.id}").status_code == 200


def test_settings_sync_requires_csrf_same_origin_bounded_form_and_exact_host(
    library_paths: tuple[Path, Path],
):
    library, cache = library_paths
    app = create_curation_app(library, cache, csrf_token=CSRF)
    client = TestClient(app)
    path = "/settings/sync"

    assert client.get(path).status_code == 405
    assert client.post(path, data={"csrf": "wrong"}).status_code == 403
    assert client.post(path, json={"csrf": CSRF}).status_code == 415
    assert (
        client.post(
            path,
            content=("csrf=" + CSRF + "x" * 5000).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        ).status_code
        == 413
    )
    assert (
        client.post(
            path,
            data={"csrf": CSRF},
            headers={"Sec-Fetch-Site": "cross-site"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            path,
            data={"csrf": CSRF},
            headers={"Origin": "https://attacker.example"},
        ).status_code
        == 403
    )
    assert (
        client.post(path, data={"csrf": CSRF}, headers={"Host": "evil.example"}).status_code == 400
    )


def test_settings_sync_returns_immediately_polls_observed_progress_and_is_single_flight(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    (library / "OLD.JPG").write_bytes(jpeg_bytes)
    app = create_curation_app(library, cache, csrf_token=CSRF)
    old_frame = app.state.curation_index.list_frames(".", 1, 24)[0]
    (library / "NEW.JPG").write_bytes(jpeg_bytes)
    started = Event()
    release_discovery = Event()
    metadata_started = Event()
    release_metadata = Event()
    scans = []

    def blocking_scan(boundary, *, observer, cancelled):
        scans.append(True)
        observer(
            ScanObservation(
                "discovering",
                directories_processed=1,
                files_processed=2,
                current_item="private/nested/NEW.JPG",
            )
        )
        started.set()
        assert release_discovery.wait(timeout=5)
        observer(
            ScanObservation(
                "reading_metadata",
                directories_processed=1,
                files_processed=2,
                photos_processed=1,
                photos_total=2,
                metadata_errors=0,
                current_item="private/nested/OLD.JPG",
            )
        )
        metadata_started.set()
        assert release_metadata.wait(timeout=5)
        return scan_library(boundary, observer=observer, cancelled=cancelled)

    app.state.index_reconciler.scanner = blocking_scan
    client = TestClient(app)
    request_started = time.perf_counter()
    first = _start_sync(client)
    request_seconds = time.perf_counter() - request_started
    assert started.wait(timeout=5)
    second = _start_sync(client)
    running = client.get("/settings/sync/status")

    assert first.status_code == 200
    assert first.headers["x-phototool-sync"] == "started"
    assert request_seconds < 0.5
    assert second.status_code == 200
    assert second.headers["x-phototool-sync"] == "already-running"
    assert len(scans) == 1
    assert app.state.curation_index.get(old_frame.id) == old_frame
    assert "OLD.JPG" in client.get("/").text
    assert "NEW.JPG" not in client.get("/").text
    assert 'hx-get="/settings/sync/status"' in running.text
    assert 'hx-trigger="every 750ms"' in running.text
    assert "Sincronizando biblioteca" in running.text
    assert "Diretórios</dt>" in running.text
    assert "Arquivos</dt>" in running.text
    assert "Fotografias encontradas" not in running.text
    assert "NEW.JPG" in running.text
    assert "private/nested" not in running.text
    document = lxml_html.fromstring(running.text)
    assert len(document.xpath("//progress[not(@value)]")) == 1

    release_discovery.set()
    assert metadata_started.wait(timeout=5)
    determinate = client.get("/settings/sync/status")
    determinate_document = lxml_html.fromstring(determinate.text)
    progress = determinate_document.xpath("//progress[@value='1' and @max='2']")
    assert len(progress) == 1
    assert "50%" in determinate.text

    release_metadata.set()
    status = _wait_for_sync(app)
    complete = client.get("/settings/sync/status")

    assert status.state == "complete"
    assert len(scans) == 1
    assert "NEW.JPG" in client.get("/").text
    assert 'hx-get="/settings/sync/status"' not in complete.text
    assert "Sincronizar biblioteca" in complete.text
    assert "Sincronização concluída e snapshot publicado." in complete.text


def test_successful_settings_sync_reports_observed_add_update_remove_delta(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    first = library / "A.JPG"
    removed = library / "C.JPG"
    first.write_bytes(jpeg_bytes)
    removed.write_bytes(jpeg_bytes)
    app = create_curation_app(library, cache, csrf_token=CSRF)
    old_database = (cache / "curation.sqlite3").read_bytes()

    first.write_bytes(jpeg_bytes)
    removed.rename(library.parent / "C-removed.JPG")
    (library / "B.JPG").write_bytes(jpeg_bytes)
    client = TestClient(app)
    response = _start_sync(client)
    status = _wait_for_sync(app)
    result = app.state.index_reconciler.last_result
    settings = client.get("/settings")

    assert response.status_code == 200
    assert status.state == "complete"
    assert result is not None
    assert result.old_photo_count == 2
    assert result.new_photo_count == 2
    assert result.added_count == 1
    assert result.updated_count == 1
    assert result.removed_count == 1
    assert "Fotografias anteriores" in settings.text
    assert "Fotografias observadas" in settings.text
    assert "Adicionadas" in settings.text
    assert "Atualizadas" in settings.text
    assert "Removidas" in settings.text
    assert (cache / "curation.sqlite3").read_bytes() != old_database


def test_application_shutdown_cancels_and_joins_settings_sync_worker(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    (library / "PRESERVED.JPG").write_bytes(jpeg_bytes)
    app = create_curation_app(library, cache, csrf_token=CSRF)
    started = Event()

    def cancellable_scan(_boundary, *, observer, cancelled):
        observer(ScanObservation("discovering"))
        started.set()
        while not cancelled():
            time.sleep(0.005)
        raise OSError("owner requested shutdown")

    app.state.index_reconciler.scanner = cancellable_scan
    with TestClient(app) as client:
        assert _start_sync(client).status_code == 200
        assert started.wait(timeout=5)
        worker = app.state.index_reconciler.worker
        assert worker is not None and worker.is_alive()

    assert not worker.is_alive()
    assert app.state.index_reconciler.worker is None
    assert app.state.index_reconciler.status.state == "failed"


def test_failed_settings_sync_survives_reload_without_persisting_exception_paths(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    (library / "PRESERVED.JPG").write_bytes(jpeg_bytes)
    app = create_curation_app(library, cache, csrf_token=CSRF)
    frame = app.state.curation_index.list_frames(".", 1, 24)[0]
    database = cache / "curation.sqlite3"
    before = database.read_bytes()

    def fail_scan(_boundary):
        raise OSError(f"private failure under {library}/secret-folder")

    app.state.index_reconciler.scanner = fail_scan
    client = TestClient(app)
    assert _start_sync(client).status_code == 200
    assert _wait_for_sync(app).state == "failed"
    assert database.read_bytes() == before
    assert app.state.curation_index.get(frame.id) == frame

    reloaded = create_cold_start_app(library, cache, csrf_token=CSRF)
    reloaded_page = TestClient(reloaded).get("/settings")
    summary = (cache / "sync-summary.json").read_bytes()

    assert reloaded_page.status_code == 200
    assert "Falhou" in reloaded_page.text
    assert "Fotografias anteriores" in reloaded_page.text
    assert str(library).encode() not in summary
    assert b"secret-folder" not in summary


def test_empty_gallery_links_to_iconographic_settings_without_sync_diagnostics(
    library_paths: tuple[Path, Path],
):
    library, cache = library_paths
    client = TestClient(create_curation_app(library, cache, csrf_token=CSRF))

    response = client.get("/")
    settings = client.get("/settings")

    assert response.status_code == 200
    assert "Nenhuma fotografia disponível" in response.text
    assert 'aria-label="Abrir configurações"' in response.text
    assert 'href="/settings"' in response.text
    assert "Tempo decorrido" not in response.text
    assert settings.status_code == 200
    assert 'aria-label="Voltar à galeria"' in settings.text
    assert "Sincronizar biblioteca" in settings.text
    assert 'action="/settings/sync"' in settings.text
    assert 'class="header-nav-button"' in settings.text


def test_gallery_persists_only_selected_editorial_indicators(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    month = library / "2026.07"
    month.mkdir()
    for name in ("EMPTY", "PICK", "REJECT", "RATING", "LABEL"):
        (month / f"{name}.JPG").write_bytes(jpeg_bytes)
    app = create_curation_app(
        library,
        cache,
        write_enabled=True,
        csrf_token=CSRF,
    )
    client = TestClient(app)
    frames = {frame.stem: frame for frame in app.state.curation_index.list_frames("2026.07", 1, 24)}

    assert _post_card(client, frames["PICK"], "flag/pick").status_code == 200
    assert _post_card(client, frames["REJECT"], "flag/reject").status_code == 200
    assert _post_card(client, frames["RATING"], "rating/4").status_code == 200
    assert _post_card(client, frames["LABEL"], "label/Red").status_code == 200

    document = lxml_html.fromstring(client.get("/?folder=2026.07").text)

    def card(name: str):
        return document.get_element_by_id(f"photo-card-{frames[name].id}")

    def persistent_state(name: str):
        return card(name).xpath(
            "./a/div[contains(concat(' ', normalize-space(@class), ' '), ' card-meta ')]"
        )

    assert persistent_state("EMPTY") == []

    pick_state = persistent_state("PICK")[0]
    assert len(pick_state.xpath(".//*[contains(@class, 'flag-pick')]")) == 1
    assert (
        pick_state.xpath(".//*[contains(concat(' ', normalize-space(@class), ' '), ' star ')]")
        == []
    )
    assert pick_state.xpath(".//*[contains(@class, 'swatch')]") == []

    reject_card = card("REJECT")
    assert "is-rejected" in reject_card.get("class").split()
    assert len(persistent_state("REJECT")[0].xpath(".//*[contains(@class, 'flag-reject')]")) == 1

    rating_state = persistent_state("RATING")[0]
    rating_stars = rating_state.xpath(
        ".//*[contains(concat(' ', normalize-space(@class), ' '), ' star ')]"
    )
    assert len(rating_stars) == 4
    assert all("is-filled" in star.get("class").split() for star in rating_stars)
    assert rating_state.xpath(".//*[contains(@class, 'flag-icon')]") == []
    assert rating_state.xpath(".//*[contains(@class, 'swatch')]") == []

    label_state = persistent_state("LABEL")[0]
    assert len(label_state.xpath(".//*[contains(@class, 'swatch-red')]")) == 1
    assert label_state.xpath(".//*[contains(@class, 'flag-icon')]") == []
    assert (
        label_state.xpath(".//*[contains(concat(' ', normalize-space(@class), ' '), ' star ')]")
        == []
    )


def test_quick_actions_persist_all_fields_return_card_fragments_and_survive_reload(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, sidecar = _client_with_frame(library, cache, jpeg_bytes)

    initial = client.get("/?folder=2025.08")
    document = lxml_html.fromstring(initial.text)
    card = document.get_element_by_id(f"photo-card-{frame.id}")
    photo_link = card.xpath("./a[@href]")[0]
    quick_forms = card.xpath("./div[contains(@class, 'quick-editor')]//form")

    assert photo_link.get("href") == f"/photo/{frame.id}"
    assert len(quick_forms) == 13
    assert all(form.getparent() is not photo_link for form in quick_forms)
    assert all(form.get("hx-target") == f"#photo-card-{frame.id}" for form in quick_forms)
    assert "quick-message-pending" in initial.text

    pick = _post_card(client, frame, "flag/pick")
    unflagged = _post_card(client, frame, "flag/unflagged")
    reject = _post_card(client, frame, "flag/reject")
    rating = _post_card(client, frame, "rating/5")
    label = _post_card(client, frame, "label/Green")

    for response in (pick, unflagged, reject, rating, label):
        assert response.status_code == 200
        assert "Persistido no XMP" in response.text
        assert "<!doctype html>" not in response.text.lower()
        assert f'id="photo-card-{frame.id}"' in response.text
    assert "is-rejected" not in pick.text
    assert "is-rejected" not in unflagged.text
    assert "is-rejected" in reject.text
    assert sidecar.exists()

    reload = client.get("/?folder=2025.08")
    filtered = client.get("/?flag=reject&min_rating=5")
    assert "Reject, 5 estrelas, verde" in reload.text
    assert "is-rejected" in reload.text
    assert reload.text.count("star is-filled") >= 5
    assert "swatch-green" in reload.text
    assert frame.display_name in filtered.text
    assert "1 fotografia · mais recentes primeiro" in filtered.text


def test_quick_action_failure_returns_real_state_without_optimistic_reject(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, sidecar = _client_with_frame(
        library,
        cache,
        jpeg_bytes,
        sidecar=b"\x00" * 128,
    )
    before = sidecar.read_bytes()

    response = _post_card(client, frame, "flag/reject")

    assert response.status_code == 200
    assert response.headers["x-phototool-error-status"] == "422"
    assert "is-quick-open" in response.text
    assert "status-error" in response.text
    assert "XMP sidecar is empty or contains NUL bytes" in response.text
    assert "is-rejected" not in response.text
    assert sidecar.read_bytes() == before


def test_non_htmx_quick_action_redirects_back_to_card_not_photo_detail(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, _ = _client_with_frame(library, cache, jpeg_bytes)

    response = client.post(
        f"/card/{frame.id}/flag/pick?q=IMG&page=2&min_rating=0",
        data={"csrf": CSRF},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == f"/?q=IMG&min_rating=0&page=2#photo-card-{frame.id}"
    assert not response.headers["location"].startswith("/photo/")


def test_quick_actions_keep_post_csrf_origin_and_enum_guards(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, sidecar = _client_with_frame(library, cache, jpeg_bytes)
    path = f"/card/{frame.id}/flag/pick"

    assert client.get(path).status_code == 405
    assert client.post(path, data={"csrf": "wrong"}).status_code == 403
    assert (
        client.post(
            path,
            data={"csrf": CSRF},
            headers={"Origin": "https://attacker.example"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/card/{frame.id}/rating/99",
            data={"csrf": CSRF},
            headers={"Origin": "http://testserver"},
        ).status_code
        == 400
    )
    assert not sidecar.exists()


def test_detail_exposes_real_neighbor_urls_and_accessible_boundary_controls(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    for name in ("A.JPG", "B.JPG", "C.JPG"):
        (library / name).write_bytes(jpeg_bytes)
    app = create_curation_app(library, cache, csrf_token=CSRF)
    client = TestClient(app)
    frames = app.state.curation_index.query_frames(FrameQuery(), 1, 24)

    first = lxml_html.fromstring(client.get(f"/photo/{frames[0].id}").text)
    middle = lxml_html.fromstring(client.get(f"/photo/{frames[1].id}").text)
    last = lxml_html.fromstring(client.get(f"/photo/{frames[2].id}").text)
    first_review = first.get_element_by_id("review")
    middle_review = middle.get_element_by_id("review")
    last_review = last.get_element_by_id("review")

    assert first_review.get("data-previous-url") is None
    assert first_review.get("data-next-url") == f"/photo/{frames[1].id}"
    assert middle_review.get("data-previous-url") == f"/photo/{frames[0].id}"
    assert middle_review.get("data-next-url") == f"/photo/{frames[2].id}"
    assert last_review.get("data-previous-url") == f"/photo/{frames[1].id}"
    assert last_review.get("data-next-url") is None
    assert len(first.xpath("//*[@aria-label='Fotografia anterior' and @aria-disabled='true']")) == 1
    assert len(first.xpath("//a[@aria-label='Próxima fotografia']")) == 1
    assert len(last.xpath("//a[@aria-label='Fotografia anterior']")) == 1
    assert len(last.xpath("//*[@aria-label='Próxima fotografia' and @aria-disabled='true']")) == 1


def test_detail_renders_only_observed_metadata_and_explicit_noreferrer_map_link(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    observed = library / "OBSERVED.JPG"
    plain = library / "PLAIN.JPG"
    broken = library / "BROKEN.JPG"
    observed.write_bytes(_metadata_jpeg())
    plain.write_bytes(jpeg_bytes)
    broken.write_bytes(b"not-a-jpeg")
    app = create_curation_app(
        library,
        cache,
        write_enabled=True,
        csrf_token=CSRF,
    )
    client = TestClient(app)
    frames = {frame.stem: frame for frame in app.state.curation_index.list_frames(".", 1, 24)}

    detail = client.get(f"/photo/{frames['OBSERVED'].id}")
    plain_detail = client.get(f"/photo/{frames['PLAIN'].id}")
    broken_detail = client.get(f"/photo/{frames['BROKEN'].id}")

    assert detail.status_code == 200
    assert "2026-07-14 09:08:07" in detail.text
    assert "FUJIFILM X-T5" in detail.text
    assert "XF33mmF1.4 R LM WR" in detail.text
    assert "33 mm" in detail.text
    assert "f/1.4" in detail.text
    assert "1/250 s" in detail.text
    assert ">640<" in detail.text
    assert "120 × 80" in detail.text
    assert "-23.550000, -46.633333" in detail.text
    assert "openstreetmap.org" in detail.text
    assert 'rel="noreferrer"' in detail.text
    assert 'target="_blank"' in detail.text
    assert "2026-07-14T09:08:07Z" not in detail.text

    assert plain_detail.status_code == 200
    assert "64 × 48" in plain_detail.text
    assert "Câmera" not in plain_detail.text
    assert "Lente" not in plain_detail.text
    assert "Localização" not in plain_detail.text

    assert broken_detail.status_code == 200
    assert 'data-metadata-status="error"' in broken_detail.text
    assert "Câmera" not in broken_detail.text
    assert "Localização" not in broken_detail.text
    broken_pick = _post(client, frames["BROKEN"], "flag/pick")
    assert broken_pick.status_code == 200
    assert "Persistido no XMP: Pick" in broken_pick.text


def test_state_changes_return_persisted_fragment_and_survive_reload(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, sidecar = _client_with_frame(library, cache, jpeg_bytes)
    raw = library / "2025.08/IMG_1234.RAF"
    jpeg = library / "2025.08/IMG_1234.JPG"
    raw_before = raw.read_bytes()
    jpeg_before = jpeg.read_bytes()

    pick = _post(client, frame, "flag/pick")
    rating = _post(client, frame, "rating/4")
    label = _post(client, frame, "label/Green")
    reload = client.get(f"/photo/{frame.id}")

    assert pick.status_code == rating.status_code == label.status_code == 200
    assert "Persistido no XMP" in label.text
    assert "Pick, 4 estrelas, verde" in label.text
    assert 'id="review-controls"' in label.text
    assert 'class="review-panel' not in label.text
    assert "/preview/" not in label.text
    assert reload.status_code == 200
    assert "Pick, 4 estrelas, verde" in reload.text
    assert sidecar.exists()
    assert raw.read_bytes() == raw_before
    assert jpeg.read_bytes() == jpeg_before


def test_non_htmx_post_redirects_then_reloads_persisted_state(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, _ = _client_with_frame(library, cache, jpeg_bytes)

    response = client.post(
        f"/photo/{frame.id}/rating/3",
        data={"csrf": CSRF},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == f"/photo/{frame.id}"
    assert "3 estrelas" in client.get(response.headers["location"]).text


def test_mutations_require_post_csrf_same_origin_form_content_and_valid_host(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, sidecar = _client_with_frame(library, cache, jpeg_bytes)
    path = f"/photo/{frame.id}/flag/pick"

    assert client.get(path).status_code == 405
    assert client.post(path, data={"csrf": "wrong"}).status_code == 403
    assert (
        client.post(
            path,
            data={"csrf": CSRF},
            headers={"Origin": "https://attacker.example"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            path,
            data={"csrf": CSRF},
            headers={"Sec-Fetch-Site": "cross-site"},
        ).status_code
        == 403
    )
    assert client.post(path, json={"csrf": CSRF}).status_code == 415
    assert (
        client.post(
            path,
            content=("csrf=" + CSRF + "x" * 5000).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        ).status_code
        == 413
    )
    assert (
        client.post(path, data={"csrf": CSRF}, headers={"Host": "evil.example"}).status_code == 400
    )
    assert not sidecar.exists()


def test_invalid_ids_values_and_traversal_do_not_mutate(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, sidecar = _client_with_frame(library, cache, jpeg_bytes)

    assert client.get("/photo/%2e%2e").status_code == 404
    assert client.get("/preview/not-an-index-id").status_code == 404
    invalid = client.post(
        f"/photo/{frame.id}/rating/99",
        data={"csrf": CSRF},
        headers={"Origin": "http://testserver"},
    )
    assert invalid.status_code == 400
    assert not sidecar.exists()


def test_read_only_mode_disables_controls_and_rejects_post(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, sidecar = _client_with_frame(library, cache, jpeg_bytes, write_enabled=False)

    page = client.get(f"/photo/{frame.id}")
    response = client.post(
        f"/photo/{frame.id}/flag/pick",
        data={"csrf": CSRF},
        headers={"Origin": "http://testserver"},
    )

    assert page.status_code == 200
    assert "Modo somente leitura" in page.text
    assert "disabled" in page.text
    assert response.status_code == 403
    assert not sidecar.exists()


def test_malformed_xmp_route_fails_closed_and_shows_error(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, sidecar = _client_with_frame(library, cache, jpeg_bytes, sidecar=b"\x00" * 128)
    before = sidecar.read_bytes()

    page = client.get(f"/photo/{frame.id}")
    response = _post(client, frame, "flag/reject")

    assert page.status_code == 200
    assert "XMP não pôde ser lido" in page.text
    assert response.status_code == 200
    assert response.headers["x-phototool-error-status"] == "422"
    assert "XMP sidecar is empty or contains NUL bytes" in response.text
    assert sidecar.read_bytes() == before


def test_preview_returns_exact_camera_jpeg_bytes(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, _ = _client_with_frame(library, cache, jpeg_bytes)

    response = client.get(f"/preview/{frame.id}")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.content == jpeg_bytes


def test_excessive_embedded_jpeg_dimensions_return_422_without_publishing_cache(
    library_paths: tuple[Path, Path],
    excessive_dimension_jpeg: bytes,
):
    library, cache = library_paths
    (library / "BOMB.CR2").write_bytes(b"synthetic-raw")
    app = create_curation_app(library, cache, csrf_token=CSRF)
    frame = app.state.curation_index.list_frames(".", 1, 24)[0]
    client = TestClient(app)

    with patch(
        "phototool_curation.previews.rawpy.imread",
        return_value=_EmbeddedJpegRaw(excessive_dimension_jpeg),
    ):
        response = client.get(f"/preview/{frame.id}")

    assert response.status_code == 422
    assert "dimensions exceed" in response.text
    assert len(response.content) < 512
    assert list((cache / "previews").iterdir()) == []


def test_in_place_media_change_does_not_serve_new_bytes_under_cached_url(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    photo = library / "IMG_1234.JPG"
    photo.write_bytes(jpeg_bytes)
    app = create_curation_app(library, cache, csrf_token=CSRF)
    frame = app.state.curation_index.list_frames(".", 1, 24)[0]
    client = TestClient(app)
    url = f"/preview/{frame.id}?v={frame.preview_version}"
    assert client.get(url).content == jpeg_bytes

    photo.write_bytes(b"new-jpeg-bytes")
    changed = client.get(url)

    assert changed.status_code == 422
    assert b"new-jpeg-bytes" not in changed.content


def test_preview_url_changes_after_same_path_media_replacement_across_runs(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    photo = library / "IMG_1234.JPG"
    photo.write_bytes(jpeg_bytes)
    old_mtime = photo.stat().st_mtime_ns
    first_app = create_curation_app(library, cache, csrf_token=CSRF)
    first_frame = first_app.state.curation_index.list_frames(".", 1, 24)[0]
    first_page = TestClient(first_app).get("/").text

    replacement = library / "replacement.JPG"
    replacement.write_bytes(b"X" * len(jpeg_bytes))
    replacement.write_bytes(jpeg_bytes[::-1])
    os.replace(replacement, photo)
    os.utime(photo, ns=(old_mtime, old_mtime))
    second_app = create_curation_app(library, cache, csrf_token=CSRF)
    second_frame = second_app.state.curation_index.list_frames(".", 1, 24)[0]
    second_page = TestClient(second_app).get("/").text

    assert first_frame.id == second_frame.id
    assert first_frame.preview_version != second_frame.preview_version
    assert f"v={first_frame.preview_version}" in first_page
    assert f"v={second_frame.preview_version}" in second_page


def test_exact_host_validation_accepts_bracketed_tailscale_ipv6(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    month = library / "2025.08"
    month.mkdir()
    (month / "IMG_1234.JPG").write_bytes(jpeg_bytes)
    app = create_curation_app(
        library,
        cache,
        csrf_token=CSRF,
        allowed_hosts=("fd7a:115c:a1e0::1234",),
    )
    client = TestClient(app)

    response = client.get("/", headers={"Host": "[fd7a:115c:a1e0::1234]:5001"})

    assert response.status_code == 200

    expanded = "fd7a:115c:a1e0:0000:0000:0000:0000:1234"
    expanded_app = create_curation_app(
        library,
        cache,
        csrf_token=CSRF,
        allowed_hosts=(expanded,),
    )
    expanded_response = TestClient(expanded_app).get("/", headers={"Host": f"[{expanded}]:5001"})
    assert expanded_response.status_code == 200


def test_filename_is_html_escaped_and_security_headers_are_present(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    month = library / "2025.08"
    month.mkdir()
    (month / "<img onerror=alert(1)>.JPG").write_bytes(jpeg_bytes)
    client = TestClient(create_curation_app(library, cache, csrf_token=CSRF))

    response = client.get("/")

    assert "<img onerror=alert(1)>.JPG" not in response.text
    assert "&lt;img onerror=alert(1)&gt;.JPG" in response.text
    assert response.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert response.headers["cache-control"] == "no-store"
