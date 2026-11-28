from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest
from lxml import etree
from lxml import html as lxml_html
from starlette.testclient import TestClient

from phototool_curation.fuji import (
    CLASSIC_CHROME_DIGEST,
    FujiProfileConflictError,
    FujiProfileStore,
    MalformedFujiProfileError,
    UnsupportedFujiProfileError,
    compatible_fuji_updates,
    compatible_xmp_updates,
)
from phototool_curation.library import LibraryBoundary, LibrarySecurityError, scan_library
from phototool_curation.web import create_curation_app
from phototool_curation.xmp import (
    CAMERA_RAW_NS,
    HDR_EDIT_MODE,
    HDR_MAX_VALUE,
    SDR_BLEND,
    SDR_BRIGHTNESS,
    SDR_CLARITY,
    SDR_CONTRAST,
    SDR_HIGHLIGHTS,
    SDR_SHADOWS,
    SDR_WHITES,
    UnsupportedXMPError,
    XMPStore,
)

FIXTURES = Path(__file__).parent / "fixtures"
CSRF = "recipe-test-csrf"


def _frame_with_profiles(
    library: Path,
    *,
    fp2: bytes | None = None,
    fp3: bytes | None = None,
    xmp: bytes | None = None,
) -> tuple[object, Path, Path, Path, Path]:
    month = library / "2025.08"
    month.mkdir(exist_ok=True)
    raw = month / "IMG_1234.RAF"
    jpeg = month / "IMG_1234.JPG"
    raw.write_bytes(b"raw-bytes-must-not-change")
    jpeg.write_bytes(b"jpeg-bytes-must-not-change")
    fp2_path = month / "IMG_1234.FP2"
    fp3_path = month / "IMG_1234.FP3"
    if fp2 is not None:
        fp2_path.write_bytes(fp2)
    if fp3 is not None:
        fp3_path.write_bytes(fp3)
    if xmp is not None:
        (month / "IMG_1234.xmp").write_bytes(xmp)
    frame = scan_library(LibraryBoundary(library))[0]
    return frame, raw, jpeg, fp2_path, fp3_path


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _xmp_values(data: bytes, qname: str) -> list[str]:
    root = etree.fromstring(data)
    values = []
    for description in root.iter("{http://www.w3.org/1999/02/22-rdf-syntax-ns#}Description"):
        if qname in description.attrib:
            values.append(description.attrib[qname])
        values.extend((child.text or "") for child in description if child.tag == qname)
    return values


def test_real_shaped_fp2_reads_xpro2_recipe(library_paths: tuple[Path, Path]):
    library, _ = library_paths
    frame, _, _, _, _ = _frame_with_profiles(
        library,
        fp2=_fixture("xpro2-editable.FP2"),
    )

    recipe = FujiProfileStore(LibraryBoundary(library)).read(frame)

    assert recipe is not None
    assert recipe.profile_kind == "fp2"
    assert recipe.editable is True
    assert recipe.device == "X-Pro2"
    assert recipe.film_simulation == "Classic"
    assert recipe.dynamic_range == 400
    assert recipe.highlight_tone == 2
    assert recipe.noise_reduction == -1


def test_fp2_mutation_preserves_bom_crlf_opaque_xml_and_exact_noop(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    source = b"\xef\xbb\xbf" + _fixture("xpro2-editable.FP2").replace(b"\n", b"\r\n")
    frame, raw, jpeg, fp2, _ = _frame_with_profiles(library, fp2=source)
    media_before = (raw.read_bytes(), jpeg.read_bytes())
    store = FujiProfileStore(LibraryBoundary(library))

    updated = store.mutate(
        frame,
        {
            "ExposureBias": "P0P67",
            "HighlightTone": "-1",
            "WBShiftR": "-1",
            "LensModulationOpt": "OFF",
        },
    )
    data = fp2.read_bytes()
    before_noop = (data, fp2.stat().st_mtime_ns)
    store.mutate(
        frame,
        {
            "ExposureBias": "P0P67",
            "HighlightTone": "-1",
            "WBShiftR": "-1",
            "LensModulationOpt": "OFF",
        },
    )

    assert updated.exposure_bias == "P0P67"
    assert updated.highlight_tone == -1
    assert data.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" in data and b"\n" not in data.replace(b"\r\n", b"")
    assert b"<FixtureOpaque>preserve-me</FixtureOpaque>" in data
    assert (fp2.read_bytes(), fp2.stat().st_mtime_ns) == before_noop
    assert (raw.read_bytes(), jpeg.read_bytes()) == media_before


def test_opaque_earlier_managed_tag_fails_closed_without_modifying_either_node(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    profile = _fixture("xpro2-editable.FP2").replace(
        b" <PropertyGroup",
        b" <Opaque><ExposureBias>P2P00</ExposureBias></Opaque>\n <PropertyGroup",
    )
    frame, _, _, fp2, _ = _frame_with_profiles(library, fp2=profile)
    before = fp2.read_bytes()
    store = FujiProfileStore(LibraryBoundary(library))

    with pytest.raises(UnsupportedFujiProfileError, match="ExposureBias"):
        store.read(frame)
    with pytest.raises(UnsupportedFujiProfileError, match="ExposureBias"):
        store.mutate(frame, {"ExposureBias": "P0P33"})

    assert fp2.read_bytes() == before
    assert b"<Opaque><ExposureBias>P2P00</ExposureBias></Opaque>" in fp2.read_bytes()
    assert b"<PropertyGroup" in fp2.read_bytes()
    assert b"<ExposureBias>0</ExposureBias>" in fp2.read_bytes()


def test_hard_linked_fp2_fails_closed_on_read_and_mutation(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    frame, _, _, fp2, _ = _frame_with_profiles(
        library,
        fp2=_fixture("xpro2-editable.FP2"),
    )
    alias = library / "2025.08/profile-alias.bin"
    os.link(fp2, alias)
    before = (fp2.read_bytes(), alias.read_bytes(), fp2.stat().st_nlink)
    store = FujiProfileStore(LibraryBoundary(library))

    with pytest.raises(LibrarySecurityError, match="hard-linked"):
        store.read(frame)
    with pytest.raises(LibrarySecurityError, match="hard-linked"):
        store.mutate(frame, {"ExposureBias": "P0P33"})

    assert (fp2.read_bytes(), alias.read_bytes(), fp2.stat().st_nlink) == before
    assert fp2.stat().st_ino == alias.stat().st_ino


def test_noneditable_fp2_is_readable_but_rejects_mutation(library_paths: tuple[Path, Path]):
    library, _ = library_paths
    profile = _fixture("xpro2-editable.FP2").replace(
        b"<Editable>TRUE</Editable>", b"<Editable>FALSE</Editable>"
    )
    frame, _, _, fp2, _ = _frame_with_profiles(library, fp2=profile)
    before = fp2.read_bytes()
    store = FujiProfileStore(LibraryBoundary(library))

    recipe = store.read(frame)
    with pytest.raises(UnsupportedFujiProfileError, match="not editable"):
        store.mutate(frame, {"ExposureBias": "P0P33"})

    assert recipe is not None and recipe.profile_kind == "fp2" and not recipe.editable
    assert fp2.read_bytes() == before


def test_fp3_is_read_only_fallback_and_never_modified(library_paths: tuple[Path, Path]):
    library, _ = library_paths
    fp3_bytes = _fixture("xpro2-rendered.FP3")
    frame, raw, jpeg, _, fp3 = _frame_with_profiles(library, fp3=fp3_bytes)
    before = (raw.read_bytes(), jpeg.read_bytes(), fp3.read_bytes(), fp3.stat().st_mtime_ns)
    store = FujiProfileStore(LibraryBoundary(library))

    recipe = store.read(frame)
    with pytest.raises(UnsupportedFujiProfileError, match="existing FP2"):
        store.mutate(frame, {"ExposureBias": "P1P00"})

    assert recipe is not None and recipe.profile_kind == "fp3" and not recipe.editable
    assert (raw.read_bytes(), jpeg.read_bytes(), fp3.read_bytes(), fp3.stat().st_mtime_ns) == before


@pytest.mark.parametrize(
    ("mutator", "error"),
    [
        (
            lambda data: data.replace(b'device="X-Pro2"', b'device="X-T5"'),
            UnsupportedFujiProfileError,
        ),
        (
            lambda data: data.replace(
                b"<ExposureBias>0</ExposureBias>",
                b"<ExposureBias>0</ExposureBias><ExposureBias>0</ExposureBias>",
            ),
            UnsupportedFujiProfileError,
        ),
        (lambda data: data[:200], MalformedFujiProfileError),
    ],
)
def test_wrong_device_duplicate_and_malformed_fp2_fail_closed(
    library_paths: tuple[Path, Path], mutator, error: type[Exception]
):
    library, _ = library_paths
    frame, _, _, fp2, _ = _frame_with_profiles(
        library,
        fp2=mutator(_fixture("xpro2-editable.FP2")),
    )
    before = fp2.read_bytes()

    with pytest.raises(error):
        FujiProfileStore(LibraryBoundary(library)).read(frame)

    assert fp2.read_bytes() == before


def test_oversized_symlink_ambiguous_and_recovery_fp2_fail_closed(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    month = library / "2025.08"
    month.mkdir()
    (month / "IMG_1234.RAF").write_bytes(b"raw")
    oversized = month / "IMG_1234.FP2"
    oversized.write_bytes(b"x" * 100)
    frame = scan_library(LibraryBoundary(library))[0]
    with pytest.raises(MalformedFujiProfileError):
        FujiProfileStore(LibraryBoundary(library), max_profile_bytes=64).read(frame)

    oversized.unlink()
    target = month / "target.FP2"
    target.write_bytes(_fixture("xpro2-editable.FP2"))
    (month / "IMG_1234.FP2").symlink_to(target.name)
    with pytest.raises(LibrarySecurityError):
        FujiProfileStore(LibraryBoundary(library)).read(frame)

    (month / "IMG_1234.FP2").unlink()
    (month / "IMG_1234.FP2").write_bytes(_fixture("xpro2-editable.FP2"))
    (month / "img_1234.fp2").write_bytes(_fixture("xpro2-editable.FP2"))
    with pytest.raises(UnsupportedFujiProfileError, match="ambiguous"):
        FujiProfileStore(LibraryBoundary(library)).read(frame)

    (month / "IMG_1234.FP2").unlink()
    (month / "img_1234.fp2").unlink()
    (month / ".IMG_1234.FP2.previous.test.xmp").write_bytes(b"preserved")
    with pytest.raises(FujiProfileConflictError, match="recovery"):
        FujiProfileStore(LibraryBoundary(library)).read(frame)


def test_fp2_concurrent_publication_conflict_is_reported(library_paths: tuple[Path, Path]):
    library, _ = library_paths
    frame, _, _, fp2, _ = _frame_with_profiles(
        library,
        fp2=_fixture("xpro2-editable.FP2"),
    )
    before = fp2.read_bytes()
    raced = before.replace(b"<ExposureBias>0</ExposureBias>", b"<ExposureBias>M0P33</ExposureBias>")
    store = FujiProfileStore(LibraryBoundary(library))
    atomic_replace = store._publisher._atomic_replace

    def race_then_publish(*args, **kwargs):
        fp2.write_bytes(raced)
        return atomic_replace(*args, **kwargs)

    with (
        patch.object(store._publisher, "_atomic_replace", side_effect=race_then_publish),
        pytest.raises(FujiProfileConflictError),
    ):
        store.mutate(frame, {"ExposureBias": "P0P33"})

    assert fp2.read_bytes() == raced
    assert fp2.read_bytes() != before


def test_hdr_custom_read_noop_disable_and_neutral_enable(library_paths: tuple[Path, Path]):
    library, _ = library_paths
    frame, raw, jpeg, _, _ = _frame_with_profiles(
        library,
        fp2=_fixture("xpro2-editable.FP2"),
        xmp=_fixture("lightroom-hdr-on.xmp"),
    )
    xmp = library / "2025.08/IMG_1234.xmp"
    media_before = (raw.read_bytes(), jpeg.read_bytes())
    store = XMPStore(LibraryBoundary(library))
    state = store.read_develop(frame)
    before_noop = (xmp.read_bytes(), xmp.stat().st_mtime_ns)

    store.mutate_develop(
        frame,
        {
            "HDREditMode": "1",
            "HDRMaxValue": "+4.00",
            "SDRBrightness": -20,
            "SDRContrast": 73,
            "SDRClarity": -24,
            "SDRHighlights": 11,
            "SDRShadows": -2,
            "SDRWhites": 17,
            "SDRBlend": 0,
        },
    )
    assert (xmp.read_bytes(), xmp.stat().st_mtime_ns) == before_noop
    assert state.hdr_enabled and state.sdr_contrast == 73

    store.mutate_develop(
        frame,
        {
            "HDREditMode": "0",
            "HDRMaxValue": None,
            "SDRBrightness": None,
            "SDRContrast": None,
            "SDRClarity": None,
            "SDRHighlights": None,
            "SDRShadows": None,
            "SDRWhites": None,
            "SDRBlend": None,
        },
    )
    disabled = xmp.read_bytes()
    assert _xmp_values(disabled, HDR_EDIT_MODE) == ["0"]
    for qname in (
        HDR_MAX_VALUE,
        SDR_BRIGHTNESS,
        SDR_CONTRAST,
        SDR_CLARITY,
        SDR_HIGHLIGHTS,
        SDR_SHADOWS,
        SDR_WHITES,
        SDR_BLEND,
    ):
        assert _xmp_values(disabled, qname) == []
    assert b"preserve-hdr-comment" in disabled and b"preserve me" in disabled

    store.mutate_develop(
        frame,
        {
            "HDREditMode": "1",
            "HDRMaxValue": "+4.00",
            "SDRBrightness": 0,
            "SDRContrast": 0,
            "SDRClarity": 0,
            "SDRHighlights": 0,
            "SDRShadows": 0,
            "SDRWhites": 0,
            "SDRBlend": 0,
        },
    )
    enabled = store.read_develop(frame)
    assert enabled.hdr_enabled and enabled.hdr_max_value == "4.00"
    assert enabled.sdr_brightness == enabled.sdr_blend == 0
    assert (raw.read_bytes(), jpeg.read_bytes()) == media_before


def test_enabling_hdr_without_xmp_creates_observed_neutral_block(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    frame, _, _, _, _ = _frame_with_profiles(library)
    store = XMPStore(LibraryBoundary(library))

    state = store.mutate_develop(
        frame,
        {
            "HDREditMode": "1",
            "HDRMaxValue": "+4.00",
            "SDRBrightness": 0,
            "SDRContrast": 0,
            "SDRClarity": 0,
            "SDRHighlights": 0,
            "SDRShadows": 0,
            "SDRWhites": 0,
            "SDRBlend": 0,
        },
    )
    data = (library / "2025.08/IMG_1234.xmp").read_bytes()

    assert state.hdr_enabled and state.hdr_max_value == "4.00"
    for qname in (
        SDR_BRIGHTNESS,
        SDR_CONTRAST,
        SDR_CLARITY,
        SDR_HIGHLIGHTS,
        SDR_SHADOWS,
        SDR_WHITES,
        SDR_BLEND,
    ):
        assert _xmp_values(data, qname) == ["0"]


@pytest.mark.parametrize(
    "updates",
    [
        {"HDREditMode": "2"},
        {"HDRMaxValue": "5"},
        {"HDRMaxValue": "1.001"},
        {"HDRMaxValue": " 4 "},
        {"SDRContrast": "101"},
        {"SDRBlend": "not-an-integer"},
    ],
)
def test_hdr_bounds_fail_without_mutation(
    library_paths: tuple[Path, Path], updates: dict[str, str]
):
    library, _ = library_paths
    frame, _, _, _, _ = _frame_with_profiles(
        library,
        xmp=_fixture("lightroom-hdr-off.xmp"),
    )
    xmp = library / "2025.08/IMG_1234.xmp"
    before = xmp.read_bytes()

    with pytest.raises(ValueError):
        XMPStore(LibraryBoundary(library)).mutate_develop(frame, updates)

    assert xmp.read_bytes() == before


@pytest.mark.parametrize("value", ["NaN", "sNaN", "Infinity", "-Infinity"])
def test_nonfinite_xmp_decimals_fail_with_bounded_errors(
    library_paths: tuple[Path, Path], value: str
):
    library, _ = library_paths
    malformed_numeric = _fixture("lightroom-hdr-on.xmp").replace(
        b'crs:HDRMaxValue="+4.00"', f'crs:HDRMaxValue="{value}"'.encode()
    )
    frame, _, _, _, _ = _frame_with_profiles(library, xmp=malformed_numeric)
    xmp = library / "2025.08/IMG_1234.xmp"
    before = xmp.read_bytes()
    store = XMPStore(LibraryBoundary(library))

    with pytest.raises(UnsupportedXMPError, match="finite"):
        store.read_develop(frame)
    with pytest.raises(UnsupportedXMPError, match="finite"):
        store.mutate_develop(frame, {"Exposure2012": "0"})

    assert xmp.read_bytes() == before


@pytest.mark.parametrize("value", ["1.001", " 4 "])
def test_hdr_maximum_unrepresentable_in_browser_fails_closed(
    library_paths: tuple[Path, Path], value: str
):
    library, _ = library_paths
    invalid = _fixture("lightroom-hdr-on.xmp").replace(
        b'crs:HDRMaxValue="+4.00"', f'crs:HDRMaxValue="{value}"'.encode()
    )
    frame, _, _, _, _ = _frame_with_profiles(library, xmp=invalid)
    xmp = library / "2025.08/IMG_1234.xmp"
    before = (xmp.read_bytes(), xmp.stat().st_mtime_ns)
    store = XMPStore(LibraryBoundary(library))

    with pytest.raises(UnsupportedXMPError):
        store.read_develop(frame)
    with pytest.raises(UnsupportedXMPError):
        store.mutate_develop(frame, {"Exposure2012": "0"})

    assert (xmp.read_bytes(), xmp.stat().st_mtime_ns) == before


@pytest.mark.parametrize("field", ["HDRMaxValue", "Exposure2012"])
@pytest.mark.parametrize("value", ["NaN", "sNaN", "Infinity", "-Infinity"])
def test_nonfinite_decimal_mutations_raise_value_error_without_writing(
    library_paths: tuple[Path, Path], field: str, value: str
):
    library, _ = library_paths
    frame, _, _, _, _ = _frame_with_profiles(
        library,
        xmp=_fixture("lightroom-hdr-off.xmp"),
    )
    xmp = library / "2025.08/IMG_1234.xmp"
    before = xmp.read_bytes()

    with pytest.raises(ValueError, match="finite"):
        XMPStore(LibraryBoundary(library)).mutate_develop(frame, {field: value})

    assert xmp.read_bytes() == before


@pytest.mark.parametrize(
    "incoherent",
    [
        _fixture("lightroom-hdr-on.xmp").replace(b'   crs:HDRMaxValue="+4.00"\n', b""),
        _fixture("lightroom-hdr-on.xmp").replace(b'   crs:SDRBlend="0"\n', b""),
        _fixture("lightroom-hdr-off.xmp").replace(
            b'crs:HDREditMode="0"', b'crs:HDREditMode="0" crs:HDRMaxValue="+4.00"'
        ),
        _fixture("lightroom-hdr-off.xmp").replace(
            b'crs:HDREditMode="0"', b'crs:HDRMaxValue="+4.00"'
        ),
    ],
)
def test_incoherent_hdr_shapes_fail_closed_without_neutral_inference(
    library_paths: tuple[Path, Path], incoherent: bytes
):
    library, _ = library_paths
    frame, _, _, _, _ = _frame_with_profiles(library, xmp=incoherent)
    xmp = library / "2025.08/IMG_1234.xmp"
    before = xmp.read_bytes()
    store = XMPStore(LibraryBoundary(library))

    with pytest.raises(UnsupportedXMPError):
        store.read_develop(frame)
    with pytest.raises(UnsupportedXMPError):
        store.mutate_develop(frame, {"Exposure2012": "0"})

    assert xmp.read_bytes() == before


def test_explicit_compatible_sync_patches_only_evidenced_fields_both_directions(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    frame, _, _, fp2, _ = _frame_with_profiles(
        library,
        fp2=_fixture("xpro2-editable.FP2"),
        xmp=_fixture("lightroom-hdr-on.xmp"),
    )
    xmp = library / "2025.08/IMG_1234.xmp"
    fuji_store = FujiProfileStore(LibraryBoundary(library))
    xmp_store = XMPStore(LibraryBoundary(library))
    recipe = fuji_store.mutate(frame, {"ExposureBias": "P0P67"})
    updates, mapped = compatible_xmp_updates(recipe)
    xmp_store.mutate_develop(frame, updates)
    develop = xmp_store.read_develop(frame)

    assert mapped == ("exposição", "Classic Chrome", "balanço de branco As Shot")
    assert develop.exposure == "+0.67"
    assert develop.camera_profile == "Camera CLASSIC CHROME"
    assert develop.camera_profile_digest == CLASSIC_CHROME_DIGEST
    assert _xmp_values(xmp.read_bytes(), f"{{{CAMERA_RAW_NS}}}CameraProfileDigest") == [
        CLASSIC_CHROME_DIGEST
    ]
    assert b"preserve-hdr-comment" in xmp.read_bytes()

    xmp_store.mutate_develop(
        frame,
        {
            "Exposure2012": "+1.00",
            "CameraProfile": "Camera CLASSIC CHROME",
            "WhiteBalance": "As Shot",
        },
    )
    develop = xmp_store.read_develop(frame)
    reverse, reverse_mapped = compatible_fuji_updates(
        develop.exposure,
        develop.camera_profile,
        develop.camera_profile_digest,
        develop.white_balance,
    )
    fuji_store.mutate(frame, reverse)
    final = fuji_store.read(frame)

    assert reverse_mapped == ("exposição", "Classic Chrome", "balanço de branco As Shot")
    assert final is not None and final.exposure_bias == "P1P00"
    assert b"<FixtureOpaque>preserve-me</FixtureOpaque>" in fp2.read_bytes()


@pytest.mark.parametrize("digest", [None, "DIFFERENT", CLASSIC_CHROME_DIGEST.lower()])
def test_reverse_classic_chrome_requires_exact_evidenced_digest(digest: str | None):
    updates, mapped = compatible_fuji_updates(
        "+0.33",
        "Camera CLASSIC CHROME",
        digest,
        None,
    )

    assert updates == {"ExposureBias": "P0P33"}
    assert mapped == ("exposição",)


@pytest.mark.parametrize(
    ("replacement", "expected_digest"),
    [
        (b"", None),
        (b'   crs:CameraProfileDigest="DIFFERENT"\n', "DIFFERENT"),
    ],
)
def test_develop_read_preserves_missing_or_mismatched_digest_without_classic_mapping(
    library_paths: tuple[Path, Path], replacement: bytes, expected_digest: str | None
):
    library, _ = library_paths
    digest_attribute = b'   crs:CameraProfileDigest="A534F9C5F32E988C21A687A4FD5FA5BB"\n'
    xmp_bytes = _fixture("lightroom-hdr-on.xmp").replace(digest_attribute, replacement)
    frame, _, _, _, _ = _frame_with_profiles(library, xmp=xmp_bytes)
    xmp = library / "2025.08/IMG_1234.xmp"
    before = (xmp.read_bytes(), xmp.stat().st_mtime_ns)

    develop = XMPStore(LibraryBoundary(library)).read_develop(frame)
    updates, mapped = compatible_fuji_updates(
        develop.exposure,
        develop.camera_profile,
        develop.camera_profile_digest,
        develop.white_balance,
    )

    assert develop.camera_profile_digest == expected_digest
    assert "FilmSimulation" not in updates
    assert "Classic Chrome" not in mapped
    assert (xmp.read_bytes(), xmp.stat().st_mtime_ns) == before


def _recipe_client(
    library: Path,
    cache: Path,
    jpeg_bytes: bytes,
    *,
    fp2: bytes | None = None,
    fp3: bytes | None = None,
    xmp: bytes | None = None,
    write_enabled: bool = True,
) -> tuple[TestClient, object, Path, Path, Path]:
    month = library / "2025.08"
    month.mkdir(exist_ok=True)
    raw = month / "IMG_1234.RAF"
    jpeg = month / "IMG_1234.JPG"
    raw.write_bytes(b"raw-web-bytes")
    jpeg.write_bytes(jpeg_bytes)
    fp2_path = month / "IMG_1234.FP2"
    fp3_path = month / "IMG_1234.FP3"
    if fp2 is not None:
        fp2_path.write_bytes(fp2)
    if fp3 is not None:
        fp3_path.write_bytes(fp3)
    if xmp is not None:
        (month / "IMG_1234.xmp").write_bytes(xmp)
    app = create_curation_app(
        library,
        cache,
        write_enabled=write_enabled,
        csrf_token=CSRF,
    )
    assert app.state.index_reconciler.reconcile().state == "complete"
    frame = app.state.curation_index.list_frames("2025.08", 1, 24)[0]
    return TestClient(app), frame, raw, fp2_path, fp3_path


def _fuji_form_data(**overrides: str) -> dict[str, str]:
    data = {
        "csrf": CSRF,
        "film_simulation": "Classic",
        "exposure_bias": "P0P67",
        "dynamic_range": "400",
        "highlight_tone": "-1",
        "shadow_tone": "1",
        "color": "2",
        "sharpness": "1",
        "noise_reduction": "-1",
        "grain_effect": "WEAK",
        "wb_shift_r": "-1",
        "wb_shift_b": "2",
        "lens_modulation": "ON",
    }
    data.update(overrides)
    return data


def _hdr_form_data(**overrides: str) -> dict[str, str]:
    data = {
        "csrf": CSRF,
        "hdr_enabled": "1",
        "hdr_max_value": "4",
        "sdr_brightness": "-20",
        "sdr_contrast": "73",
        "sdr_clarity": "-24",
        "sdr_highlights": "11",
        "sdr_shadows": "-2",
        "sdr_whites": "17",
        "sdr_blend": "0",
    }
    data.update(overrides)
    return data


@pytest.mark.parametrize("maximum", ["4", "+4.00"])
def test_detail_recipe_panel_shows_fp2_and_real_hdr_controls(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes, maximum: str
):
    library, cache = library_paths
    xmp_bytes = _fixture("lightroom-hdr-on.xmp").replace(
        b'crs:HDRMaxValue="+4.00"', f'crs:HDRMaxValue="{maximum}"'.encode()
    )
    client, frame, _, _, _ = _recipe_client(
        library,
        cache,
        jpeg_bytes,
        fp2=_fixture("xpro2-editable.FP2"),
        xmp=xmp_bytes,
    )
    raw = library / "2025.08/IMG_1234.RAF"
    jpeg = library / "2025.08/IMG_1234.JPG"
    fp2 = library / "2025.08/IMG_1234.FP2"
    xmp = library / "2025.08/IMG_1234.xmp"
    protected = (raw, jpeg, fp2, xmp)
    before_get = tuple((path.read_bytes(), path.stat().st_mtime_ns) for path in protected)

    response = client.get(f"/photo/{frame.id}")
    document = lxml_html.fromstring(response.text)
    panel = document.get_element_by_id("recipe-panel")

    assert response.status_code == 200
    assert panel.tag == "details"
    assert panel.get("open") is None
    assert panel.get("data-fuji-profile") == "fp2"
    assert panel.get("data-hdr-enabled") == "true"
    assert panel.xpath("./summary[@class='recipe-summary']")
    assert panel.xpath(".//*[@data-recipe-channel='fuji']")
    assert panel.xpath(".//*[@data-recipe-channel='hdr']")
    assert panel.xpath(".//*[@data-recipe-channel='transfer']")
    assert panel.xpath(".//summary[normalize-space()='Ajustes finos']")
    assert panel.xpath(".//summary[normalize-space()='Mapeamento SDR']")
    assert "FP2 editável" in panel.text_content()
    assert "Classic Chrome" in panel.text_content()
    assert "HDR 4,00 EV" in panel.text_content()
    assert panel.xpath(".//select[@name='film_simulation']/option[@value='Classic' and @selected]")
    assert panel.xpath(".//input[@name='hdr_max_value' and @value='4.00']")
    assert not panel.xpath(".//input[@name='hdr_max_value' and starts-with(@value, '+')]")
    assert panel.xpath(".//input[@name='sdr_contrast' and @value='73' and not(@disabled)]")
    assert panel.xpath(".//select[@name='hdr_enabled']/option[@value='1' and text()='Ativado']")
    assert panel.xpath(".//select[@name='hdr_enabled']/option[@value='0' and text()='Desativado']")
    assert panel.xpath(".//form[contains(@action, '/recipe/to-lightroom')]")
    assert panel.xpath(".//button[@id='recipe-fuji-submit']")
    assert panel.xpath(".//button[@id='recipe-hdr-submit']")
    assert panel.xpath(".//button[@id='recipe-to-lightroom-submit']")
    assert panel.xpath(".//button[@id='recipe-to-fuji-submit']")
    assert "Round-trip de metadata" not in panel.text_content()
    assert tuple((path.read_bytes(), path.stat().st_mtime_ns) for path in protected) == before_get


def test_recipe_write_disabled_disables_controls_and_rejects_post_without_changes(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, raw, fp2, fp3 = _recipe_client(
        library,
        cache,
        jpeg_bytes,
        fp2=_fixture("xpro2-editable.FP2"),
        fp3=_fixture("xpro2-rendered.FP3"),
        xmp=_fixture("lightroom-hdr-off.xmp"),
        write_enabled=False,
    )
    jpeg = library / "2025.08/IMG_1234.JPG"
    xmp = library / "2025.08/IMG_1234.xmp"
    before = tuple(path.read_bytes() for path in (raw, jpeg, fp2, fp3, xmp))

    detail = lxml_html.fromstring(client.get(f"/photo/{frame.id}").text)
    requests = (
        ("fuji", _fuji_form_data()),
        ("hdr", _hdr_form_data()),
        ("to-lightroom", {"csrf": CSRF}),
        ("to-fuji", {"csrf": CSRF}),
    )
    responses = [
        client.post(
            f"/photo/{frame.id}/recipe/{route}",
            data=data,
            headers={"Origin": "http://testserver"},
        )
        for route, data in requests
    ]

    assert detail.xpath("//*[@id='recipe-panel']//button[@disabled]")
    assert [response.status_code for response in responses] == [403, 403, 403, 403]
    assert tuple(path.read_bytes() for path in (raw, jpeg, fp2, fp3, xmp)) == before


def test_secure_fuji_htmx_mutation_replaces_panel_and_preserves_media(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, raw, fp2, _ = _recipe_client(
        library,
        cache,
        jpeg_bytes,
        fp2=_fixture("xpro2-editable.FP2"),
        xmp=_fixture("lightroom-hdr-off.xmp"),
    )
    jpeg = library / "2025.08/IMG_1234.JPG"
    media_before = (raw.read_bytes(), jpeg.read_bytes())

    blocked = client.post(
        f"/photo/{frame.id}/recipe/fuji",
        data=_fuji_form_data(),
        headers={
            "HX-Request": "true",
            "Origin": "https://attacker.test",
            "Sec-Fetch-Site": "cross-site",
        },
    )
    before_success = fp2.read_bytes()
    saved = client.post(
        f"/photo/{frame.id}/recipe/fuji",
        data=_fuji_form_data(),
        headers={"HX-Request": "true", "Origin": "http://testserver"},
    )

    assert blocked.status_code == 403
    assert saved.status_code == 200
    assert 'id="recipe-panel"' in saved.text
    assert "FP2 salvo" in saved.text
    saved_panel = lxml_html.fromstring(saved.text)
    assert saved_panel.get("open") is not None
    assert saved_panel.xpath(".//*[@data-recipe-channel='fuji' and @open]")
    assert b"<ExposureBias>P0P67</ExposureBias>" in fp2.read_bytes()
    assert fp2.read_bytes() != before_success
    assert (raw.read_bytes(), jpeg.read_bytes()) == media_before


def test_fp3_only_panel_is_read_only_and_fuji_post_preserves_fp3(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, raw, _, fp3 = _recipe_client(
        library,
        cache,
        jpeg_bytes,
        fp3=_fixture("xpro2-rendered.FP3"),
        xmp=_fixture("lightroom-hdr-off.xmp"),
    )
    before = (raw.read_bytes(), fp3.read_bytes(), fp3.stat().st_mtime_ns)

    detail = client.get(f"/photo/{frame.id}")
    response = client.post(
        f"/photo/{frame.id}/recipe/fuji",
        data=_fuji_form_data(),
        headers={"HX-Request": "true", "Origin": "http://testserver"},
    )

    assert "FP3 somente leitura" in detail.text
    assert response.status_code == 200
    assert response.headers["X-PhotoTool-Error-Status"] == "422"
    assert "existing FP2" in response.text
    assert (raw.read_bytes(), fp3.read_bytes(), fp3.stat().st_mtime_ns) == before


def test_hdr_htmx_toggle_and_configuration_match_lightroom_shape(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, raw, _, fp3 = _recipe_client(
        library,
        cache,
        jpeg_bytes,
        fp2=_fixture("xpro2-editable.FP2"),
        fp3=_fixture("xpro2-rendered.FP3"),
        xmp=_fixture("lightroom-hdr-off.xmp"),
    )
    jpeg = library / "2025.08/IMG_1234.JPG"
    protected = (raw, jpeg, fp3)
    protected_before = tuple((path.read_bytes(), path.stat().st_mtime_ns) for path in protected)

    off_document = lxml_html.fromstring(client.get(f"/photo/{frame.id}").text)
    off_panel = off_document.get_element_by_id("recipe-panel")
    assert off_panel.xpath(
        ".//select[@name='hdr_enabled']/option[@value='0' and @selected and text()='Desativado']"
    )
    assert off_panel.xpath(".//*[@data-hdr-dependent='true' and @disabled]")
    assert not off_panel.xpath(".//*[@data-hdr-dependent='true' and not(@disabled)]")

    enabled = client.post(
        f"/photo/{frame.id}/recipe/hdr",
        data=_hdr_form_data(),
        headers={"HX-Request": "true", "Origin": "http://testserver"},
    )
    xmp = library / "2025.08/IMG_1234.xmp"
    state = client.app.state.xmp_store.read_develop(frame)
    disabled = client.post(
        f"/photo/{frame.id}/recipe/hdr",
        data=_hdr_form_data(hdr_enabled="0"),
        headers={"HX-Request": "true", "Origin": "http://testserver"},
    )

    enabled_panel = lxml_html.fromstring(enabled.text)
    disabled_panel = lxml_html.fromstring(disabled.text)
    assert enabled.status_code == 200 and "HDR salvo no XMP" in enabled.text
    assert state.hdr_enabled and state.sdr_contrast == 73 and state.sdr_whites == 17
    assert enabled_panel.xpath(".//*[@data-hdr-dependent='true' and not(@disabled)]")
    assert not enabled_panel.xpath(".//*[@data-hdr-dependent='true' and @disabled]")
    assert enabled_panel.get("open") is not None
    assert enabled_panel.xpath(".//*[@data-recipe-channel='hdr' and @open]")
    assert disabled.status_code == 200
    assert disabled_panel.xpath(".//*[@data-hdr-dependent='true' and @disabled]")
    assert _xmp_values(xmp.read_bytes(), HDR_EDIT_MODE) == ["0"]
    assert _xmp_values(xmp.read_bytes(), HDR_MAX_VALUE) == []
    assert (
        tuple((path.read_bytes(), path.stat().st_mtime_ns) for path in protected)
        == protected_before
    )


def test_initially_off_no_javascript_hdr_enable_uses_neutral_defaults(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, _, _, _ = _recipe_client(
        library,
        cache,
        jpeg_bytes,
        xmp=_fixture("lightroom-hdr-off.xmp"),
    )

    response = client.post(
        f"/photo/{frame.id}/recipe/hdr",
        data={"csrf": CSRF, "hdr_enabled": "1"},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    state = client.app.state.xmp_store.read_develop(frame)

    assert response.status_code == 303
    assert state.hdr_enabled and state.hdr_max_value == "4.00"
    assert {
        state.sdr_brightness,
        state.sdr_contrast,
        state.sdr_clarity,
        state.sdr_highlights,
        state.sdr_shadows,
        state.sdr_whites,
        state.sdr_blend,
    } == {0}


def test_ordinary_recipe_form_redirects_and_cross_origin_request_is_rejected(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, _, fp2, _ = _recipe_client(
        library,
        cache,
        jpeg_bytes,
        fp2=_fixture("xpro2-editable.FP2"),
        xmp=_fixture("lightroom-hdr-off.xmp"),
    )
    before_blocked = fp2.read_bytes()

    blocked = client.post(
        f"/photo/{frame.id}/recipe/fuji",
        data=_fuji_form_data(),
        headers={"Origin": "https://attacker.test", "Sec-Fetch-Site": "cross-site"},
        follow_redirects=False,
    )
    after_blocked = fp2.read_bytes()
    saved = client.post(
        f"/photo/{frame.id}/recipe/fuji",
        data=_fuji_form_data(),
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )

    assert blocked.status_code == 403
    assert after_blocked == before_blocked
    assert fp2.read_bytes() != before_blocked
    assert saved.status_code == 303
    assert saved.headers["location"].startswith(f"/photo/{frame.id}")


def test_ordinary_recipe_error_returns_complete_usable_document(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, _, _, _ = _recipe_client(
        library,
        cache,
        jpeg_bytes,
        fp2=_fixture("xpro2-editable.FP2"),
        xmp=_fixture("lightroom-hdr-off.xmp"),
    )

    response = client.post(
        f"/photo/{frame.id}/recipe/hdr",
        data=_hdr_form_data(hdr_max_value="1.001"),
        headers={"Origin": "http://testserver"},
    )
    document = lxml_html.fromstring(response.text)

    assert response.status_code == 400
    assert document.tag == "html"
    assert document.xpath("/html/head/title[contains(text(), 'IMG_1234')]")
    assert document.xpath("/html/head/link[contains(@href, '/asset/style?v=')]")
    assert document.xpath("/html/head/script[contains(@src, '/asset/app?v=')]")
    assert document.xpath("/html/body/main[contains(@class, 'review-page')]")
    assert "HDR maximum must use at most 0.01 precision" in document.text_content()


def test_explicit_web_sync_controls_move_only_evidenced_fields(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    client, frame, raw, fp2, fp3 = _recipe_client(
        library,
        cache,
        jpeg_bytes,
        fp2=_fixture("xpro2-editable.FP2"),
        fp3=_fixture("xpro2-rendered.FP3"),
        xmp=_fixture("lightroom-hdr-on.xmp"),
    )
    jpeg = library / "2025.08/IMG_1234.JPG"
    xmp = library / "2025.08/IMG_1234.xmp"
    store = client.app.state.fuji_profile_store
    store.mutate(frame, {"ExposureBias": "P0P67"})
    protected_before = (raw.read_bytes(), jpeg.read_bytes(), fp3.read_bytes())
    hdr_before = {
        qname: _xmp_values(xmp.read_bytes(), qname)
        for qname in (
            HDR_EDIT_MODE,
            HDR_MAX_VALUE,
            SDR_BRIGHTNESS,
            SDR_CONTRAST,
            SDR_CLARITY,
            SDR_HIGHLIGHTS,
            SDR_SHADOWS,
            SDR_WHITES,
            SDR_BLEND,
        )
    }

    to_lightroom = client.post(
        f"/photo/{frame.id}/recipe/to-lightroom",
        data={"csrf": CSRF},
        headers={"HX-Request": "true", "Origin": "http://testserver"},
    )
    client.app.state.xmp_store.mutate_develop(frame, {"Exposure2012": "+1.00"})
    to_fuji = client.post(
        f"/photo/{frame.id}/recipe/to-fuji",
        data={"csrf": CSRF},
        headers={"HX-Request": "true", "Origin": "http://testserver"},
    )

    assert to_lightroom.status_code == 200
    assert "Campos sem calibração foram preservados" in to_lightroom.text
    assert to_fuji.status_code == 200
    assert b"<ExposureBias>P1P00</ExposureBias>" in fp2.read_bytes()
    assert b"<FixtureOpaque>preserve-me</FixtureOpaque>" in fp2.read_bytes()
    assert b"preserve-hdr-comment" in xmp.read_bytes()
    assert b'custom:keep="unchanged"' in xmp.read_bytes()
    assert {qname: _xmp_values(xmp.read_bytes(), qname) for qname in hdr_before} == hdr_before
    assert (raw.read_bytes(), jpeg.read_bytes(), fp3.read_bytes()) == protected_before


def test_wrong_camera_fuji_profile_does_not_disable_independent_hdr_controls(
    library_paths: tuple[Path, Path], jpeg_bytes: bytes
):
    library, cache = library_paths
    wrong_camera = _fixture("xpro2-editable.FP2").replace(b'device="X-Pro2"', b'device="X-T5"')
    client, frame, _, _, _ = _recipe_client(
        library,
        cache,
        jpeg_bytes,
        fp2=wrong_camera,
        xmp=_fixture("lightroom-hdr-on.xmp"),
    )

    document = lxml_html.fromstring(client.get(f"/photo/{frame.id}").text)
    panel = document.get_element_by_id("recipe-panel")

    assert "Perfil Fuji indisponível" in panel.text_content()
    assert panel.get("data-hdr-enabled") == "true"
    assert panel.xpath(".//form[contains(@action, '/recipe/hdr')]//button[not(@disabled)]")
    assert not panel.xpath(".//form[contains(@action, '/recipe/fuji')]")
