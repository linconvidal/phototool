from __future__ import annotations

import hashlib
import ipaddress
import logging
import os
import secrets
import sqlite3
from calendar import monthrange
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from fasthtml.common import (
    H1,
    H2,
    A,
    Button,
    Dd,
    Div,
    Dl,
    Dt,
    Form,
    Header,
    Img,
    Input,
    Label,
    Link,
    Main,
    Option,
    P,
    Script,
    Section,
    Select,
    Small,
    Span,
    Time,
    Title,
    fast_app,
    ft,
    to_xml,
)
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)

from .batch import (
    BatchCurator,
    BatchMode,
    BatchPlan,
    KeywordAction,
    normalize_batch_keywords,
    parse_photo_ids,
)
from .batch_ui import batch_mode_button, batch_result_panel, batch_select_button, batch_workspace
from .domain import MUTABLE_FLAGS, EditorialState, Flag, FlagStatus, PhotoFrame
from .fuji import (
    DYNAMIC_RANGES,
    EXPOSURE_BIASES,
    FILM_SIMULATIONS,
    GRAIN_EFFECTS,
    FujiProfileConflictError,
    FujiProfileError,
    FujiProfileStore,
    MalformedFujiProfileError,
    UnsupportedFujiProfileError,
    compatible_fuji_updates,
    compatible_xmp_updates,
    exposure_bias_to_decimal,
)
from .icons import flag_icon, icon, label_swatch, star_strip
from .library import (
    CacheConfigurationError,
    CurationIndex,
    DateFilterOptions,
    FrameQuery,
    LibraryBoundary,
    LibrarySecurityError,
    prepare_cache_directory,
)
from .previews import PreviewError, PreviewService
from .reconciliation import IndexReconciler, ReconciliationStatus, SyncResult, SyncSummaryStore
from .xmp import (
    DevelopSettings,
    MalformedXMPError,
    UnsupportedXMPError,
    XMPConflictError,
    XMPError,
    XMPStore,
    normalize_keyword,
)

PAGE_SIZE = 24
MAX_GALLERY_PAGE = 10_000
# The batch form carries the whole selection in one hidden field (~27 bytes per photo id, so
# 16 MiB holds ~620k photos). This cap only bounds one request body; it never shapes the selection.
MAX_BATCH_BODY_BYTES = 16 * 1024 * 1024
STATIC_DIRECTORY = Path(__file__).parent / "static"
LOGGER = logging.getLogger(__name__)
_SHORT_MONTHS_PT_BR = (
    "jan",
    "fev",
    "mar",
    "abr",
    "mai",
    "jun",
    "jul",
    "ago",
    "set",
    "out",
    "nov",
    "dez",
)


def _asset_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def _versioned_asset_url(name: str, digest: str) -> str:
    return f"/asset/{name}?v={digest}"


def _asset_cache_headers(expected_digest: str, requested_digest: str | None) -> dict[str, str]:
    headers = {"ETag": f'"{expected_digest}"'}
    if requested_digest == expected_digest:
        headers["Cache-Control"] = "public, max-age=31536000, immutable"
    else:
        headers["Cache-Control"] = "no-cache, max-age=0, must-revalidate"
    return headers


def _year_range(year: int) -> tuple[str, str]:
    return f"{year:04d}-01-01", f"{year:04d}-12-31"


def _month_range(year: int, month: int) -> tuple[str, str]:
    last_day = monthrange(year, month)[1]
    return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last_day:02d}"


def _day_range(year: int, month: int, day: int) -> tuple[str, str]:
    value = f"{year:04d}-{month:02d}-{day:02d}"
    return value, value


def _date_selection(query: FrameQuery) -> tuple[str, int | None, int | None, int | None]:
    if not query.start_date or not query.end_date:
        return "interval" if query.start_date or query.end_date else "none", None, None, None
    try:
        start = date.fromisoformat(query.start_date)
        end = date.fromisoformat(query.end_date)
    except ValueError:
        return "interval", None, None, None
    if start == end:
        return "day", start.year, start.month, start.day
    if start.day == 1 and start.year == end.year and start.month == end.month:
        expected_start, expected_end = _month_range(start.year, start.month)
        if query.start_date == expected_start and query.end_date == expected_end:
            return "month", start.year, start.month, None
    if start.month == 1 and start.day == 1 and start.year == end.year:
        expected_start, expected_end = _year_range(start.year)
        if query.start_date == expected_start and query.end_date == expected_end:
            return "year", start.year, None, None
    return "interval", None, None, None


def _month_short_name(month: int) -> str:
    return _SHORT_MONTHS_PT_BR[month - 1]


def _date_range_label(start: str | None, end: str | None) -> str:
    if start and end:
        return f"{start} – {end}"
    if start:
        return f"Desde {start}"
    if end:
        return f"Até {end}"
    return "Todo o arquivo"


def _host_without_port(value: str) -> str | None:
    value = value.strip()
    if value.startswith("["):
        closing = value.find("]")
        if closing < 0:
            return None
        remainder = value[closing + 1 :]
        if remainder and (not remainder.startswith(":") or not remainder[1:].isdigit()):
            return None
        try:
            return ipaddress.ip_address(value[1:closing]).compressed.casefold()
        except ValueError:
            return None
    try:
        return ipaddress.ip_address(value).compressed.casefold()
    except ValueError:
        pass
    if value.count(":") > 1:
        return None
    host, separator, port = value.rpartition(":")
    if separator:
        if not port.isdigit():
            return None
        value = host
    return value.casefold() or None


class ExactHostMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, allowed_hosts: tuple[str, ...]):
        super().__init__(app)
        self.allowed_hosts = {
            normalized
            for host in allowed_hosts
            if (normalized := _host_without_port(host)) is not None
        }

    async def dispatch(self, request: Request, call_next):
        host = _host_without_port(request.headers.get("host", ""))
        if host not in self.allowed_hosts:
            return PlainTextResponse("Invalid host header", status_code=400)
        return await call_next(request)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self'; script-src 'self' 'unsafe-eval'; "
            "style-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if response.headers.get("content-type", "").startswith("text/html"):
            response.headers["Cache-Control"] = "no-store"
        return response


def _query_url(path: str, **parameters: object) -> str:
    values = {key: value for key, value in parameters.items() if value is not None}
    return f"{path}?{urlencode(values)}" if values else path


def _bounded_text(value: str | None, maximum: int) -> str | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    return text[:maximum]


def _date_param(value: str | None) -> str | None:
    text = _bounded_text(value, 10)
    if text is None:
        return None
    try:
        date.fromisoformat(text)
    except ValueError:
        return None
    return text


def _gallery_query_from_params(params) -> tuple[FrameQuery, int] | PlainTextResponse:
    page_value = _bounded_text(params.get("page", "1"), 32)
    if page_value is None or not page_value.isdecimal():
        return PlainTextResponse("Invalid page", status_code=400)
    try:
        page = int(page_value)
    except ValueError:
        return PlainTextResponse("Invalid page", status_code=400)
    if page < 1 or page > MAX_GALLERY_PAGE:
        return PlainTextResponse("Invalid page", status_code=400)

    flag = _bounded_text(params.get("flag"), 24)
    if flag is not None and flag not in {flag_value.value for flag_value in MUTABLE_FLAGS}:
        return PlainTextResponse("Invalid flag filter", status_code=400)
    gps = _bounded_text(params.get("gps"), 16)
    if gps is not None and gps not in {"present", "missing"}:
        return PlainTextResponse("Invalid GPS filter", status_code=400)
    min_rating_value = _bounded_text(params.get("min_rating"), 1)
    min_rating = None
    if min_rating_value is not None:
        try:
            min_rating = int(min_rating_value)
        except ValueError:
            return PlainTextResponse("Invalid rating filter", status_code=400)
        if min_rating not in range(6):
            return PlainTextResponse("Invalid rating filter", status_code=400)

    raw_keyword = params.get("keyword")
    keyword = None
    if raw_keyword is not None and raw_keyword.strip():
        try:
            keyword = normalize_keyword(raw_keyword)
        except ValueError:
            return PlainTextResponse("Invalid keyword filter", status_code=400)

    return (
        FrameQuery(
            search=_bounded_text(params.get("q"), 120),
            keyword=keyword,
            start_date=_date_param(params.get("start")),
            end_date=_date_param(params.get("end")),
            flag=flag,
            camera=_bounded_text(params.get("camera"), 256),
            lens=_bounded_text(params.get("lens"), 256),
            min_rating=min_rating,
            gps=gps,
        ),
        page,
    )


def _gallery_parameters(query: FrameQuery, *, page: int | None = None) -> dict[str, object]:
    values: dict[str, object] = {}
    if query.search:
        values["q"] = query.search
    if query.keyword:
        values["keyword"] = query.keyword
    if query.start_date:
        values["start"] = query.start_date
    if query.end_date:
        values["end"] = query.end_date
    if query.flag:
        values["flag"] = query.flag
    if query.camera:
        values["camera"] = query.camera
    if query.lens:
        values["lens"] = query.lens
    if query.min_rating is not None:
        values["min_rating"] = query.min_rating
    if query.gps:
        values["gps"] = query.gps
    if page is not None and page > 1:
        values["page"] = page
    return values


def _gallery_url(query: FrameQuery, *, page: int | None = None) -> str:
    return _query_url("/", **_gallery_parameters(query, page=page))


def _filter_count(query: FrameQuery) -> int:
    count = 0
    if query.search:
        count += 1
    if query.keyword:
        count += 1
    if query.start_date or query.end_date:
        count += 1
    for value in (query.flag, query.camera, query.lens, query.min_rating, query.gps):
        if value is not None:
            count += 1
    return count


def _filter_url_without(query: FrameQuery, *keys: str) -> str:
    parameters = _gallery_parameters(query)
    for key in keys:
        parameters.pop(key, None)
    return _query_url("/", **parameters)


def _photo_url(photo_id: str, query: FrameQuery, *, page: int | None = None) -> str:
    return _query_url(f"/photo/{photo_id}", **_gallery_parameters(query, page=page))


def _post_url(path: str, query: FrameQuery, *, page: int | None = None) -> str:
    return _query_url(path, **_gallery_parameters(query, page=page))


def _state_words(state: EditorialState) -> str:
    flag = {
        Flag.PICK: "Pick",
        Flag.UNFLAGGED: "Sem flag",
        Flag.REJECT: "Reject",
        Flag.UNKNOWN: "Flag indisponível",
    }[state.flag]
    label = {None: "sem cor", "Red": "vermelho", "Yellow": "amarelo", "Green": "verde"}[state.label]
    stars = "1 estrela" if state.rating == 1 else f"{state.rating} estrelas"
    return f"{flag}, {stars}, {label}"


def _keyword_display(value: str) -> str:
    return value.replace("|", " › ")


def _batch_form_value(fields: dict[str, list[str]], name: str) -> str:
    values = fields.get(name, [])
    if len(values) != 1:
        raise ValueError(f"Campo ausente ou repetido: {name}")
    return values[0]


def _batch_mode(fields: dict[str, list[str]], field: str) -> BatchMode:
    try:
        return BatchMode(_batch_form_value(fields, f"{field}_mode"))
    except ValueError as exc:
        raise ValueError(f"Modo inválido para {field}") from exc


def _batch_plan_from_fields(fields: dict[str, list[str]]) -> BatchPlan:
    flag_mode = _batch_mode(fields, "flag")
    rating_mode = _batch_mode(fields, "rating")
    label_mode = _batch_mode(fields, "label")
    keywords_mode = _batch_mode(fields, "keywords")
    fuji_mode = _batch_mode(fields, "fuji")
    hdr_mode = _batch_mode(fields, "hdr")

    flag_value = (
        Flag(_batch_form_value(fields, "flag_value")) if flag_mode is BatchMode.SET else None
    )
    rating_value = (
        int(_batch_form_value(fields, "rating_value")) if rating_mode is BatchMode.SET else None
    )
    label_value = _batch_form_value(fields, "label_value") if label_mode is BatchMode.SET else None
    keyword_action = None
    keywords: tuple[str, ...] = ()
    if keywords_mode is BatchMode.SET:
        keyword_action = KeywordAction(_batch_form_value(fields, "keyword_action"))
        keywords = normalize_batch_keywords(fields.get("keyword", []), keyword_action)

    fuji_updates: tuple[tuple[str, str], ...] = ()
    if fuji_mode is BatchMode.SET:
        fuji_updates = (
            ("FilmSimulation", _batch_form_value(fields, "fuji_film_simulation")),
            ("ExposureBias", _batch_form_value(fields, "fuji_exposure_bias")),
            ("DynamicRange", _batch_form_value(fields, "fuji_dynamic_range")),
        )

    hdr_updates: tuple[tuple[str, object | None], ...] = ()
    if hdr_mode is BatchMode.SET:
        hdr_updates = (
            ("HDREditMode", "1"),
            ("HDRMaxValue", _batch_form_value(fields, "hdr_max_value")),
            ("SDRBrightness", _batch_form_value(fields, "sdr_brightness")),
            ("SDRContrast", _batch_form_value(fields, "sdr_contrast")),
            ("SDRClarity", _batch_form_value(fields, "sdr_clarity")),
            ("SDRHighlights", _batch_form_value(fields, "sdr_highlights")),
            ("SDRShadows", _batch_form_value(fields, "sdr_shadows")),
            ("SDRWhites", _batch_form_value(fields, "sdr_whites")),
            ("SDRBlend", _batch_form_value(fields, "sdr_blend")),
        )

    return BatchPlan(
        flag_mode=flag_mode,
        flag_value=flag_value,
        rating_mode=rating_mode,
        rating_value=rating_value,
        label_mode=label_mode,
        label_value=label_value,
        keywords_mode=keywords_mode,
        keyword_action=keyword_action,
        keywords=keywords,
        fuji_mode=fuji_mode,
        fuji_updates=fuji_updates,
        hdr_mode=hdr_mode,
        hdr_updates=hdr_updates,
    )


def _icon_button_content(name: str, label: str):
    return icon(name), Span(label, cls="sr-only")


def _card_state(state: EditorialState):
    indicators = []
    if state.flag in {Flag.PICK, Flag.REJECT}:
        indicators.append(flag_icon(state.flag))
    elif state.flag is Flag.UNKNOWN:
        indicators.append(icon("x", cls="card-state-error"))
    if state.rating:
        indicators.append(star_strip(state.rating, filled_only=True))
    if state.label is not None:
        indicators.append(label_swatch(state.label))
    if not indicators:
        return None
    return Div(
        *indicators,
        cls="card-state",
        aria_label=_state_words(state),
    )


def _compact_number(value: float) -> str:
    return f"{value:.4f}".rstrip("0").rstrip(".")


def _exposure_label(seconds: float) -> str:
    if seconds < 1:
        denominator = round(1 / seconds)
        if denominator > 0 and abs(seconds - 1 / denominator) < 0.00001:
            return f"1/{denominator} s"
    return f"{_compact_number(seconds)} s"


def _metadata_panel(frame: PhotoFrame):
    metadata = frame.metadata
    entries = []
    if metadata.captured_at is not None:
        entries.append(
            (
                "Capturada",
                Time(metadata.captured_at.replace("T", " ", 1), datetime=metadata.captured_at),
            )
        )
    if metadata.camera is not None:
        entries.append(("Câmera", metadata.camera))
    if metadata.lens is not None:
        entries.append(("Lente", metadata.lens))
    if metadata.focal_length is not None:
        entries.append(("Distância focal", f"{_compact_number(metadata.focal_length)} mm"))
    if metadata.aperture is not None:
        entries.append(("Abertura", f"f/{_compact_number(metadata.aperture)}"))
    if metadata.exposure_seconds is not None:
        entries.append(("Velocidade", _exposure_label(metadata.exposure_seconds)))
    if metadata.iso is not None:
        entries.append(("ISO", str(metadata.iso)))
    if metadata.width is not None and metadata.height is not None:
        entries.append(("Dimensões", f"{metadata.width} × {metadata.height}"))
    if metadata.latitude is not None and metadata.longitude is not None:
        latitude = f"{metadata.latitude:.6f}"
        longitude = f"{metadata.longitude:.6f}"
        map_url = (
            "https://www.openstreetmap.org/"
            f"?mlat={latitude}&mlon={longitude}#map=16/{latitude}/{longitude}"
        )
        entries.append(
            (
                "Localização",
                A(
                    f"{latitude}, {longitude}",
                    href=map_url,
                    target="_blank",
                    rel="noreferrer",
                    title="Abrir coordenadas no OpenStreetMap",
                ),
            )
        )
    if not entries:
        return None
    return Section(
        H2("Metadata"),
        Dl(*[Div(Dt(label), Dd(value)) for label, value in entries]),
        cls="photo-metadata",
        data_metadata_status=metadata.status,
    )


def _folder_form(folders: list[tuple[str, int]], selected: str):
    return Form(
        Label("Pasta ou mês", _for="folder", cls="sr-only"),
        Select(
            *[
                Option(
                    f"{folder} ({count})",
                    value=folder,
                    selected=folder == selected,
                )
                for folder, count in folders
            ],
            id="folder",
            name="folder",
        ),
        Button(
            *_icon_button_content("arrow-right", "Abrir pasta"),
            type="submit",
            cls="icon-button folder-open",
            aria_label="Abrir pasta",
            title="Abrir pasta",
        ),
        method="get",
        action="/",
        cls="folder-nav",
    )


def _empty_state(query: FrameQuery):
    has_filters = _filter_count(query) > 0
    return Section(
        icon("grid", cls="empty-icon"),
        H2("Nenhuma fotografia encontrada" if has_filters else "Nenhuma fotografia disponível"),
        P(
            "Ajuste ou limpe os filtros para voltar à galeria."
            if has_filters
            else "Abra as configurações para sincronizar a biblioteca."
        ),
        A(
            "Limpar filtros" if has_filters else "Abrir configurações",
            href="/" if has_filters else "/settings",
            cls="button empty-action",
        ),
        cls="empty-state",
    )


def _site_header(title: str, destination: str, icon_name: str, label: str):
    return Header(
        H1(title),
        ft(
            "nav",
            A(
                icon(icon_name),
                Span(label, cls="sr-only"),
                href=destination,
                cls="header-nav-button",
                aria_label=label,
                title=label,
            ),
            aria_label="Navegação principal",
        ),
        cls="site-header",
    )


def create_curation_app(
    library_root: Path | str,
    cache_dir: Path | str,
    *,
    write_enabled: bool = False,
    allowed_hosts: tuple[str, ...] = ("testserver", "127.0.0.1", "localhost", "[::1]"),
    csrf_token: str | None = None,
):
    boundary = LibraryBoundary(library_root)
    cache_boundary = prepare_cache_directory(cache_dir, boundary)
    index = CurationIndex(
        cache_boundary.database_path,
        library_identity=boundary.identity,
    )
    summary_store = SyncSummaryStore(cache_boundary.descriptor)
    reconciler = IndexReconciler(boundary, index, summary_store=summary_store)
    xmp_store = XMPStore(boundary)
    fuji_store = FujiProfileStore(boundary)
    batch_curator = BatchCurator(index, xmp_store, fuji_store)
    previews = PreviewService(boundary, cache_boundary)
    csrf = csrf_token or secrets.token_urlsafe(32)
    asset_versions = {
        "style": _asset_digest(STATIC_DIRECTORY / "app.css"),
        "app": _asset_digest(STATIC_DIRECTORY / "app.js"),
    }
    asset_urls = {
        name: _versioned_asset_url(name, digest) for name, digest in asset_versions.items()
    }

    middleware = (
        Middleware(ExactHostMiddleware, allowed_hosts=allowed_hosts),
        Middleware(SecurityHeadersMiddleware),
    )
    app, _route = fast_app(
        htmx=False,
        surreal=False,
        pico=False,
        secret_key=csrf,
        middleware=middleware,
        hdrs=(
            Link(rel="stylesheet", href=asset_urls["style"]),
            Script(src="/asset/htmx"),
            Script(src=asset_urls["app"]),
        ),
    )
    app.state.library_boundary = boundary
    app.state.cache_boundary = cache_boundary
    app.state.curation_index = index
    app.state.index_reconciler = reconciler
    app.state.xmp_store = xmp_store
    app.state.fuji_profile_store = fuji_store
    app.state.batch_curator = batch_curator
    app.state.preview_service = previews
    app.state.csrf_token = csrf
    app.state.write_enabled = write_enabled
    app.state.asset_versions = asset_versions
    app.on_event("shutdown")(reconciler.shutdown)

    def read_state(frame: PhotoFrame) -> tuple[EditorialState | None, str | None]:
        try:
            return xmp_store.read(frame), None
        except (XMPError, LibrarySecurityError, OSError) as exc:
            return None, str(exc)

    def flag_field_message(state: EditorialState):
        if state.flag_status is FlagStatus.COMPATIBLE:
            return Div(
                icon("check"),
                Span("Flag compatível; representação XMP original preservada."),
                cls="flag-field-message status-compatible",
                role="status",
            )
        if state.flag_status is FlagStatus.UNAVAILABLE:
            return Div(
                icon("x"),
                Span(f"Flag indisponível: {state.flag_error}"),
                cls="flag-field-message status-error",
                role="alert",
            )
        return None

    def photo_card(
        frame: PhotoFrame,
        query: FrameQuery,
        page: int,
        message: str | None = None,
        message_kind: str = "normal",
        *,
        editor_open: bool = False,
    ):
        state, error = read_state(frame)
        state_visual = _card_state(state) if state is not None else None
        accessible_state = _state_words(state) if state is not None else "erro de leitura do XMP"
        rejected = state is not None and state.flag is Flag.REJECT
        card_id = f"photo-card-{frame.id}"
        editor_id = f"quick-editor-{frame.id}"
        classes = ["photo-card", frame.preview_orientation]
        if state_visual is not None:
            classes.append("has-editorial-state")
        if rejected:
            classes.append("is-rejected")
        if editor_open:
            classes.append("is-quick-open")
        return Div(
            A(
                Img(
                    src=f"/preview/{frame.id}?v={frame.preview_version}",
                    alt="",
                    width=frame.preview_width,
                    height=frame.preview_height,
                    loading="lazy",
                    decoding="async",
                    data_photo_id=frame.id,
                    data_transition_photo="true",
                ),
                Span(frame.display_name, cls="sr-only"),
                Div(state_visual, cls="card-meta") if state_visual is not None else None,
                href=_photo_url(frame.id, query, page=page),
                aria_label=f"Abrir {frame.display_name}. {accessible_state}",
                title=f"{frame.display_name} · {accessible_state}",
                data_photo_id=frame.id,
                data_photo_nav="detail",
            ),
            batch_select_button(frame.id, frame.display_name),
            Button(
                flag_icon(Flag.UNFLAGGED),
                Span("Abrir curadoria rápida", cls="sr-only"),
                type="button",
                cls="quick-toggle",
                aria_label=f"Abrir curadoria rápida de {frame.display_name}",
                title="Segurar ou focar para curadoria rápida",
                aria_expanded="true" if editor_open else "false",
                aria_controls=editor_id,
                data_quick_toggle="true",
                data_contextual_control="true",
            ),
            quick_editor(
                frame,
                state,
                error,
                query,
                page,
                message=message,
                message_kind=message_kind,
            ),
            Span(
                icon("x"),
                cls="card-error",
                role="img",
                title=error,
                aria_label=f"Erro no XMP: {error}",
            )
            if error
            else None,
            id=card_id,
            cls=" ".join(classes),
            data_masonry_item="true",
            data_photo_card_id=frame.id,
            data_batch_photo="true",
            data_batch_id=frame.id,
            data_batch_name=frame.display_name,
            data_editor_open="true" if editor_open else "false",
        )

    def gallery_fragment(query: FrameQuery, page: int):
        frames = index.query_frames(query, page, PAGE_SIZE)
        cards = [photo_card(frame, query, page) for frame in frames]
        loaded = page * PAGE_SIZE
        total = index.query_count(query)
        if loaded < total:
            cards.append(
                Div(
                    icon("refresh", cls="spinner"),
                    Span("Carregando mais fotografias", cls="sr-only"),
                    id=f"page-{page + 1}",
                    cls="page-sentinel",
                    role="status",
                    aria_label="Carregando mais fotografias",
                    hx_get=_query_url("/gallery", **_gallery_parameters(query, page=page + 1)),
                    hx_trigger="revealed",
                    hx_swap="outerHTML",
                )
            )
        return cards

    def action_form(
        frame: PhotoFrame,
        field: str,
        value: str,
        label: str,
        visual,
        query: FrameQuery,
        page: int,
        *,
        active: bool,
        css_class: str = "",
        shortcut: str | None = None,
        disabled: bool = False,
    ):
        title = f"{label} · tecla {shortcut.upper()}" if shortcut else label
        button = Button(
            visual,
            Span(label, cls="sr-only"),
            id=f"control-{field}-{value.casefold()}",
            type="submit",
            cls=f"{css_class} {'active' if active else ''}".strip(),
            disabled=disabled,
            aria_pressed="true" if active else "false",
            aria_label=label,
            title=title,
            data_vibrate="true",
        )
        if disabled:
            return Div(button)
        path = _post_url(f"/photo/{frame.id}/{field}/{value}", query, page=page)
        trigger = "submit"
        if shortcut:
            trigger += f", keyup[key=='{shortcut.lower()}'||key=='{shortcut.upper()}'] from:body"
        return Form(
            Input(type="hidden", name="csrf", value=csrf),
            button,
            method="post",
            action=path,
            enctype="application/x-www-form-urlencoded",
            hx_post=path,
            hx_target="#review-controls",
            hx_swap="outerHTML transition:true",
            hx_trigger=trigger,
            hx_sync="#review-controls:queue all",
            hx_indicator="#review-controls",
            hx_disabled_elt="find button",
        )

    def quick_action_form(
        frame: PhotoFrame,
        field: str,
        value: str,
        label: str,
        visual,
        query: FrameQuery,
        page: int,
        *,
        active: bool,
        css_class: str = "",
        disabled: bool = False,
    ):
        button = Button(
            visual,
            Span(label, cls="sr-only"),
            id=f"quick-{frame.id}-{field}-{value.casefold()}",
            type="submit",
            cls=f"{css_class} {'active' if active else ''}".strip(),
            disabled=disabled,
            aria_pressed="true" if active else "false",
            aria_label=label,
            title=label,
            data_vibrate="true",
        )
        if disabled:
            return Div(button)
        path = _post_url(f"/card/{frame.id}/{field}/{value}", query, page=page)
        card_target = f"#photo-card-{frame.id}"
        return Form(
            Input(type="hidden", name="csrf", value=csrf),
            button,
            method="post",
            action=path,
            enctype="application/x-www-form-urlencoded",
            hx_post=path,
            hx_target=card_target,
            hx_swap="outerHTML",
            hx_indicator=card_target,
            hx_sync=f"{card_target}:queue all",
            hx_disabled_elt="find button",
        )

    def quick_editor(
        frame: PhotoFrame,
        state: EditorialState | None,
        state_error: str | None,
        query: FrameQuery,
        page: int,
        *,
        message: str | None = None,
        message_kind: str = "normal",
    ):
        effective = state or EditorialState()
        disabled = not write_enabled or not frame.writable or state is None
        flag_disabled = disabled or effective.flag_status is FlagStatus.UNAVAILABLE
        if message is None:
            if state_error:
                message = f"XMP não pôde ser lido: {state_error}"
                message_kind = "error"
            elif not write_enabled:
                message = f"Modo somente leitura · {_state_words(state)}"
            elif frame.issue:
                message = frame.issue
                message_kind = "error"
            elif state.version == "missing":
                message = f"{_state_words(state)} · sidecar ainda não criado"
            else:
                message = _state_words(state)

        status_icon = "x" if message_kind == "error" else "check"
        return Div(
            Div(
                Span("Curadoria rápida", cls="quick-editor-title"),
                Button(
                    icon("x"),
                    Span("Fechar curadoria rápida", cls="sr-only"),
                    type="button",
                    cls="quick-close",
                    aria_label="Fechar curadoria rápida",
                    title="Fechar curadoria rápida",
                    data_quick_close="true",
                ),
                cls="quick-editor-header",
            ),
            Div(
                H2("Flag", cls="sr-only"),
                quick_action_form(
                    frame,
                    "flag",
                    "pick",
                    "Marcar como Pick",
                    flag_icon(Flag.PICK),
                    query,
                    page,
                    active=effective.flag is Flag.PICK,
                    css_class="flag-pick",
                    disabled=flag_disabled,
                ),
                quick_action_form(
                    frame,
                    "flag",
                    "unflagged",
                    "Remover flag",
                    flag_icon(Flag.UNFLAGGED),
                    query,
                    page,
                    active=effective.flag is Flag.UNFLAGGED,
                    disabled=flag_disabled,
                ),
                quick_action_form(
                    frame,
                    "flag",
                    "reject",
                    "Marcar como Reject",
                    flag_icon(Flag.REJECT),
                    query,
                    page,
                    active=effective.flag is Flag.REJECT,
                    css_class="flag-reject",
                    disabled=flag_disabled,
                ),
                cls="quick-control-row quick-flags",
                role="group",
                aria_label="Flag",
            ),
            flag_field_message(effective),
            Div(
                H2("Estrelas", cls="sr-only"),
                *[
                    quick_action_form(
                        frame,
                        "rating",
                        str(rating),
                        "Sem estrelas" if rating == 0 else f"{rating} estrelas",
                        Div(
                            icon("star-off" if rating == 0 else "star"),
                            Span(str(rating), cls="rating-number") if rating else None,
                            cls="rating-visual",
                        ),
                        query,
                        page,
                        active=effective.rating == rating,
                        disabled=disabled,
                    )
                    for rating in range(6)
                ],
                cls="quick-control-row quick-ratings",
                role="group",
                aria_label="Estrelas",
            ),
            Div(
                H2("Cor", cls="sr-only"),
                quick_action_form(
                    frame,
                    "label",
                    "none",
                    "Sem cor",
                    label_swatch(None),
                    query,
                    page,
                    active=effective.label is None,
                    disabled=disabled,
                ),
                *[
                    quick_action_form(
                        frame,
                        "label",
                        value,
                        label,
                        label_swatch(value),
                        query,
                        page,
                        active=effective.label == value,
                        css_class=f"label-{value.casefold()}",
                        disabled=disabled,
                    )
                    for value, label in (
                        ("Red", "Vermelho"),
                        ("Yellow", "Amarelo"),
                        ("Green", "Verde"),
                    )
                ],
                cls="quick-control-row quick-labels",
                role="group",
                aria_label="Cor",
            ),
            Div(
                Span(
                    icon(status_icon),
                    Span(message),
                    cls="quick-message-current",
                ),
                Span(
                    icon("refresh", cls="spinner"),
                    Span("Salvando no XMP"),
                    cls="quick-message-pending",
                ),
                cls=f"quick-message status-{message_kind}",
                role="alert" if message_kind == "error" else "status",
                aria_live="assertive" if message_kind == "error" else "polite",
            ),
            id=f"quick-editor-{frame.id}",
            cls="quick-editor",
            role="region",
            aria_label=f"Curadoria rápida de {frame.display_name}",
        )

    def review_controls(
        frame: PhotoFrame,
        query: FrameQuery,
        page: int,
        message: str | None = None,
        message_kind: str = "normal",
    ):
        state, state_error = read_state(frame)
        effective = state or EditorialState()
        disabled = not write_enabled or not frame.writable or state is None
        flag_disabled = disabled or effective.flag_status is FlagStatus.UNAVAILABLE
        if message is None:
            if state_error:
                message = f"XMP não pôde ser lido: {state_error}"
                message_kind = "error"
            elif not write_enabled:
                message = f"Modo somente leitura · {_state_words(state)}"
            elif frame.issue:
                message = frame.issue
                message_kind = "error"
            elif state.version == "missing":
                message = f"{_state_words(state)} · sidecar ainda não criado"
            else:
                message = _state_words(state)

        status_icon = "x" if message_kind == "error" else "check"
        return Div(
            Div(
                H2("Flag", cls="sr-only"),
                Div(
                    action_form(
                        frame,
                        "flag",
                        "pick",
                        "Marcar como Pick",
                        flag_icon(Flag.PICK),
                        query,
                        page,
                        active=effective.flag is Flag.PICK,
                        css_class="flag-pick",
                        shortcut="p",
                        disabled=flag_disabled,
                    ),
                    action_form(
                        frame,
                        "flag",
                        "unflagged",
                        "Remover flag",
                        flag_icon(Flag.UNFLAGGED),
                        query,
                        page,
                        active=effective.flag is Flag.UNFLAGGED,
                        shortcut="u",
                        disabled=flag_disabled,
                    ),
                    action_form(
                        frame,
                        "flag",
                        "reject",
                        "Marcar como Reject",
                        flag_icon(Flag.REJECT),
                        query,
                        page,
                        active=effective.flag is Flag.REJECT,
                        css_class="flag-reject",
                        shortcut="x",
                        disabled=flag_disabled,
                    ),
                    cls="control-row flags inspector-rail",
                    role="group",
                    aria_label="Flag",
                    data_inspector_group="flag",
                ),
                flag_field_message(effective),
                cls="control-group control-group-flag",
            ),
            Div(
                H2("Estrelas", cls="sr-only"),
                Div(
                    *[
                        action_form(
                            frame,
                            "rating",
                            str(rating),
                            "Sem estrelas" if rating == 0 else f"{rating} estrelas",
                            Div(
                                icon("star-off" if rating == 0 else "star"),
                                Span(str(rating), cls="rating-number") if rating else None,
                                cls="rating-visual",
                            ),
                            query,
                            page,
                            active=effective.rating == rating,
                            shortcut=str(rating),
                            disabled=disabled,
                        )
                        for rating in range(6)
                    ],
                    cls="control-row ratings inspector-rail",
                    role="group",
                    aria_label="Estrelas",
                    data_inspector_group="rating",
                ),
                cls="control-group control-group-rating",
            ),
            Div(
                H2("Cor", cls="sr-only"),
                Div(
                    action_form(
                        frame,
                        "label",
                        "none",
                        "Sem cor",
                        label_swatch(None),
                        query,
                        page,
                        active=effective.label is None,
                        shortcut="n",
                        disabled=disabled,
                    ),
                    *[
                        action_form(
                            frame,
                            "label",
                            value,
                            label,
                            label_swatch(value),
                            query,
                            page,
                            active=effective.label == value,
                            css_class=f"label-{value.casefold()}",
                            shortcut=shortcut,
                            disabled=disabled,
                        )
                        for value, label, shortcut in (
                            ("Red", "Vermelho", "r"),
                            ("Yellow", "Amarelo", "y"),
                            ("Green", "Verde", "g"),
                        )
                    ],
                    cls="control-row labels inspector-rail",
                    role="group",
                    aria_label="Cor",
                    data_inspector_group="label",
                ),
                cls="control-group control-group-label",
            ),
            Div(
                Span(
                    icon(status_icon),
                    Span(message),
                    cls="review-message-current",
                ),
                Span(
                    icon("refresh", cls="spinner"),
                    Span("Salvando no XMP"),
                    cls="review-message-pending",
                ),
                cls=f"review-message status-{message_kind}",
                role="alert" if message_kind == "error" else "status",
                aria_live="assertive" if message_kind == "error" else "polite",
            ),
            id="review-controls",
            cls="review-controls review-inspector",
            aria_busy="false",
            data_detail_inspector="true",
        )

    def keyword_panel(
        frame: PhotoFrame,
        query: FrameQuery,
        page: int,
        message: str | None = None,
        message_kind: str = "normal",
    ):
        state, state_error = read_state(frame)
        disabled = not write_enabled or not frame.writable or state is None
        suggestions = index.keyword_options(limit=200)
        if message is None:
            if state_error:
                message = f"Keywords indisponíveis: {state_error}"
                message_kind = "error"
            elif not write_enabled:
                message = "Modo somente leitura"
            elif frame.issue:
                message = frame.issue
                message_kind = "error"
            else:
                message = ""
        datalist_id = f"keyword-suggestions-{frame.id}"
        action = _post_url(f"/photo/{frame.id}/keyword/add", query, page=page)

        def remove_form(keyword: str):
            remove_action = _post_url(f"/photo/{frame.id}/keyword/remove", query, page=page)
            return Form(
                Input(type="hidden", name="csrf", value=csrf),
                Input(type="hidden", name="keyword", value=keyword),
                Button(
                    icon("x"),
                    Span(f"Remover keyword {_keyword_display(keyword)}", cls="sr-only"),
                    type="submit",
                    cls="keyword-chip-remove",
                    disabled=disabled,
                    aria_label=f"Remover keyword {_keyword_display(keyword)}",
                    data_vibrate="true",
                ),
                method="post",
                action=remove_action,
                enctype="application/x-www-form-urlencoded",
                hx_post=remove_action,
                hx_target="#keyword-panel",
                hx_swap="outerHTML",
                hx_indicator="#keyword-panel",
                hx_sync="#keyword-panel:queue all",
                hx_disabled_elt="find button",
                cls="keyword-chip-form",
            )

        keywords = state.keywords if state is not None else ()
        return Section(
            H2("Keywords"),
            Div(
                *[
                    Span(
                        Span(
                            _keyword_display(keyword),
                            cls="keyword-chip-label",
                            title=_keyword_display(keyword),
                        ),
                        remove_form(keyword),
                        cls="keyword-chip",
                        title=_keyword_display(keyword),
                    )
                    for keyword in keywords
                ],
                P("Sem keywords", cls="keyword-empty") if not keywords else None,
                cls="keyword-chips",
                aria_label="Keywords atuais",
                data_keyword_list="true",
            ),
            ft("datalist", *[Option(value=value) for value in suggestions], id=datalist_id),
            Form(
                Input(type="hidden", name="csrf", value=csrf),
                Label(
                    Span("Nova keyword", cls="sr-only"),
                    Input(
                        type="search",
                        name="keyword",
                        list=datalist_id,
                        placeholder="old-cars",
                        autocomplete="off",
                        disabled=disabled,
                        aria_label="Nova keyword",
                    ),
                    cls="keyword-input-shell",
                ),
                Button(
                    icon("tag"),
                    Span("Adicionar keyword", cls="sr-only"),
                    type="submit",
                    disabled=disabled,
                    cls="keyword-add-button",
                    aria_label="Adicionar keyword",
                    title="Adicionar",
                    data_vibrate="true",
                ),
                method="post",
                action=action,
                enctype="application/x-www-form-urlencoded",
                hx_post=action,
                hx_target="#keyword-panel",
                hx_swap="outerHTML",
                hx_indicator="#keyword-panel",
                hx_sync="#keyword-panel:queue all",
                hx_disabled_elt="find button",
                cls="keyword-add-form",
                aria_label="Adicionar keyword",
            ),
            Div(
                Span(
                    icon("x" if message_kind == "error" else "check"),
                    Span(message),
                    cls="keyword-message-current",
                ),
                Span(
                    icon("refresh", cls="spinner"),
                    Span("Salvando keyword"),
                    cls="keyword-message-pending",
                ),
                cls=f"keyword-message status-{message_kind} {'is-empty' if not message else ''}".strip(),
                role="alert" if message_kind == "error" else "status",
                aria_live="assertive" if message_kind == "error" else "polite",
            ),
            id="keyword-panel",
            cls="keyword-panel",
            data_keywords="true",
        )

    def recipe_panel(
        frame: PhotoFrame,
        query: FrameQuery,
        page: int,
        message: str | None = None,
        message_kind: str = "normal",
        active_channel: str | None = None,
    ):
        if frame.raw_rel is None or Path(frame.raw_rel).suffix.casefold() != ".raf":
            return None
        fuji_error = None
        develop_error = None
        try:
            recipe = fuji_store.read(frame)
        except (FujiProfileError, LibrarySecurityError, OSError) as exc:
            recipe = None
            fuji_error = str(exc)
        try:
            develop = xmp_store.read_develop(frame)
        except (XMPError, LibrarySecurityError, OSError) as exc:
            develop = DevelopSettings()
            develop_error = str(exc)

        fuji_writable = (
            write_enabled
            and frame.writable
            and recipe is not None
            and recipe.editable
            and fuji_error is None
        )
        xmp_writable = write_enabled and frame.writable and develop_error is None
        source_label = "Sem perfil Fuji"
        if recipe is not None:
            if recipe.profile_kind == "fp3":
                source_label = "FP3 somente leitura"
            elif recipe.editable:
                source_label = "FP2 editável"
            else:
                source_label = "FP2 não editável"
        if fuji_error:
            source_label = "Perfil Fuji indisponível"
        status_text = message or ""
        if not status_text and not write_enabled:
            status_text = "Modo somente leitura"
        if not status_text and fuji_error:
            status_text = fuji_error
            message_kind = "error"
        if not status_text and develop_error:
            status_text = develop_error
            message_kind = "error"

        film_simulation_labels = {
            "Classic": "Classic Chrome",
            "NEGAStd": "Pro Neg. Std",
            "Astia": "Astia",
        }

        def exposure_label(value: object) -> str:
            decimal = exposure_bias_to_decimal(str(value))
            if decimal == 0:
                return "0 EV"
            return f"{decimal:+.2f} EV".replace(".", ",")

        def select_control(
            label: str,
            name: str,
            values,
            selected,
            *,
            disabled: bool,
            value_labels: dict[str, str] | None = None,
            wide: bool = False,
        ):
            return Label(
                Span(label),
                Select(
                    *[
                        Option(
                            (value_labels or {}).get(str(value), str(value)),
                            value=str(value),
                            selected=str(value) == str(selected),
                        )
                        for value in values
                    ],
                    name=name,
                    disabled=disabled,
                ),
                cls=f"recipe-field {'recipe-field-wide' if wide else ''}".strip(),
            )

        def number_control(
            label: str,
            name: str,
            value: int | str,
            minimum: int | str,
            maximum: int | str,
            *,
            disabled: bool,
            step: str = "1",
            hdr_dependent: bool = False,
            wide: bool = False,
        ):
            return Label(
                Span(label),
                Input(
                    type="number",
                    name=name,
                    value=str(value),
                    min=str(minimum),
                    max=str(maximum),
                    step=step,
                    disabled=disabled,
                    data_hdr_dependent="true" if hdr_dependent else None,
                ),
                cls=f"recipe-field {'recipe-field-wide' if wide else ''}".strip(),
            )

        fuji_fields = None
        if recipe is not None:
            fuji_action = _post_url(f"/photo/{frame.id}/recipe/fuji", query, page=page)
            exposure_labels = {str(value): exposure_label(value) for value in EXPOSURE_BIASES}
            fuji_fields = Form(
                Div(
                    select_control(
                        "Simulação",
                        "film_simulation",
                        FILM_SIMULATIONS,
                        recipe.film_simulation,
                        disabled=not fuji_writable,
                        value_labels=film_simulation_labels,
                        wide=True,
                    ),
                    select_control(
                        "Exposição",
                        "exposure_bias",
                        EXPOSURE_BIASES,
                        recipe.exposure_bias,
                        disabled=not fuji_writable,
                        value_labels=exposure_labels,
                    ),
                    select_control(
                        "Alcance dinâmico",
                        "dynamic_range",
                        DYNAMIC_RANGES,
                        recipe.dynamic_range,
                        disabled=not fuji_writable,
                    ),
                    cls="recipe-grid recipe-grid-primary",
                ),
                ft(
                    "details",
                    ft(
                        "summary",
                        Span("Ajustes finos"),
                        icon("chevron-right"),
                        cls="recipe-subdisclosure-summary",
                        data_pressable="true",
                    ),
                    Div(
                        number_control(
                            "Realces",
                            "highlight_tone",
                            recipe.highlight_tone,
                            -4,
                            4,
                            disabled=not fuji_writable,
                        ),
                        number_control(
                            "Sombras",
                            "shadow_tone",
                            recipe.shadow_tone,
                            -4,
                            4,
                            disabled=not fuji_writable,
                        ),
                        number_control(
                            "Cor",
                            "color",
                            recipe.color,
                            -4,
                            4,
                            disabled=not fuji_writable,
                        ),
                        number_control(
                            "Nitidez",
                            "sharpness",
                            recipe.sharpness,
                            -4,
                            4,
                            disabled=not fuji_writable,
                        ),
                        number_control(
                            "Redução de ruído",
                            "noise_reduction",
                            recipe.noise_reduction,
                            -4,
                            4,
                            disabled=not fuji_writable,
                        ),
                        select_control(
                            "Grão",
                            "grain_effect",
                            GRAIN_EFFECTS,
                            recipe.grain_effect,
                            disabled=not fuji_writable,
                            value_labels={"OFF": "Sem grão", "WEAK": "Fraco", "STRONG": "Forte"},
                        ),
                        number_control(
                            "WB vermelho",
                            "wb_shift_r",
                            recipe.wb_shift_r,
                            -9,
                            9,
                            disabled=not fuji_writable,
                        ),
                        number_control(
                            "WB azul",
                            "wb_shift_b",
                            recipe.wb_shift_b,
                            -9,
                            9,
                            disabled=not fuji_writable,
                        ),
                        select_control(
                            "Otimização da lente",
                            "lens_modulation",
                            ("ON", "OFF"),
                            "ON" if recipe.lens_modulation else "OFF",
                            disabled=not fuji_writable,
                            value_labels={"ON": "Ativada", "OFF": "Desativada"},
                            wide=True,
                        ),
                        cls="recipe-grid recipe-grid-fine",
                    ),
                    cls="recipe-subdisclosure",
                ),
                Input(type="hidden", name="csrf", value=csrf),
                Div(
                    Button(
                        icon("check"),
                        Span("Salvar FP2"),
                        id="recipe-fuji-submit",
                        type="submit",
                        disabled=not fuji_writable,
                        cls="recipe-save",
                        data_vibrate="true",
                    ),
                    cls="recipe-actions",
                ),
                method="post",
                action=fuji_action,
                enctype="application/x-www-form-urlencoded",
                hx_post=fuji_action,
                hx_target="#recipe-panel",
                hx_swap="outerHTML",
                hx_indicator="#recipe-panel",
                hx_sync="#recipe-panel:queue all",
                hx_disabled_elt="find button",
                cls="recipe-form",
            )

        hdr_action = _post_url(f"/photo/{frame.id}/recipe/hdr", query, page=page)
        hdr_values = {
            "hdr_max_value": (develop.hdr_max_value or "4.00").removeprefix("+"),
            "sdr_brightness": develop.sdr_brightness or 0,
            "sdr_contrast": develop.sdr_contrast or 0,
            "sdr_clarity": develop.sdr_clarity or 0,
            "sdr_highlights": develop.sdr_highlights or 0,
            "sdr_shadows": develop.sdr_shadows or 0,
            "sdr_whites": develop.sdr_whites or 0,
            "sdr_blend": develop.sdr_blend or 0,
        }
        hdr_form = Form(
            Div(
                Label(
                    Span("Modo HDR"),
                    Select(
                        Option("Ativado", value="1", selected=develop.hdr_enabled),
                        Option("Desativado", value="0", selected=not develop.hdr_enabled),
                        name="hdr_enabled",
                        disabled=not xmp_writable,
                        data_hdr_mode="true",
                    ),
                    cls="recipe-field",
                ),
                number_control(
                    "Limite HDR",
                    "hdr_max_value",
                    hdr_values["hdr_max_value"],
                    1,
                    4,
                    disabled=not xmp_writable or not develop.hdr_enabled,
                    step="0.01",
                    hdr_dependent=True,
                ),
                cls="recipe-grid recipe-grid-primary recipe-grid-hdr-primary",
            ),
            ft(
                "details",
                ft(
                    "summary",
                    Span("Mapeamento SDR"),
                    icon("chevron-right"),
                    cls="recipe-subdisclosure-summary",
                    data_pressable="true",
                ),
                Div(
                    *[
                        number_control(
                            label,
                            name,
                            hdr_values[name],
                            -100,
                            100,
                            disabled=not xmp_writable or not develop.hdr_enabled,
                            hdr_dependent=True,
                        )
                        for label, name in (
                            ("Brilho SDR", "sdr_brightness"),
                            ("Contraste SDR", "sdr_contrast"),
                            ("Claridade SDR", "sdr_clarity"),
                            ("Realces SDR", "sdr_highlights"),
                            ("Sombras SDR", "sdr_shadows"),
                            ("Brancos SDR", "sdr_whites"),
                            ("Mescla SDR", "sdr_blend"),
                        )
                    ],
                    cls="recipe-grid recipe-grid-hdr",
                ),
                cls="recipe-subdisclosure",
            ),
            Input(type="hidden", name="csrf", value=csrf),
            Div(
                Button(
                    icon("check"),
                    Span("Salvar HDR"),
                    id="recipe-hdr-submit",
                    type="submit",
                    disabled=not xmp_writable,
                    cls="recipe-save",
                    data_vibrate="true",
                ),
                cls="recipe-actions",
            ),
            method="post",
            action=hdr_action,
            enctype="application/x-www-form-urlencoded",
            hx_post=hdr_action,
            hx_target="#recipe-panel",
            hx_swap="outerHTML",
            hx_indicator="#recipe-panel",
            hx_sync="#recipe-panel:queue all",
            hx_disabled_elt="find button",
            cls="recipe-form",
        )

        def sync_form(direction: str, label: str, *, disabled: bool):
            action = _post_url(f"/photo/{frame.id}/recipe/{direction}", query, page=page)
            return Form(
                Input(type="hidden", name="csrf", value=csrf),
                Button(
                    icon("arrow-right"),
                    Span(label),
                    id=f"recipe-{direction}-submit",
                    type="submit",
                    disabled=disabled,
                    cls="recipe-transfer-button",
                ),
                method="post",
                action=action,
                enctype="application/x-www-form-urlencoded",
                hx_post=action,
                hx_target="#recipe-panel",
                hx_swap="outerHTML",
                hx_indicator="#recipe-panel",
                hx_sync="#recipe-panel:queue all",
                hx_disabled_elt="find button",
            )

        film_summary = (
            film_simulation_labels.get(recipe.film_simulation, recipe.film_simulation)
            if recipe is not None
            else None
        )
        hdr_summary = (
            f"HDR {hdr_values['hdr_max_value']} EV".replace(".", ",")
            if develop.hdr_enabled
            else None
        )
        summary_states = [
            Span(film_summary, cls="recipe-state recipe-state-fuji") if film_summary else None,
            Span(hdr_summary, cls="recipe-state recipe-state-hdr") if hdr_summary else None,
        ]
        if not any(summary_states):
            summary_states = [Span("Neutra", cls="recipe-state recipe-state-neutral")]

        fuji_body = (
            fuji_fields
            if fuji_fields is not None
            else P(
                "Nenhum FP2 ou FP3 associado.",
                cls="recipe-empty",
            )
        )
        transfer_body = Div(
            Div(
                Span("Exposição"),
                Span("Classic Chrome"),
                Span("WB As Shot"),
                cls="recipe-compatible-list",
            ),
            Div(
                sync_form(
                    "to-lightroom",
                    "Fuji para Lightroom",
                    disabled=not xmp_writable or recipe is None or fuji_error is not None,
                ),
                sync_form(
                    "to-fuji",
                    "Lightroom para FP2",
                    disabled=not fuji_writable or develop_error is not None,
                ),
                cls="recipe-sync-actions",
            ),
            cls="recipe-transfer-body",
        )

        def recipe_channel(
            channel: str,
            title: str,
            state: str,
            body,
        ):
            return ft(
                "details",
                ft(
                    "summary",
                    Div(
                        Span(title, cls="recipe-channel-title"),
                        Span(state, cls="recipe-channel-state"),
                        cls="recipe-channel-copy",
                    ),
                    icon("chevron-right"),
                    cls="recipe-channel-summary",
                    data_pressable="true",
                ),
                Div(body, cls="recipe-channel-body"),
                open=True if active_channel == channel else None,
                cls=f"recipe-channel recipe-channel-{channel}",
                data_recipe_channel=channel,
            )

        return ft(
            "details",
            ft(
                "summary",
                Span(icon("adjustments"), cls="recipe-summary-icon"),
                Div(
                    Span("Receita", cls="recipe-summary-title"),
                    Div(*summary_states, cls="recipe-summary-states"),
                    cls="recipe-summary-copy",
                ),
                icon("chevron-right", cls="recipe-summary-chevron"),
                cls="recipe-summary",
                data_pressable="true",
            ),
            Div(
                Div(
                    Span(icon("x" if message_kind == "error" else "check")),
                    Span(status_text),
                    cls=f"recipe-message status-{message_kind} {'is-empty' if not status_text else ''}".strip(),
                    role="alert" if message_kind == "error" else "status",
                    aria_live="assertive" if message_kind == "error" else "polite",
                ),
                recipe_channel("fuji", "Fuji", source_label, fuji_body),
                recipe_channel(
                    "hdr",
                    "Lightroom HDR",
                    hdr_summary or "Desativado",
                    hdr_form,
                ),
                recipe_channel(
                    "transfer",
                    "Transferir ajustes",
                    "3 campos compatíveis",
                    transfer_body,
                ),
                cls="recipe-body",
            ),
            id="recipe-panel",
            cls="recipe-panel",
            open=True if status_text or active_channel else None,
            data_fuji_profile=recipe.profile_kind if recipe is not None else "missing",
            data_hdr_enabled="true" if develop.hdr_enabled else "false",
            data_recipe_disclosure="true",
        )

    def navigation_control(
        target: PhotoFrame | None,
        icon_name: str,
        label: str,
        query: FrameQuery,
        page: int,
        direction: str,
    ):
        if target is None:
            return Span(
                icon(icon_name),
                cls="nav-button disabled",
                aria_label=label,
                aria_disabled="true",
                title=label,
            )
        return A(
            icon(icon_name),
            href=_photo_url(target.id, query, page=page),
            cls="nav-button",
            aria_label=label,
            title=label,
            data_photo_nav=direction,
        )

    def review_panel(
        frame: PhotoFrame,
        query: FrameQuery,
        page: int,
        message: str | None = None,
        message_kind: str = "normal",
        recipe_message: str | None = None,
        recipe_message_kind: str = "normal",
        recipe_channel: str | None = None,
    ):
        previous, following = index.query_neighbors(frame, query)
        previous_url = _photo_url(previous.id, query, page=page) if previous is not None else None
        following_url = (
            _photo_url(following.id, query, page=page) if following is not None else None
        )
        return Section(
            Div(
                navigation_control(
                    previous,
                    "chevron-left",
                    "Fotografia anterior",
                    query,
                    page,
                    "previous",
                ),
                A(
                    H1(frame.display_name),
                    Small(f"{frame.folder} · {frame.authority_rel}"),
                    href=_gallery_url(query, page=page),
                    cls="review-title",
                    aria_label="Voltar à galeria com os filtros atuais",
                    title="Voltar à galeria",
                    data_photo_nav="gallery",
                ),
                navigation_control(
                    following,
                    "chevron-right",
                    "Próxima fotografia",
                    query,
                    page,
                    "next",
                ),
                batch_select_button(frame.id, frame.display_name, detail=True),
                cls="review-topbar",
            ),
            Div(
                Img(
                    src=f"/preview/{frame.id}?v={frame.preview_version}",
                    alt=f"Prévia de {frame.display_name}",
                    width=frame.preview_width,
                    height=frame.preview_height,
                    decoding="async",
                    data_photo_id=frame.id,
                    data_transition_photo="true",
                    data_review_image="true",
                ),
                cls="review-image",
                data_review_stage="true",
            ),
            Div(
                review_controls(frame, query, page, message=message, message_kind=message_kind),
                recipe_panel(
                    frame,
                    query,
                    page,
                    message=recipe_message,
                    message_kind=recipe_message_kind,
                    active_channel=recipe_channel,
                ),
                keyword_panel(frame, query, page),
                _metadata_panel(frame),
                cls="review-sidebar",
            ),
            batch_workspace(
                _post_url("/batch/apply", query, page=page),
                csrf,
                write_enabled=write_enabled,
            ),
            id="review",
            cls=f"review-panel state-{message_kind}",
            data_photo_review="true",
            data_photo_id=frame.id,
            data_batch_photo="true",
            data_batch_id=frame.id,
            data_batch_name=frame.display_name,
            data_previous_url=previous_url,
            data_next_url=following_url,
            data_metadata_status=frame.metadata.status,
        )

    def request_gallery_state(request: Request) -> tuple[FrameQuery, int]:
        parsed = _gallery_query_from_params(request.query_params)
        if isinstance(parsed, PlainTextResponse):
            return FrameQuery(), 1
        return parsed

    def mutation_error(
        request: Request,
        frame: PhotoFrame,
        message: str,
        status_code: int,
        *,
        surface: str,
    ):
        query, page = request_gallery_state(request)
        if surface == "card":
            fragment = photo_card(
                frame,
                query,
                page,
                message=message,
                message_kind="error",
                editor_open=True,
            )
        else:
            fragment = review_controls(frame, query, page, message=message, message_kind="error")
        if request.headers.get("HX-Request") == "true":
            return HTMLResponse(
                to_xml(fragment),
                status_code=200,
                headers={"X-PhotoTool-Error-Status": str(status_code)},
            )
        if surface == "card":
            return HTMLResponse(
                to_xml(
                    Main(
                        A("Voltar à galeria", href=_gallery_url(query, page=page)),
                        fragment,
                        cls="gallery-shell card-fallback",
                    )
                ),
                status_code=status_code,
            )
        return HTMLResponse(
            to_xml(review_panel(frame, query, page, message=message, message_kind="error")),
            status_code=status_code,
        )

    def _mark_index_sync_required(reason: str) -> None:
        try:
            index.mark_sync_required(reason)
        except Exception:
            LOGGER.exception("Could not mark the editorial cache as requiring synchronization")

    def _index_update_failure_message() -> str:
        return (
            "XMP foi atualizado, mas o índice SQLite não foi atualizado. "
            "Sincronize a biblioteca antes de confiar nos filtros."
        )

    async def validated_form_fields(
        request: Request,
        *,
        max_num_fields: int = 8,
        max_body_bytes: int = 4096,
    ) -> dict[str, list[str]] | PlainTextResponse:
        content_length = request.headers.get("content-length")
        if content_length and (
            not content_length.isdigit() or int(content_length) > max_body_bytes
        ):
            return PlainTextResponse("Request body is too large", status_code=413)
        chunks: list[bytes] = []
        body_size = 0
        async for chunk in request.stream():
            body_size += len(chunk)
            if body_size > max_body_bytes:
                return PlainTextResponse("Request body is too large", status_code=413)
            chunks.append(chunk)
        body = b"".join(chunks)
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/x-www-form-urlencoded":
            return PlainTextResponse("Unsupported request content type", status_code=415)
        if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
            return PlainTextResponse("Cross-site mutation rejected", status_code=403)
        origin = request.headers.get("origin")
        if origin:
            parsed = urlsplit(origin)
            if (
                parsed.scheme not in {"http", "https"}
                or parsed.netloc.casefold() != request.headers.get("host", "").casefold()
            ):
                return PlainTextResponse("Origin does not match Host", status_code=403)
        try:
            fields = parse_qs(
                body.decode("utf-8"),
                keep_blank_values=True,
                strict_parsing=True,
                max_num_fields=max_num_fields,
            )
        except (UnicodeDecodeError, ValueError):
            return PlainTextResponse("Malformed form body", status_code=400)
        submitted_values = fields.get("csrf", [])
        if len(submitted_values) != 1 or not secrets.compare_digest(submitted_values[0], csrf):
            return PlainTextResponse("Invalid CSRF token", status_code=403)
        return fields

    async def validate_form_request(request: Request) -> str | PlainTextResponse:
        fields = await validated_form_fields(request)
        if isinstance(fields, PlainTextResponse):
            return fields
        return fields["csrf"][0]

    async def validate_mutation(request: Request) -> str | PlainTextResponse:
        if not write_enabled:
            return PlainTextResponse("XMP writing is disabled", status_code=403)
        return await validate_form_request(request)

    async def mutate(
        request: Request,
        photo_id: str,
        field: str,
        value: str,
        *,
        surface: str = "review",
    ):
        frame = index.get(photo_id)
        if frame is None:
            return PlainTextResponse("Photo not found", status_code=404)
        validation = await validate_mutation(request)
        if isinstance(validation, PlainTextResponse):
            return validation
        try:
            state = xmp_store.mutate(frame, field, value)
        except ValueError as exc:
            return mutation_error(request, frame, str(exc), 400, surface=surface)
        except XMPConflictError as exc:
            return mutation_error(request, frame, str(exc), 409, surface=surface)
        except (MalformedXMPError, UnsupportedXMPError) as exc:
            return mutation_error(request, frame, str(exc), 422, surface=surface)
        except (LibrarySecurityError, PermissionError) as exc:
            return mutation_error(request, frame, str(exc), 403, surface=surface)
        except (XMPError, OSError) as exc:
            return mutation_error(request, frame, str(exc), 500, surface=surface)
        try:
            index.update_editorial_state(frame.id, state)
        except (CacheConfigurationError, OSError, sqlite3.DatabaseError, RuntimeError) as exc:
            LOGGER.exception("Editorial cache state could not be updated after XMP write")
            _mark_index_sync_required(str(exc))
            return mutation_error(
                request,
                frame,
                _index_update_failure_message(),
                503,
                surface=surface,
            )
        query, page = request_gallery_state(request)
        if request.headers.get("HX-Request") == "true":
            if surface == "card":
                return photo_card(
                    frame,
                    query,
                    page,
                    message=f"Persistido no XMP: {_state_words(state)}.",
                    message_kind="success",
                )
            return review_controls(
                frame,
                query,
                page,
                message=f"Persistido no XMP: {_state_words(state)}.",
                message_kind="success",
            )
        if surface == "card":
            return RedirectResponse(
                f"{_gallery_url(query, page=page)}#photo-card-{frame.id}", status_code=303
            )
        return RedirectResponse(_photo_url(frame.id, query, page=page), status_code=303)

    def keyword_mutation_error(
        request: Request,
        frame: PhotoFrame,
        message: str,
        status_code: int,
    ):
        query, page = request_gallery_state(request)
        fragment = keyword_panel(frame, query, page, message=message, message_kind="error")
        if request.headers.get("HX-Request") == "true":
            return HTMLResponse(
                to_xml(fragment),
                status_code=200,
                headers={"X-PhotoTool-Error-Status": str(status_code)},
            )
        return HTMLResponse(
            to_xml(review_panel(frame, query, page, message=message, message_kind="error")),
            status_code=status_code,
        )

    async def mutate_keyword(request: Request, photo_id: str, operation: str):
        frame = index.get(photo_id)
        if frame is None:
            return PlainTextResponse("Photo not found", status_code=404)
        validation = await validated_form_fields(request, max_num_fields=4)
        if isinstance(validation, PlainTextResponse):
            return validation
        if not write_enabled:
            return PlainTextResponse("XMP writing is disabled", status_code=403)
        values = validation.get("keyword", [])
        if len(values) != 1:
            return keyword_mutation_error(request, frame, "Keyword ausente", 400)
        try:
            keyword = normalize_keyword(values[0])
            if operation == "add" and "|" in keyword:
                raise ValueError("A interface adiciona somente keywords planas")
            state = xmp_store.mutate(frame, f"keyword_{operation}", keyword)
        except ValueError as exc:
            return keyword_mutation_error(request, frame, str(exc), 400)
        except XMPConflictError as exc:
            return keyword_mutation_error(request, frame, str(exc), 409)
        except (MalformedXMPError, UnsupportedXMPError) as exc:
            return keyword_mutation_error(request, frame, str(exc), 422)
        except (LibrarySecurityError, PermissionError) as exc:
            return keyword_mutation_error(request, frame, str(exc), 403)
        except (XMPError, OSError) as exc:
            return keyword_mutation_error(request, frame, str(exc), 500)
        try:
            index.update_editorial_state(frame.id, state)
        except (CacheConfigurationError, OSError, sqlite3.DatabaseError, RuntimeError) as exc:
            LOGGER.exception("Keyword cache state could not be updated after XMP write")
            _mark_index_sync_required(str(exc))
            return keyword_mutation_error(request, frame, _index_update_failure_message(), 503)
        query, page = request_gallery_state(request)
        verb = "adicionada" if operation == "add" else "removida"
        if request.headers.get("HX-Request") == "true":
            return keyword_panel(
                frame,
                query,
                page,
                message=f"Keyword {verb}: {_keyword_display(keyword)}.",
                message_kind="success",
            )
        return RedirectResponse(_photo_url(frame.id, query, page=page), status_code=303)

    def recipe_mutation_response(
        request: Request,
        frame: PhotoFrame,
        message: str,
        message_kind: str,
        status_code: int = 200,
        *,
        active_channel: str,
    ):
        query, page = request_gallery_state(request)
        fragment = recipe_panel(
            frame,
            query,
            page,
            message=message,
            message_kind=message_kind,
            active_channel=active_channel,
        )
        if fragment is None:
            return PlainTextResponse("Recipe controls require a RAF", status_code=422)
        if request.headers.get("HX-Request") == "true":
            headers = {}
            if status_code != 200:
                headers["X-PhotoTool-Error-Status"] = str(status_code)
            return HTMLResponse(to_xml(fragment), status_code=200, headers=headers)
        if status_code != 200:
            title = f"{frame.display_name} · Curadoria"
            document = "\n".join(
                (
                    "<!doctype html>",
                    '<html lang="pt-BR">',
                    "<head>",
                    '<meta charset="utf-8">',
                    '<meta name="viewport" content="width=device-width, initial-scale=1">',
                    to_xml(Title(title)),
                    f'<link rel="stylesheet" href="{asset_urls["style"]}">',
                    '<script src="/asset/htmx"></script>',
                    f'<script src="{asset_urls["app"]}"></script>',
                    "</head>",
                    "<body>",
                    to_xml(
                        Main(
                            review_panel(
                                frame,
                                query,
                                page,
                                recipe_message=message,
                                recipe_message_kind="error",
                                recipe_channel=active_channel,
                            ),
                            cls="review-page",
                        )
                    ),
                    "</body>",
                    "</html>",
                )
            )
            return HTMLResponse(document, status_code=status_code)
        return RedirectResponse(_photo_url(frame.id, query, page=page), status_code=303)

    def _single_form_value(fields: dict[str, list[str]], name: str) -> str:
        values = fields.get(name, [])
        if len(values) != 1:
            raise ValueError(f"Campo ausente ou repetido: {name}")
        return values[0]

    async def mutate_fuji_recipe(request: Request, photo_id: str):
        frame = index.get(photo_id)
        if frame is None:
            return PlainTextResponse("Photo not found", status_code=404)
        if not write_enabled:
            return PlainTextResponse("Recipe writing is disabled", status_code=403)
        fields = await validated_form_fields(request, max_num_fields=20)
        if isinstance(fields, PlainTextResponse):
            return fields
        try:
            updates = {
                "FilmSimulation": _single_form_value(fields, "film_simulation"),
                "ExposureBias": _single_form_value(fields, "exposure_bias"),
                "DynamicRange": _single_form_value(fields, "dynamic_range"),
                "HighlightTone": _single_form_value(fields, "highlight_tone"),
                "ShadowTone": _single_form_value(fields, "shadow_tone"),
                "Color": _single_form_value(fields, "color"),
                "Sharpness": _single_form_value(fields, "sharpness"),
                "NoisReduction": _single_form_value(fields, "noise_reduction"),
                "GrainEffect": _single_form_value(fields, "grain_effect"),
                "WBShiftR": _single_form_value(fields, "wb_shift_r"),
                "WBShiftB": _single_form_value(fields, "wb_shift_b"),
                "LensModulationOpt": _single_form_value(fields, "lens_modulation"),
            }
            fuji_store.mutate(frame, updates)
        except ValueError as exc:
            return recipe_mutation_response(
                request, frame, str(exc), "error", 400, active_channel="fuji"
            )
        except FujiProfileConflictError as exc:
            return recipe_mutation_response(
                request, frame, str(exc), "error", 409, active_channel="fuji"
            )
        except (MalformedFujiProfileError, UnsupportedFujiProfileError) as exc:
            return recipe_mutation_response(
                request, frame, str(exc), "error", 422, active_channel="fuji"
            )
        except (LibrarySecurityError, PermissionError) as exc:
            return recipe_mutation_response(
                request, frame, str(exc), "error", 403, active_channel="fuji"
            )
        except (FujiProfileError, OSError) as exc:
            return recipe_mutation_response(
                request, frame, str(exc), "error", 500, active_channel="fuji"
            )
        return recipe_mutation_response(
            request,
            frame,
            "FP2 salvo. O XMP permaneceu inalterado.",
            "success",
            active_channel="fuji",
        )

    async def mutate_hdr_recipe(request: Request, photo_id: str):
        frame = index.get(photo_id)
        if frame is None:
            return PlainTextResponse("Photo not found", status_code=404)
        if not write_enabled:
            return PlainTextResponse("Recipe writing is disabled", status_code=403)
        fields = await validated_form_fields(request, max_num_fields=16)
        if isinstance(fields, PlainTextResponse):
            return fields
        try:
            enabled = _single_form_value(fields, "hdr_enabled")
            if enabled not in {"0", "1"}:
                raise ValueError("Modo HDR inválido")
            if enabled == "0":
                updates: dict[str, object | None] = {
                    "HDREditMode": "0",
                    "HDRMaxValue": None,
                    "SDRBrightness": None,
                    "SDRContrast": None,
                    "SDRClarity": None,
                    "SDRHighlights": None,
                    "SDRShadows": None,
                    "SDRWhites": None,
                    "SDRBlend": None,
                }
            else:
                current = xmp_store.read_develop(frame)
                allow_neutral_defaults = not current.hdr_enabled

                def hdr_value(name: str, default: str) -> str:
                    values = fields.get(name, [])
                    if not values and allow_neutral_defaults:
                        return default
                    if len(values) != 1:
                        raise ValueError(f"Campo ausente ou repetido: {name}")
                    return values[0]

                updates = {
                    "HDREditMode": "1",
                    "HDRMaxValue": hdr_value("hdr_max_value", "4.00"),
                    "SDRBrightness": hdr_value("sdr_brightness", "0"),
                    "SDRContrast": hdr_value("sdr_contrast", "0"),
                    "SDRClarity": hdr_value("sdr_clarity", "0"),
                    "SDRHighlights": hdr_value("sdr_highlights", "0"),
                    "SDRShadows": hdr_value("sdr_shadows", "0"),
                    "SDRWhites": hdr_value("sdr_whites", "0"),
                    "SDRBlend": hdr_value("sdr_blend", "0"),
                }
            xmp_store.mutate_develop(frame, updates)
        except ValueError as exc:
            return recipe_mutation_response(
                request, frame, str(exc), "error", 400, active_channel="hdr"
            )
        except XMPConflictError as exc:
            return recipe_mutation_response(
                request, frame, str(exc), "error", 409, active_channel="hdr"
            )
        except (MalformedXMPError, UnsupportedXMPError) as exc:
            return recipe_mutation_response(
                request, frame, str(exc), "error", 422, active_channel="hdr"
            )
        except (LibrarySecurityError, PermissionError) as exc:
            return recipe_mutation_response(
                request, frame, str(exc), "error", 403, active_channel="hdr"
            )
        except (XMPError, OSError) as exc:
            return recipe_mutation_response(
                request, frame, str(exc), "error", 500, active_channel="hdr"
            )
        return recipe_mutation_response(
            request,
            frame,
            "HDR salvo no XMP.",
            "success",
            active_channel="hdr",
        )

    async def sync_recipe(request: Request, photo_id: str, direction: str):
        frame = index.get(photo_id)
        if frame is None:
            return PlainTextResponse("Photo not found", status_code=404)
        validation = await validate_mutation(request)
        if isinstance(validation, PlainTextResponse):
            return validation
        try:
            if direction == "to-lightroom":
                recipe = fuji_store.read(frame)
                if recipe is None:
                    raise ValueError("Nenhum FP2 ou FP3 foi encontrado")
                updates, mapped = compatible_xmp_updates(recipe)
                xmp_store.mutate_develop(frame, updates)
                destination = "Lightroom XMP"
            elif direction == "to-fuji":
                develop = xmp_store.read_develop(frame)
                updates, mapped = compatible_fuji_updates(
                    develop.exposure,
                    develop.camera_profile,
                    develop.camera_profile_digest,
                    develop.white_balance,
                )
                fuji_store.mutate(frame, updates)
                destination = "FP2"
            else:
                return PlainTextResponse("Unsupported recipe direction", status_code=400)
        except ValueError as exc:
            return recipe_mutation_response(
                request, frame, str(exc), "error", 400, active_channel="transfer"
            )
        except (FujiProfileConflictError, XMPConflictError) as exc:
            return recipe_mutation_response(
                request, frame, str(exc), "error", 409, active_channel="transfer"
            )
        except (
            MalformedFujiProfileError,
            UnsupportedFujiProfileError,
            MalformedXMPError,
            UnsupportedXMPError,
        ) as exc:
            return recipe_mutation_response(
                request, frame, str(exc), "error", 422, active_channel="transfer"
            )
        except (LibrarySecurityError, PermissionError) as exc:
            return recipe_mutation_response(
                request, frame, str(exc), "error", 403, active_channel="transfer"
            )
        except (FujiProfileError, XMPError, OSError) as exc:
            return recipe_mutation_response(
                request, frame, str(exc), "error", 500, active_channel="transfer"
            )
        mapped_text = ", ".join(mapped)
        return recipe_mutation_response(
            request,
            frame,
            f"Aplicado em {destination}: {mapped_text}. Campos sem calibração foram preservados.",
            "success",
            active_channel="transfer",
        )

    def batch_error_response(message: str, status_code: int, query: FrameQuery, page: int):
        content = Section(
            icon("x", cls="empty-icon"),
            H1("Lote não aplicado"),
            P(message),
            A(
                "Voltar à seleção",
                href=_gallery_url(query, page=page),
                cls="button empty-action",
            ),
            cls="empty-state batch-error-state",
        )
        document = "\n".join(
            (
                "<!doctype html>",
                '<html lang="pt-BR">',
                "<head>",
                '<meta charset="utf-8">',
                '<meta name="viewport" content="width=device-width, initial-scale=1">',
                "<title>Lote não aplicado · PhotoTool</title>",
                f'<link rel="stylesheet" href="{asset_urls["style"]}">',
                '<script src="/asset/htmx"></script>',
                f'<script src="{asset_urls["app"]}"></script>',
                "</head>",
                "<body>",
                to_xml(_site_header("Curadoria", "/settings", "settings", "Abrir configurações")),
                to_xml(Main(content, cls="batch-result-page")),
                "</body>",
                "</html>",
            )
        )
        return HTMLResponse(document, status_code=status_code)

    async def apply_batch(request: Request):
        query, page = request_gallery_state(request)
        fields = await validated_form_fields(
            request,
            max_num_fields=64,
            max_body_bytes=MAX_BATCH_BODY_BYTES,
        )
        if isinstance(fields, PlainTextResponse):
            return fields
        if not write_enabled:
            return batch_error_response("A escrita XMP está desabilitada.", 403, query, page)
        try:
            photo_ids = parse_photo_ids(_batch_form_value(fields, "photo_ids"))
            plan = _batch_plan_from_fields(fields)
            result = batch_curator.apply(photo_ids, plan)
        except ValueError as exc:
            return batch_error_response(str(exc), 400, query, page)
        return (
            Title("Resultado do lote · PhotoTool"),
            _site_header("Curadoria", "/settings", "settings", "Abrir configurações"),
            Main(
                batch_result_panel(result, _gallery_url(query, page=page)),
                cls="batch-result-page",
            ),
        )

    def _duration_label(seconds: float) -> str:
        if seconds < 60:
            return f"{seconds:.1f}".replace(".", ",") + " s"
        rounded = round(seconds)
        minutes, remaining = divmod(rounded, 60)
        if minutes < 60:
            return f"{minutes} min {remaining} s"
        hours, minutes = divmod(minutes, 60)
        return f"{hours} h {minutes} min"

    def _sync_stat(label: str, value: object):
        return Div(Dt(label), Dd(value))

    def _sync_time(value: str):
        visible = value.replace("T", " ").replace("+00:00", " UTC")
        return Time(visible, datetime=value)

    def sync_progress(status: ReconciliationStatus):
        phase_labels = {
            "idle": "Aguardando",
            "preparing": "Preparando",
            "discovering": "Descobrindo arquivos",
            "reading_metadata": "Lendo metadata",
            "building_snapshot": "Montando snapshot",
            "validating": "Validando snapshot",
            "publishing": "Publicando snapshot",
            "complete": "Concluída",
            "failed": "Falhou",
        }
        statistics = []
        if status.directories_processed is not None:
            statistics.append(_sync_stat("Diretórios", status.directories_processed))
        if status.files_processed is not None:
            statistics.append(_sync_stat("Arquivos", status.files_processed))
        if status.photos_processed is not None:
            statistics.append(_sync_stat("Fotografias processadas", status.photos_processed))
        if status.photos_total is not None:
            statistics.append(_sync_stat("Fotografias encontradas", status.photos_total))
        if status.metadata_errors is not None:
            statistics.append(_sync_stat("Erros de metadata", status.metadata_errors))
        if status.elapsed_seconds is not None:
            statistics.append(
                _sync_stat("Tempo decorrido", _duration_label(status.elapsed_seconds))
            )

        progress = None
        percentage = None
        if status.running:
            if (
                status.photos_total is not None
                and status.photos_total > 0
                and status.photos_processed is not None
            ):
                observed_percentage = min(
                    100,
                    int(status.photos_processed * 100 / status.photos_total),
                )
                progress = ft(
                    "progress",
                    value=status.photos_processed,
                    max=status.photos_total,
                    aria_label=f"Progresso observado: {observed_percentage}%",
                )
                percentage = P(f"{observed_percentage}%", cls="sync-percentage")
            else:
                progress = ft(
                    "progress",
                    aria_label="Sincronização em andamento, total ainda desconhecido",
                )

        state_icon = (
            "x"
            if status.state == "failed"
            else ("check" if status.state == "complete" else "refresh")
        )
        return Div(
            Div(
                icon(state_icon, cls="spinner" if status.running else ""),
                Div(
                    Span(phase_labels[status.phase], cls="sync-phase"),
                    P(status.message),
                ),
                cls="sync-state-heading",
            ),
            progress,
            percentage,
            Dl(*statistics, cls="sync-statistics") if statistics else None,
            P(
                Span("Item atual", cls="sync-current-label"),
                Span(status.current_item),
                cls="sync-current",
            )
            if status.current_item is not None
            else None,
            cls=f"sync-progress status-{status.state}",
            role="alert" if status.state == "failed" else "status",
            aria_live="assertive" if status.state == "failed" else "polite",
            aria_busy="true" if status.running else "false",
        )

    def last_sync_result(result: SyncResult | None):
        if result is None:
            return Section(
                H2("Último resultado"),
                P("Nenhuma sincronização concluída registrada.", cls="settings-muted"),
                cls="last-sync",
            )
        entries = [
            _sync_stat("Início", _sync_time(result.started_at)),
            _sync_stat("Fim", _sync_time(result.finished_at)),
            _sync_stat("Duração", _duration_label(result.duration_seconds)),
        ]
        optional_counts = (
            ("Fotografias anteriores", result.old_photo_count),
            ("Fotografias observadas", result.new_photo_count),
            ("Adicionadas", result.added_count),
            ("Atualizadas", result.updated_count),
            ("Removidas", result.removed_count),
            ("Erros de metadata", result.metadata_error_count),
        )
        entries.extend(
            _sync_stat(label, value) for label, value in optional_counts if value is not None
        )
        return Section(
            H2("Último resultado"),
            Div(
                icon("check" if result.outcome == "success" else "x"),
                Span("Concluída" if result.outcome == "success" else "Falhou"),
                cls=f"last-sync-outcome status-{'complete' if result.outcome == 'success' else 'failed'}",
            ),
            Dl(*entries, cls="last-sync-statistics"),
            Div(
                P("Códigos de erro de metadata observados"),
                Div(*[Span(code) for code in result.metadata_errors], cls="metadata-error-codes"),
                cls="last-sync-errors",
            )
            if result.metadata_errors
            else None,
            cls="last-sync",
        )

    def sync_region(status_override: ReconciliationStatus | None = None):
        status = status_override or reconciler.status
        if status.running:
            action = Button(
                icon("refresh", cls="spinner"),
                Span("Sincronizando biblioteca"),
                type="button",
                cls="sync-button",
                disabled=True,
                aria_label="Sincronização da biblioteca em andamento",
            )
        else:
            action = Form(
                Input(type="hidden", name="csrf", value=csrf),
                Button(
                    icon("refresh"),
                    Span("Sincronizar biblioteca"),
                    type="submit",
                    cls="sync-button",
                    data_vibrate="true",
                ),
                method="post",
                action="/settings/sync",
                enctype="application/x-www-form-urlencoded",
                hx_post="/settings/sync",
                hx_target="#sync-region",
                hx_swap="outerHTML",
                hx_indicator="#sync-region",
                hx_disabled_elt="find button",
                cls="sync-form",
            )
        polling = (
            {
                "hx_get": "/settings/sync/status",
                "hx_trigger": "every 750ms",
                "hx_swap": "outerHTML",
            }
            if status.running
            else {}
        )
        return Div(
            action,
            sync_progress(status),
            last_sync_result(reconciler.last_result),
            id="sync-region",
            **polling,
        )

    def filter_form(
        query: FrameQuery,
        cameras: list[str],
        lenses: list[str],
        keywords: list[str],
        date_options: DateFilterOptions,
    ):
        active_count = _filter_count(query)
        active_label = f"{active_count} ativo" if active_count == 1 else f"{active_count} ativos"
        flag_value = query.flag or ""
        rating_value = "" if query.min_rating is None else str(query.min_rating)
        gps_value = query.gps or ""

        def initial_mode() -> str:
            if query.keyword:
                return "keywords"
            if query.camera or query.lens:
                return "equipment"
            if query.start_date or query.end_date:
                return "date"
            if query.gps:
                return "gps"
            if query.min_rating is not None:
                return "stars"
            return "editorial"

        active_mode = initial_mode()

        def filter_choice(
            name: str,
            value: str,
            label: str,
            visual,
            active_value: str,
            *,
            aria_label: str | None = None,
            css_class: str = "",
        ):
            active = value == active_value
            return Label(
                Input(
                    type="radio",
                    name=name,
                    value=value,
                    checked=active,
                    aria_label=aria_label or label,
                ),
                Div(visual, cls="filter-choice-mark"),
                Span(label, cls="filter-choice-label"),
                Span(icon("check"), cls="filter-choice-selected", aria_hidden="true"),
                cls=f"filter-choice {'is-active' if active else ''} {css_class}".strip(),
                data_selected="true" if active else "false",
                data_pressable="true",
            )

        def filter_group(legend: str, choices, *, css_class: str = ""):
            return ft(
                "fieldset",
                ft("legend", legend),
                Div(*choices, cls=f"filter-choice-grid {css_class}".strip()),
                cls="filter-group",
            )

        def rating_visual(value: str):
            rating = int(value) if value else None
            return Div(
                icon("star" if rating else "star-off"),
                cls="filter-rating-mark",
            )

        def mode_status(mode: str) -> str | None:
            if mode == "editorial" and query.flag:
                return {"pick": "Pick", "unflagged": "Sem flag", "reject": "Reject"}[query.flag]
            if mode == "stars" and query.min_rating is not None:
                return f"{query.min_rating}+"
            if mode == "gps" and query.gps:
                return "Com" if query.gps == "present" else "Sem"
            if mode == "keywords" and query.keyword:
                return _keyword_display(query.keyword)
            if mode == "date" and (query.start_date or query.end_date):
                return "Ativo"
            if mode == "equipment" and (query.camera or query.lens):
                return "Ativo"
            return None

        def mode_input(mode: str):
            return Input(
                type="radio",
                id=f"filter-mode-{mode}",
                name="_filter_mode",
                value=mode,
                checked=active_mode == mode,
                cls="filter-mode-input",
                form="filter-mode-tabs",
            )

        def mode_tab(mode: str, label: str, visual):
            status = mode_status(mode)
            return Label(
                visual,
                Span(label, cls="filter-mode-label"),
                Span(status, cls="filter-mode-status") if status else None,
                Span(icon("check"), cls="filter-mode-selected", aria_hidden="true"),
                _for=f"filter-mode-{mode}",
                cls=f"filter-mode-tab filter-mode-tab-{mode}",
                role="tab",
                aria_selected="true" if active_mode == mode else "false",
                data_pressable="true",
            )

        def mode_hero(icon_name: str, title: str, text: str | None = None, *, text_cls: str = ""):
            return Div(
                icon(icon_name),
                Div(H2(title), P(text, cls=text_cls) if text else None, cls="filter-mode-copy"),
                cls="filter-mode-hero",
            )

        def picker_details(
            name: str,
            label: str,
            icon_name: str,
            value: str | None,
            options: list[str],
            placeholder: str,
        ):
            datalist_id = f"{name}-filter-options"
            value_label = value or placeholder
            return ft(
                "details",
                ft(
                    "summary",
                    icon(icon_name),
                    Span(label, cls="filter-trigger-label"),
                    Span(value_label, cls="filter-trigger-value"),
                    cls="filter-trigger",
                    data_pressable="true",
                ),
                Div(
                    Label(
                        Span(f"Pesquisar {label.casefold()}"),
                        Input(
                            type="search",
                            id=f"{name}-filter-input",
                            name=name,
                            value=value or "",
                            list=datalist_id,
                            placeholder=placeholder,
                            autocomplete="off",
                            data_filter_draft="true",
                            data_empty_label=placeholder,
                        ),
                    ),
                    ft("datalist", *[Option(value=option) for option in options], id=datalist_id),
                    Button(
                        icon("x"),
                        Span(f"Limpar {label.casefold()}"),
                        type="button",
                        cls="filter-clear filter-picker-clear",
                        data_clear_filter=f"{name}-filter-input",
                        data_pressable="true",
                    )
                    if value
                    else None,
                    cls="filter-popover-fields",
                ),
                cls="filter-popover filter-picker",
            )

        flag_choices = (
            filter_choice("flag", "", "Todos", icon("grid"), flag_value),
            filter_choice(
                "flag",
                "pick",
                "Pick",
                flag_icon(Flag.PICK),
                flag_value,
                css_class="choice-pick",
            ),
            filter_choice(
                "flag",
                "unflagged",
                "Sem flag",
                flag_icon(Flag.UNFLAGGED),
                flag_value,
            ),
            filter_choice(
                "flag",
                "reject",
                "Reject",
                flag_icon(Flag.REJECT),
                flag_value,
                css_class="choice-reject",
            ),
        )
        rating_choices = tuple(
            filter_choice(
                "min_rating",
                value,
                "Qualquer" if value == "" else f"{value}+",
                rating_visual(value),
                rating_value,
                aria_label="Qualquer nota" if value == "" else f"No mínimo {value} estrelas",
            )
            for value in ("", "0", "1", "2", "3", "4", "5")
        )
        gps_choices = (
            filter_choice("gps", "", "Qualquer", icon("pin"), gps_value),
            filter_choice("gps", "present", "Com GPS", icon("pin"), gps_value),
            filter_choice("gps", "missing", "Sem GPS", icon("pin-off"), gps_value),
        )

        def date_button(
            level: str,
            label: str,
            start: str,
            end: str,
            count: int,
            *,
            year: int,
            month: int | None = None,
            day: int | None = None,
            active: bool = False,
        ):
            return Button(
                Span(label, cls="date-choice-label"),
                Span(str(count), cls="date-choice-count", aria_label=f"{count} fotografias"),
                Span(icon("check"), cls="filter-choice-selected", aria_hidden="true"),
                type="button",
                cls=f"date-choice date-choice-{level} {'is-active' if active else ''}".strip(),
                aria_pressed="true" if active else "false",
                data_date_choice="true",
                data_date_level=level,
                data_date_year=str(year),
                data_date_month="" if month is None else str(month),
                data_date_day="" if day is None else str(day),
                data_date_start=start,
                data_date_end=end,
                data_pressable="true",
            )

        def date_drilldown():
            selected_level, selected_year, selected_month, selected_day = _date_selection(query)
            visible_level = "year"
            if selected_year is not None:
                visible_level = "month"
            if selected_month is not None:
                visible_level = "day"
            date_label_text = _date_range_label(query.start_date, query.end_date)

            def view_button(
                label: str, level: str, *, year: int | None = None, month: int | None = None
            ):
                return Button(
                    label,
                    type="button",
                    cls=f"date-breadcrumb-step {'is-active' if visible_level == level else ''}".strip(),
                    data_date_view=level,
                    data_date_year="" if year is None else str(year),
                    data_date_month="" if month is None else str(month),
                    data_pressable="true",
                )

            year_choices = [
                date_button(
                    "year",
                    str(year),
                    *_year_range(year),
                    count,
                    year=year,
                    active=selected_level == "year" and selected_year == year,
                )
                for year, count in date_options.years
            ]
            month_sections = []
            day_sections = []
            for year, _year_count in date_options.years:
                month_choices = []
                for month, month_count in date_options.months_for(year):
                    start, end = _month_range(year, month)
                    month_choices.append(
                        date_button(
                            "month",
                            _month_short_name(month),
                            start,
                            end,
                            month_count,
                            year=year,
                            month=month,
                            active=selected_level == "month"
                            and selected_year == year
                            and selected_month == month,
                        )
                    )
                    days = date_options.days_for(year, month)
                    day_sections.append(
                        Div(
                            *[
                                date_button(
                                    "day",
                                    f"{day:02d}",
                                    *_day_range(year, month, day),
                                    day_count,
                                    year=year,
                                    month=month,
                                    day=day,
                                    active=selected_level == "day"
                                    and selected_year == year
                                    and selected_month == month
                                    and selected_day == day,
                                )
                                for day, day_count in days
                            ],
                            cls="date-choice-grid date-day-grid date-level-panel",
                            data_date_level_panel="day",
                            data_date_year=str(year),
                            data_date_month=str(month),
                            hidden=not (selected_year == year and selected_month == month),
                        )
                    )
                month_sections.append(
                    Div(
                        *month_choices,
                        cls="date-choice-grid date-month-grid date-level-panel",
                        data_date_level_panel="month",
                        data_date_year=str(year),
                        hidden=selected_year != year,
                    )
                )

            return Div(
                Div(
                    view_button("Anos", "year"),
                    Button(
                        "" if selected_year is None else str(selected_year),
                        type="button",
                        cls="date-breadcrumb-step date-breadcrumb-year",
                        data_date_view="month",
                        data_date_crumb="year",
                        data_date_year="" if selected_year is None else str(selected_year),
                        data_pressable="true",
                        hidden=selected_year is None,
                    ),
                    Button(
                        "" if selected_month is None else _month_short_name(selected_month),
                        type="button",
                        cls="date-breadcrumb-step date-breadcrumb-month",
                        data_date_view="day",
                        data_date_crumb="month",
                        data_date_year="" if selected_year is None else str(selected_year),
                        data_date_month="" if selected_month is None else str(selected_month),
                        data_pressable="true",
                        hidden=selected_month is None,
                    ),
                    Span(
                        "" if selected_day is None else f"{selected_day:02d}",
                        cls="date-breadcrumb-current date-breadcrumb-day",
                        data_date_crumb="day",
                        hidden=selected_day is None,
                    ),
                    cls="date-breadcrumb",
                    aria_label="Nível do recorte por data",
                ),
                Div(
                    *year_choices,
                    cls="date-choice-grid date-year-grid date-level-panel",
                    data_date_level_panel="year",
                    hidden=visible_level != "year",
                ),
                *month_sections,
                *day_sections,
                P("Nenhuma data de captura observada no snapshot.", cls="date-empty")
                if not date_options.years
                else None,
                ft(
                    "details",
                    ft(
                        "summary",
                        icon("calendar"),
                        Span("Intervalo específico"),
                        Span(date_label_text, cls="filter-trigger-value date-current-range"),
                        cls="filter-trigger filter-date-trigger",
                        data_pressable="true",
                    ),
                    Div(
                        Label(
                            Span("Início"),
                            Input(
                                type="date",
                                id="date-start-input",
                                name="start",
                                value=query.start_date or "",
                                data_date_bound="start",
                            ),
                        ),
                        Label(
                            Span("Fim"),
                            Input(
                                type="date",
                                id="date-end-input",
                                name="end",
                                value=query.end_date or "",
                                data_date_bound="end",
                            ),
                        ),
                        Button(
                            icon("x"),
                            Span("Limpar data"),
                            type="button",
                            cls="filter-clear filter-picker-clear date-clear-button",
                            data_date_clear="true",
                            data_pressable="true",
                        ),
                        cls="filter-popover-fields filter-date-fields",
                    ),
                    cls="filter-popover filter-date-popover",
                    open=selected_level == "interval",
                ),
                ft(
                    "noscript",
                    P(
                        "Sem JavaScript, use Intervalo específico e pressione Aplicar.",
                        cls="date-noscript",
                    ),
                ),
                cls="date-drilldown",
                data_date_drilldown="true",
            )

        mode_shell = Div(
            *[
                mode_input(mode)
                for mode in ("editorial", "stars", "gps", "keywords", "date", "equipment")
            ],
            Div(
                mode_tab("editorial", "Editorial", flag_icon(Flag.PICK)),
                mode_tab("stars", "Estrelas", icon("star")),
                mode_tab("gps", "GPS", icon("pin")),
                mode_tab("keywords", "Keywords", icon("tag")),
                mode_tab("date", "Data", icon("calendar")),
                mode_tab("equipment", "Equip.", icon("camera")),
                cls="filter-mode-rail",
                role="tablist",
                aria_label="Modos de refinamento",
            ),
            Div(
                Section(
                    mode_hero("grid", "Decisão editorial"),
                    filter_group("Estado editorial", flag_choices, css_class="flag-filter-grid"),
                    cls="filter-mode-panel mode-editorial-panel",
                ),
                Section(
                    mode_hero("star", "Nota mínima"),
                    filter_group(
                        "Estrelas mínimas", rating_choices, css_class="rating-filter-grid"
                    ),
                    cls="filter-mode-panel mode-stars-panel",
                ),
                Section(
                    mode_hero("pin", "Localização"),
                    filter_group("GPS", gps_choices, css_class="gps-filter-grid"),
                    cls="filter-mode-panel mode-gps-panel",
                ),
                Section(
                    mode_hero(
                        "tag", "Keyword", _keyword_display(query.keyword) if query.keyword else None
                    ),
                    picker_details(
                        "keyword",
                        "Keyword",
                        "tag",
                        query.keyword,
                        keywords,
                        "Todas as keywords",
                    ),
                    cls="filter-mode-panel mode-keywords-panel",
                ),
                Section(
                    mode_hero(
                        "calendar",
                        "Recorte no tempo",
                        _date_range_label(query.start_date, query.end_date),
                        text_cls="date-current-range",
                    ),
                    date_drilldown(),
                    cls="filter-mode-panel mode-date-panel",
                ),
                Section(
                    mode_hero("camera", "Câmera e lente"),
                    Div(
                        picker_details(
                            "camera",
                            "Câmera",
                            "camera",
                            query.camera,
                            cameras,
                            "Todas as câmeras",
                        ),
                        picker_details(
                            "lens",
                            "Lente",
                            "lens",
                            query.lens,
                            lenses,
                            "Todas as lentes",
                        ),
                        cls="filter-equipment-stack",
                    ),
                    cls="filter-mode-panel mode-equipment-panel",
                ),
                cls="filter-mode-stack",
            ),
            cls="filter-mode-shell",
        )

        return Form(
            Div(
                Label(
                    Span("Buscar", cls="sr-only"),
                    Input(
                        type="search",
                        name="q",
                        value=query.search or "",
                        placeholder="Nome, câmera ou lente",
                        autocomplete="off",
                    ),
                    cls="filter-search-label",
                ),
                Button(
                    icon("search"),
                    Span("Buscar", cls="sr-only"),
                    type="submit",
                    cls="search-submit",
                    aria_label="Buscar fotografias",
                    title="Buscar fotografias",
                    data_pressable="true",
                ),
                ft(
                    "details",
                    ft(
                        "summary",
                        icon("adjustments"),
                        Span("Filtros", cls="filter-toggle-label"),
                        Span(active_label, cls="filter-toggle-count") if active_count else None,
                        cls="filter-toggle",
                        aria_label="Abrir filtros",
                        data_pressable="true",
                    ),
                    Div(
                        Div(
                            Span("Filtros", cls="filter-panel-kicker"),
                            cls="filter-panel-heading",
                        ),
                        mode_shell,
                        Div(
                            Button(
                                icon("check"),
                                Span("Aplicar"),
                                type="submit",
                                cls="filter-submit",
                                data_pressable="true",
                            ),
                            A(
                                icon("x"),
                                Span("Limpar"),
                                href="/",
                                cls="filter-clear filter-clear-panel",
                                data_pressable="true",
                            ),
                            cls="filter-actions",
                        ),
                        cls="filter-panel",
                    ),
                    cls="filter-disclosure",
                ),
                A(
                    icon("x"),
                    Span("Limpar", cls="filter-clear-label"),
                    href="/",
                    cls=f"filter-clear filter-clear-compact {'is-empty' if active_count == 0 else ''}",
                    aria_label="Limpar filtros",
                    title="Limpar filtros",
                    data_pressable="true",
                ),
                cls=f"filter-command-bar {'has-active-filters' if active_count else 'no-active-filters'}",
            ),
            method="get",
            action="/",
            cls="filter-form",
            role="search",
            aria_label="Buscar e filtrar fotografias",
        )

    def active_filter_summary(query: FrameQuery):
        chips = []

        def chip(label: str, *keys: str):
            chips.append(
                A(
                    Span(label),
                    icon("x"),
                    href=_filter_url_without(query, *keys),
                    cls="active-filter-chip",
                    aria_label=f"Remover filtro aplicado {label}",
                    data_applied_clear_query=",".join(keys),
                    data_pressable="true",
                )
            )

        if query.search:
            chip(f"Busca · {query.search}", "q")
        if query.keyword:
            chip(f"Keyword · {_keyword_display(query.keyword)}", "keyword")
        if query.start_date or query.end_date:
            chip(
                f"Data · {query.start_date or 'início'} – {query.end_date or 'fim'}", "start", "end"
            )
        if query.flag:
            chip({"pick": "Pick", "unflagged": "Sem flag", "reject": "Reject"}[query.flag], "flag")
        if query.min_rating is not None:
            chip(f"{query.min_rating}+ estrelas", "min_rating")
        if query.gps:
            chip("Com GPS" if query.gps == "present" else "Sem GPS", "gps")
        if query.camera:
            chip(f"Câmera · {query.camera}", "camera")
        if query.lens:
            chip(f"Lente · {query.lens}", "lens")
        if not chips:
            return None
        return Div(
            Span("Filtros ativos", cls="active-filters-label"),
            Div(*chips, cls="active-filter-chips"),
            A(
                icon("x"),
                Span("Limpar tudo"),
                href="/",
                cls="active-filters-clear",
                data_pressable="true",
            ),
            cls="active-filters",
        )

    def result_summary(total: int):
        noun = "fotografia" if total == 1 else "fotografias"
        return P(
            Span(f"{total} {noun} · mais recentes primeiro", cls="sr-only"),
            Span(str(total), cls="result-count-number", aria_hidden="true"),
            Span(noun, aria_hidden="true"),
            Span("recentes primeiro", cls="result-order", aria_hidden="true"),
            cls="folder-summary result-summary",
            aria_label=f"{total} {noun}, mais recentes primeiro",
        )

    def library_view(query: FrameQuery, page: int):
        total = index.query_count(query)
        cameras, lenses = index.filter_options()
        keywords = index.keyword_options(limit=200)
        date_options = index.date_filter_options()
        toolbar = Div(
            filter_form(query, cameras, lenses, keywords, date_options),
            active_filter_summary(query),
            cls="library-toolbar",
        )
        summary = Div(
            result_summary(total),
            batch_mode_button(),
            cls="gallery-summary-row",
        )
        body = (
            (summary, _empty_state(query))
            if total == 0
            else (
                summary,
                Div(
                    *gallery_fragment(query, page),
                    id="gallery",
                    cls="gallery",
                    data_masonry_gallery="true",
                ),
            )
        )
        return Div(
            toolbar,
            *body,
            batch_workspace(
                _post_url("/batch/apply", query, page=page),
                csrf,
                write_enabled=write_enabled,
            ),
            id="library-view",
        )

    def query_error_response(response: PlainTextResponse):
        message = response.body.decode("utf-8", errors="replace")
        title = "Filtro inválido"
        document = "\n".join(
            (
                "<!doctype html>",
                '<html lang="pt-BR">',
                "<head>",
                '<meta charset="utf-8">',
                '<meta name="viewport" content="width=device-width, initial-scale=1">',
                f"<title>{title} · PhotoTool</title>",
                f'<link rel="stylesheet" href="{asset_urls["style"]}">',
                f'<script src="{asset_urls["app"]}"></script>',
                "</head>",
                "<body>",
                to_xml(_site_header("Curadoria", "/settings", "settings", "Abrir configurações")),
                to_xml(
                    Main(
                        Section(
                            icon("x", cls="empty-icon"),
                            H2(title),
                            P(
                                "A URL trouxe um filtro fora do contrato da galeria. "
                                "Limpe a seleção e aplique os filtros novamente."
                            ),
                            Small(message, cls="query-error-code"),
                            A("Limpar filtros", href="/", cls="button empty-action"),
                            cls="empty-state query-error-state",
                        ),
                        cls="gallery-shell",
                    )
                ),
                "</body>",
                "</html>",
            )
        )
        return HTMLResponse(document, status_code=response.status_code)

    @app.get("/asset/htmx")
    def htmx_asset():
        return FileResponse(STATIC_DIRECTORY / "htmx.min.js", media_type="text/javascript")

    @app.get("/asset/app")
    def app_asset(request: Request):
        return FileResponse(
            STATIC_DIRECTORY / "app.js",
            media_type="text/javascript",
            headers=_asset_cache_headers(asset_versions["app"], request.query_params.get("v")),
        )

    @app.get("/asset/style")
    def css_asset(request: Request):
        return FileResponse(
            STATIC_DIRECTORY / "app.css",
            media_type="text/css",
            headers=_asset_cache_headers(asset_versions["style"], request.query_params.get("v")),
        )

    @app.get("/")
    def gallery_page(request: Request):
        parsed = _gallery_query_from_params(request.query_params)
        if isinstance(parsed, PlainTextResponse):
            return query_error_response(parsed)
        query, page = parsed
        return (
            Title("PhotoTool · Curadoria"),
            _site_header("Curadoria", "/settings", "settings", "Abrir configurações"),
            Main(library_view(query, page), cls="gallery-shell"),
        )

    @app.get("/settings")
    def settings_page():
        return (
            Title("PhotoTool · Configurações"),
            _site_header("Configurações", "/", "grid", "Voltar à galeria"),
            Main(
                Section(
                    Div(icon("settings"), cls="settings-mark", aria_hidden="true"),
                    H2("Biblioteca"),
                    P(
                        "A sincronização lê a biblioteca e publica um novo snapshot somente "
                        "depois da validação. A galeria continua usando o snapshot anterior "
                        "durante o trabalho.",
                        cls="settings-intro",
                    ),
                    sync_region(),
                    cls="settings-panel",
                ),
                cls="settings-shell",
            ),
        )

    @app.get("/settings/sync/status")
    def settings_sync_status():
        return HTMLResponse(to_xml(sync_region()))

    @app.post("/settings/sync")
    async def start_settings_sync(request: Request):
        validation = await validate_form_request(request)
        if isinstance(validation, PlainTextResponse):
            return validation
        started = reconciler.start()
        if request.headers.get("HX-Request") == "true":
            return HTMLResponse(
                to_xml(sync_region(None if started.started else started.status)),
                headers={"X-PhotoTool-Sync": "started" if started.started else "already-running"},
            )
        return RedirectResponse("/settings", status_code=303)

    @app.get("/gallery")
    def gallery_next_page(request: Request):
        parsed = _gallery_query_from_params(request.query_params)
        if isinstance(parsed, PlainTextResponse):
            return parsed
        query, page = parsed
        return tuple(gallery_fragment(query, page))

    @app.get("/photo/{photo_id}")
    def photo_page(request: Request, photo_id: str):
        frame = index.get(photo_id)
        if frame is None:
            return PlainTextResponse("Photo not found", status_code=404)
        parsed = _gallery_query_from_params(request.query_params)
        if isinstance(parsed, PlainTextResponse):
            return query_error_response(parsed)
        query, page = parsed
        return Title(f"{frame.display_name} · Curadoria"), Main(
            review_panel(frame, query, page), cls="review-page"
        )

    @app.get("/preview/{photo_id}")
    def photo_preview(photo_id: str):
        frame = index.get(photo_id)
        if frame is None:
            return PlainTextResponse("Photo not found", status_code=404)
        try:
            source = previews.open_preview(frame)
        except (PreviewError, LibrarySecurityError, OSError) as exc:
            return PlainTextResponse(str(exc), status_code=422)

        def stream_preview():
            try:
                while chunk := os.read(source.descriptor, 1024 * 1024):
                    yield chunk
            finally:
                os.close(source.descriptor)

        return StreamingResponse(
            stream_preview(),
            media_type=source.media_type,
            headers={
                "Cache-Control": "private, max-age=3600",
                "Content-Length": str(source.size),
            },
        )

    @app.post("/photo/{photo_id}/flag/{value}")
    async def set_flag(request: Request, photo_id: str, value: str):
        if value not in {flag.value for flag in MUTABLE_FLAGS}:
            return PlainTextResponse("Unsupported flag", status_code=400)
        return await mutate(request, photo_id, "flag", value)

    @app.post("/photo/{photo_id}/rating/{value}")
    async def set_rating(request: Request, photo_id: str, value: str):
        if value not in {str(rating) for rating in range(6)}:
            return PlainTextResponse("Unsupported rating", status_code=400)
        return await mutate(request, photo_id, "rating", value)

    @app.post("/photo/{photo_id}/label/{value}")
    async def set_label(request: Request, photo_id: str, value: str):
        if value not in {"none", "Red", "Yellow", "Green"}:
            return PlainTextResponse("Unsupported label", status_code=400)
        return await mutate(request, photo_id, "label", value)

    @app.post("/photo/{photo_id}/keyword/add")
    async def add_keyword(request: Request, photo_id: str):
        return await mutate_keyword(request, photo_id, "add")

    @app.post("/photo/{photo_id}/keyword/remove")
    async def remove_keyword(request: Request, photo_id: str):
        return await mutate_keyword(request, photo_id, "remove")

    @app.post("/photo/{photo_id}/recipe/fuji")
    async def save_fuji_recipe(request: Request, photo_id: str):
        return await mutate_fuji_recipe(request, photo_id)

    @app.post("/photo/{photo_id}/recipe/hdr")
    async def save_hdr_recipe(request: Request, photo_id: str):
        return await mutate_hdr_recipe(request, photo_id)

    @app.post("/photo/{photo_id}/recipe/to-lightroom")
    async def apply_fuji_to_lightroom(request: Request, photo_id: str):
        return await sync_recipe(request, photo_id, "to-lightroom")

    @app.post("/photo/{photo_id}/recipe/to-fuji")
    async def apply_lightroom_to_fuji(request: Request, photo_id: str):
        return await sync_recipe(request, photo_id, "to-fuji")

    @app.post("/batch/apply")
    async def apply_batch_route(request: Request):
        return await apply_batch(request)

    @app.post("/card/{photo_id}/flag/{value}")
    async def set_card_flag(request: Request, photo_id: str, value: str):
        if value not in {flag.value for flag in MUTABLE_FLAGS}:
            return PlainTextResponse("Unsupported flag", status_code=400)
        return await mutate(request, photo_id, "flag", value, surface="card")

    @app.post("/card/{photo_id}/rating/{value}")
    async def set_card_rating(request: Request, photo_id: str, value: str):
        if value not in {str(rating) for rating in range(6)}:
            return PlainTextResponse("Unsupported rating", status_code=400)
        return await mutate(request, photo_id, "rating", value, surface="card")

    @app.post("/card/{photo_id}/label/{value}")
    async def set_card_label(request: Request, photo_id: str, value: str):
        if value not in {"none", "Red", "Yellow", "Green"}:
            return PlainTextResponse("Unsupported label", status_code=400)
        return await mutate(request, photo_id, "label", value, surface="card")

    return app
