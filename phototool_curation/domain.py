from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

RAW_EXTENSIONS = frozenset({".cr2", ".cr3", ".dng", ".raf"})
JPEG_EXTENSIONS = frozenset({".jpeg", ".jpg"})
XMP_EXTENSION = ".xmp"


class Flag(StrEnum):
    PICK = "pick"
    UNFLAGGED = "unflagged"
    REJECT = "reject"
    UNKNOWN = "unknown"


class FlagStatus(StrEnum):
    CANONICAL = "canonical"
    COMPATIBLE = "compatible"
    UNAVAILABLE = "unavailable"


MUTABLE_FLAGS = frozenset({Flag.PICK, Flag.UNFLAGGED, Flag.REJECT})
SUPPORTED_LABELS = (None, "Red", "Yellow", "Green")


@dataclass(frozen=True, slots=True)
class EditorialState:
    flag: Flag = Flag.UNFLAGGED
    flag_status: FlagStatus = FlagStatus.CANONICAL
    flag_error: str | None = None
    good: bool | None = None
    good_error: str | None = None
    rating: int = 0
    label: str | None = None
    version: str = "missing"
    keywords: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PhotoMetadata:
    captured_at: str | None = None
    camera_make: str | None = None
    camera_model: str | None = None
    lens: str | None = None
    focal_length: float | None = None
    aperture: float | None = None
    exposure_seconds: float | None = None
    iso: int | None = None
    latitude: float | None = None
    longitude: float | None = None
    width: int | None = None
    height: int | None = None
    status: str = "missing"
    error: str | None = None

    @property
    def camera(self) -> str | None:
        if self.camera_make and self.camera_model:
            if self.camera_model.casefold().startswith(self.camera_make.casefold()):
                return self.camera_model
            return f"{self.camera_make} {self.camera_model}"
        return self.camera_model or self.camera_make

    @property
    def has_values(self) -> bool:
        return any(
            value is not None
            for value in (
                self.captured_at,
                self.camera_make,
                self.camera_model,
                self.lens,
                self.focal_length,
                self.aperture,
                self.exposure_seconds,
                self.iso,
                self.latitude,
                self.longitude,
                self.width,
                self.height,
            )
        )


@dataclass(frozen=True, slots=True)
class PhotoFrame:
    id: str
    folder: str
    stem: str
    authority_rel: str
    raw_rel: str | None
    jpeg_rel: str | None
    source_device: int
    source_inode: int
    source_version: str
    preview_device: int
    preview_inode: int
    preview_version: str
    preview_width: int = 3
    preview_height: int = 2
    metadata: PhotoMetadata = field(default_factory=PhotoMetadata)
    editorial: EditorialState = field(default_factory=EditorialState)
    writable: bool = True
    issue: str | None = None

    @property
    def preview_orientation(self) -> str:
        ratio = self.preview_width / self.preview_height
        if ratio >= 2:
            return "panorama"
        if ratio > 1.08:
            return "landscape"
        if ratio < 0.92:
            return "portrait"
        return "square"

    @property
    def preview_rel(self) -> str:
        if self.jpeg_rel is not None:
            return self.jpeg_rel
        if self.raw_rel is not None:
            return self.raw_rel
        raise ValueError("A photo frame must have a RAW or JPEG source")

    @property
    def display_name(self) -> str:
        source = self.raw_rel or self.jpeg_rel
        if source is None:
            return self.stem
        return source.rsplit("/", 1)[-1]
