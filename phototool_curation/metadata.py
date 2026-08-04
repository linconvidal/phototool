from __future__ import annotations

import math
import os
import re
import time
from datetime import datetime
from pathlib import Path

import rawpy
from PIL import Image, UnidentifiedImageError

from .domain import JPEG_EXTENSIONS, RAW_EXTENSIONS, PhotoMetadata

MAX_METADATA_SOURCE_BYTES = 1024 * 1024 * 1024
_EXIF_IFD = 34665
_GPS_IFD = 34853

_DATE_TIME_ORIGINAL = 36867
_OFFSET_TIME_ORIGINAL = 36881
_SUBSEC_TIME_ORIGINAL = 37521
_MAKE = 271
_MODEL = 272
_LENS_MODEL = 42036
_FOCAL_LENGTH = 37386
_F_NUMBER = 33437
_EXPOSURE_TIME = 33434
_ISO_SPEED = 34855

_GPS_LATITUDE_REF = 1
_GPS_LATITUDE = 2
_GPS_LONGITUDE_REF = 3
_GPS_LONGITUDE = 4

_OFFSET_PATTERN = re.compile(r"^[+-](?:0\d|1[0-4]):[0-5]\d$")


def _clean_text(value: object, errors: set[str], code: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            errors.add(code)
            return None
    text = str(value).replace("\x00", "").strip()
    if not text:
        return None
    if len(text) > 256:
        errors.add(code)
        return None
    return text


def _number(
    value: object,
    errors: set[str],
    code: str,
    *,
    minimum: float,
    maximum: float,
) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, ZeroDivisionError):
        errors.add(code)
        return None
    if not math.isfinite(number) or not minimum <= number <= maximum:
        errors.add(code)
        return None
    return number


def _integer(
    value: object,
    errors: set[str],
    code: str,
    *,
    minimum: int,
    maximum: int,
) -> int | None:
    number = _number(value, errors, code, minimum=minimum, maximum=maximum)
    if number is None:
        return None
    integer = round(number)
    if not math.isclose(number, integer):
        errors.add(code)
        return None
    return integer


def _capture_time(
    value: object,
    offset: object,
    subsecond: object,
    errors: set[str],
) -> str | None:
    text = _clean_text(value, errors, "invalid-capture-time")
    if text is None:
        return None
    try:
        captured = time.strptime(text, "%Y:%m:%d %H:%M:%S")
    except ValueError:
        errors.add("invalid-capture-time")
        return None

    result = time.strftime("%Y-%m-%dT%H:%M:%S", captured)
    subsecond_text = _clean_text(subsecond, errors, "invalid-capture-subseconds")
    if subsecond_text is not None:
        if not subsecond_text.isdigit():
            errors.add("invalid-capture-subseconds")
        else:
            result += f".{subsecond_text}"

    offset_text = _clean_text(offset, errors, "invalid-capture-offset")
    if offset_text is not None:
        if not _OFFSET_PATTERN.fullmatch(offset_text):
            errors.add("invalid-capture-offset")
        else:
            result += offset_text
    return result


def _coordinate(
    value: object,
    reference: object,
    errors: set[str],
    code: str,
    *,
    positive_reference: str,
    negative_reference: str,
    maximum: float,
) -> float | None:
    if value is None and reference is None:
        return None
    reference_text = _clean_text(reference, errors, code)
    if reference_text is None:
        errors.add(code)
        return None
    try:
        degrees, minutes, seconds = (float(part) for part in value)  # type: ignore[union-attr]
    except (TypeError, ValueError, ZeroDivisionError):
        errors.add(code)
        return None
    if (
        not all(math.isfinite(part) for part in (degrees, minutes, seconds))
        or not 0 <= degrees <= maximum
        or not 0 <= minutes < 60
        or not 0 <= seconds < 60
    ):
        errors.add(code)
        return None
    coordinate = degrees + minutes / 60 + seconds / 3600
    if coordinate > maximum:
        errors.add(code)
        return None
    normalized_reference = reference_text.upper()
    if normalized_reference == negative_reference:
        coordinate *= -1
    elif normalized_reference != positive_reference:
        errors.add(code)
        return None
    return round(coordinate, 7)


def _result(errors: set[str], **values: object) -> PhotoMetadata:
    has_values = any(value is not None for value in values.values())
    if errors:
        status = "partial" if has_values else "error"
    else:
        status = "available" if has_values else "missing"
    return PhotoMetadata(
        **values,
        status=status,
        error=",".join(sorted(errors)) or None,
    )


def _jpeg_metadata(descriptor: int) -> PhotoMetadata:
    errors: set[str] = set()
    try:
        with os.fdopen(os.dup(descriptor), "rb") as stream, Image.open(stream) as image:
            width, height = image.size
            exif = image.getexif()
            values = dict(exif.items())
            try:
                values.update(exif.get_ifd(_EXIF_IFD))
            except (KeyError, TypeError, ValueError, SyntaxError):
                errors.add("malformed-exif-ifd")
            try:
                gps = exif.get_ifd(_GPS_IFD)
            except (KeyError, TypeError, ValueError, SyntaxError):
                gps = {}
                errors.add("malformed-gps-ifd")
    except Image.DecompressionBombError:
        return PhotoMetadata(status="error", error="decompression-bomb-metadata")
    except (OSError, UnidentifiedImageError, ValueError, SyntaxError):
        return PhotoMetadata(status="error", error="unreadable-image-metadata")

    latitude = _coordinate(
        gps.get(_GPS_LATITUDE),
        gps.get(_GPS_LATITUDE_REF),
        errors,
        "invalid-gps-latitude",
        positive_reference="N",
        negative_reference="S",
        maximum=90,
    )
    longitude = _coordinate(
        gps.get(_GPS_LONGITUDE),
        gps.get(_GPS_LONGITUDE_REF),
        errors,
        "invalid-gps-longitude",
        positive_reference="E",
        negative_reference="W",
        maximum=180,
    )
    if (latitude is None) != (longitude is None):
        errors.add("incomplete-gps-coordinate")
        latitude = None
        longitude = None

    return _result(
        errors,
        captured_at=_capture_time(
            values.get(_DATE_TIME_ORIGINAL),
            values.get(_OFFSET_TIME_ORIGINAL),
            values.get(_SUBSEC_TIME_ORIGINAL),
            errors,
        ),
        camera_make=_clean_text(values.get(_MAKE), errors, "invalid-camera-make"),
        camera_model=_clean_text(values.get(_MODEL), errors, "invalid-camera-model"),
        lens=_clean_text(values.get(_LENS_MODEL), errors, "invalid-lens-model"),
        focal_length=_number(
            values.get(_FOCAL_LENGTH),
            errors,
            "invalid-focal-length",
            minimum=0.01,
            maximum=10_000,
        ),
        aperture=_number(
            values.get(_F_NUMBER),
            errors,
            "invalid-aperture",
            minimum=0.1,
            maximum=128,
        ),
        exposure_seconds=_number(
            values.get(_EXPOSURE_TIME),
            errors,
            "invalid-exposure-time",
            minimum=0.000001,
            maximum=86_400,
        ),
        iso=_integer(
            values.get(_ISO_SPEED),
            errors,
            "invalid-iso",
            minimum=1,
            maximum=10_000_000,
        ),
        latitude=latitude,
        longitude=longitude,
        width=width if width > 0 else None,
        height=height if height > 0 else None,
    )


def _raw_metadata(descriptor: int) -> PhotoMetadata:
    errors: set[str] = set()
    sizes = None
    other = None
    lens = None

    try:
        with rawpy.imread(f"/proc/self/fd/{descriptor}") as raw:
            try:
                sizes = raw.sizes
            except Exception:  # noqa: BLE001, S110
                pass
            try:
                lens = raw.lens
            except Exception:  # noqa: BLE001, S110
                pass
            try:
                other = raw.other
            except Exception:  # noqa: BLE001, S110
                pass
    except (rawpy.LibRawError, OSError, ValueError):
        return PhotoMetadata(status="error", error="unreadable-raw-metadata")

    timestamp = getattr(other, "timestamp", None) if other else None
    captured_at = None
    if isinstance(timestamp, datetime) and 1971 < timestamp.year < 3000:
        captured_at = timestamp.isoformat(timespec="seconds")
    lens_model = (
        _clean_text(getattr(lens, "model", None), errors, "invalid-lens-model") if lens else None
    )

    return _result(
        errors,
        captured_at=captured_at,
        camera_make=None,
        camera_model=None,
        lens=lens_model,
        focal_length=_number(
            getattr(other, "focal_length", None),
            errors,
            "invalid-focal-length",
            minimum=0.01,
            maximum=10_000,
        )
        if other
        else None,
        aperture=_number(
            getattr(other, "aperture", None),
            errors,
            "invalid-aperture",
            minimum=0.1,
            maximum=128,
        )
        if other
        else None,
        exposure_seconds=_number(
            getattr(other, "shutter_speed", None),
            errors,
            "invalid-exposure-time",
            minimum=0.000001,
            maximum=86_400,
        )
        if other
        else None,
        iso=_integer(
            getattr(other, "iso_speed", None),
            errors,
            "invalid-iso",
            minimum=1,
            maximum=10_000_000,
        )
        if other
        else None,
        latitude=None,
        longitude=None,
        width=sizes.width if sizes and sizes.width > 0 else None,
        height=sizes.height if sizes and sizes.height > 0 else None,
    )


import io
from dataclasses import fields

from lxml import etree

XMP_META_NS = "adobe:ns:meta/"
RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
XMP_NS = "http://ns.adobe.com/xap/1.0/"
EXIF_NS = "http://ns.adobe.com/exif/1.0/"
AUX_NS = "http://ns.adobe.com/exif/1.0/aux/"
TIFF_NS = "http://ns.adobe.com/tiff/1.0/"


def merge_metadata(*sources: PhotoMetadata | None) -> PhotoMetadata:
    values = {}
    errors = set()
    has_values = False

    for source in sources:
        if not source:
            continue
        if source.error:
            errors.update(source.error.split(","))
        for field in fields(PhotoMetadata):
            if field.name in ("status", "error"):
                continue
            val = getattr(source, field.name)
            if val is not None and values.get(field.name) is None:
                values[field.name] = val
                has_values = True

    if errors:
        status = "partial" if has_values else "error"
    else:
        status = "available" if has_values else "missing"

    return PhotoMetadata(
        **values,
        status=status,
        error=",".join(sorted(errors)) or None,
    )


def _get_single(tree: etree._ElementTree, qname: str) -> str | None:
    for desc in tree.iter(f"{{{RDF_NS}}}Description"):
        if qname in desc.attrib:
            return desc.attrib[qname]
        for child in desc:
            if child.tag == qname:
                for li in child.iter(f"{{{RDF_NS}}}li"):
                    return li.text
                return child.text
    return None


def _xmp_metadata(descriptor: int) -> PhotoMetadata:
    errors: set[str] = set()
    try:
        with os.fdopen(os.dup(descriptor), "rb") as stream:
            tree = etree.parse(io.BytesIO(stream.read()))
    except Exception:  # noqa: BLE001
        return PhotoMetadata(status="error", error="unreadable-xmp-metadata")

    date_str = _get_single(tree, f"{{{EXIF_NS}}}DateTimeOriginal") or _get_single(
        tree, f"{{{XMP_NS}}}CreateDate"
    )
    captured_at = None
    if date_str and len(date_str) >= 19:
        captured_at = date_str[:19].replace(":", "-").replace(" ", "T")
        # Ensure it resembles YYYY-MM-DDTHH:MM:SS
        if len(captured_at) >= 19 and captured_at[10] == "T":
            # Just keep the first 19 chars (which normally are valid if isoformat)
            pass

    focal_str = _get_single(tree, f"{{{EXIF_NS}}}FocalLength")
    aperture_str = _get_single(tree, f"{{{EXIF_NS}}}FNumber")
    exposure_str = _get_single(tree, f"{{{EXIF_NS}}}ExposureTime")

    def parse_frac(val: str | None, code: str, min_v: float, max_v: float) -> float | None:
        if not val:
            return None
        try:
            if "/" in val:
                n, d = val.split("/")
                v = float(n) / float(d)
            else:
                v = float(val)
            if min_v <= v <= max_v:
                return v
        except Exception:  # noqa: BLE001, S110
            pass
        errors.add(code)
        return None

    focal = parse_frac(focal_str, "invalid-focal-length", 0.01, 10000)
    aperture = parse_frac(aperture_str, "invalid-aperture", 0.1, 128)
    exposure = parse_frac(exposure_str, "invalid-exposure-time", 0.000001, 86400)

    iso_str = _get_single(tree, f"{{{EXIF_NS}}}ISOSpeedRatings")
    iso = None
    if iso_str:
        try:
            iso = int(iso_str)
        except ValueError:
            errors.add("invalid-iso")

    make = _clean_text(_get_single(tree, f"{{{TIFF_NS}}}Make"), errors, "invalid-camera-make")
    model = _clean_text(_get_single(tree, f"{{{TIFF_NS}}}Model"), errors, "invalid-camera-model")
    lens = _clean_text(
        _get_single(tree, f"{{{AUX_NS}}}Lens") or _get_single(tree, f"{{{EXIF_NS}}}LensModel"),
        errors,
        "invalid-lens-model",
    )

    return _result(
        errors,
        captured_at=captured_at,
        camera_make=make,
        camera_model=model,
        lens=lens,
        focal_length=focal,
        aperture=aperture,
        exposure_seconds=exposure,
        iso=iso,
        latitude=None,
        longitude=None,
        width=None,
        height=None,
    )


def extract_photo_metadata(
    descriptor: int,
    relative: str,
    size: int,
    *,
    fallback_dimensions: tuple[int, int] | None = None,
) -> PhotoMetadata:
    if size > MAX_METADATA_SOURCE_BYTES:
        values: dict[str, object] = {}
        if fallback_dimensions is not None:
            values["width"], values["height"] = fallback_dimensions
        return _result({"metadata-source-too-large"}, **values)

    suffix = Path(relative).suffix.casefold()
    if suffix in JPEG_EXTENSIONS:
        result = _jpeg_metadata(descriptor)
    elif suffix in RAW_EXTENSIONS:
        raw_res = _raw_metadata(descriptor)
        # Try to extract EXIF from TIFF-based RAWs using Pillow
        try:
            tiff_res = _jpeg_metadata(descriptor)
            result = merge_metadata(raw_res, tiff_res)
        except Exception:  # noqa: BLE001
            result = raw_res
    elif suffix == ".xmp":
        result = _xmp_metadata(descriptor)
    else:
        return PhotoMetadata(status="error", error="unsupported-metadata-source")

    if result.has_values or fallback_dimensions is None:
        return result
    return PhotoMetadata(
        width=fallback_dimensions[0],
        height=fallback_dimensions[1],
        status="partial" if result.error else "available",
        error=result.error,
    )
