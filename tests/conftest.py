from __future__ import annotations

from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image


@pytest.fixture
def jpeg_bytes() -> bytes:
    stream = BytesIO()
    Image.new("RGB", (64, 48), (142, 82, 45)).save(stream, format="JPEG")
    return stream.getvalue()


@pytest.fixture
def excessive_dimension_jpeg(jpeg_bytes: bytes) -> bytes:
    data = bytearray(jpeg_bytes)
    marker = data.find(b"\xff\xc0")
    assert marker >= 0
    data[marker + 5 : marker + 7] = (65_535).to_bytes(2, "big")
    data[marker + 7 : marker + 9] = (65_535).to_bytes(2, "big")
    result = bytes(data)
    with pytest.raises(Image.DecompressionBombError):
        Image.open(BytesIO(result))
    return result


@pytest.fixture
def library_paths(tmp_path: Path) -> tuple[Path, Path]:
    library = tmp_path / "library"
    cache = tmp_path / "cache"
    library.mkdir()
    cache.mkdir()
    return library, cache
