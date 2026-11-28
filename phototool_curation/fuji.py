from __future__ import annotations

import hashlib
import io
import os
import re
import stat
import threading
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path, PurePosixPath

from lxml import etree

from .domain import PhotoFrame
from .library import LibraryBoundary, LibrarySecurityError
from .xmp import XMPConflictError, XMPStore

FUJI_PROFILE_SUFFIXES = frozenset({".fp2", ".fp3"})
MAX_FUJI_PROFILE_BYTES = 64 * 1024
CLASSIC_CHROME_PROFILE = "Camera CLASSIC CHROME"
CLASSIC_CHROME_DIGEST = "A534F9C5F32E988C21A687A4FD5FA5BB"

FILM_SIMULATIONS = ("Classic", "NEGAStd", "Astia")
DYNAMIC_RANGES = (100, 200, 400)
GRAIN_EFFECTS = ("OFF", "WEAK", "STRONG")
LENS_MODULATION_VALUES = ("OFF", "ON")


def _exposure_token(thirds: int) -> str:
    if thirds == 0:
        return "0"
    sign = "P" if thirds > 0 else "M"
    absolute = abs(thirds)
    whole, remainder = divmod(absolute, 3)
    fraction = {0: "00", 1: "33", 2: "67"}[remainder]
    return f"{sign}{whole}P{fraction}"


EXPOSURE_BIASES = tuple(_exposure_token(thirds) for thirds in range(-9, 10))
_EXPOSURE_PATTERN = re.compile(r"^([PM])(\d+)P(00|33|67)$")


def exposure_bias_to_decimal(value: str) -> Decimal:
    if value == "0":
        return Decimal(0)
    match = _EXPOSURE_PATTERN.fullmatch(value)
    if match is None:
        raise ValueError("Unsupported Fuji exposure bias")
    sign, whole, fraction = match.groups()
    decimal = (
        Decimal(whole) + {"00": Decimal(0), "33": Decimal("0.33"), "67": Decimal("0.67")}[fraction]
    )
    return decimal if sign == "P" else -decimal


def exposure_bias_from_xmp(value: str) -> str:
    try:
        decimal = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("Lightroom exposure is not numeric") from exc
    thirds = int((decimal * 3).to_integral_value(rounding=ROUND_HALF_UP))
    if thirds not in range(-9, 10):
        raise ValueError("Lightroom exposure is outside the supported Fuji range")
    return _exposure_token(thirds)


def exposure_bias_to_xmp(value: str) -> str:
    decimal = exposure_bias_to_decimal(value)
    if decimal == 0:
        return "0.00"
    return f"{decimal:+.2f}"


@dataclass(frozen=True, slots=True)
class FujiRecipe:
    profile_rel: str
    profile_kind: str
    editable: bool
    device: str
    exposure_bias: str
    dynamic_range: int
    film_simulation: str
    grain_effect: str
    shooting_condition: bool
    white_balance: str
    wb_shift_r: int
    wb_shift_b: int
    highlight_tone: int
    shadow_tone: int
    color: int
    sharpness: int
    noise_reduction: int
    lens_modulation: bool
    version: str


class FujiProfileError(RuntimeError):
    """Base error for an X RAW Studio conversion profile."""


class MalformedFujiProfileError(FujiProfileError):
    """The profile is malformed or exceeds the bounded XML contract."""


class UnsupportedFujiProfileError(FujiProfileError):
    """The profile is valid XML but outside the supported X-Pro2 contract."""


class FujiProfileConflictError(FujiProfileError):
    """The profile topology or bytes changed while an update was prepared."""


class _FujiDocument:
    _FIELDS = (
        "Editable",
        "ExposureBias",
        "DynamicRange",
        "FilmSimulation",
        "GrainEffect",
        "WBShootCond",
        "WhiteBalance",
        "WBShiftR",
        "WBShiftB",
        "HighlightTone",
        "ShadowTone",
        "Color",
        "Sharpness",
        "NoisReduction",
        "LensModulationOpt",
    )

    def __init__(self, data: bytes, profile_rel: str):
        if not data or b"\x00" in data:
            raise MalformedFujiProfileError("Fuji profile is empty or contains NUL bytes")
        if b"<!doctype" in data.lower():
            raise MalformedFujiProfileError(
                "DOCTYPE declarations are not accepted in Fuji profiles"
            )
        self.original = data
        self.profile_rel = profile_rel
        self.has_bom = data.startswith(b"\xef\xbb\xbf")
        try:
            self.text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise MalformedFujiProfileError("Fuji profile must use UTF-8") from exc
        parser = etree.XMLParser(
            resolve_entities=False,
            no_network=True,
            recover=False,
            remove_blank_text=False,
            huge_tree=False,
        )
        try:
            tree = etree.parse(io.BytesIO(data), parser)
        except (etree.XMLSyntaxError, ValueError) as exc:
            raise MalformedFujiProfileError("Fuji profile is malformed") from exc
        if tree.docinfo.doctype:
            raise MalformedFujiProfileError(
                "DOCTYPE declarations are not accepted in Fuji profiles"
            )
        root = tree.getroot()
        if root.tag != "ConversionProfile" or root.get("application") != "XRFC":
            raise UnsupportedFujiProfileError("File is not an X RAW Studio conversion profile")
        groups = root.findall("PropertyGroup")
        if len(groups) != 1:
            raise UnsupportedFujiProfileError("Fuji profile must contain one PropertyGroup")
        self.group = groups[0]
        self.device = self.group.get("device") or ""
        if self.device != "X-Pro2":
            raise UnsupportedFujiProfileError("Only X-Pro2 Fuji profiles are supported")
        self.values: dict[str, str] = {}
        for field in self._FIELDS:
            elements = self.group.findall(field)
            all_elements = list(root.iter(field))
            if (
                len(elements) != 1
                or len(all_elements) != 1
                or all_elements[0] is not elements[0]
                or len(elements[0])
                or elements[0].attrib
            ):
                raise UnsupportedFujiProfileError(f"Fuji profile has an unsupported {field} field")
            pattern = self._field_pattern(field)
            if len(pattern.findall(self.text)) != 1:
                raise UnsupportedFujiProfileError(
                    f"Fuji profile has an ambiguous serialized {field} field"
                )
            self.values[field] = elements[0].text or ""
        self._validate_values()

    @staticmethod
    def _field_pattern(field: str) -> re.Pattern[str]:
        return re.compile(rf"(<{field}>)([^<]*)(</{field}>)")

    def _validate_values(self) -> None:
        if self.values["Editable"] not in {"TRUE", "FALSE"}:
            raise UnsupportedFujiProfileError("Fuji Editable value is unsupported")
        if self.values["ExposureBias"] not in EXPOSURE_BIASES:
            raise UnsupportedFujiProfileError("Fuji exposure bias is unsupported")
        self._enum("DynamicRange", {str(value) for value in DYNAMIC_RANGES})
        self._enum("FilmSimulation", set(FILM_SIMULATIONS))
        self._enum("GrainEffect", set(GRAIN_EFFECTS))
        self._enum("WBShootCond", {"ON", "OFF"})
        self._enum("LensModulationOpt", set(LENS_MODULATION_VALUES))
        for field in (
            "WBShiftR",
            "WBShiftB",
            "HighlightTone",
            "ShadowTone",
            "Color",
            "Sharpness",
            "NoisReduction",
        ):
            self._bounded_integer(
                field,
                -9 if field.startswith("WBShift") else -4,
                9 if field.startswith("WBShift") else 4,
            )

    def _enum(self, field: str, values: set[str]) -> None:
        if self.values[field] not in values:
            raise UnsupportedFujiProfileError(f"Fuji {field} value is unsupported")

    def _bounded_integer(self, field: str, minimum: int, maximum: int) -> None:
        try:
            value = int(self.values[field])
        except ValueError as exc:
            raise UnsupportedFujiProfileError(f"Fuji {field} must be an integer") from exc
        if value not in range(minimum, maximum + 1):
            raise UnsupportedFujiProfileError(f"Fuji {field} is outside the supported range")

    def recipe(self) -> FujiRecipe:
        kind = Path(self.profile_rel).suffix.casefold().removeprefix(".")
        editable = self.values["Editable"] == "TRUE" and kind == "fp2"
        return FujiRecipe(
            profile_rel=self.profile_rel,
            profile_kind=kind,
            editable=editable,
            device=self.device,
            exposure_bias=self.values["ExposureBias"],
            dynamic_range=int(self.values["DynamicRange"]),
            film_simulation=self.values["FilmSimulation"],
            grain_effect=self.values["GrainEffect"],
            shooting_condition=self.values["WBShootCond"] == "ON",
            white_balance=self.values["WhiteBalance"],
            wb_shift_r=int(self.values["WBShiftR"]),
            wb_shift_b=int(self.values["WBShiftB"]),
            highlight_tone=int(self.values["HighlightTone"]),
            shadow_tone=int(self.values["ShadowTone"]),
            color=int(self.values["Color"]),
            sharpness=int(self.values["Sharpness"]),
            noise_reduction=int(self.values["NoisReduction"]),
            lens_modulation=self.values["LensModulationOpt"] == "ON",
            version=hashlib.sha256(self.original).hexdigest()[:16],
        )

    def update(self, updates: dict[str, str]) -> bytes:
        text = self.text
        for field, value in updates.items():
            current = self.values[field]
            if current == value:
                continue
            pattern = self._field_pattern(field)
            text, count = pattern.subn(rf"\g<1>{value}\g<3>", text)
            if count != 1:
                raise UnsupportedFujiProfileError(f"Fuji {field} could not be updated safely")
        encoded = text.encode("utf-8")
        return (b"\xef\xbb\xbf" + encoded) if self.has_bom else encoded


class FujiProfileStore:
    def __init__(
        self,
        boundary: LibraryBoundary,
        max_profile_bytes: int = MAX_FUJI_PROFILE_BYTES,
    ):
        self.boundary = boundary
        self.max_profile_bytes = max_profile_bytes
        self._publisher = XMPStore(boundary, max_sidecar_bytes=max_profile_bytes)
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def _lock_for(self, relative: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(relative.casefold(), threading.Lock())

    @staticmethod
    def _candidate_relative(frame: PhotoFrame) -> str:
        if frame.raw_rel is None or Path(frame.raw_rel).suffix.casefold() != ".raf":
            raise UnsupportedFujiProfileError("Fuji profiles require an indexed RAF source")
        return str(PurePosixPath(frame.raw_rel).with_suffix(".FP2"))

    @staticmethod
    def _locate(directory_fd: int, frame: PhotoFrame) -> tuple[str | None, str | None]:
        source = PurePosixPath(frame.raw_rel or "")
        stem = source.stem.casefold()
        fp2: list[str] = []
        fp3: list[str] = []
        entries = os.listdir(directory_fd)
        for name in entries:
            path = Path(name)
            if path.stem.casefold() != stem:
                continue
            suffix = path.suffix.casefold()
            if suffix not in FUJI_PROFILE_SUFFIXES:
                continue
            metadata = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if not stat.S_ISREG(metadata.st_mode):
                raise LibrarySecurityError("Fuji profile is symlinked or not a regular file")
            if metadata.st_nlink != 1:
                raise LibrarySecurityError("Fuji profile must not be hard-linked")
            (fp2 if suffix == ".fp2" else fp3).append(name)
        if len(fp2) > 1 or len(fp3) > 1:
            raise UnsupportedFujiProfileError("Multiple exact-stem Fuji profiles are ambiguous")
        expected_fp2 = fp2[0] if fp2 else source.with_suffix(".FP2").name
        recovery_prefixes = (
            f".{expected_fp2}.previous.".casefold(),
            f".{expected_fp2}.conflict.".casefold(),
        )
        recovery = [name for name in entries if name.casefold().startswith(recovery_prefixes)]
        if not fp2 and recovery:
            raise FujiProfileConflictError(
                "FP2 is absent while recovery artifacts exist; manual review is required"
            )
        return (fp2[0] if fp2 else None, fp3[0] if fp3 else None)

    def _read_bytes(self, directory_fd: int, filename: str) -> tuple[bytes, int]:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            descriptor = os.open(filename, flags, dir_fd=directory_fd)
        except OSError as exc:
            raise LibrarySecurityError("Fuji profile is missing, symlinked, or unsafe") from exc
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode):
                raise LibrarySecurityError("Fuji profile is not a regular file")
            if metadata.st_nlink != 1:
                raise LibrarySecurityError("Fuji profile must not be hard-linked")
            if metadata.st_size > self.max_profile_bytes:
                raise MalformedFujiProfileError("Fuji profile exceeds the safety size limit")
            chunks: list[bytes] = []
            remaining = self.max_profile_bytes + 1
            while remaining:
                chunk = os.read(descriptor, min(16 * 1024, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            data = b"".join(chunks)
            if len(data) > self.max_profile_bytes:
                raise MalformedFujiProfileError("Fuji profile exceeds the safety size limit")
            return data, stat.S_IMODE(metadata.st_mode)
        finally:
            os.close(descriptor)

    def read(self, frame: PhotoFrame) -> FujiRecipe | None:
        candidate = self._candidate_relative(frame)
        with self.boundary.open_fuji_profile_parent(candidate) as (directory_fd, _):
            self._publisher._validate_pinned_media(frame, directory_fd)
            fp2, fp3 = self._locate(directory_fd, frame)
            filename = fp2 or fp3
            if filename is None:
                return None
            data, _ = self._read_bytes(directory_fd, filename)
        relative = str(PurePosixPath(candidate).with_name(filename))
        return _FujiDocument(data, relative).recipe()

    @staticmethod
    def _validate_updates(updates: dict[str, object]) -> dict[str, str]:
        allowed = {
            "ExposureBias",
            "DynamicRange",
            "FilmSimulation",
            "GrainEffect",
            "WBShootCond",
            "WhiteBalance",
            "WBShiftR",
            "WBShiftB",
            "HighlightTone",
            "ShadowTone",
            "Color",
            "Sharpness",
            "NoisReduction",
            "LensModulationOpt",
        }
        if not updates or not set(updates) <= allowed:
            raise ValueError("Fuji recipe update contains unsupported fields")
        normalized = {field: str(value) for field, value in updates.items()}
        probe = {
            "Editable": "TRUE",
            "ExposureBias": "0",
            "DynamicRange": "100",
            "FilmSimulation": "Classic",
            "GrainEffect": "OFF",
            "WBShootCond": "ON",
            "WhiteBalance": "INVALID",
            "WBShiftR": "0",
            "WBShiftB": "0",
            "HighlightTone": "0",
            "ShadowTone": "0",
            "Color": "0",
            "Sharpness": "0",
            "NoisReduction": "0",
            "LensModulationOpt": "ON",
        }
        probe.update(normalized)
        if probe["ExposureBias"] not in EXPOSURE_BIASES:
            raise ValueError("Unsupported Fuji exposure bias")
        enum_contracts = {
            "DynamicRange": {str(value) for value in DYNAMIC_RANGES},
            "FilmSimulation": set(FILM_SIMULATIONS),
            "GrainEffect": set(GRAIN_EFFECTS),
            "WBShootCond": {"ON", "OFF"},
            "LensModulationOpt": set(LENS_MODULATION_VALUES),
        }
        for field, values in enum_contracts.items():
            if probe[field] not in values:
                raise ValueError(f"Unsupported Fuji {field} value")
        for field in ("WBShiftR", "WBShiftB"):
            try:
                value = int(probe[field])
            except ValueError as exc:
                raise ValueError(f"Fuji {field} must be an integer") from exc
            if value not in range(-9, 10):
                raise ValueError(f"Fuji {field} is outside the supported range")
        for field in ("HighlightTone", "ShadowTone", "Color", "Sharpness", "NoisReduction"):
            try:
                value = int(probe[field])
            except ValueError as exc:
                raise ValueError(f"Fuji {field} must be an integer") from exc
            if value not in range(-4, 5):
                raise ValueError(f"Fuji {field} is outside the supported range")
        return normalized

    def mutate(self, frame: PhotoFrame, updates: dict[str, object]) -> FujiRecipe:
        if not frame.writable:
            raise LibrarySecurityError(frame.issue or "Ambiguous frame may not be mutated")
        candidate = self._candidate_relative(frame)
        normalized = self._validate_updates(updates)
        with (
            self._lock_for(candidate),
            self.boundary.open_fuji_profile_parent(candidate) as (directory_fd, _),
        ):
            self._publisher._validate_pinned_media(frame, directory_fd)
            self._publisher._validate_topology(
                frame,
                directory_fd,
                PurePosixPath(frame.authority_rel).name,
            )
            fp2, _fp3 = self._locate(directory_fd, frame)
            if fp2 is None:
                raise UnsupportedFujiProfileError("An existing FP2 profile is required")
            original, mode = self._read_bytes(directory_fd, fp2)
            relative = str(PurePosixPath(candidate).with_name(fp2))
            document = _FujiDocument(original, relative)
            before = document.recipe()
            if not before.editable:
                raise UnsupportedFujiProfileError("Fuji profile is not editable")
            updated = document.update(normalized)
            if updated == original:
                return before
            _FujiDocument(updated, relative)
            try:
                self._publisher._atomic_replace(
                    directory_fd,
                    fp2,
                    updated,
                    expected=original,
                    existing_mode=mode,
                )
            except XMPConflictError as exc:
                raise FujiProfileConflictError(str(exc).replace("XMP", "FP2")) from exc
            installed, _ = self._read_bytes(directory_fd, fp2)
            if installed != updated:
                raise FujiProfileConflictError("Installed FP2 changed before readback")
            return _FujiDocument(installed, relative).recipe()


def compatible_xmp_updates(recipe: FujiRecipe) -> tuple[dict[str, str], tuple[str, ...]]:
    updates = {"Exposure2012": exposure_bias_to_xmp(recipe.exposure_bias)}
    mapped = ["exposição"]
    if recipe.film_simulation == "Classic":
        updates["CameraProfile"] = CLASSIC_CHROME_PROFILE
        updates["CameraProfileDigest"] = CLASSIC_CHROME_DIGEST
        mapped.append("Classic Chrome")
    if recipe.shooting_condition and recipe.white_balance == "INVALID":
        updates["WhiteBalance"] = "As Shot"
        mapped.append("balanço de branco As Shot")
    return updates, tuple(mapped)


def compatible_fuji_updates(
    exposure: str | None,
    camera_profile: str | None,
    camera_profile_digest: str | None,
    white_balance: str | None,
) -> tuple[dict[str, str], tuple[str, ...]]:
    updates: dict[str, str] = {}
    mapped: list[str] = []
    if exposure is not None:
        updates["ExposureBias"] = exposure_bias_from_xmp(exposure)
        mapped.append("exposição")
    if camera_profile == CLASSIC_CHROME_PROFILE and camera_profile_digest == CLASSIC_CHROME_DIGEST:
        updates["FilmSimulation"] = "Classic"
        mapped.append("Classic Chrome")
    if white_balance == "As Shot":
        updates.update({"WBShootCond": "ON", "WhiteBalance": "INVALID"})
        mapped.append("balanço de branco As Shot")
    if not updates:
        raise ValueError("Lightroom XMP has no evidenced fields compatible with Fuji")
    return updates, tuple(mapped)
