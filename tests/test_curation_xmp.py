from __future__ import annotations

import errno
import os
import threading
import xml.etree.ElementTree as stdlib_etree
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from lxml import etree

from phototool_curation.domain import Flag, PhotoFrame
from phototool_curation.library import (
    CurationIndex,
    FrameQuery,
    LibraryBoundary,
    LibrarySecurityError,
    scan_library,
)
from phototool_curation.xmp import (
    GOOD,
    HIERARCHICAL_SUBJECT,
    LABEL,
    PICK,
    RATING,
    SUBJECT,
    MalformedXMPError,
    UnsupportedXMPError,
    XMPConflictError,
    XMPStore,
)

XMP_DM_NS = "http://ns.adobe.com/xmp/1.0/DynamicMedia/"
XMP_NS = "http://ns.adobe.com/xap/1.0/"
DC_NS = "http://purl.org/dc/elements/1.1/"
LR_NS = "http://ns.adobe.com/lightroom/1.0/"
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


def _array_values(data: bytes, qname: str) -> list[str]:
    tree = etree.fromstring(data)
    values: list[str] = []
    for item in tree.findall(f".//{qname}/{{{RDF_NS}}}Bag/{{{RDF_NS}}}li"):
        values.append(item.text or "")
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


def _editorial_payload(
    pick: str | None,
    good: str | None,
    *,
    rating: str = "4",
    label: str = "Green",
    keyword: str = "existing-keyword",
) -> bytes:
    attributes = [f'xmp:Rating="{rating}"', f'xmp:Label="{label}"']
    if pick is not None:
        attributes.append(f'xmpDM:pick="{pick}"')
    if good is not None:
        attributes.append(f'xmpDM:good="{good}"')
    return f"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="{RDF_NS}"><rdf:Description rdf:about=""
 xmlns:xmp="{XMP_NS}" xmlns:xmpDM="{XMP_DM_NS}" xmlns:dc="{DC_NS}"
 xmlns:custom="{CUSTOM_NS}" custom:keep="unchanged" {" ".join(attributes)}>
 <!--preserve-partial-flag-comment-->
 <dc:subject><rdf:Bag><rdf:li>{keyword}</rdf:li></rdf:Bag></dc:subject>
 </rdf:Description></rdf:RDF>
</x:xmpmeta>""".encode()


@pytest.mark.parametrize(
    ("good", "expected_good"),
    [
        pytest.param("False", False, id="good-false"),
        pytest.param("True", True, id="good-true"),
        pytest.param("false", False, id="good-lowercase-false"),
        pytest.param("true", True, id="good-lowercase-true"),
    ],
)
def test_good_only_is_independent_and_never_infers_a_flag(
    library_paths: tuple[Path, Path], good: str, expected_good: bool
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library, _editorial_payload(None, good))
    before = sidecar.read_bytes()

    state = XMPStore(LibraryBoundary(library)).read(frame)

    assert state.flag is Flag.UNFLAGGED
    assert state.good is expected_good
    assert state.flag_error is None
    assert state.good_error is None
    assert state.rating == 4
    assert state.label == "Green"
    assert state.keywords == ("existing-keyword",)
    assert sidecar.read_bytes() == before


@pytest.mark.parametrize(
    ("pick", "good", "expected_flag", "expected_good"),
    [
        pytest.param("1", "False", Flag.PICK, False, id="pick-with-good-false"),
        pytest.param("-1", "True", Flag.REJECT, True, id="reject-with-good-true"),
        pytest.param("0", "True", Flag.UNFLAGGED, True, id="zero-with-good-true"),
        pytest.param("0", "False", Flag.UNFLAGGED, False, id="zero-with-good-false"),
    ],
)
def test_pick_is_the_only_flag_authority_without_cross_field_contradictions(
    library_paths: tuple[Path, Path],
    pick: str,
    good: str,
    expected_flag: Flag,
    expected_good: bool,
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library, _editorial_payload(pick, good))
    before = sidecar.read_bytes()

    state = XMPStore(LibraryBoundary(library)).read(frame)

    assert state.flag is expected_flag
    assert state.good is expected_good
    assert state.flag_error is None
    assert state.good_error is None
    assert state.rating == 4
    assert state.label == "Green"
    assert state.keywords == ("existing-keyword",)
    assert sidecar.read_bytes() == before


def test_invalid_good_is_bounded_independently_from_valid_pick_and_other_fields(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library, _editorial_payload("1", "yes"))
    before = sidecar.read_bytes()

    state = XMPStore(LibraryBoundary(library)).read(frame)

    assert state.flag is Flag.PICK
    assert state.flag_error is None
    assert state.good is None
    assert state.good_error == "xmpDM:good is not an unambiguous XMP Boolean"
    assert state.rating == 4
    assert state.label == "Green"
    assert state.keywords == ("existing-keyword",)
    assert sidecar.read_bytes() == before


@pytest.mark.parametrize(
    ("pick", "good", "expected_flag", "expected_good", "expected_status"),
    [
        pytest.param(None, "False", Flag.UNFLAGGED, False, "canonical", id="good-false"),
        pytest.param(None, "True", Flag.UNFLAGGED, True, "canonical", id="good-true"),
        pytest.param("1", "true", Flag.PICK, True, "canonical", id="lowercase-good"),
        pytest.param("1", None, Flag.PICK, None, "canonical", id="pick-only"),
        pytest.param("-1", None, Flag.REJECT, None, "canonical", id="reject-only"),
        pytest.param("+01", None, Flag.PICK, None, "compatible", id="equivalent-integer-lexeme"),
    ],
)
def test_pick_and_good_are_read_independently(
    library_paths: tuple[Path, Path],
    pick: str | None,
    good: str | None,
    expected_flag: Flag,
    expected_good: bool | None,
    expected_status: str,
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library, _editorial_payload(pick, good))
    before = sidecar.read_bytes()

    state = XMPStore(LibraryBoundary(library)).read(frame)

    assert state.flag is expected_flag
    assert state.good is expected_good
    assert state.flag_status.value == expected_status
    assert state.flag_error is None
    assert state.good_error is None
    assert state.rating == 4
    assert state.label == "Green"
    assert state.keywords == ("existing-keyword",)
    assert sidecar.read_bytes() == before


@pytest.mark.parametrize(
    ("pick", "good", "expected_flag", "expected_good", "flag_error", "good_error"),
    [
        pytest.param(
            "2",
            "True",
            Flag.UNKNOWN,
            True,
            "xmpDM:pick is not an unambiguous Lightroom flag value",
            None,
            id="unsupported-pick",
        ),
        pytest.param(
            None,
            "yes",
            Flag.UNFLAGGED,
            None,
            None,
            "xmpDM:good is not an unambiguous XMP Boolean",
            id="unsupported-good",
        ),
    ],
)
def test_invalid_individual_flag_fields_are_bounded_without_hiding_other_fields(
    library_paths: tuple[Path, Path],
    pick: str | None,
    good: str | None,
    expected_flag: Flag,
    expected_good: bool | None,
    flag_error: str | None,
    good_error: str | None,
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library, _editorial_payload(pick, good))
    before = sidecar.read_bytes()

    state = XMPStore(LibraryBoundary(library)).read(frame)

    assert state.flag is expected_flag
    assert state.good is expected_good
    assert state.flag_error == flag_error
    assert state.good_error == good_error
    assert state.rating == 4
    assert state.label == "Green"
    assert state.keywords == ("existing-keyword",)
    assert sidecar.read_bytes() == before


def test_rating_and_label_mutations_preserve_independent_flag_lexemes(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library, _editorial_payload("1", "False"))
    store = XMPStore(LibraryBoundary(library))

    after_rating = store.mutate(frame, "rating", 2)
    after_label = store.mutate(frame, "label", "Yellow")
    updated = sidecar.read_bytes()

    assert after_rating.flag is Flag.PICK
    assert after_rating.good is False
    assert after_rating.rating == 2
    assert after_label.flag is Flag.PICK
    assert after_label.good is False
    assert after_label.rating == 2
    assert after_label.label == "Yellow"
    assert _values(updated, PICK) == ["1"]
    assert _values(updated, GOOD) == ["False"]
    assert b'xmpDM:pick="1"' in updated
    assert b'xmpDM:good="False"' in updated


def test_keyword_roundtrip_preserves_untouched_legacy_flag_lexemes(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    payload = _editorial_payload(None, "False")
    frame, raw, sidecar = _frame_with_sidecar(library, payload)
    raw_before = raw.read_bytes()
    store = XMPStore(LibraryBoundary(library))

    state = store.mutate(frame, "keyword_add", "old-cars")
    updated = sidecar.read_bytes()

    assert state.flag is Flag.UNFLAGGED
    assert state.good is False
    assert state.flag_status.value == "canonical"
    assert state.keywords == ("existing-keyword", "old-cars")
    assert _values(updated, PICK) == []
    assert _values(updated, GOOD) == ["False"]
    assert b'xmpDM:good="False"' in updated
    assert b"xmpDM:pick=" not in updated
    assert b'custom:keep="unchanged"' in updated
    assert b"preserve-partial-flag-comment" in updated
    assert raw.read_bytes() == raw_before


def test_keyword_roundtrip_preserves_lowercase_good_until_explicit_flag_action(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library, _editorial_payload("1", "true"))
    store = XMPStore(LibraryBoundary(library))

    after_keyword = store.mutate(frame, "keyword_add", "old-cars")
    keyword_bytes = sidecar.read_bytes()
    after_flag = store.mutate(frame, "flag", Flag.REJECT)
    flag_bytes = sidecar.read_bytes()

    assert after_keyword.flag is Flag.PICK
    assert after_keyword.good is True
    assert after_keyword.flag_status.value == "canonical"
    assert _values(keyword_bytes, PICK) == ["1"]
    assert _values(keyword_bytes, GOOD) == ["true"]
    assert b'xmpDM:good="true"' in keyword_bytes
    assert after_flag.flag is Flag.REJECT
    assert after_flag.good is False
    assert after_flag.flag_status.value == "canonical"
    assert _values(flag_bytes, PICK) == ["-1"]
    assert _values(flag_bytes, GOOD) == ["False"]


def test_explicit_flag_action_applies_the_documented_authoring_contract(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library, _editorial_payload("1", "False"))

    state = XMPStore(LibraryBoundary(library)).mutate(frame, "flag", Flag.PICK)

    assert state.flag is Flag.PICK
    assert state.good is True
    assert state.flag_status.value == "canonical"
    assert state.flag_error is None
    assert state.good_error is None
    assert _values(sidecar.read_bytes(), PICK) == ["1"]
    assert _values(sidecar.read_bytes(), GOOD) == ["True"]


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


def test_flat_keyword_add_writes_lightroom_compatible_arrays_and_preserves_unknowns(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    frame, raw, sidecar = _frame_with_sidecar(library)
    before_raw = raw.read_bytes()
    store = XMPStore(LibraryBoundary(library))

    state = store.mutate(frame, "keyword_add", "  carros   antigos  ")
    data = sidecar.read_bytes()
    description = stdlib_etree.parse(sidecar).find(f".//{{{RDF_NS}}}Description")

    assert state.keywords == ("carros antigos",)
    assert _array_values(data, SUBJECT) == ["carros antigos"]
    assert _array_values(data, HIERARCHICAL_SUBJECT) == ["carros antigos"]
    assert description is not None
    assert description.find(f".//{{{DC_NS}}}subject/{{{RDF_NS}}}Bag") is not None
    assert description.find(f".//{{{LR_NS}}}hierarchicalSubject/{{{RDF_NS}}}Bag") is not None
    assert b"keep-comment" in data
    assert b"ToneCurveName2012" in data
    assert raw.read_bytes() == before_raw


def test_hierarchical_keyword_add_preserves_exact_path_without_inventing_flat_leaf(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library, sidecar=None)
    store = XMPStore(LibraryBoundary(library))

    state = store.mutate(frame, "keyword_add", "projetos | carros antigos | praia")
    reloaded = XMPStore(LibraryBoundary(library)).read(frame)
    data = sidecar.read_bytes()

    assert state.keywords == ("projetos|carros antigos|praia",)
    assert reloaded.keywords == state.keywords
    assert _array_values(data, SUBJECT) == []
    assert _array_values(data, HIERARCHICAL_SUBJECT) == ["projetos|carros antigos|praia"]
    assert b"projetos|carros antigos|praia" in data


def test_removing_added_hierarchy_preserves_preexisting_flat_keyword_same_leaf(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    keyword_xmp = f"""<?xml version="1.0" encoding="UTF-8"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="{RDF_NS}">
  <rdf:Description rdf:about="" xmlns:dc="{DC_NS}" xmlns:lr="{LR_NS}"
   xmlns:xmp="{XMP_NS}" xmlns:xmpDM="{XMP_DM_NS}" xmlns:crs="{CRS_NS}"
   xmlns:custom="{CUSTOM_NS}" xmpDM:pick="0" crs:Exposure2012="+0.35"
   custom:keep="unchanged">
   <!--preserve-keyword-comment-->
   <crs:ToneCurveName2012>Medium Contrast</crs:ToneCurveName2012>
   <custom:payload custom:mode="opaque">preserve me</custom:payload>
   <dc:subject><rdf:Bag>
    <rdf:li>2025</rdf:li><rdf:li>ilha-grande</rdf:li><rdf:li>trip</rdf:li>
   </rdf:Bag></dc:subject>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>""".encode()
    frame, raw, sidecar = _frame_with_sidecar(library, keyword_xmp)
    raw_before = raw.read_bytes()
    store = XMPStore(LibraryBoundary(library))

    added = store.mutate(frame, "keyword_add", "contexto|2025")
    removed = store.mutate(frame, "keyword_remove", "contexto|2025")
    data = sidecar.read_bytes()
    root = etree.fromstring(data)
    payload = root.find(f".//{{{CUSTOM_NS}}}payload")

    assert added.keywords == ("2025", "ilha-grande", "trip", "contexto|2025")
    assert removed.keywords == ("2025", "ilha-grande", "trip")
    assert _array_values(data, SUBJECT) == ["2025", "ilha-grande", "trip"]
    assert _array_values(data, HIERARCHICAL_SUBJECT) == []
    assert root.find(f".//{{{CRS_NS}}}ToneCurveName2012").text == "Medium Contrast"
    assert payload is not None
    assert payload.attrib[f"{{{CUSTOM_NS}}}mode"] == "opaque"
    assert b"preserve-keyword-comment" in data
    assert raw.read_bytes() == raw_before


def test_flat_keyword_with_same_leaf_hierarchy_remains_observable_and_indexed(
    library_paths: tuple[Path, Path],
):
    library, cache = library_paths
    keyword_xmp = f"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="{RDF_NS}">
  <rdf:Description rdf:about="" xmlns:dc="{DC_NS}" xmlns:lr="{LR_NS}"
   xmlns:xmp="{XMP_NS}" xmlns:xmpDM="{XMP_DM_NS}" xmpDM:pick="0">
   <dc:subject><rdf:Bag><rdf:li>2025</rdf:li></rdf:Bag></dc:subject>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>""".encode()
    frame, raw, sidecar = _frame_with_sidecar(library, keyword_xmp)
    raw_before = raw.read_bytes()
    store = XMPStore(LibraryBoundary(library))

    before = store.read(frame)
    added = store.mutate(frame, "keyword_add", "contexto|2025")
    reloaded = XMPStore(LibraryBoundary(library)).read(frame)
    data = sidecar.read_bytes()
    index = CurationIndex(cache / "curation.sqlite3")
    index.rebuild([replace(frame, editorial=reloaded)])

    assert before.keywords == ("2025",)
    assert added.keywords == ("2025", "contexto|2025")
    assert reloaded.keywords == added.keywords
    assert _array_values(data, SUBJECT) == ["2025"]
    assert _array_values(data, HIERARCHICAL_SUBJECT) == ["contexto|2025"]
    assert index.query_count(FrameQuery(keyword="2025")) == 1
    assert index.query_count(FrameQuery(keyword="CONTEXTO|2025")) == 1
    assert index.query_frames(FrameQuery(keyword="2025"), 1, 24)[0].editorial.keywords == (
        "2025",
        "contexto|2025",
    )
    assert raw.read_bytes() == raw_before


def test_lightroom_hierarchy_pattern_observes_leaf_and_full_path(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    keyword_xmp = f"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="{RDF_NS}">
  <rdf:Description rdf:about="" xmlns:dc="{DC_NS}" xmlns:lr="{LR_NS}"
   xmlns:xmp="{XMP_NS}" xmlns:xmpDM="{XMP_DM_NS}" xmpDM:pick="0">
   <dc:subject><rdf:Bag><rdf:li>2025</rdf:li></rdf:Bag></dc:subject>
   <lr:hierarchicalSubject><rdf:Bag><rdf:li>contexto|2025</rdf:li></rdf:Bag></lr:hierarchicalSubject>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>""".encode()
    frame, _, sidecar = _frame_with_sidecar(library, keyword_xmp)
    before = sidecar.read_bytes()

    state = XMPStore(LibraryBoundary(library)).read(frame)

    assert state.keywords == ("2025", "contexto|2025")
    assert sidecar.read_bytes() == before


def test_multiple_hierarchies_with_same_leaf_remain_observable_in_order(
    library_paths: tuple[Path, Path],
):
    library, cache = library_paths
    keyword_xmp = f"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="{RDF_NS}">
  <rdf:Description rdf:about="" xmlns:dc="{DC_NS}" xmlns:lr="{LR_NS}"
   xmlns:xmp="{XMP_NS}" xmlns:xmpDM="{XMP_DM_NS}" xmpDM:pick="0">
   <dc:subject><rdf:Bag><rdf:li>praia</rdf:li></rdf:Bag></dc:subject>
   <lr:hierarchicalSubject><rdf:Bag>
    <rdf:li>lugares|praia</rdf:li><rdf:li>projetos|praia</rdf:li>
   </rdf:Bag></lr:hierarchicalSubject>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>""".encode()
    frame, _, _ = _frame_with_sidecar(library, keyword_xmp)
    state = XMPStore(LibraryBoundary(library)).read(frame)
    index = CurationIndex(cache / "curation.sqlite3")
    index.rebuild([replace(frame, editorial=state)])

    assert state.keywords == ("praia", "lugares|praia", "projetos|praia")
    assert index.query_count(FrameQuery(keyword="PRAIA")) == 1
    assert index.query_count(FrameQuery(keyword="lugares|PRAIA")) == 1
    assert index.query_count(FrameQuery(keyword="projetos|praia")) == 1
    assert index.keyword_options() == ["lugares|praia", "praia", "projetos|praia"]


def test_keyword_add_remove_reload_preserves_shared_leaf_namespace_facts(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    keyword_xmp = f"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="{RDF_NS}">
  <rdf:Description rdf:about="" xmlns:dc="{DC_NS}" xmlns:lr="{LR_NS}"
   xmlns:xmp="{XMP_NS}" xmlns:xmpDM="{XMP_DM_NS}" xmpDM:pick="0">
   <dc:subject><rdf:Bag><rdf:li>2025</rdf:li></rdf:Bag></dc:subject>
   <lr:hierarchicalSubject><rdf:Bag><rdf:li>contexto|2025</rdf:li></rdf:Bag></lr:hierarchicalSubject>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>""".encode()
    frame, _, sidecar = _frame_with_sidecar(library, keyword_xmp)
    store = XMPStore(LibraryBoundary(library))

    without_flat = store.mutate(frame, "keyword_remove", "2025")
    assert without_flat.keywords == ("contexto|2025",)
    assert _array_values(sidecar.read_bytes(), SUBJECT) == []
    assert _array_values(sidecar.read_bytes(), HIERARCHICAL_SUBJECT) == ["contexto|2025"]

    reloaded_store = XMPStore(LibraryBoundary(library))
    restored_flat = reloaded_store.mutate(frame, "keyword_add", "2025")
    assert restored_flat.keywords == ("2025", "contexto|2025")
    assert _array_values(sidecar.read_bytes(), SUBJECT) == ["2025"]
    assert _array_values(sidecar.read_bytes(), HIERARCHICAL_SUBJECT) == [
        "contexto|2025",
        "2025",
    ]

    without_hierarchy = XMPStore(LibraryBoundary(library)).mutate(
        frame,
        "keyword_remove",
        "contexto|2025",
    )
    assert without_hierarchy.keywords == ("2025",)
    assert _array_values(sidecar.read_bytes(), SUBJECT) == ["2025"]
    assert _array_values(sidecar.read_bytes(), HIERARCHICAL_SUBJECT) == ["2025"]


def test_hierarchical_keyword_add_preserves_existing_flat_keyword_order(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    keyword_xmp = f"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="{RDF_NS}">
  <rdf:Description rdf:about="" xmlns:dc="{DC_NS}" xmlns:lr="{LR_NS}"
   xmlns:xmp="{XMP_NS}" xmlns:xmpDM="{XMP_DM_NS}" xmpDM:pick="0">
   <dc:subject><rdf:Bag>
    <rdf:li>2025</rdf:li><rdf:li>ilha-grande</rdf:li><rdf:li>trip</rdf:li>
   </rdf:Bag></dc:subject>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>""".encode()
    frame, _, sidecar = _frame_with_sidecar(library, keyword_xmp)
    store = XMPStore(LibraryBoundary(library))

    state = store.mutate(frame, "keyword_add", "roundtrip|keyword-evidence")

    assert state.keywords == ("2025", "ilha-grande", "trip", "roundtrip|keyword-evidence")
    assert _array_values(sidecar.read_bytes(), SUBJECT) == [
        "2025",
        "ilha-grande",
        "trip",
    ]


def test_keyword_remove_deletes_exact_path_without_flattening_other_hierarchies(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    keyword_xmp = f"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="{RDF_NS}">
  <rdf:Description rdf:about="" xmlns:dc="{DC_NS}" xmlns:lr="{LR_NS}"
   xmlns:xmp="{XMP_NS}" xmlns:xmpDM="{XMP_DM_NS}" xmpDM:pick="0">
   <dc:subject><rdf:Bag><rdf:li>praia</rdf:li></rdf:Bag></dc:subject>
   <lr:hierarchicalSubject><rdf:Bag>
    <rdf:li>projetos|praia</rdf:li><rdf:li>lugares|praia</rdf:li>
   </rdf:Bag></lr:hierarchicalSubject>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>""".encode()
    frame, _, sidecar = _frame_with_sidecar(library, keyword_xmp)
    store = XMPStore(LibraryBoundary(library))

    state = store.mutate(frame, "keyword_remove", "projetos|praia")
    data = sidecar.read_bytes()

    assert state.keywords == ("praia", "lugares|praia")
    assert _array_values(data, SUBJECT) == ["praia"]
    assert _array_values(data, HIERARCHICAL_SUBJECT) == ["lugares|praia"]


def test_keyword_unicode_duplicate_rule_and_noop_preserve_bytes(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library, sidecar=None)
    store = XMPStore(LibraryBoundary(library))

    first = store.mutate(frame, "keyword_add", "São Paulo")
    before = sidecar.read_bytes()
    mtime_before = sidecar.stat().st_mtime_ns
    second = store.mutate(frame, "keyword_add", "são paulo")

    assert first.keywords == ("São Paulo",)
    assert second.keywords == first.keywords
    assert _array_values(sidecar.read_bytes(), SUBJECT) == ["São Paulo"]
    assert sidecar.read_bytes() == before
    assert sidecar.stat().st_mtime_ns == mtime_before


@pytest.mark.parametrize("keyword", ["", "   ", "old\ncar", "x" * 161, "old;cars", "old,cars"])
def test_keyword_input_limits_fail_before_publication(
    library_paths: tuple[Path, Path], keyword: str
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library)
    before = sidecar.read_bytes()
    store = XMPStore(LibraryBoundary(library))

    with pytest.raises(ValueError):
        store.mutate(frame, "keyword_add", keyword)

    assert sidecar.read_bytes() == before
    assert not list(sidecar.parent.glob(".*.tmp"))


@pytest.mark.parametrize(
    ("array_name", "qname", "value"),
    [
        pytest.param("dc:subject", SUBJECT, "old,cars", id="flat-comma"),
        pytest.param(
            "lr:hierarchicalSubject",
            HIERARCHICAL_SUBJECT,
            "contexto||2025",
            id="hierarchy-empty-level",
        ),
    ],
)
def test_invalid_existing_keyword_values_fail_as_unsupported_xmp_without_mutation(
    library_paths: tuple[Path, Path], array_name: str, qname: str, value: str
):
    library, _ = library_paths
    prefix = "dc" if qname == SUBJECT else "lr"
    namespace = DC_NS if qname == SUBJECT else LR_NS
    payload = f"""<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="{RDF_NS}">
<rdf:Description rdf:about="" xmlns:{prefix}="{namespace}" xmlns:xmpDM="{XMP_DM_NS}" xmpDM:pick="0">
<{prefix}:{qname.rsplit("}", 1)[1]}><rdf:Bag><rdf:li>{value}</rdf:li></rdf:Bag></{prefix}:{qname.rsplit("}", 1)[1]}>
</rdf:Description></rdf:RDF></x:xmpmeta>""".encode()
    frame, _, sidecar = _frame_with_sidecar(library, payload)
    before = sidecar.read_bytes()
    store = XMPStore(LibraryBoundary(library))

    with pytest.raises(UnsupportedXMPError, match=array_name) as read_error:
        store.read(frame)
    with pytest.raises(UnsupportedXMPError, match=array_name):
        store.mutate(frame, "keyword_add", "beach")

    assert isinstance(read_error.value.__cause__, ValueError)
    assert sidecar.read_bytes() == before
    assert not list(sidecar.parent.glob(".*.tmp"))


@pytest.mark.parametrize(
    "payload",
    [
        f"""<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="{RDF_NS}">
<rdf:Description rdf:about="" xmlns:dc="{DC_NS}" xmlns:xmpDM="{XMP_DM_NS}" xmpDM:pick="0">
<dc:subject><rdf:Seq><rdf:li>old-cars</rdf:li></rdf:Seq></dc:subject>
</rdf:Description></rdf:RDF></x:xmpmeta>""".encode(),
        f"""<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="{RDF_NS}">
<rdf:Description rdf:about="" xmlns:dc="{DC_NS}" xmlns:xmpDM="{XMP_DM_NS}" xmpDM:pick="0">
<dc:subject><rdf:Bag><rdf:li>old-cars</rdf:li><rdf:li>OLD-CARS</rdf:li></rdf:Bag></dc:subject>
</rdf:Description></rdf:RDF></x:xmpmeta>""".encode(),
    ],
)
def test_ambiguous_keyword_xmp_fails_closed(library_paths: tuple[Path, Path], payload: bytes):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library, payload)
    before = sidecar.read_bytes()

    with pytest.raises(UnsupportedXMPError):
        XMPStore(LibraryBoundary(library)).mutate(frame, "keyword_add", "beach")

    assert sidecar.read_bytes() == before


def test_keyword_count_limit_fails_closed(library_paths: tuple[Path, Path]):
    library, _ = library_paths
    items = "".join(f"<rdf:li>k{index}</rdf:li>" for index in range(257))
    payload = f"""<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="{RDF_NS}">
<rdf:Description rdf:about="" xmlns:dc="{DC_NS}" xmlns:xmpDM="{XMP_DM_NS}" xmpDM:pick="0">
<dc:subject><rdf:Bag>{items}</rdf:Bag></dc:subject>
</rdf:Description></rdf:RDF></x:xmpmeta>""".encode()
    frame, _, sidecar = _frame_with_sidecar(library, payload)
    before = sidecar.read_bytes()

    with pytest.raises(UnsupportedXMPError, match="count limit"):
        XMPStore(LibraryBoundary(library)).mutate(frame, "keyword_add", "extra")

    assert sidecar.read_bytes() == before


def test_keyword_atomic_failure_rolls_back_without_replacing_sidecar(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library)
    before = sidecar.read_bytes()
    store = XMPStore(LibraryBoundary(library))

    with (
        patch("phototool_curation.xmp._rename_exchange", side_effect=OSError("injected")),
        pytest.raises(OSError, match="injected"),
    ):
        store.mutate(frame, "keyword_add", "old-cars")

    assert sidecar.read_bytes() == before
    assert not list(sidecar.parent.glob(".*.tmp"))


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


def test_batch_mutation_compares_readback_with_serialized_published_bytes(
    library_paths: tuple[Path, Path],
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library)
    store = XMPStore(LibraryBoundary(library))
    before = sidecar.read_bytes()

    mutation = store.mutate_batch(frame, editorial_updates=(("rating", 4),))

    assert mutation.editorial_changed is True
    assert mutation.develop_changed is False
    assert mutation.changed is True
    assert mutation.editorial == store.read(frame)
    assert mutation.editorial is not None
    assert mutation.editorial.rating == 4
    assert sidecar.read_bytes() != before


def test_batch_mutation_detects_real_byte_change_before_readback(
    library_paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
):
    library, _ = library_paths
    frame, _, sidecar = _frame_with_sidecar(library)
    store = XMPStore(LibraryBoundary(library))
    real_atomic = store._atomic_replace

    def publish_then_change_unknown_metadata(*args, **kwargs):
        real_atomic(*args, **kwargs)
        installed = sidecar.read_bytes()
        sidecar.write_bytes(
            installed.replace(b'custom:keep="unchanged"', b'custom:keep="external"')
        )

    monkeypatch.setattr(store, "_atomic_replace", publish_then_change_unknown_metadata)

    with pytest.raises(XMPConflictError, match="changed before readback"):
        store.mutate_batch(frame, editorial_updates=(("rating", 4),))

    assert b'custom:keep="external"' in sidecar.read_bytes()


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
