from __future__ import annotations

import importlib.util
import json
import logging
import math
import os
import re
import selectors
import subprocess
import time
from dataclasses import dataclass
from datetime import date as calendar_date
from datetime import time as clock_time
from functools import lru_cache
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from .domain import JPEG_EXTENSIONS, RAW_EXTENSIONS, PhotoMetadata

LOGGER = logging.getLogger(__name__)

MAX_METADATA_SOURCE_BYTES = 1024 * 1024 * 1024
MAX_EXIFTOOL_STDOUT_BYTES = 2 * 1024 * 1024
MAX_EXIFTOOL_STDERR_BYTES = 64 * 1024
_EXIFTOOL_TIMEOUT_SECONDS = 30.0
_EXIFTOOL_READ_CHUNK_BYTES = 64 * 1024
_EXIFTOOL_KILL_GRACE_SECONDS = 2.0
_MAX_CAPTURE_SUBSECOND_DIGITS = 6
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
_RAW_CAPTURE_PATTERN = re.compile(
    r"^(?P<date>\d{4}:\d{2}:\d{2})[ T](?P<time>\d{2}:\d{2}:\d{2})"
    r"(?:\.(?P<subsecond>\d+))?(?P<offset>[+-](?:0\d|1[0-4]):?[0-5]\d)?$"
)


@dataclass(frozen=True, slots=True)
class _BoundedProcessOutput:
    stdout: bytes
    stderr: bytes
    returncode: int | None
    timed_out: bool = False
    output_too_large: bool = False


_RAW_EXIFTOOL_TAGS = (
    "-DateTimeOriginal",
    "-SubSecDateTimeOriginal",
    "-OffsetTimeOriginal",
    "-CreateDate",
    "-Make",
    "-Model",
    "-LensModel",
    "-Lens",
    "-FocalLength",
    "-FNumber",
    "-ExposureTime",
    "-ISO",
    "-ISOSpeedRatings",
    "-GPSLatitude",
    "-GPSLongitude",
    "-ImageSize",
    "-RawImageCroppedSize",
    "-RawImageWidth",
    "-RawImageHeight",
    "-RawImageFullSize",
    "-RawImageFullWidth",
    "-RawImageFullHeight",
    "-DefaultCropSize",
    "-ExifImageWidth",
    "-ExifImageHeight",
    "-ImageWidth",
    "-ImageHeight",
    "-Orientation",
)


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
    if not text or text.casefold() == "undef":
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
    if isinstance(value, str) and value.strip().casefold() in {"", "undef"}:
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


def _normalize_offset(value: str | None, errors: set[str]) -> str | None:
    if value is None:
        return None
    offset = value.strip()
    if len(offset) == 5 and offset[0] in "+-" and offset[1:].isdigit():
        offset = f"{offset[:3]}:{offset[3:]}"
    if not _OFFSET_PATTERN.fullmatch(offset):
        errors.add("invalid-capture-offset")
        return None
    return offset


def _capture_time(
    value: object,
    offset: object | None,
    subsecond: object | None,
    errors: set[str],
) -> str | None:
    text = _clean_text(value, errors, "invalid-capture-time")
    if text is None:
        return None
    match = _RAW_CAPTURE_PATTERN.fullmatch(text)
    if match is None:
        errors.add("invalid-capture-time")
        return None
    try:
        year, month, day = (int(part) for part in match.group("date").split(":"))
        hour, minute, second = (int(part) for part in match.group("time").split(":"))
    except ValueError:
        errors.add("invalid-capture-time")
        return None
    try:
        calendar_date(year, month, day)
        clock_time(hour, minute, second)
    except ValueError:
        errors.add("invalid-capture-time")
        return None

    subsecond_text = match.group("subsecond")
    error_count_before_subsecond = len(errors)
    explicit_subsecond = _clean_text(subsecond, errors, "invalid-capture-subseconds")
    if (
        subsecond is not None
        and explicit_subsecond is None
        and len(errors) > error_count_before_subsecond
    ):
        return None
    if subsecond_text is None and explicit_subsecond is not None:
        subsecond_text = explicit_subsecond
    if subsecond_text is not None and (
        not subsecond_text.isdigit() or len(subsecond_text) > _MAX_CAPTURE_SUBSECOND_DIGITS
    ):
        errors.add("invalid-capture-subseconds")
        return None

    result = f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{second:02d}"
    if subsecond_text is not None:
        result += f".{subsecond_text}"

    offset_text = match.group("offset")
    explicit_offset = _clean_text(offset, errors, "invalid-capture-offset")
    if explicit_offset is not None:
        offset_text = explicit_offset
    normalized_offset = _normalize_offset(offset_text, errors)
    if normalized_offset is not None:
        result += normalized_offset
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


@lru_cache(maxsize=1)
def _exiftool_binary() -> str | None:
    spec = importlib.util.find_spec("exiftoolpy")
    if spec is None or spec.submodule_search_locations is None:
        return None
    executable = Path(spec.submodule_search_locations[0]) / "exiftool"
    if not executable.is_file() or not os.access(executable, os.X_OK):
        return None
    return str(executable)


def _kill_process(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        process.kill()
    try:
        process.wait(timeout=_EXIFTOOL_KILL_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        LOGGER.warning("ExifTool process did not exit after being killed")


def _communicate_bounded(process: subprocess.Popen[bytes]) -> _BoundedProcessOutput:
    chunks: dict[str, list[bytes]] = {"stdout": [], "stderr": []}
    sizes = {"stdout": 0, "stderr": 0}
    limits = {"stdout": MAX_EXIFTOOL_STDOUT_BYTES, "stderr": MAX_EXIFTOOL_STDERR_BYTES}
    streams = (("stdout", process.stdout), ("stderr", process.stderr))
    deadline = time.monotonic() + _EXIFTOOL_TIMEOUT_SECONDS
    timed_out = False
    output_too_large = False

    with selectors.DefaultSelector() as selector:
        for name, stream in streams:
            if stream is None:
                continue
            os.set_blocking(stream.fileno(), False)
            selector.register(stream.fileno(), selectors.EVENT_READ, name)

        while selector.get_map():
            remaining_seconds = deadline - time.monotonic()
            if remaining_seconds <= 0:
                timed_out = True
                break
            events = selector.select(remaining_seconds)
            if not events:
                continue
            for key, _mask in events:
                name = key.data
                read_size = min(_EXIFTOOL_READ_CHUNK_BYTES, limits[name] - sizes[name] + 1)
                try:
                    chunk = os.read(key.fd, read_size)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(key.fd)
                    continue
                sizes[name] += len(chunk)
                if sizes[name] > limits[name]:
                    output_too_large = True
                    break
                chunks[name].append(chunk)
            if output_too_large:
                break

    if timed_out or output_too_large:
        _kill_process(process)
    else:
        try:
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_process(process)

    for _name, stream in streams:
        if stream is not None:
            stream.close()
    return _BoundedProcessOutput(
        stdout=b"".join(chunks["stdout"]),
        stderr=b"".join(chunks["stderr"]),
        returncode=process.returncode,
        timed_out=timed_out,
        output_too_large=output_too_large,
    )


def _run_raw_exiftool(descriptor: int) -> tuple[dict[str, object] | None, str | None]:
    executable = _exiftool_binary()
    if executable is None:
        return None, "raw-extractor-unavailable"
    command = [
        executable,
        "-j",
        "-n",
        "-G1",
        "-a",
        "-s",
        *_RAW_EXIFTOOL_TAGS,
        "--",
        f"/proc/self/fd/{descriptor}",
    ]
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            pass_fds=(descriptor,),
        )
    except OSError:
        return None, "raw-extractor-unavailable"
    output = _communicate_bounded(process)
    if output.timed_out:
        return None, "raw-extractor-timeout"
    if output.output_too_large:
        return None, "raw-extractor-output-too-large"
    if output.returncode != 0 and not output.stdout.strip():
        return None, "unreadable-raw-metadata"
    try:
        stdout = output.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None, "unreadable-raw-metadata"
    try:
        payload = json.loads(stdout)
    except (json.JSONDecodeError, TypeError):
        return None, "unreadable-raw-metadata"
    if not isinstance(payload, list) or len(payload) != 1 or not isinstance(payload[0], dict):
        return None, "unreadable-raw-metadata"
    return payload[0], None


def _first_tag(entry: dict[str, object], *names: str) -> object | None:
    for name in names:
        if name in entry:
            return entry[name]
    return None


def _dimensions_from_text(value: object, errors: set[str]) -> tuple[int, int] | None:
    text = _clean_text(value, errors, "invalid-dimensions")
    if text is None:
        return None
    parts = re.split(r"[ x,]+", text)
    if len(parts) < 2:
        errors.add("invalid-dimensions")
        return None
    width = _integer(parts[0], errors, "invalid-dimensions", minimum=1, maximum=1_000_000)
    height = _integer(parts[1], errors, "invalid-dimensions", minimum=1, maximum=1_000_000)
    if width is None or height is None:
        return None
    return width, height


def _raw_dimensions(entry: dict[str, object], errors: set[str]) -> tuple[int | None, int | None]:
    for key in (
        "Composite:ImageSize",
        "RAF:RawImageCroppedSize",
        "SubIFD:DefaultCropSize",
        "RAF:RawImageFullSize",
    ):
        dimensions = _dimensions_from_text(entry.get(key), errors)
        if dimensions is not None:
            return dimensions

    pairs = (
        ("RAF:RawImageWidth", "RAF:RawImageHeight"),
        ("FujiIFD:RawImageFullWidth", "FujiIFD:RawImageFullHeight"),
        ("ExifIFD:ExifImageWidth", "ExifIFD:ExifImageHeight"),
        ("IFD0:ImageWidth", "IFD0:ImageHeight"),
        ("File:ImageWidth", "File:ImageHeight"),
    )
    for width_key, height_key in pairs:
        width_value = entry.get(width_key)
        height_value = entry.get(height_key)
        if width_value is None or height_value is None:
            continue
        width = _integer(width_value, errors, "invalid-dimensions", minimum=1, maximum=1_000_000)
        height = _integer(height_value, errors, "invalid-dimensions", minimum=1, maximum=1_000_000)
        if width is not None and height is not None:
            return width, height
    return None, None


def _signed_coordinate(value: object, errors: set[str], code: str, maximum: float) -> float | None:
    coordinate = _number(value, errors, code, minimum=-maximum, maximum=maximum)
    if coordinate is None:
        return None
    return round(coordinate, 7)


def _raw_metadata(descriptor: int) -> PhotoMetadata:
    entry, failure = _run_raw_exiftool(descriptor)
    if entry is None:
        return PhotoMetadata(status="error", error=failure or "unreadable-raw-metadata")

    errors: set[str] = set()
    width, height = _raw_dimensions(entry, errors)
    latitude = _signed_coordinate(
        _first_tag(entry, "Composite:GPSLatitude", "GPS:GPSLatitude", "ExifIFD:GPSLatitude"),
        errors,
        "invalid-gps-latitude",
        90,
    )
    longitude = _signed_coordinate(
        _first_tag(entry, "Composite:GPSLongitude", "GPS:GPSLongitude", "ExifIFD:GPSLongitude"),
        errors,
        "invalid-gps-longitude",
        180,
    )
    if (latitude is None) != (longitude is None):
        errors.add("incomplete-gps-coordinate")
        latitude = None
        longitude = None

    return _result(
        errors,
        captured_at=_capture_time(
            _first_tag(
                entry,
                "Composite:SubSecDateTimeOriginal",
                "ExifIFD:DateTimeOriginal",
                "IFD0:DateTimeOriginal",
                "ExifIFD:CreateDate",
            ),
            _first_tag(entry, "ExifIFD:OffsetTimeOriginal", "Composite:OffsetTimeOriginal"),
            None,
            errors,
        ),
        camera_make=_clean_text(
            _first_tag(entry, "IFD0:Make", "ExifIFD:Make"), errors, "invalid-camera-make"
        ),
        camera_model=_clean_text(
            _first_tag(entry, "IFD0:Model", "ExifIFD:Model"), errors, "invalid-camera-model"
        ),
        lens=_clean_text(
            _first_tag(
                entry,
                "ExifIFD:LensModel",
                "Canon:LensModel",
                "Composite:Lens",
                "XMP-aux:Lens",
            ),
            errors,
            "invalid-lens-model",
        ),
        focal_length=_number(
            _first_tag(entry, "ExifIFD:FocalLength", "Canon:FocalLength", "Composite:FocalLength"),
            errors,
            "invalid-focal-length",
            minimum=0.01,
            maximum=10_000,
        ),
        aperture=_number(
            _first_tag(entry, "ExifIFD:FNumber", "Canon:FNumber", "Composite:FNumber"),
            errors,
            "invalid-aperture",
            minimum=0.1,
            maximum=128,
        ),
        exposure_seconds=_number(
            _first_tag(
                entry,
                "ExifIFD:ExposureTime",
                "Canon:ExposureTime",
                "Composite:ExposureTime",
            ),
            errors,
            "invalid-exposure-time",
            minimum=0.000001,
            maximum=86_400,
        ),
        iso=_integer(
            _first_tag(
                entry,
                "ExifIFD:ISO",
                "Composite:ISO",
                "Canon:ISO",
                "ExifIFD:ISOSpeedRatings",
            ),
            errors,
            "invalid-iso",
            minimum=1,
            maximum=10_000_000,
        ),
        latitude=latitude,
        longitude=longitude,
        width=width,
        height=height,
    )


def extract_photo_metadata(
    descriptor: int,
    relative: str,
    size: int,
    *,
    fallback_dimensions: tuple[int, int] | None = None,
) -> PhotoMetadata:
    del fallback_dimensions
    if size > MAX_METADATA_SOURCE_BYTES:
        return PhotoMetadata(status="error", error="metadata-source-too-large")

    suffix = Path(relative).suffix.casefold()
    if suffix in JPEG_EXTENSIONS:
        return _jpeg_metadata(descriptor)
    if suffix in RAW_EXTENSIONS:
        return _raw_metadata(descriptor)
    return PhotoMetadata(status="error", error="unsupported-metadata-source")
