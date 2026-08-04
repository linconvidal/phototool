from __future__ import annotations

import errno
import os
import threading
import xml.etree.ElementTree as stdlib_etree
from pathlib import Path
from unittest.mock import patch

import pytest
from lxml import etree

from phototool_curation.domain import Flag, PhotoFrame
from phototool_curation.library import LibraryBoundary, LibrarySecurityError, scan_library
from phototool_curation.xmp import (
    GOOD,
    LABEL,
    PICK,
    RATING,
    MalformedXMPError,
    UnsupportedXMPError,
    XMPConflictError,
    XMPStore,
)

XMP_DM_NS = "http://ns.adobe.com/xmp/1.0/DynamicMedia/"
XMP_NS = "http://ns.adobe.com/xap/1.0/"
RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
CRS_NS = "http://ns.adobe.com/camera-raw-settings/1.0/"
CUSTOM_NS = "https://example.test/custom/"

COMPLEX_XMP = f"""<?xml version="1.0" encoding="UTF-8"?>
<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="{RDF_NS}">
  <rdf:Description rdf:about=""
    xmlns:xmp="{XMP_NS}"
    xmlns:xmpDM="{XMP_DM_NS}"
    xmlns:crs="{CRS_NS}"
    xmlns:custom="{CUSTOM_NS}"
    xmp:Rating="2"
    crs:Exposure2012="+0.35"
    custom:keep="unchanged"
    xmpDM:pick="0">
   <!--keep-comment-->
   <crs:ToneCurveName2012>Medium Contrast</crs:ToneCurveName2012>
   <custom:payload custom:mode="opaque">preserve me</custom:payload>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>""".encode()


def _frame_with_sidecar(
    library: Path, sidecar: bytes | None = COMPLEX_XMP, raw_bytes: bytes = b"raw-original"
) -> tuple[PhotoFrame, Path, Path]:
    month = library / "2025.08"
    month.mkdir(exist_ok=True)
    raw = month / "IMG_1234.RAF"
    raw.write_bytes(raw_bytes)
    xmp = month / "IMG_1234.xmp"
    if sidecar is not None:
        xmp.write_bytes(sidecar)
    frame = scan_library(LibraryBoundary(library))[0]
    return frame, raw, xmp


def _values(data: bytes, qname: str) -> list[str]:
    tree = etree.fromstring(data)
    values: list[str] = []
    for description in tree.iter(f"{{{RDF_NS}}}Description"):
        if qname in description.attrib:
            values.append(description.attrib[qname])
        values.extend((child.text or "") for child in description if child.tag == qname)
    return values


@pytest.mark.parametrize(
    ("flag", "pick", "good"),
    [
        (Flag.PICK, "1", "True"),
        (Flag.UNFLAGGED, "0", None),
        (Flag.REJECT, "-1", "False"),
    ],
)
def test_all_lightroom_flag_contract_states_are_exact(
    library_paths: tuple[Path, Path], flag: Flag, pick: str, good: str | None
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library)
    store = XMPStore(LibraryBoundary(library))

    state = store.mutate(frame, "flag", flag)
    data = sidecar.read_bytes()

    assert state.flag is flag
    assert _values(data, PICK) == [pick]
    assert _values(data, GOOD) == ([] if good is None else [good])


def test_rating_and_label_remain_independent_from_flag(library_paths: tuple[Path, Path]):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library)
    store = XMPStore(LibraryBoundary(library))

    store.mutate(frame, "flag", Flag.PICK)
    store.mutate(frame, "rating", 5)
    store.mutate(frame, "label", "Green")
    final = store.mutate(frame, "flag", Flag.UNFLAGGED)
    data = sidecar.read_bytes()

    assert final.flag is Flag.UNFLAGGED
    assert final.rating == 5
    assert final.label == "Green"
    assert _values(data, PICK) == ["0"]
    assert _values(data, GOOD) == []
    assert _values(data, RATING) == ["5"]
    assert _values(data, LABEL) == ["Green"]


def test_unknown_fields_comments_and_develop_settings_are_preserved(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    frame, raw, sidecar = _frame_with_sidecar(library)
    raw_before = raw.read_bytes()
    store = XMPStore(LibraryBoundary(library))

    store.mutate(frame, "flag", Flag.REJECT)
    updated = sidecar.read_bytes()
    root = etree.fromstring(updated)
    description = next(root.iter(f"{{{RDF_NS}}}Description"))

    assert description.attrib[f"{{{CRS_NS}}}Exposure2012"] == "+0.35"
    assert description.attrib[f"{{{CUSTOM_NS}}}keep"] == "unchanged"
    assert root.find(f".//{{{CRS_NS}}}ToneCurveName2012").text == "Medium Contrast"
    payload = root.find(f".//{{{CUSTOM_NS}}}payload")
    assert payload.text == "preserve me"
    assert payload.attrib[f"{{{CUSTOM_NS}}}mode"] == "opaque"
    assert b"keep-comment" in updated
    assert b"xpacket" in updated
    assert raw.read_bytes() == raw_before


def test_element_form_properties_are_updated_without_creating_duplicates(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    element_xmp = f"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="{RDF_NS}">
  <rdf:Description rdf:about="" xmlns:xmp="{XMP_NS}" xmlns:xmpDM="{XMP_DM_NS}">
   <xmpDM:pick>1</xmpDM:pick><xmpDM:good>True</xmpDM:good>
   <xmp:Rating>1</xmp:Rating><xmp:Label>Red</xmp:Label>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>""".encode()
    frame, _, sidecar = _frame_with_sidecar(library, element_xmp)
    store = XMPStore(LibraryBoundary(library))

    store.mutate(frame, "flag", Flag.REJECT)
    store.mutate(frame, "rating", 4)
    store.mutate(frame, "label", "Yellow")
    data = sidecar.read_bytes()

    assert _values(data, PICK) == ["-1"]
    assert _values(data, GOOD) == ["False"]
    assert _values(data, RATING) == ["4"]
    assert _values(data, LABEL) == ["Yellow"]
    assert data.count(b"xmpDM:pick") == 2  # opening and closing element


def test_noop_mutation_preserves_exact_xml_bytes_and_mtime(library_paths: tuple[Path, Path]):
    library, _ = library_paths
    canonical = COMPLEX_XMP.replace(b'xmpDM:pick="0"', b'xmpDM:pick="1" xmpDM:good="True"')
    frame, _, sidecar = _frame_with_sidecar(library, canonical)
    before = sidecar.read_bytes()
    mtime_before = sidecar.stat().st_mtime_ns

    state = XMPStore(LibraryBoundary(library)).mutate(frame, "flag", Flag.PICK)

    assert state.flag is Flag.PICK
    assert sidecar.read_bytes() == before
    assert sidecar.stat().st_mtime_ns == mtime_before


def test_absent_zero_rating_is_an_exact_semantic_noop(library_paths: tuple[Path, Path]):
    library, _ = library_paths
    no_rating = f"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="{RDF_NS}"><rdf:Description rdf:about=""
 xmlns:xmp="{XMP_NS}" xmlns:xmpDM="{XMP_DM_NS}" custom:keep="yes"
 xmlns:custom="{CUSTOM_NS}"/></rdf:RDF>
</x:xmpmeta>""".encode()
    frame, _, sidecar = _frame_with_sidecar(library, no_rating)
    before = sidecar.read_bytes()
    mtime_before = sidecar.stat().st_mtime_ns

    state = XMPStore(LibraryBoundary(library)).mutate(frame, "rating", 0)

    assert state.rating == 0
    assert sidecar.read_bytes() == before
    assert sidecar.stat().st_mtime_ns == mtime_before


def test_absent_zero_rating_does_not_create_a_sidecar(library_paths: tuple[Path, Path]):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library, sidecar=None)

    state = XMPStore(LibraryBoundary(library)).mutate(frame, "rating", 0)

    assert state.rating == 0
    assert not sidecar.exists()


@pytest.mark.parametrize(
    ("pick", "good"),
    [("1", "False"), ("0", "True"), (None, "False"), ("-1", None)],
)
def test_noncanonical_flag_combinations_fail_closed(
    library_paths: tuple[Path, Path], pick: str | None, good: str | None
):
    library, _ = library_paths
    attributes = []
    if pick is not None:
        attributes.append(f'xmpDM:pick="{pick}"')
    if good is not None:
        attributes.append(f'xmpDM:good="{good}"')
    contradictory = f"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="{RDF_NS}"><rdf:Description rdf:about=""
 xmlns:xmp="{XMP_NS}" xmlns:xmpDM="{XMP_DM_NS}" {" ".join(attributes)}/></rdf:RDF>
</x:xmpmeta>""".encode()
    frame, _, sidecar = _frame_with_sidecar(library, contradictory)
    before = sidecar.read_bytes()
    store = XMPStore(LibraryBoundary(library))

    with pytest.raises(UnsupportedXMPError):
        store.read(frame)
    with pytest.raises(UnsupportedXMPError):
        store.mutate(frame, "rating", 4)

    assert sidecar.read_bytes() == before


@pytest.mark.parametrize("label", ["", "Blue", "Purple", "master", "arbitrary"])
def test_unsupported_label_values_fail_closed(library_paths: tuple[Path, Path], label: str):
    library, _ = library_paths
    unsupported = COMPLEX_XMP.replace(
        b'xmp:Rating="2"', f'xmp:Rating="2" xmp:Label="{label}"'.encode()
    )
    frame, _, sidecar = _frame_with_sidecar(library, unsupported)
    before = sidecar.read_bytes()
    store = XMPStore(LibraryBoundary(library))

    with pytest.raises(UnsupportedXMPError, match="supported color set"):
        store.read(frame)
    with pytest.raises(UnsupportedXMPError, match="supported color set"):
        store.mutate(frame, "rating", 4)

    assert sidecar.read_bytes() == before


def test_empty_element_label_fails_closed(library_paths: tuple[Path, Path]):
    library, _ = library_paths
    empty_element = COMPLEX_XMP.replace(
        b"<crs:ToneCurveName2012>", b"<xmp:Label/><crs:ToneCurveName2012>"
    )
    frame, _, sidecar = _frame_with_sidecar(library, empty_element)
    before = sidecar.read_bytes()

    with pytest.raises(UnsupportedXMPError, match="supported color set"):
        XMPStore(LibraryBoundary(library)).mutate(frame, "rating", 4)

    assert sidecar.read_bytes() == before


def test_stdlib_xml_reader_independently_reads_written_contract(library_paths: tuple[Path, Path]):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library, sidecar=None)
    store = XMPStore(LibraryBoundary(library))
    store.mutate(frame, "flag", Flag.PICK)
    store.mutate(frame, "rating", 3)
    store.mutate(frame, "label", "Red")

    description = stdlib_etree.parse(sidecar).find(f".//{{{RDF_NS}}}Description")

    assert description is not None
    assert description.attrib[PICK] == "1"
    assert description.attrib[GOOD] == "True"
    assert description.attrib[RATING] == "3"
    assert description.attrib[LABEL] == "Red"


def test_mutation_returns_state_read_back_from_installed_sidecar(
    library_paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library)
    store = XMPStore(LibraryBoundary(library))
    real_atomic = store._atomic_replace

    def install_then_external_update(*args, **kwargs):
        real_atomic(*args, **kwargs)
        installed = sidecar.read_bytes()
        sidecar.write_bytes(installed.replace(b'xmp:Rating="4"', b'xmp:Rating="5"'))

    monkeypatch.setattr(store, "_atomic_replace", install_then_external_update)

    state = store.mutate(frame, "rating", 4)

    assert state.rating == 5
    assert _values(sidecar.read_bytes(), RATING) == ["5"]


@pytest.mark.parametrize(
    "malformed",
    [b"", b"<x:xmpmeta", b"\x00" * 64, b"<!DOCTYPE x [<!ENTITY e 'boom'>]><x>&e;</x>"],
)
def test_malformed_xmp_fails_closed_without_replacement(
    library_paths: tuple[Path, Path], malformed: bytes
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library, malformed)
    before = sidecar.read_bytes()

    with pytest.raises(MalformedXMPError):
        XMPStore(LibraryBoundary(library)).mutate(frame, "rating", 4)

    assert sidecar.read_bytes() == before
    assert not list(sidecar.parent.glob(".*.tmp"))


def test_serialized_xmp_limit_is_enforced_before_any_publication(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    limit = 1024
    opening = f"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="{RDF_NS}">
  <rdf:Description rdf:about="" xmlns:xmp="{XMP_NS}" xmlns:xmpDM="{XMP_DM_NS}">""".encode()
    closing = b"</rdf:Description></rdf:RDF></x:xmpmeta>"
    sidecar_bytes = opening + b" " * (limit - len(opening) - len(closing)) + closing
    assert len(sidecar_bytes) == limit
    frame, _, sidecar = _frame_with_sidecar(library, sidecar_bytes)
    before = sidecar.read_bytes()
    metadata_before = sidecar.stat()
    store = XMPStore(LibraryBoundary(library), max_sidecar_bytes=limit)

    with (
        patch.object(store, "_atomic_replace", wraps=store._atomic_replace) as publication,
        pytest.raises(MalformedXMPError, match="exceeds the safety size limit"),
    ):
        store.mutate(frame, "rating", 5)

    publication.assert_not_called()
    assert sidecar.read_bytes() == before
    metadata_after = sidecar.stat()
    assert (metadata_after.st_ino, metadata_after.st_size, metadata_after.st_mtime_ns) == (
        metadata_before.st_ino,
        metadata_before.st_size,
        metadata_before.st_mtime_ns,
    )
    assert list(sidecar.parent.glob(".IMG_1234.xmp.*")) == []


def test_atomic_replace_failure_leaves_old_sidecar_and_no_temp(library_paths: tuple[Path, Path]):
    library, _ = library_paths
    frame, raw, sidecar = _frame_with_sidecar(library)
    original_xmp = sidecar.read_bytes()
    original_raw = raw.read_bytes()
    store = XMPStore(LibraryBoundary(library))

    with (
        patch("phototool_curation.xmp._rename_exchange", side_effect=OSError("injected")),
        pytest.raises(OSError, match="injected"),
    ):
        store.mutate(frame, "rating", 4)

    assert sidecar.read_bytes() == original_xmp
    assert raw.read_bytes() == original_raw
    assert not list(sidecar.parent.glob(".*.tmp"))


def test_new_sidecar_falls_back_to_hard_link_when_renameat2_returns_einval(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    frame, raw, sidecar = _frame_with_sidecar(library, sidecar=None)
    raw_before = raw.read_bytes()
    store = XMPStore(LibraryBoundary(library))

    with patch(
        "phototool_curation.xmp._rename_noreplace",
        side_effect=OSError(errno.EINVAL, "unsupported rename flag"),
    ):
        state = store.mutate(frame, "rating", 3)

    assert state.rating == 3
    assert store.read(frame) == state
    assert _values(sidecar.read_bytes(), RATING) == ["3"]
    assert sidecar.stat().st_nlink == 1
    assert raw.read_bytes() == raw_before
    assert not list(sidecar.parent.glob(".*.tmp"))


def test_existing_sidecar_falls_back_with_exact_durable_previous_and_unknown_fields(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    frame, raw, sidecar = _frame_with_sidecar(library)
    original = sidecar.read_bytes()
    raw_before = raw.read_bytes()
    os.chmod(sidecar, 0o640)
    store = XMPStore(LibraryBoundary(library))

    capability_error = OSError(errno.EINVAL, "unsupported rename flag")
    with (
        patch("phototool_curation.xmp._rename_exchange", side_effect=capability_error),
        patch("phototool_curation.xmp._rename_noreplace", side_effect=capability_error),
    ):
        state = store.mutate(frame, "flag", Flag.PICK)

    updated = sidecar.read_bytes()
    root = etree.fromstring(updated)
    description = next(root.iter(f"{{{RDF_NS}}}Description"))
    previous_files = list(sidecar.parent.glob(".IMG_1234.xmp.previous.*.xmp"))

    assert state.flag is Flag.PICK
    assert store.read(frame) == state
    assert _values(updated, PICK) == ["1"]
    assert _values(updated, GOOD) == ["True"]
    assert description.attrib[f"{{{CRS_NS}}}Exposure2012"] == "+0.35"
    assert description.attrib[f"{{{CUSTOM_NS}}}keep"] == "unchanged"
    assert b"keep-comment" in updated
    assert b"xpacket" in updated
    assert len(previous_files) == 1
    assert previous_files[0].read_bytes() == original
    assert previous_files[0].stat().st_mode & 0o777 == 0o640
    assert sidecar.stat().st_mode & 0o777 == 0o640
    assert raw.read_bytes() == raw_before
    assert not list(sidecar.parent.glob(".*.tmp"))


@pytest.mark.parametrize("failure_errno", [errno.EACCES, errno.EIO])
def test_non_capability_exchange_errors_never_enter_fallback(
    library_paths: tuple[Path, Path], failure_errno: int
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library)
    original = sidecar.read_bytes()
    store = XMPStore(LibraryBoundary(library))

    with (
        patch(
            "phototool_curation.xmp._rename_exchange",
            side_effect=OSError(failure_errno, "injected non-capability failure"),
        ),
        patch("phototool_curation.xmp.os.replace") as replace,
        pytest.raises(OSError) as raised,
    ):
        store.mutate(frame, "rating", 4)

    assert raised.value.errno == failure_errno
    replace.assert_not_called()
    assert sidecar.read_bytes() == original
    assert not list(sidecar.parent.glob(".*.tmp"))


def test_fallback_os_replace_failure_restores_original_and_cleans_temp(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library)
    original = sidecar.read_bytes()
    store = XMPStore(LibraryBoundary(library))

    with (
        patch(
            "phototool_curation.xmp._rename_exchange",
            side_effect=OSError(errno.EINVAL, "unsupported rename flag"),
        ),
        patch(
            "phototool_curation.xmp.os.replace",
            side_effect=OSError(errno.EIO, "injected replace failure"),
        ),
        pytest.raises(OSError, match="injected replace failure") as raised,
    ):
        store.mutate(frame, "rating", 4)

    assert raised.value.errno == errno.EIO
    assert sidecar.read_bytes() == original
    assert not list(sidecar.parent.glob(".IMG_1234.xmp.previous.*.xmp"))
    assert not list(sidecar.parent.glob(".IMG_1234.xmp.conflict.*.xmp"))
    assert not list(sidecar.parent.glob(".*.tmp"))


def test_fallback_never_overwrites_a_preexisting_previous_artifact(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library)
    original = sidecar.read_bytes()
    token = "a" * 32
    preexisting = sidecar.parent / f".IMG_1234.xmp.previous.{token}.xmp"
    preexisting.write_bytes(b"preexisting-artifact")
    store = XMPStore(LibraryBoundary(library))

    def fixed_token(size: int) -> str:
        return "b" * 12 if size == 6 else token

    with (
        patch("phototool_curation.xmp.secrets.token_hex", side_effect=fixed_token),
        patch(
            "phototool_curation.xmp._rename_exchange",
            side_effect=OSError(errno.EINVAL, "unsupported rename flag"),
        ),
        pytest.raises(FileExistsError),
    ):
        store.mutate(frame, "rating", 4)

    assert sidecar.read_bytes() == original
    assert preexisting.read_bytes() == b"preexisting-artifact"
    assert not list(sidecar.parent.glob(".*.tmp"))


def test_fallback_never_overwrites_a_preexisting_conflict_artifact(
    library_paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library)
    concurrent = COMPLEX_XMP.replace(b'xmp:Rating="2"', b'xmp:Rating="5"')
    conflict_token = "a" * 32
    preexisting = sidecar.parent / f".IMG_1234.xmp.conflict.{conflict_token}.xmp"
    preexisting.write_bytes(b"preexisting-conflict")
    store = XMPStore(LibraryBoundary(library))
    real_replace = os.replace
    token_calls = 0

    def fixed_tokens(size: int) -> str:
        nonlocal token_calls
        token_calls += 1
        if size == 6:
            return "b" * 12
        if token_calls == 2:
            return "c" * 32
        return conflict_token

    def concurrent_write_then_replace(
        source: str,
        target: str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ):
        if source == sidecar.name and ".previous." in target:
            descriptor = os.open(source, os.O_WRONLY | os.O_TRUNC, dir_fd=src_dir_fd)
            try:
                os.write(descriptor, concurrent)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        return real_replace(
            source,
            target,
            src_dir_fd=src_dir_fd,
            dst_dir_fd=dst_dir_fd,
        )

    monkeypatch.setattr(os, "replace", concurrent_write_then_replace)
    with (
        patch("phototool_curation.xmp.secrets.token_hex", side_effect=fixed_tokens),
        patch(
            "phototool_curation.xmp._rename_exchange",
            side_effect=OSError(errno.EINVAL, "unsupported rename flag"),
        ),
        pytest.raises(FileExistsError),
    ):
        store.mutate(frame, "rating", 4)

    previous_files = list(sidecar.parent.glob(".IMG_1234.xmp.previous.*.xmp"))
    assert sidecar.read_bytes() == concurrent
    assert len(previous_files) == 1
    assert previous_files[0].read_bytes() == concurrent
    assert preexisting.read_bytes() == b"preexisting-conflict"
    assert not list(sidecar.parent.glob(".*.tmp"))


def test_new_sidecar_hard_link_failure_is_not_masked_and_cleans_temp(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library, sidecar=None)
    store = XMPStore(LibraryBoundary(library))

    with (
        patch(
            "phototool_curation.xmp._rename_noreplace",
            side_effect=OSError(errno.EINVAL, "unsupported rename flag"),
        ),
        patch(
            "phototool_curation.xmp._link_noreplace",
            side_effect=OSError(errno.EIO, "injected hard-link failure"),
        ),
        pytest.raises(OSError, match="injected hard-link failure") as raised,
    ):
        store.mutate(frame, "rating", 3)

    assert raised.value.errno == errno.EIO
    assert not sidecar.exists()
    assert not list(sidecar.parent.glob(".*.tmp"))


def test_external_change_conflict_fails_without_replacement(
    library_paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library)
    store = XMPStore(LibraryBoundary(library))
    original = sidecar.read_bytes()
    real_read = store._read_current
    calls = 0

    def changing_read(directory_fd: int, filename: str):
        nonlocal calls
        calls += 1
        data, mode = real_read(directory_fd, filename)
        if calls == 2:
            return data + b"external-change", mode
        return data, mode

    monkeypatch.setattr(store, "_read_current", changing_read)

    with pytest.raises(XMPConflictError):
        store.mutate(frame, "rating", 4)

    assert sidecar.read_bytes() == original
    assert not list(sidecar.parent.glob(".*.tmp"))


def test_fallback_conflict_preserves_and_restores_concurrent_bytes(
    library_paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library)
    store = XMPStore(LibraryBoundary(library))
    concurrent = COMPLEX_XMP.replace(b'xmp:Rating="2"', b'xmp:Rating="5"')
    real_replace = os.replace
    injected = False

    def concurrent_write_then_replace(
        source: str,
        target: str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ):
        nonlocal injected
        if source == sidecar.name and ".previous." in target and not injected:
            descriptor = os.open(source, os.O_WRONLY | os.O_TRUNC, dir_fd=src_dir_fd)
            try:
                os.write(descriptor, concurrent)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            injected = True
        return real_replace(
            source,
            target,
            src_dir_fd=src_dir_fd,
            dst_dir_fd=dst_dir_fd,
        )

    monkeypatch.setattr(os, "replace", concurrent_write_then_replace)
    with (
        patch(
            "phototool_curation.xmp._rename_exchange",
            side_effect=OSError(errno.EINVAL, "unsupported rename flag"),
        ),
        pytest.raises(XMPConflictError, match="concurrent bytes preserved"),
    ):
        store.mutate(frame, "rating", 4)

    conflict_files = list(sidecar.parent.glob(".IMG_1234.xmp.conflict.*.xmp"))
    assert sidecar.read_bytes() == concurrent
    assert len(conflict_files) == 1
    assert conflict_files[0].read_bytes() == concurrent
    assert sidecar.stat().st_ino == conflict_files[0].stat().st_ino
    assert not list(sidecar.parent.glob(".*.tmp"))


def test_fallback_concurrent_mode_change_is_a_preserved_conflict(
    library_paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library)
    store = XMPStore(LibraryBoundary(library))
    original = sidecar.read_bytes()
    real_replace = os.replace
    injected = False

    def chmod_then_replace(
        source: str,
        target: str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ):
        nonlocal injected
        if source == sidecar.name and ".previous." in target and not injected:
            os.chmod(source, 0o600, dir_fd=src_dir_fd)
            injected = True
        return real_replace(
            source,
            target,
            src_dir_fd=src_dir_fd,
            dst_dir_fd=dst_dir_fd,
        )

    monkeypatch.setattr(os, "replace", chmod_then_replace)
    with (
        patch(
            "phototool_curation.xmp._rename_exchange",
            side_effect=OSError(errno.EINVAL, "unsupported rename flag"),
        ),
        pytest.raises(XMPConflictError, match="concurrent bytes preserved"),
    ):
        store.mutate(frame, "rating", 4)

    conflict_files = list(sidecar.parent.glob(".IMG_1234.xmp.conflict.*.xmp"))
    assert sidecar.read_bytes() == original
    assert sidecar.stat().st_mode & 0o777 == 0o600
    assert len(conflict_files) == 1
    assert conflict_files[0].read_bytes() == original
    assert conflict_files[0].stat().st_mode & 0o777 == 0o600
    assert not list(sidecar.parent.glob(".*.tmp"))


def test_fallback_held_descriptor_write_is_retained_in_previous(
    library_paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library)
    store = XMPStore(LibraryBoundary(library))
    late_external = COMPLEX_XMP.replace(b'xmp:Rating="2"', b'xmp:Rating="5"')
    held_descriptor = os.open(sidecar, os.O_WRONLY)
    real_install = store._install_noreplace
    injected = False

    def late_write_then_install(directory_fd: int, source: str, target: str):
        nonlocal injected
        if target == sidecar.name and not injected:
            os.ftruncate(held_descriptor, 0)
            os.write(held_descriptor, late_external)
            os.fsync(held_descriptor)
            injected = True
        real_install(directory_fd, source, target)

    monkeypatch.setattr(store, "_install_noreplace", late_write_then_install)
    try:
        with (
            patch(
                "phototool_curation.xmp._rename_exchange",
                side_effect=OSError(errno.EINVAL, "unsupported rename flag"),
            ),
            patch(
                "phototool_curation.xmp._rename_noreplace",
                side_effect=OSError(errno.EINVAL, "unsupported rename flag"),
            ),
        ):
            state = store.mutate(frame, "rating", 4)
    finally:
        os.close(held_descriptor)

    previous_files = list(sidecar.parent.glob(".IMG_1234.xmp.previous.*.xmp"))
    assert state.rating == 4
    assert len(previous_files) == 1
    assert previous_files[0].read_bytes() == late_external
    assert not list(sidecar.parent.glob(".*.tmp"))


def test_fallback_mutation_returns_state_read_back_from_installed_sidecar(
    library_paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library)
    store = XMPStore(LibraryBoundary(library))
    real_atomic = store._atomic_replace

    def fallback_install_then_external_update(*args, **kwargs):
        with patch(
            "phototool_curation.xmp._rename_exchange",
            side_effect=OSError(errno.EINVAL, "unsupported rename flag"),
        ):
            real_atomic(*args, **kwargs)
        installed = sidecar.read_bytes()
        sidecar.write_bytes(installed.replace(b'xmp:Rating="4"', b'xmp:Rating="5"'))

    monkeypatch.setattr(store, "_atomic_replace", fallback_install_then_external_update)

    state = store.mutate(frame, "rating", 4)

    assert state.rating == 5
    assert _values(sidecar.read_bytes(), RATING) == ["5"]


def test_late_write_through_pre_exchange_descriptor_is_preserved(
    library_paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library)
    store = XMPStore(LibraryBoundary(library))
    late_external = COMPLEX_XMP.replace(b'xmp:Rating="2"', b'xmp:Rating="5"')
    held_descriptor = os.open(sidecar, os.O_WRONLY)
    from phototool_curation import xmp as xmp_module

    real_noreplace = xmp_module._rename_noreplace
    injected = False

    def late_write_then_preserve(directory_fd: int, source: str, target: str):
        nonlocal injected
        if ".previous." in target and not injected:
            os.ftruncate(held_descriptor, 0)
            os.write(held_descriptor, late_external)
            os.fsync(held_descriptor)
            injected = True
        real_noreplace(directory_fd, source, target)

    monkeypatch.setattr(xmp_module, "_rename_noreplace", late_write_then_preserve)
    try:
        state = store.mutate(frame, "rating", 4)
    finally:
        os.close(held_descriptor)

    previous_files = list(sidecar.parent.glob(".IMG_1234.xmp.previous.*.xmp"))
    assert state.rating == 4
    assert len(previous_files) == 1
    assert previous_files[0].read_bytes() == late_external


def test_final_window_conflicts_preserve_both_external_versions(
    library_paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library)
    store = XMPStore(LibraryBoundary(library))
    displaced_external = COMPLEX_XMP.replace(b'xmp:Rating="2"', b'xmp:Rating="3"')
    latest_external = COMPLEX_XMP.replace(b'xmp:Rating="2"', b'xmp:Rating="5"')
    from phototool_curation import xmp as xmp_module

    real_exchange = xmp_module._rename_exchange
    real_noreplace = xmp_module._rename_noreplace
    injected_exchange = False
    injected_latest = False

    def external_then_exchange(directory_fd: int, source: str, target: str):
        nonlocal injected_exchange
        if not injected_exchange:
            descriptor = os.open(target, os.O_WRONLY | os.O_TRUNC, dir_fd=directory_fd)
            try:
                os.write(descriptor, displaced_external)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            injected_exchange = True
        real_exchange(directory_fd, source, target)

    def latest_then_preserve(directory_fd: int, source: str, target: str):
        nonlocal injected_latest
        if ".conflict." in target and not injected_latest:
            descriptor = os.open(sidecar.name, os.O_WRONLY | os.O_TRUNC, dir_fd=directory_fd)
            try:
                os.write(descriptor, latest_external)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            injected_latest = True
        real_noreplace(directory_fd, source, target)

    monkeypatch.setattr(xmp_module, "_rename_exchange", external_then_exchange)
    monkeypatch.setattr(xmp_module, "_rename_noreplace", latest_then_preserve)

    with pytest.raises(XMPConflictError, match="during replacement"):
        store.mutate(frame, "rating", 4)

    conflict_files = list(sidecar.parent.glob(".IMG_1234.xmp.conflict.*.xmp"))
    assert sidecar.read_bytes() == latest_external
    assert len(conflict_files) == 1
    assert conflict_files[0].read_bytes() == displaced_external


def test_concurrent_field_updates_are_serialized_and_merged(library_paths: tuple[Path, Path]):
    library, _ = library_paths
    frame, _, _ = _frame_with_sidecar(library)
    store = XMPStore(LibraryBoundary(library))
    barrier = threading.Barrier(3)
    errors: list[BaseException] = []

    def update(field: str, value: object):
        try:
            barrier.wait()
            store.mutate(frame, field, value)
        except (OSError, RuntimeError, ValueError) as exc:  # captured and asserted below
            errors.append(exc)

    threads = [
        threading.Thread(target=update, args=("flag", Flag.PICK)),
        threading.Thread(target=update, args=("rating", 5)),
        threading.Thread(target=update, args=("label", "Green")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    state = store.read(frame)
    assert state.flag is Flag.PICK
    assert state.rating == 5
    assert state.label == "Green"


def test_sidecar_topology_added_after_scan_fails_closed(library_paths: tuple[Path, Path]):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library, sidecar=None)
    legacy = sidecar.with_name("IMG_1234.RAF.xmp")
    legacy.write_bytes(COMPLEX_XMP)
    before = legacy.read_bytes()

    with pytest.raises(LibrarySecurityError, match="ambiguous"):
        XMPStore(LibraryBoundary(library)).mutate(frame, "rating", 5)

    assert legacy.read_bytes() == before
    assert not sidecar.exists()


@pytest.mark.parametrize("artifact_kind", ["previous", "conflict"])
def test_missing_canonical_with_recovery_artifact_fails_closed(
    library_paths: tuple[Path, Path], artifact_kind: str
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library, sidecar=None)
    recovery = sidecar.parent / f".IMG_1234.xmp.{artifact_kind}.{'a' * 32}.xmp"
    recovery.write_bytes(COMPLEX_XMP)
    before = recovery.read_bytes()
    store = XMPStore(LibraryBoundary(library))

    with pytest.raises(XMPConflictError, match="recovery artifacts"):
        store.mutate(frame, "rating", 4)

    assert not sidecar.exists()
    assert recovery.read_bytes() == before
    assert not list(sidecar.parent.glob(".*.tmp"))


def test_in_place_authoritative_media_change_rejects_sidecar_mutation(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    frame, raw, sidecar = _frame_with_sidecar(library, sidecar=None)
    raw.write_bytes(b"changed-in-place")

    with pytest.raises(LibrarySecurityError, match="changed after indexing"):
        XMPStore(LibraryBoundary(library)).mutate(frame, "rating", 2)

    assert not sidecar.exists()


def test_replacement_directory_with_same_media_name_fails_identity_check(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library, sidecar=None)
    original_month = library / "2025.08"
    moved_month = library / "original-month"
    original_month.rename(moved_month)
    original_month.mkdir()
    (original_month / "IMG_1234.RAF").write_bytes(b"different-raw-same-name")

    with pytest.raises(LibrarySecurityError, match="changed after indexing"):
        XMPStore(LibraryBoundary(library)).mutate(frame, "rating", 2)

    assert not sidecar.exists()
    assert not (original_month / "IMG_1234.xmp").exists()


def test_pinned_parent_descriptor_prevents_ancestor_swap_escape(
    library_paths: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    library, _ = library_paths
    frame, _, _ = _frame_with_sidecar(library, sidecar=None)
    store = XMPStore(LibraryBoundary(library))
    month = library / "2025.08"
    moved_month = library / "moved-month"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "IMG_1234.RAF").write_bytes(b"outside-raw")
    real_validate = store._validate_topology
    swapped = False

    def swap_after_validation(frame_arg, directory_fd: int, filename: str):
        nonlocal swapped
        real_validate(frame_arg, directory_fd, filename)
        if not swapped:
            month.rename(moved_month)
            month.symlink_to(outside, target_is_directory=True)
            swapped = True

    monkeypatch.setattr(store, "_validate_topology", swap_after_validation)

    state = store.mutate(frame, "rating", 2)

    assert state.rating == 2
    assert (moved_month / "IMG_1234.xmp").exists()
    assert not (outside / "IMG_1234.xmp").exists()


def test_symlinked_sidecar_cannot_escape_or_modify_target(
    library_paths: tuple[Path, Path], tmp_path: Path
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library, sidecar=None)
    outside = tmp_path / "outside.xmp"
    outside.write_bytes(COMPLEX_XMP)
    sidecar.symlink_to(outside)
    before = outside.read_bytes()

    with pytest.raises(LibrarySecurityError):
        XMPStore(LibraryBoundary(library)).mutate(frame, "rating", 5)

    assert outside.read_bytes() == before
    assert sidecar.is_symlink()


def test_new_sidecar_and_replacement_preserve_media_bytes_and_existing_mode(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    frame, raw, sidecar = _frame_with_sidecar(library, sidecar=None)
    media_before = raw.read_bytes()
    store = XMPStore(LibraryBoundary(library))

    store.mutate(frame, "rating", 2)
    os.chmod(sidecar, 0o640)
    store.mutate(frame, "label", "Yellow")

    assert raw.read_bytes() == media_before
    assert sidecar.stat().st_mode & 0o777 == 0o640
