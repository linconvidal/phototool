from __future__ import annotations

import ctypes
import errno
import hashlib
import io
import os
import re
import secrets
import stat
import threading
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath

from lxml import etree

from .domain import (
    JPEG_EXTENSIONS,
    MUTABLE_FLAGS,
    RAW_EXTENSIONS,
    EditorialState,
    Flag,
    FlagStatus,
    PhotoFrame,
)
from .library import LibraryBoundary, LibrarySecurityError, media_identity_version

XMP_META_NS = "adobe:ns:meta/"
RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
DC_NS = "http://purl.org/dc/elements/1.1/"
XMP_NS = "http://ns.adobe.com/xap/1.0/"
XMP_DM_NS = "http://ns.adobe.com/xmp/1.0/DynamicMedia/"
LIGHTROOM_NS = "http://ns.adobe.com/lightroom/1.0/"
CAMERA_RAW_NS = "http://ns.adobe.com/camera-raw-settings/1.0/"

PICK = f"{{{XMP_DM_NS}}}pick"
GOOD = f"{{{XMP_DM_NS}}}good"
RATING = f"{{{XMP_NS}}}Rating"
LABEL = f"{{{XMP_NS}}}Label"
SUBJECT = f"{{{DC_NS}}}subject"
HIERARCHICAL_SUBJECT = f"{{{LIGHTROOM_NS}}}hierarchicalSubject"
EXPOSURE_2012 = f"{{{CAMERA_RAW_NS}}}Exposure2012"
CAMERA_PROFILE = f"{{{CAMERA_RAW_NS}}}CameraProfile"
CAMERA_PROFILE_DIGEST = f"{{{CAMERA_RAW_NS}}}CameraProfileDigest"
WHITE_BALANCE = f"{{{CAMERA_RAW_NS}}}WhiteBalance"
HDR_EDIT_MODE = f"{{{CAMERA_RAW_NS}}}HDREditMode"
HDR_MAX_VALUE = f"{{{CAMERA_RAW_NS}}}HDRMaxValue"
SDR_BRIGHTNESS = f"{{{CAMERA_RAW_NS}}}SDRBrightness"
SDR_CONTRAST = f"{{{CAMERA_RAW_NS}}}SDRContrast"
SDR_CLARITY = f"{{{CAMERA_RAW_NS}}}SDRClarity"
SDR_HIGHLIGHTS = f"{{{CAMERA_RAW_NS}}}SDRHighlights"
SDR_SHADOWS = f"{{{CAMERA_RAW_NS}}}SDRShadows"
SDR_WHITES = f"{{{CAMERA_RAW_NS}}}SDRWhites"
SDR_BLEND = f"{{{CAMERA_RAW_NS}}}SDRBlend"
DESCRIPTION = f"{{{RDF_NS}}}Description"
RDF_BAG = f"{{{RDF_NS}}}Bag"
RDF_LI = f"{{{RDF_NS}}}li"

MAX_KEYWORD_CHARACTERS = 160
MAX_KEYWORDS_PER_ARRAY = 256

_PICK_ERROR = "xmpDM:pick is not an unambiguous Lightroom flag value"
_GOOD_ERROR = "xmpDM:good is not an unambiguous XMP Boolean"
_XMP_INTEGER = re.compile(r"^[+-]?[0-9]+$")
_CANONICAL_PICK_LEXEMES = frozenset({None, "-1", "0", "1"})

RENAME_NOREPLACE = 1
RENAME_EXCHANGE = 2
RENAMEAT2_CAPABILITY_ERRORS = frozenset({errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP})


def _renameat2(directory_fd: int, source: str, target: str, flags: int) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise OSError(errno.ENOSYS, "renameat2 is required for conflict-safe XMP writes")
    renameat2.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    renameat2.restype = ctypes.c_int
    result = renameat2(
        directory_fd,
        os.fsencode(source),
        directory_fd,
        os.fsencode(target),
        flags,
    )
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), target)


def _rename_noreplace(directory_fd: int, source: str, target: str) -> None:
    _renameat2(directory_fd, source, target, RENAME_NOREPLACE)


def _rename_exchange(directory_fd: int, source: str, target: str) -> None:
    _renameat2(directory_fd, source, target, RENAME_EXCHANGE)


def _renameat2_capability_error(error: OSError) -> bool:
    """Return whether renameat2 failed because the syscall/flag is unsupported."""

    return error.errno in RENAMEAT2_CAPABILITY_ERRORS


def _link_noreplace(directory_fd: int, source: str, target: str) -> None:
    """Add target as an atomic no-replace hard link to source."""

    os.link(
        source,
        target,
        src_dir_fd=directory_fd,
        dst_dir_fd=directory_fd,
        follow_symlinks=False,
    )


BASE_XMP = f"""<x:xmpmeta xmlns:x=\"{XMP_META_NS}\">
 <rdf:RDF xmlns:rdf=\"{RDF_NS}\">
  <rdf:Description rdf:about=\"\" xmlns:xmp=\"{XMP_NS}\" xmlns:xmpDM=\"{XMP_DM_NS}\"/>
 </rdf:RDF>
</x:xmpmeta>""".encode()


class XMPError(RuntimeError):
    """Base error for an XMP sidecar that cannot be safely processed."""


class MalformedXMPError(XMPError):
    """The existing sidecar is not well-formed, bounded XML."""


class UnsupportedXMPError(XMPError):
    """The sidecar uses conflicting or unsupported managed values."""


class XMPConflictError(XMPError):
    """The sidecar changed outside this process while an update was prepared."""


@dataclass(slots=True)
class _PropertyReference:
    kind: str
    owner: etree._Element


@dataclass(frozen=True, slots=True)
class _FlagReading:
    flag: Flag
    status: FlagStatus
    error: str | None = None


@dataclass(frozen=True, slots=True)
class _GoodReading:
    value: bool | None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class DevelopSettings:
    hdr_enabled: bool = False
    hdr_max_value: str | None = None
    sdr_brightness: int | None = None
    sdr_contrast: int | None = None
    sdr_clarity: int | None = None
    sdr_highlights: int | None = None
    sdr_shadows: int | None = None
    sdr_whites: int | None = None
    sdr_blend: int | None = None
    exposure: str | None = None
    camera_profile: str | None = None
    camera_profile_digest: str | None = None
    white_balance: str | None = None
    version: str = "missing"


@dataclass(frozen=True, slots=True)
class XMPBatchMutation:
    editorial: EditorialState | None
    develop: DevelopSettings | None
    editorial_changed: bool
    develop_changed: bool

    @property
    def changed(self) -> bool:
        return self.editorial_changed or self.develop_changed


_HDR_INTEGER_PROPERTIES = {
    "SDRBrightness": SDR_BRIGHTNESS,
    "SDRContrast": SDR_CONTRAST,
    "SDRClarity": SDR_CLARITY,
    "SDRHighlights": SDR_HIGHLIGHTS,
    "SDRShadows": SDR_SHADOWS,
    "SDRWhites": SDR_WHITES,
    "SDRBlend": SDR_BLEND,
}
_DEVELOP_PROPERTIES = {
    "Exposure2012": EXPOSURE_2012,
    "CameraProfile": CAMERA_PROFILE,
    "CameraProfileDigest": CAMERA_PROFILE_DIGEST,
    "WhiteBalance": WHITE_BALANCE,
    "HDREditMode": HDR_EDIT_MODE,
    "HDRMaxValue": HDR_MAX_VALUE,
    **_HDR_INTEGER_PROPERTIES,
}


def _uses_hundredth_precision(value: Decimal) -> bool:
    digits = value.as_tuple().digits
    exponent = value.as_tuple().exponent
    if not isinstance(exponent, int) or exponent >= -2:
        return isinstance(exponent, int)
    required_zeros = -2 - exponent
    return required_zeros <= len(digits) and all(digit == 0 for digit in digits[-required_zeros:])


def _keyword_key(value: str) -> str:
    return unicodedata.normalize("NFC", value).casefold()


def normalize_keyword(value: object) -> str:
    if type(value) is not str:
        raise ValueError("Keyword must be text")
    text = unicodedata.normalize("NFC", value.strip())
    if any(unicodedata.category(character).startswith("C") for character in text):
        raise ValueError("Keyword contains unsupported control characters")
    if "," in text or ";" in text:
        raise ValueError("Keyword cannot contain comma or semicolon")
    parts = [" ".join(part.split()) for part in text.split("|")]
    if any(not part for part in parts):
        raise ValueError("Keyword hierarchy contains an empty level")
    normalized = "|".join(parts)
    if not normalized:
        raise ValueError("Keyword cannot be empty")
    if len(normalized) > MAX_KEYWORD_CHARACTERS:
        raise ValueError("Keyword is too long")
    return normalized


def _normalize_existing_keyword(value: object, name: str) -> str:
    try:
        return normalize_keyword(value)
    except ValueError as exc:
        raise UnsupportedXMPError(f"{name} contains an unsupported keyword value") from exc


def keyword_casefold(value: str) -> str:
    return _keyword_key(normalize_keyword(value))


class _XMPDocument:
    def __init__(self, data: bytes):
        if not data or b"\x00" in data:
            raise MalformedXMPError("XMP sidecar is empty or contains NUL bytes")
        if b"<!doctype" in data.lower():
            raise MalformedXMPError("DOCTYPE declarations are not accepted in XMP sidecars")
        parser = etree.XMLParser(
            resolve_entities=False,
            no_network=True,
            recover=False,
            remove_blank_text=False,
            strip_cdata=False,
            huge_tree=False,
        )
        try:
            self.tree = etree.parse(io.BytesIO(data), parser)
        except (etree.XMLSyntaxError, ValueError) as exc:
            raise MalformedXMPError("XMP sidecar is malformed") from exc
        if self.tree.docinfo.doctype:
            raise MalformedXMPError("DOCTYPE declarations are not accepted in XMP sidecars")
        self.original = data
        self.encoding = self.tree.docinfo.encoding or "UTF-8"
        stripped = data.lstrip(b"\xef\xbb\xbf\x00\t\r\n ")
        self.has_xml_declaration = stripped.startswith(b"<?xml")
        if not self._descriptions():
            raise UnsupportedXMPError("XMP sidecar has no rdf:Description")

    def _descriptions(self) -> list[etree._Element]:
        return list(self.tree.iter(DESCRIPTION))

    def _references(self, qname: str) -> list[_PropertyReference]:
        references: list[_PropertyReference] = []
        for description in self._descriptions():
            if qname in description.attrib:
                references.append(_PropertyReference("attribute", description))
            for child in description:
                if child.tag == qname:
                    references.append(_PropertyReference("element", child))
        return references

    def _values(self, qname: str) -> list[str]:
        values: list[str] = []
        for reference in self._references(qname):
            if reference.kind == "attribute":
                values.append(reference.owner.attrib[qname])
            else:
                values.append(reference.owner.text or "")
        return values

    def _single_value(self, qname: str, name: str) -> str | None:
        values = self._values(qname)
        unique = set(values)
        if len(unique) > 1:
            raise UnsupportedXMPError(f"Conflicting {name} values exist in the sidecar")
        return values[0] if values else None

    def _array_bag(self, qname: str, name: str) -> etree._Element | None:
        references = self._references(qname)
        if not references:
            return None
        if len(references) > 1:
            raise UnsupportedXMPError(f"Multiple {name} arrays exist in the sidecar")
        reference = references[0]
        if reference.kind != "element":
            raise UnsupportedXMPError(f"{name} must be represented as an RDF array")
        element_children = [child for child in reference.owner if isinstance(child.tag, str)]
        if len(element_children) != 1 or element_children[0].tag != RDF_BAG:
            raise UnsupportedXMPError(f"{name} must use rdf:Bag")
        bag = element_children[0]
        for child in bag:
            if not isinstance(child.tag, str):
                continue
            if child.tag != RDF_LI or len(child) or child.attrib:
                raise UnsupportedXMPError(f"{name} contains unsupported RDF array items")
        return bag

    def _array_values(self, qname: str, name: str) -> tuple[str, ...]:
        bag = self._array_bag(qname, name)
        if bag is None:
            return ()
        values = tuple(
            child.text or "" for child in bag if isinstance(child.tag, str) and child.tag == RDF_LI
        )
        if len(values) > MAX_KEYWORDS_PER_ARRAY:
            raise UnsupportedXMPError(f"{name} exceeds the keyword count limit")
        seen: set[str] = set()
        for value in values:
            normalized = _normalize_existing_keyword(value, name)
            key = _keyword_key(normalized)
            if key in seen:
                raise UnsupportedXMPError(f"{name} contains duplicate keywords")
            seen.add(key)
        return values

    def _ensure_array_bag(self, qname: str, prefix: str, namespace: str) -> etree._Element:
        bag = self._array_bag(qname, prefix)
        if bag is not None:
            return bag
        description = self._ensure_namespace(prefix, namespace)
        property_element = etree.SubElement(description, qname)
        return etree.SubElement(property_element, RDF_BAG)

    def _append_array_value(
        self,
        qname: str,
        value: str,
        prefix: str,
        namespace: str,
        name: str,
    ) -> bool:
        values = self._array_values(qname, name)
        key = _keyword_key(value)
        if any(_keyword_key(existing) == key for existing in values):
            return False
        if len(values) >= MAX_KEYWORDS_PER_ARRAY:
            raise ValueError("Too many keywords")
        bag = self._ensure_array_bag(qname, prefix, namespace)
        item = etree.SubElement(bag, RDF_LI)
        item.text = value
        return True

    def _remove_array_value(self, qname: str, value: str, name: str) -> bool:
        bag = self._array_bag(qname, name)
        if bag is None:
            return False
        key = _keyword_key(value)
        changed = False
        for item in list(bag):
            if not isinstance(item.tag, str) or item.tag != RDF_LI:
                continue
            if _keyword_key(item.text or "") == key:
                bag.remove(item)
                changed = True
        return changed

    def _keyword_values(self) -> tuple[str, ...]:
        """Return every observable keyword fact without inferring hierarchy provenance.

        XMP stores flat keywords in ``dc:subject`` and hierarchical paths in
        ``lr:hierarchicalSubject``.  The RDF bytes do not say whether a flat leaf was
        authored independently or mirrored for a Lightroom hierarchy, so reading must
        not pair values by leaf name or hide one namespace behind the other.  The
        observable state is therefore the exact ``dc:subject`` values in document order,
        followed by the exact ``lr:hierarchicalSubject`` values in document order.
        Only exact duplicate values are collapsed case-insensitively for the UI/index.
        """

        values = [
            *self._array_values(SUBJECT, "dc:subject"),
            *self._array_values(HIERARCHICAL_SUBJECT, "lr:hierarchicalSubject"),
        ]
        seen: set[str] = set()
        unique: list[str] = []
        for value in values:
            key = _keyword_key(value)
            if key in seen:
                continue
            seen.add(key)
            unique.append(value)
        return tuple(unique)

    @staticmethod
    def _pick_value(value: str | None) -> int | None:
        if value is None:
            return None
        if len(value) > 64 or _XMP_INTEGER.fullmatch(value) is None:
            raise ValueError("xmpDM:pick is not an XMP integer")
        parsed = int(value)
        if parsed not in {-1, 0, 1}:
            raise ValueError("xmpDM:pick is outside the Lightroom flag domain")
        return parsed

    @staticmethod
    def _good_value(value: str | None) -> bool | None:
        if value is None:
            return None
        normalized = value.casefold()
        if normalized == "true":
            return True
        if normalized == "false":
            return False
        raise ValueError("xmpDM:good is not a recognized XMP Boolean")

    def _flag_reading(self) -> _FlagReading:
        try:
            pick_text = self._single_value(PICK, "xmpDM:pick")
            pick = self._pick_value(pick_text)
        except (UnsupportedXMPError, ValueError):
            return _FlagReading(Flag.UNKNOWN, FlagStatus.UNAVAILABLE, _PICK_ERROR)

        flag = {
            1: Flag.PICK,
            -1: Flag.REJECT,
            0: Flag.UNFLAGGED,
            None: Flag.UNFLAGGED,
        }[pick]
        status = (
            FlagStatus.CANONICAL if pick_text in _CANONICAL_PICK_LEXEMES else FlagStatus.COMPATIBLE
        )
        return _FlagReading(flag, status)

    def _good_reading(self) -> _GoodReading:
        try:
            good_text = self._single_value(GOOD, "xmpDM:good")
            return _GoodReading(self._good_value(good_text))
        except (UnsupportedXMPError, ValueError):
            return _GoodReading(None, _GOOD_ERROR)

    def state(self) -> EditorialState:
        flag = self._flag_reading()
        good = self._good_reading()

        rating_text = self._single_value(RATING, "xmp:Rating")
        try:
            rating = 0 if rating_text is None else int(rating_text)
        except ValueError as exc:
            raise UnsupportedXMPError("xmp:Rating must be an integer") from exc
        if rating not in range(6):
            raise UnsupportedXMPError("xmp:Rating must be between 0 and 5")

        label = self._single_value(LABEL, "xmp:Label")
        if label not in {None, "Red", "Yellow", "Green"}:
            raise UnsupportedXMPError("xmp:Label is outside the supported color set")
        return EditorialState(
            flag=flag.flag,
            flag_status=flag.status,
            flag_error=flag.error,
            good=good.value,
            good_error=good.error,
            rating=rating,
            label=label,
            version=hashlib.sha256(self.original).hexdigest()[:16],
            keywords=self._keyword_values(),
        )

    @staticmethod
    def _bounded_decimal(value: str, name: str, minimum: str, maximum: str) -> Decimal:
        try:
            parsed = Decimal(value)
        except InvalidOperation as exc:
            raise UnsupportedXMPError(f"{name} must be numeric") from exc
        if not parsed.is_finite():
            raise UnsupportedXMPError(f"{name} must be finite")
        if not Decimal(minimum) <= parsed <= Decimal(maximum):
            raise UnsupportedXMPError(f"{name} is outside the supported range")
        return parsed

    def develop_state(self) -> DevelopSettings:
        mode = self._single_value(HDR_EDIT_MODE, "crs:HDREditMode")
        if mode not in {None, "0", "1"}:
            raise UnsupportedXMPError("crs:HDREditMode must be 0 or 1")
        maximum = self._single_value(HDR_MAX_VALUE, "crs:HDRMaxValue")
        if maximum is not None:
            if maximum != maximum.strip():
                raise UnsupportedXMPError("crs:HDRMaxValue must not contain surrounding whitespace")
            parsed_maximum = self._bounded_decimal(maximum, "crs:HDRMaxValue", "1", "4")
            if not _uses_hundredth_precision(parsed_maximum):
                raise UnsupportedXMPError("crs:HDRMaxValue must use at most 0.01 precision")
            maximum = f"{parsed_maximum:.2f}"
        integers: dict[str, int | None] = {}
        for name, qname in _HDR_INTEGER_PROPERTIES.items():
            text = self._single_value(qname, f"crs:{name}")
            if text is None:
                integers[name] = None
                continue
            try:
                value = int(text)
            except ValueError as exc:
                raise UnsupportedXMPError(f"crs:{name} must be an integer") from exc
            if value not in range(-100, 101):
                raise UnsupportedXMPError(f"crs:{name} is outside the supported range")
            integers[name] = value
        hdr_values_present = maximum is not None or any(
            value is not None for value in integers.values()
        )
        hdr_values_complete = maximum is not None and all(
            value is not None for value in integers.values()
        )
        if mode == "1" and not hdr_values_complete:
            raise UnsupportedXMPError("Enabled HDR requires a complete HDR and SDR field block")
        if mode == "0" and hdr_values_present:
            raise UnsupportedXMPError("Disabled HDR must not retain HDR or SDR fields")
        if mode is None and hdr_values_present:
            raise UnsupportedXMPError("HDR or SDR fields require crs:HDREditMode")
        exposure = self._single_value(EXPOSURE_2012, "crs:Exposure2012")
        if exposure is not None:
            self._bounded_decimal(exposure, "crs:Exposure2012", "-5", "5")
        return DevelopSettings(
            hdr_enabled=mode == "1",
            hdr_max_value=maximum,
            sdr_brightness=integers["SDRBrightness"],
            sdr_contrast=integers["SDRContrast"],
            sdr_clarity=integers["SDRClarity"],
            sdr_highlights=integers["SDRHighlights"],
            sdr_shadows=integers["SDRShadows"],
            sdr_whites=integers["SDRWhites"],
            sdr_blend=integers["SDRBlend"],
            exposure=exposure,
            camera_profile=self._single_value(CAMERA_PROFILE, "crs:CameraProfile"),
            camera_profile_digest=self._single_value(
                CAMERA_PROFILE_DIGEST, "crs:CameraProfileDigest"
            ),
            white_balance=self._single_value(WHITE_BALANCE, "crs:WhiteBalance"),
            version=hashlib.sha256(self.original).hexdigest()[:16],
        )

    def apply_develop_updates(self, updates: dict[str, object | None]) -> bool:
        if not updates or not set(updates) <= set(_DEVELOP_PROPERTIES):
            raise ValueError("Develop update contains unsupported fields")
        normalized: dict[str, str | None] = {}
        for name, value in updates.items():
            if value is None:
                normalized[name] = None
                continue
            if name == "HDREditMode":
                text = str(value)
                if text not in {"0", "1"}:
                    raise ValueError("HDR mode must be 0 or 1")
                normalized[name] = text
                continue
            if name == "HDRMaxValue":
                text = str(value)
                if text != text.strip():
                    raise ValueError("HDR maximum must not contain surrounding whitespace")
                try:
                    parsed = Decimal(text)
                except InvalidOperation as exc:
                    raise ValueError("HDR maximum must be numeric") from exc
                if not parsed.is_finite():
                    raise ValueError("HDR maximum must be finite")
                if not Decimal(1) <= parsed <= Decimal(4):
                    raise ValueError("HDR maximum must be between 1 and 4")
                if not _uses_hundredth_precision(parsed):
                    raise ValueError("HDR maximum must use at most 0.01 precision")
                normalized[name] = f"{parsed:+.2f}"
                continue
            if name in _HDR_INTEGER_PROPERTIES:
                try:
                    parsed_integer = int(str(value))
                except ValueError as exc:
                    raise ValueError(f"{name} must be an integer") from exc
                if parsed_integer not in range(-100, 101):
                    raise ValueError(f"{name} must be between -100 and 100")
                normalized[name] = "0" if parsed_integer == 0 else f"{parsed_integer:+d}"
                continue
            text = str(value)
            if not text or len(text) > 256 or any(ord(character) < 32 for character in text):
                raise ValueError(f"{name} contains unsupported text")
            if name == "Exposure2012":
                try:
                    parsed_exposure = Decimal(text)
                except InvalidOperation as exc:
                    raise ValueError("Exposure2012 must be numeric") from exc
                if not parsed_exposure.is_finite():
                    raise ValueError("Exposure2012 must be finite")
                if not Decimal(-5) <= parsed_exposure <= Decimal(5):
                    raise ValueError("Exposure2012 must be between -5 and 5")
                text = "0.00" if parsed_exposure == 0 else f"{parsed_exposure:+.2f}"
            normalized[name] = text
        changed = False
        for name, value in normalized.items():
            changed = (
                self.set_property(
                    _DEVELOP_PROPERTIES[name],
                    value,
                    "crs",
                    CAMERA_RAW_NS,
                )
                or changed
            )
        return changed

    def has_property(self, qname: str) -> bool:
        return bool(self._references(qname))

    def _ensure_namespace(self, prefix: str, namespace: str) -> etree._Element:
        description = self._descriptions()[0]
        if namespace in description.nsmap.values():
            return description
        if prefix in description.nsmap and description.nsmap[prefix] != namespace:
            raise UnsupportedXMPError(f"Namespace prefix {prefix} is already bound differently")
        parent = description.getparent()
        if parent is None:
            raise UnsupportedXMPError("rdf:Description has no parent")
        namespace_map = dict(description.nsmap)
        namespace_map[prefix] = namespace
        replacement = etree.Element(description.tag, nsmap=namespace_map)
        replacement.attrib.update(description.attrib)
        replacement.text = description.text
        replacement.tail = description.tail
        for child in list(description):
            replacement.append(child)
        parent.replace(description, replacement)
        return replacement

    def set_property(self, qname: str, value: str | None, prefix: str, namespace: str) -> bool:
        references = self._references(qname)
        if value is None:
            if not references:
                return False
            for reference in references:
                if reference.kind == "attribute":
                    del reference.owner.attrib[qname]
                else:
                    parent = reference.owner.getparent()
                    if parent is not None:
                        parent.remove(reference.owner)
            return True

        if references:
            changed = False
            for reference in references:
                if reference.kind == "attribute":
                    if reference.owner.attrib[qname] != value:
                        reference.owner.attrib[qname] = value
                        changed = True
                elif (reference.owner.text or "") != value:
                    reference.owner.text = value
                    changed = True
            return changed

        description = self._ensure_namespace(prefix, namespace)
        description.attrib[qname] = value
        return True

    def serialize(self) -> bytes:
        try:
            return etree.tostring(
                self.tree,
                encoding=self.encoding,
                xml_declaration=self.has_xml_declaration,
                pretty_print=False,
            )
        except (LookupError, ValueError) as exc:
            raise UnsupportedXMPError(
                "Could not serialize the XMP with its original encoding"
            ) from exc


class XMPStore:
    def __init__(self, boundary: LibraryBoundary, max_sidecar_bytes: int = 16 * 1024 * 1024):
        self.boundary = boundary
        self.max_sidecar_bytes = max_sidecar_bytes
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def _lock_for(self, relative: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(relative, threading.Lock())

    def _validate_frame(self, frame: PhotoFrame) -> None:
        source = frame.raw_rel or frame.jpeg_rel
        if source is None:
            raise LibrarySecurityError("Frame has no authoritative media source")
        expected = str(PurePosixPath(source).with_suffix(".xmp"))
        if expected.casefold() != frame.authority_rel.casefold():
            raise LibrarySecurityError("Frame sidecar does not follow the media basename")

    @staticmethod
    def _validate_pinned_media(frame: PhotoFrame, directory_fd: int) -> None:
        source = PurePosixPath(frame.raw_rel or frame.jpeg_rel or "")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            descriptor = os.open(source.name, flags, dir_fd=directory_fd)
        except OSError as exc:
            raise LibrarySecurityError("Authoritative media is missing or unsafe") from exc
        try:
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or (metadata.st_dev, metadata.st_ino) != (frame.source_device, frame.source_inode)
                or media_identity_version(metadata) != frame.source_version
            ):
                raise LibrarySecurityError("Authoritative media changed after indexing")
        finally:
            os.close(descriptor)

    @staticmethod
    def _validate_topology(frame: PhotoFrame, directory_fd: int, sidecar_filename: str) -> None:
        source = PurePosixPath(frame.raw_rel or frame.jpeg_rel or "")
        entries = os.listdir(directory_fd)
        stem = source.stem.casefold()
        raws = sorted(
            name
            for name in entries
            if Path(name).suffix.casefold() in RAW_EXTENSIONS and Path(name).stem.casefold() == stem
        )
        jpegs = sorted(
            name
            for name in entries
            if Path(name).suffix.casefold() in JPEG_EXTENSIONS
            and Path(name).stem.casefold() == stem
        )
        if frame.raw_rel is not None:
            if raws != [source.name]:
                raise LibrarySecurityError("Exact-stem RAW topology changed after indexing")
            expected_jpegs = [PurePosixPath(frame.jpeg_rel).name] if frame.jpeg_rel else []
            if jpegs != expected_jpegs:
                raise LibrarySecurityError("Exact-stem JPEG topology changed after indexing")
        elif raws or jpegs != [source.name]:
            raise LibrarySecurityError("Standalone JPEG topology changed after indexing")

        canonical: list[str] = []
        legacy: list[str] = []
        media_extensions = RAW_EXTENSIONS | JPEG_EXTENSIONS
        for name in entries:
            path = Path(name)
            if path.suffix.casefold() != ".xmp":
                continue
            inner = Path(path.stem)
            if inner.suffix.casefold() in media_extensions and inner.stem.casefold() == stem:
                legacy.append(name)
            elif path.stem.casefold() == stem:
                canonical.append(name)
        recovery_prefixes = (
            f".{sidecar_filename}.previous.".casefold(),
            f".{sidecar_filename}.conflict.".casefold(),
        )
        recovery_artifacts = sorted(
            name
            for name in entries
            if name.casefold().endswith(".xmp") and name.casefold().startswith(recovery_prefixes)
        )
        if not canonical and recovery_artifacts:
            raise XMPConflictError(
                "Canonical XMP is absent while recovery artifacts exist; manual review is required"
            )
        if legacy or len(canonical) > 1:
            raise LibrarySecurityError("Sidecar authority became ambiguous after indexing")
        if canonical and canonical[0] != sidecar_filename:
            raise LibrarySecurityError("Canonical sidecar name changed after indexing")

    def _read_current(self, directory_fd: int, filename: str) -> tuple[bytes | None, int | None]:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(filename, flags, dir_fd=directory_fd)
        except FileNotFoundError:
            return None, None
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise LibrarySecurityError("XMP sidecar is a symlink or unsafe path") from exc
            raise
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode):
                raise LibrarySecurityError("XMP sidecar is not a regular file")
            if metadata.st_size > self.max_sidecar_bytes:
                raise MalformedXMPError("XMP sidecar exceeds the safety size limit")
            chunks: list[bytes] = []
            remaining = self.max_sidecar_bytes + 1
            while remaining:
                chunk = os.read(descriptor, min(1024 * 1024, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            data = b"".join(chunks)
            if len(data) > self.max_sidecar_bytes:
                raise MalformedXMPError("XMP sidecar exceeds the safety size limit")
            return data, stat.S_IMODE(metadata.st_mode)
        finally:
            os.close(descriptor)

    @staticmethod
    def _apply(document: _XMPDocument, field: str, value: object) -> bool:
        if field == "flag":
            flag = Flag(value)
            if flag not in MUTABLE_FLAGS:
                raise ValueError("Unsupported flag state")
            if flag is Flag.PICK:
                pick, good = "1", "True"
            elif flag is Flag.REJECT:
                pick, good = "-1", "False"
            else:
                pick, good = "0", None
            changed = document.set_property(PICK, pick, "xmpDM", XMP_DM_NS)
            return document.set_property(GOOD, good, "xmpDM", XMP_DM_NS) or changed
        if field == "rating":
            rating = int(value)
            if rating not in range(6):
                raise ValueError("Rating must be between 0 and 5")
            if rating == 0 and not document.has_property(RATING):
                return False
            return document.set_property(RATING, str(rating), "xmp", XMP_NS)
        if field == "label":
            label = None if value in {None, "none", ""} else str(value)
            if label not in {None, "Red", "Yellow", "Green"}:
                raise ValueError("Unsupported color label")
            return document.set_property(LABEL, label, "xmp", XMP_NS)
        if field == "keyword_add":
            keyword = normalize_keyword(value)
            if "|" in keyword:
                return document._append_array_value(
                    HIERARCHICAL_SUBJECT,
                    keyword,
                    "lr",
                    LIGHTROOM_NS,
                    "lr:hierarchicalSubject",
                )
            changed = document._append_array_value(SUBJECT, keyword, "dc", DC_NS, "dc:subject")
            changed = (
                document._append_array_value(
                    HIERARCHICAL_SUBJECT,
                    keyword,
                    "lr",
                    LIGHTROOM_NS,
                    "lr:hierarchicalSubject",
                )
                or changed
            )
            return changed
        if field == "keyword_remove":
            keyword = normalize_keyword(value)
            changed = document._remove_array_value(
                HIERARCHICAL_SUBJECT,
                keyword,
                "lr:hierarchicalSubject",
            )
            if "|" not in keyword:
                changed = document._remove_array_value(SUBJECT, keyword, "dc:subject") or changed
            return changed
        if field == "keyword_clear":
            changed = document.set_property(SUBJECT, None, "dc", DC_NS)
            return (
                document.set_property(
                    HIERARCHICAL_SUBJECT,
                    None,
                    "lr",
                    LIGHTROOM_NS,
                )
                or changed
            )
        raise ValueError("Unsupported editorial field")

    def read(self, frame: PhotoFrame) -> EditorialState:
        self._validate_frame(frame)
        with self.boundary.open_sidecar_parent(frame.authority_rel) as (directory_fd, filename):
            self._validate_pinned_media(frame, directory_fd)
            # The committed snapshot already records the discovered topology. A read opens only
            # that canonical authority; enumerating its whole directory for every gallery card
            # turns the first request into repeated library scans. Mutations still revalidate the
            # complete current topology immediately before publishing any XMP bytes.
            data, _ = self._read_current(directory_fd, filename)
        if data is None:
            return EditorialState()
        return _XMPDocument(data).state()

    def read_develop(self, frame: PhotoFrame) -> DevelopSettings:
        self._validate_frame(frame)
        with self.boundary.open_sidecar_parent(frame.authority_rel) as (directory_fd, filename):
            self._validate_pinned_media(frame, directory_fd)
            data, _ = self._read_current(directory_fd, filename)
        if data is None:
            return DevelopSettings()
        return _XMPDocument(data).develop_state()

    def mutate_develop(
        self,
        frame: PhotoFrame,
        updates: dict[str, object | None],
    ) -> DevelopSettings:
        if not frame.writable:
            raise LibrarySecurityError(frame.issue or "Ambiguous frame may not be mutated")
        with self._lock_for(frame.authority_rel):
            self._validate_frame(frame)
            with self.boundary.open_sidecar_parent(frame.authority_rel) as (
                directory_fd,
                filename,
            ):
                self._validate_pinned_media(frame, directory_fd)
                self._validate_topology(frame, directory_fd, filename)
                original, original_mode = self._read_current(directory_fd, filename)
                document = _XMPDocument(original if original is not None else BASE_XMP)
                before = document.develop_state()
                if not document.apply_develop_updates(updates):
                    return before
                updated = document.serialize()
                if len(updated) > self.max_sidecar_bytes:
                    raise MalformedXMPError("XMP sidecar exceeds the safety size limit")
                installed_state = _XMPDocument(updated).develop_state()
                self._atomic_replace(
                    directory_fd,
                    filename,
                    updated,
                    expected=original,
                    existing_mode=original_mode,
                )
                installed, _ = self._read_current(directory_fd, filename)
                if installed is None:
                    raise XMPConflictError("Installed XMP disappeared before readback")
                readback = _XMPDocument(installed).develop_state()
                if readback != installed_state:
                    raise XMPConflictError("Installed XMP develop settings changed before readback")
                return readback

    def mutate_batch(
        self,
        frame: PhotoFrame,
        *,
        editorial_updates: tuple[tuple[str, object], ...] = (),
        develop_updates: dict[str, object | None] | None = None,
    ) -> XMPBatchMutation:
        develop_updates = develop_updates or {}
        if not editorial_updates and not develop_updates:
            raise ValueError("Batch XMP mutation requires at least one update")
        if not frame.writable:
            raise LibrarySecurityError(frame.issue or "Ambiguous frame may not be mutated")
        with self._lock_for(frame.authority_rel):
            self._validate_frame(frame)
            with self.boundary.open_sidecar_parent(frame.authority_rel) as (
                directory_fd,
                filename,
            ):
                self._validate_pinned_media(frame, directory_fd)
                self._validate_topology(frame, directory_fd, filename)
                original, original_mode = self._read_current(directory_fd, filename)
                document = _XMPDocument(original if original is not None else BASE_XMP)
                editorial_before = document.state() if editorial_updates else None
                develop_before = document.develop_state() if develop_updates else None
                editorial_changed = False
                for field, value in editorial_updates:
                    editorial_changed = self._apply(document, field, value) or editorial_changed
                develop_changed = (
                    document.apply_develop_updates(develop_updates) if develop_updates else False
                )
                if not editorial_changed and not develop_changed:
                    return XMPBatchMutation(
                        editorial_before,
                        develop_before,
                        editorial_changed=False,
                        develop_changed=False,
                    )

                updated = document.serialize()
                if len(updated) > self.max_sidecar_bytes:
                    raise MalformedXMPError("XMP sidecar exceeds the safety size limit")
                published = _XMPDocument(updated)
                expected_editorial = published.state() if editorial_updates else None
                expected_develop = published.develop_state() if develop_updates else None
                self._atomic_replace(
                    directory_fd,
                    filename,
                    updated,
                    expected=original,
                    existing_mode=original_mode,
                )
                installed, _ = self._read_current(directory_fd, filename)
                if installed is None:
                    raise XMPConflictError("Installed XMP disappeared before batch readback")
                readback = _XMPDocument(installed)
                editorial = readback.state() if editorial_updates else None
                develop = readback.develop_state() if develop_updates else None
                if editorial != expected_editorial or develop != expected_develop:
                    raise XMPConflictError("Installed XMP batch state changed before readback")
                return XMPBatchMutation(
                    editorial,
                    develop,
                    editorial_changed=editorial_changed,
                    develop_changed=develop_changed,
                )

    def mutate(self, frame: PhotoFrame, field: str, value: object) -> EditorialState:
        if not frame.writable:
            raise LibrarySecurityError(frame.issue or "Ambiguous frame may not be mutated")
        with self._lock_for(frame.authority_rel):
            self._validate_frame(frame)
            return self._mutate_locked(frame, field, value)

    def _mutate_locked(self, frame: PhotoFrame, field: str, value: object) -> EditorialState:
        with self.boundary.open_sidecar_parent(frame.authority_rel) as (directory_fd, filename):
            self._validate_pinned_media(frame, directory_fd)
            self._validate_topology(frame, directory_fd, filename)
            original, original_mode = self._read_current(directory_fd, filename)
            document = _XMPDocument(original if original is not None else BASE_XMP)
            state_before = document.state()
            changed = self._apply(document, field, value)
            if not changed:
                return state_before if original is not None else EditorialState()
            updated = document.serialize()
            if len(updated) > self.max_sidecar_bytes:
                raise MalformedXMPError("XMP sidecar exceeds the safety size limit")
            _XMPDocument(updated).state()
            self._atomic_replace(
                directory_fd,
                filename,
                updated,
                expected=original,
                existing_mode=original_mode,
            )
            installed, _ = self._read_current(directory_fd, filename)
            if installed is None:
                raise XMPConflictError("Installed XMP disappeared before readback")
            return _XMPDocument(installed).state()

    @staticmethod
    def _fsync_named_regular(directory_fd: int, filename: str) -> None:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        descriptor = os.open(filename, flags, dir_fd=directory_fd)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise LibrarySecurityError("Preserved XMP is not a regular file")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    @staticmethod
    def _install_noreplace(directory_fd: int, source: str, target: str) -> None:
        """Install source without replacing target, with a capability-only fallback."""

        try:
            _rename_noreplace(directory_fd, source, target)
            return
        except OSError as exc:
            if not _renameat2_capability_error(exc):
                raise

        # link(2) provides the same no-replace decision atomically. The prepared
        # inode is already fsynced. Sync the published name before removing the
        # source name, then sync the final one-name directory state.
        _link_noreplace(directory_fd, source, target)
        os.fsync(directory_fd)
        os.unlink(source, dir_fd=directory_fd)
        os.fsync(directory_fd)

    @staticmethod
    def _reserve_previous_name(directory_fd: int, filename: str) -> str:
        previous = f".{filename}.previous.{secrets.token_hex(16)}.xmp"
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        descriptor = os.open(previous, flags, 0o600, dir_fd=directory_fd)
        os.close(descriptor)
        return previous

    @staticmethod
    def _restore_preserved_alias(
        directory_fd: int, preserved: str, filename: str, error: BaseException
    ) -> None:
        """Restore a no-replace alias when fallback installation did not finish."""

        try:
            _link_noreplace(directory_fd, preserved, filename)
        except FileExistsError:
            # A concurrent writer owns the canonical name; both versions remain.
            return
        except OSError as restore_error:
            error.add_note(
                f"Canonical XMP could not be restored safely; bytes remain as {preserved}: "
                f"{restore_error}"
            )

    def _replace_without_exchange(
        self,
        directory_fd: int,
        filename: str,
        temporary: str,
        expected: bytes,
        expected_mode: int,
    ) -> str:
        """Safely replace an existing sidecar when RENAME_EXCHANGE is unavailable.

        There is a short interval in which the canonical name is absent. Moving
        the old inode to a durable unique name first is deliberately preferred to
        os.replace(temporary, filename): the latter could silently unlink a file
        that a concurrent writer installed after our final comparison.
        """

        current, current_mode = self._read_current(directory_fd, filename)
        if current != expected or current_mode != expected_mode:
            raise XMPConflictError("XMP changed before fallback replacement")

        previous = self._reserve_previous_name(directory_fd, filename)
        preserved = previous
        try:
            # The random destination is internal and unique. A plain rename is
            # the only supported fuseblk primitive that atomically moves whatever
            # currently owns filename without discarding its inode.
            os.replace(
                filename,
                previous,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
            )
        except BaseException as exc:
            try:
                os.unlink(previous, dir_fd=directory_fd)
            except OSError as cleanup_error:
                exc.add_note(f"Could not remove reserved XMP artifact {previous}: {cleanup_error}")
            if isinstance(exc, FileNotFoundError):
                raise XMPConflictError("XMP disappeared before fallback replacement") from exc
            raise

        try:
            self._fsync_named_regular(directory_fd, previous)
            os.fsync(directory_fd)
            displaced, displaced_mode = self._read_current(directory_fd, previous)
            if displaced != expected or displaced_mode != expected_mode:
                conflict = f".{filename}.conflict.{secrets.token_hex(16)}.xmp"
                self._install_noreplace(directory_fd, previous, conflict)
                preserved = conflict
                os.fsync(directory_fd)
                raise XMPConflictError(
                    "XMP changed during fallback replacement; "
                    f"concurrent bytes preserved as {conflict}"
                )

            try:
                self._install_noreplace(directory_fd, temporary, filename)
            except FileExistsError as exc:
                raise XMPConflictError(
                    f"XMP appeared during fallback replacement; prior bytes preserved as {previous}"
                ) from exc
            os.fsync(directory_fd)
            return previous
        except BaseException as exc:
            self._restore_preserved_alias(directory_fd, preserved, filename, exc)
            try:
                os.fsync(directory_fd)
            except OSError as sync_error:
                exc.add_note(f"Could not fsync XMP recovery directory: {sync_error}")
            raise

    def _atomic_replace(
        self,
        directory_fd: int,
        filename: str,
        data: bytes,
        expected: bytes | None,
        existing_mode: int | None,
    ) -> None:
        temporary = f".{filename}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(6)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(temporary, flags, 0o666, dir_fd=directory_fd)
        try:
            view = memoryview(data)
            while view:
                written = os.write(descriptor, view)
                if written == 0:
                    raise OSError("Short write while preparing XMP sidecar")
                view = view[written:]
            if existing_mode is not None:
                os.fchmod(descriptor, existing_mode)
            os.fsync(descriptor)
        except BaseException:
            os.close(descriptor)
            try:
                os.unlink(temporary, dir_fd=directory_fd)
            except OSError:
                pass
            raise
        else:
            os.close(descriptor)

        temporary_exists = True
        exchanged = False
        try:
            current, current_mode = self._read_current(directory_fd, filename)
            if current != expected or current_mode != existing_mode:
                raise XMPConflictError("XMP changed while the update was being prepared")
            if expected is None:
                try:
                    self._install_noreplace(directory_fd, temporary, filename)
                except FileExistsError as exc:
                    raise XMPConflictError(
                        "XMP appeared while the update was being prepared"
                    ) from exc
                temporary_exists = False
            else:
                try:
                    _rename_exchange(directory_fd, temporary, filename)
                except OSError as exc:
                    if not _renameat2_capability_error(exc):
                        raise
                    self._replace_without_exchange(
                        directory_fd,
                        filename,
                        temporary,
                        expected,
                        existing_mode,
                    )
                    temporary_exists = False
                else:
                    exchanged = True
                    displaced, displaced_mode = self._read_current(directory_fd, temporary)
                    if displaced != expected or displaced_mode != existing_mode:
                        conflict = f".{filename}.conflict.{secrets.token_hex(16)}.xmp"
                        self._install_noreplace(directory_fd, temporary, conflict)
                        temporary_exists = False
                        exchanged = False
                        os.fsync(directory_fd)
                        raise XMPConflictError(
                            "XMP changed during replacement; "
                            f"displaced bytes preserved as {conflict}"
                        )
                    os.fsync(directory_fd)
                    previous = f".{filename}.previous.{secrets.token_hex(16)}.xmp"
                    self._install_noreplace(directory_fd, temporary, previous)
                    temporary_exists = False
                    exchanged = False
            os.fsync(directory_fd)
        except BaseException:
            if exchanged:
                conflict = f".{filename}.conflict.{secrets.token_hex(16)}.xmp"
                self._install_noreplace(directory_fd, temporary, conflict)
                temporary_exists = False
                exchanged = False
                os.fsync(directory_fd)
            if temporary_exists:
                try:
                    os.unlink(temporary, dir_fd=directory_fd)
                except OSError:
                    pass
            raise
