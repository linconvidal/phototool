from __future__ import annotations

from fasthtml.common import Svg, ft

from .domain import Flag

_ICON_SHAPES: dict[str, tuple[tuple[str, dict[str, str]], ...]] = {
    "arrow-right": (("path", {"d": "M5 12h14M13 6l6 6-6 6"}),),
    "check": (("path", {"d": "m5 12 4 4L19 6"}),),
    "chevron-left": (("path", {"d": "m15 18-6-6 6-6"}),),
    "chevron-right": (("path", {"d": "m9 18 6-6-6-6"}),),
    "grid": (
        ("rect", {"x": "4", "y": "4", "width": "6", "height": "6", "rx": "1"}),
        ("rect", {"x": "14", "y": "4", "width": "6", "height": "6", "rx": "1"}),
        ("rect", {"x": "4", "y": "14", "width": "6", "height": "6", "rx": "1"}),
        ("rect", {"x": "14", "y": "14", "width": "6", "height": "6", "rx": "1"}),
    ),
    "adjustments": (
        ("path", {"d": "M4 7h10M18 7h2"}),
        ("circle", {"cx": "16", "cy": "7", "r": "2"}),
        ("path", {"d": "M4 17h2M10 17h10"}),
        ("circle", {"cx": "8", "cy": "17", "r": "2"}),
    ),
    "calendar": (
        ("path", {"d": "M7 3v3M17 3v3"}),
        ("rect", {"x": "4", "y": "5", "width": "16", "height": "16", "rx": "3"}),
        ("path", {"d": "M4 10h16M8 14h3M13 14h3M8 17h3"}),
    ),
    "camera": (
        (
            "path",
            {
                "d": "M4 8.5A2.5 2.5 0 0 1 6.5 6h2.1l1.3-2h4.2l1.3 2h2.1A2.5 2.5 0 0 1 20 8.5v8A2.5 2.5 0 0 1 17.5 19h-11A2.5 2.5 0 0 1 4 16.5Z"
            },
        ),
        ("circle", {"cx": "12", "cy": "12.5", "r": "3.4"}),
        ("path", {"d": "M7.5 9h.01"}),
    ),
    "lens": (
        ("circle", {"cx": "11", "cy": "11", "r": "6"}),
        ("path", {"d": "m15.5 15.5 4 4"}),
        ("path", {"d": "M8.5 8.5h5v5h-5Z"}),
    ),
    "pin": (
        ("path", {"d": "M12 21s6-5.6 6-11a6 6 0 0 0-12 0c0 5.4 6 11 6 11Z"}),
        ("circle", {"cx": "12", "cy": "10", "r": "2"}),
    ),
    "pin-off": (
        ("path", {"d": "M12 21s6-5.6 6-11a6 6 0 0 0-9.4-4.9"}),
        ("path", {"d": "M6.3 8.3A6.8 6.8 0 0 0 6 10c0 5.4 6 11 6 11"}),
        ("path", {"d": "M4 4l16 16"}),
    ),
    "search": (
        ("circle", {"cx": "11", "cy": "11", "r": "6"}),
        ("path", {"d": "m15.5 15.5 4 4"}),
    ),
    "refresh": (
        ("path", {"d": "M20 11a8 8 0 0 0-14.9-4M4 4v5h5"}),
        ("path", {"d": "M4 13a8 8 0 0 0 14.9 4M20 20v-5h-5"}),
    ),
    "settings": (
        ("circle", {"cx": "12", "cy": "12", "r": "3"}),
        (
            "path",
            {
                "d": "M19.4 15a1.7 1.7 0 0 0 .3 1.9l.1.1-2.8 2.8-.1-.1a1.7 1.7 0 0 0-1.9-.3 1.7 1.7 0 0 0-1 1.6v.2h-4V21a1.7 1.7 0 0 0-1-1.6 1.7 1.7 0 0 0-1.9.3l-.1.1L4.2 17l.1-.1a1.7 1.7 0 0 0 .3-1.9A1.7 1.7 0 0 0 3 14H2.8v-4H3a1.7 1.7 0 0 0 1.6-1 1.7 1.7 0 0 0-.3-1.9L4.2 7 7 4.2l.1.1A1.7 1.7 0 0 0 9 4.6 1.7 1.7 0 0 0 10 3v-.2h4V3a1.7 1.7 0 0 0 1 1.6 1.7 1.7 0 0 0 1.9-.3l.1-.1L19.8 7l-.1.1a1.7 1.7 0 0 0-.3 1.9 1.7 1.7 0 0 0 1.6 1h.2v4H21a1.7 1.7 0 0 0-1.6 1Z"
            },
        ),
    ),
    "star": (
        ("path", {"d": "m12 2.8 2.8 5.7 6.2.9-4.5 4.4 1.1 6.2-5.6-3-5.6 3 1.1-6.2L3 9.4l6.2-.9Z"}),
    ),
    "star-off": (
        ("path", {"d": "m12 2.8 2.8 5.7 6.2.9-4.5 4.4 1.1 6.2-5.6-3-5.6 3 1.1-6.2L3 9.4l6.2-.9Z"}),
        ("path", {"d": "M4 4l16 16"}),
    ),
    "tag": (
        (
            "path",
            {
                "d": "M4 5.5V11l8.7 8.7a2.2 2.2 0 0 0 3.1 0l3.9-3.9a2.2 2.2 0 0 0 0-3.1L11 4H5.5A1.5 1.5 0 0 0 4 5.5Z"
            },
        ),
        ("circle", {"cx": "8", "cy": "8", "r": "1.4"}),
    ),
    "x": (
        ("path", {"d": "M6 6l12 12"}),
        ("path", {"d": "M18 6 6 18"}),
    ),
}

_FLAG_SHAPES: dict[Flag, tuple[tuple[str, dict[str, str]], ...]] = {
    Flag.PICK: (
        ("path", {"d": "M5 21V4"}),
        ("path", {"d": "M5 5h11l-2 4 2 4H5Z", "class": "flag-surface"}),
        ("path", {"d": "m8 9 2 2 3-4"}),
    ),
    Flag.UNFLAGGED: (
        ("path", {"d": "M5 21V4"}),
        ("path", {"d": "M5 5h11l-2 4 2 4H5Z"}),
        ("path", {"d": "m8 12 6-6"}),
    ),
    Flag.REJECT: (
        ("path", {"d": "M5 21V4"}),
        ("path", {"d": "M5 5h11l-2 4 2 4H5Z", "class": "flag-surface"}),
        ("path", {"d": "m8.5 7.5 4 4m0-4-4 4"}),
    ),
}


def _svg(shapes: tuple[tuple[str, dict[str, str]], ...], *, cls: str = ""):
    return Svg(
        *[ft(tag, **attributes) for tag, attributes in shapes],
        viewBox="0 0 24 24",
        cls=f"icon {cls}".strip(),
        aria_hidden="true",
        focusable="false",
    )


def icon(name: str, *, cls: str = ""):
    return _svg(_ICON_SHAPES[name], cls=cls)


def flag_icon(flag: Flag, *, cls: str = ""):
    return _svg(_FLAG_SHAPES[flag], cls=f"flag-icon flag-{flag.value} {cls}".strip())


def star_strip(rating: int, *, cls: str = "", filled_only: bool = False):
    positions = range(1, rating + 1) if filled_only else range(1, 6)
    return ft(
        "span",
        *[
            icon("star", cls="star is-filled" if position <= rating else "star")
            for position in positions
        ],
        cls=f"star-strip {cls}".strip(),
        aria_hidden="true",
    )


def label_swatch(label: str | None, *, cls: str = ""):
    swatch_class = f"swatch swatch-{(label or 'none').casefold()} {cls}".strip()
    shapes: tuple[tuple[str, dict[str, str]], ...] = (
        ("circle", {"cx": "12", "cy": "12", "r": "7", "class": "swatch-surface"}),
    )
    if label is None:
        shapes += (("path", {"d": "M7 17 17 7"}),)
    return _svg(shapes, cls=swatch_class)
