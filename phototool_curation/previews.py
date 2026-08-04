from __future__ import annotations

import hashlib
import os
import secrets
import stat
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import rawpy
from PIL import Image, UnidentifiedImageError

from .domain import JPEG_EXTENSIONS, RAW_EXTENSIONS, PhotoFrame
from .library import (
    CacheBoundary,
    LibraryBoundary,
    LibrarySecurityError,
    media_identity_version,
)


class PreviewError(RuntimeError):
    """A safe preview could not be produced from the authoritative media."""


@dataclass(frozen=True, slots=True)
class PreviewSource:
    descriptor: int
    size: int
    media_type: str
    cache_path: Path | None = None


class PreviewService:
    _FILE_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    _MAX_PREVIEW_DIMENSION = 16_384
    _MAX_PREVIEW_PIXELS = 64 * 1024 * 1024

    def __init__(self, boundary: LibraryBoundary, cache: CacheBoundary):
        self.boundary = boundary
        self.cache = cache
        try:
            os.mkdir("previews", mode=0o700, dir_fd=cache.descriptor)
        except FileExistsError:
            pass
        try:
            self._preview_descriptor = os.open(
                "previews", LibraryBoundary._DIRECTORY_FLAGS, dir_fd=cache.descriptor
            )
            self.preview_directory = Path(os.readlink(f"/proc/self/fd/{self._preview_descriptor}"))
        except OSError as exc:
            raise LibrarySecurityError("Could not safely pin the preview cache") from exc

    def __del__(self):
        descriptor = getattr(self, "_preview_descriptor", None)
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
            self._preview_descriptor = None

    @staticmethod
    def _validate_preview_identity(
        frame: PhotoFrame, descriptor: int, metadata: os.stat_result
    ) -> None:
        if (metadata.st_dev, metadata.st_ino) != (
            frame.preview_device,
            frame.preview_inode,
        ) or media_identity_version(metadata) != frame.preview_version:
            os.close(descriptor)
            raise LibrarySecurityError("Preview source changed after indexing")

    def open_preview(self, frame: PhotoFrame) -> PreviewSource:
        if frame.jpeg_rel is not None:
            descriptor, metadata = self.boundary.open_existing_descriptor(
                frame.jpeg_rel, JPEG_EXTENSIONS
            )
            self._validate_preview_identity(frame, descriptor, metadata)
            return PreviewSource(descriptor, metadata.st_size, "image/jpeg")
        if frame.raw_rel is None:
            raise PreviewError("Frame has no preview source")
        raw_descriptor, metadata = self.boundary.open_existing_descriptor(
            frame.raw_rel, RAW_EXTENSIONS
        )
        self._validate_preview_identity(frame, raw_descriptor, metadata)
        try:
            cache_name = self._raw_thumbnail(raw_descriptor, metadata, frame.raw_rel)
        finally:
            os.close(raw_descriptor)
        descriptor, size = self._open_cached_preview(cache_name)
        return PreviewSource(
            descriptor,
            size,
            "image/jpeg",
            cache_path=self.preview_directory / cache_name,
        )

    def _raw_thumbnail(self, raw_descriptor: int, metadata: os.stat_result, relative: str) -> str:
        cache_key = hashlib.sha256(
            (
                f"raw-thumb-v2\x00{relative}\x00{metadata.st_dev}\x00{metadata.st_ino}"
                f"\x00{metadata.st_size}\x00{metadata.st_mtime_ns}\x00{metadata.st_ctime_ns}"
            ).encode()
        ).hexdigest()
        destination = f"{cache_key}.jpg"
        if self._valid_cached_jpeg(destination):
            return destination

        try:
            with rawpy.imread(f"/proc/self/fd/{raw_descriptor}") as raw:
                thumbnail = raw.extract_thumb()
            if thumbnail.format is rawpy.ThumbFormat.JPEG:
                data = bytes(thumbnail.data)
                self._validate_jpeg_bytes(data)
                self._atomic_cache_write(destination, data=data)
            elif thumbnail.format is rawpy.ThumbFormat.BITMAP:
                image = self._bitmap_image(thumbnail.data)
                self._atomic_cache_write(destination, image=image)
            else:
                raise PreviewError("RAW file has no supported embedded thumbnail")
        except Image.DecompressionBombError as exc:
            raise PreviewError(
                "Embedded RAW thumbnail dimensions exceed the preview limit"
            ) from exc
        except (rawpy.LibRawError, OSError, ValueError, UnidentifiedImageError) as exc:
            raise PreviewError(f"Could not extract embedded RAW thumbnail: {exc}") from exc
        return destination

    @classmethod
    def _validate_dimensions(cls, width: object, height: object) -> None:
        if (
            type(width) is not int
            or type(height) is not int
            or width <= 0
            or height <= 0
            or width > cls._MAX_PREVIEW_DIMENSION
            or height > cls._MAX_PREVIEW_DIMENSION
            or width * height > cls._MAX_PREVIEW_PIXELS
        ):
            raise PreviewError("Embedded RAW thumbnail dimensions exceed the preview limit")

    @classmethod
    def _validate_jpeg_bytes(cls, data: bytes) -> None:
        if len(data) > 64 * 1024 * 1024:
            raise PreviewError("Embedded RAW thumbnail exceeds the preview size limit")
        try:
            with Image.open(BytesIO(data)) as image:
                if image.format != "JPEG":
                    raise PreviewError("Embedded RAW thumbnail is not JPEG")
                cls._validate_dimensions(*image.size)
                image.verify()
        except Image.DecompressionBombError as exc:
            raise PreviewError(
                "Embedded RAW thumbnail dimensions exceed the preview limit"
            ) from exc

    @classmethod
    def _bitmap_image(cls, data: object) -> Image.Image:
        shape = getattr(data, "shape", None)
        if not isinstance(shape, tuple) or len(shape) < 2:
            raise PreviewError("Embedded RAW bitmap has invalid dimensions")
        try:
            height = int(shape[0])
            width = int(shape[1])
        except (TypeError, ValueError, OverflowError) as exc:
            raise PreviewError("Embedded RAW bitmap has invalid dimensions") from exc
        cls._validate_dimensions(width, height)
        try:
            image = Image.fromarray(data)
        except (AttributeError, TypeError, ValueError) as exc:
            raise PreviewError("Embedded RAW bitmap could not be decoded") from exc
        cls._validate_dimensions(*image.size)
        return image

    def _open_cached_preview(self, filename: str) -> tuple[int, int]:
        try:
            descriptor = os.open(filename, self._FILE_FLAGS, dir_fd=self._preview_descriptor)
        except OSError as exc:
            raise PreviewError("Cached preview is missing or unsafe") from exc
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            os.close(descriptor)
            raise PreviewError("Cached preview is not a regular file")
        return descriptor, metadata.st_size

    def _valid_cached_jpeg(self, filename: str) -> bool:
        try:
            descriptor, _ = self._open_cached_preview(filename)
        except PreviewError:
            return False
        try:
            with os.fdopen(descriptor, "rb") as stream, Image.open(stream) as image:
                if image.format != "JPEG":
                    return False
                self._validate_dimensions(*image.size)
                image.verify()
        except (Image.DecompressionBombError, OSError, PreviewError, UnidentifiedImageError):
            return False
        return True

    def _atomic_cache_write(
        self, destination: str, *, data: bytes | None = None, image: Image.Image | None = None
    ) -> None:
        temporary = f".{destination}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        descriptor = os.open(temporary, flags, 0o600, dir_fd=self._preview_descriptor)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                if data is not None:
                    stream.write(data)
                elif image is not None:
                    image.save(stream, format="JPEG", quality=92)
                else:
                    raise ValueError("Preview cache write has no image data")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(
                temporary,
                destination,
                src_dir_fd=self._preview_descriptor,
                dst_dir_fd=self._preview_descriptor,
            )
            os.fsync(self._preview_descriptor)
        except BaseException:
            try:
                os.unlink(temporary, dir_fd=self._preview_descriptor)
            except OSError:
                pass
            raise
