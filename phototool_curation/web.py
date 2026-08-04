from __future__ import annotations

import ipaddress
import os
import secrets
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

from .domain import EditorialState, Flag, PhotoFrame
from .icons import flag_icon, icon, label_swatch, star_strip
from .library import (
    CurationIndex,
    LibraryBoundary,
    LibrarySecurityError,
    prepare_cache_directory,
)
from .previews import PreviewError, PreviewService
from .reconciliation import IndexReconciler, ReconciliationStatus, SyncResult, SyncSummaryStore
from .xmp import (
    MalformedXMPError,
    UnsupportedXMPError,
    XMPConflictError,
    XMPError,
    XMPStore,
)

PAGE_SIZE = 24
STATIC_DIRECTORY = Path(__file__).parent / "static"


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


def _state_words(state: EditorialState) -> str:
    flag = {
        Flag.PICK: "Pick",
        Flag.UNFLAGGED: "Sem flag",
        Flag.REJECT: "Reject",
    }[state.flag]
    label = {None: "sem cor", "Red": "vermelho", "Yellow": "amarelo", "Green": "verde"}[state.label]
    stars = "1 estrela" if state.rating == 1 else f"{state.rating} estrelas"
    return f"{flag}, {stars}, {label}"


def _icon_button_content(name: str, label: str):
    return icon(name), Span(label, cls="sr-only")


def _card_state(state: EditorialState):
    indicators = []
    if state.flag is not Flag.UNFLAGGED:
        indicators.append(flag_icon(state.flag))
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


def _empty_state():
    return Section(
        icon("grid", cls="empty-icon"),
        H2("Nenhuma fotografia disponível"),
        P("Abra as configurações para sincronizar a biblioteca."),
        A("Abrir configurações", href="/settings", cls="button empty-action"),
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
    previews = PreviewService(boundary, cache_boundary)
    csrf = csrf_token or secrets.token_urlsafe(32)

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
            Link(rel="stylesheet", href="/asset/style"),
            Script(src="/asset/htmx"),
            Script(src="/asset/app"),
        ),
    )
    app.state.library_boundary = boundary
    app.state.cache_boundary = cache_boundary
    app.state.curation_index = index
    app.state.index_reconciler = reconciler
    app.state.xmp_store = xmp_store
    app.state.preview_service = previews
    app.state.csrf_token = csrf
    app.state.write_enabled = write_enabled
    app.on_event("shutdown")(reconciler.shutdown)

    def read_state(frame: PhotoFrame) -> tuple[EditorialState | None, str | None]:
        try:
            return xmp_store.read(frame), None
        except (XMPError, LibrarySecurityError, OSError) as exc:
            return None, str(exc)

    def photo_card(
        frame: PhotoFrame,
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
                ),
                Span(frame.display_name, cls="sr-only"),
                Div(state_visual, cls="card-meta") if state_visual is not None else None,
                href=f"/photo/{frame.id}",
                aria_label=f"Abrir {frame.display_name}. {accessible_state}",
                title=f"{frame.display_name} · {accessible_state}",
            ),
            Button(
                icon("adjustments"),
                Span("Abrir curadoria rápida", cls="sr-only"),
                type="button",
                cls="quick-toggle",
                aria_label=f"Abrir curadoria rápida de {frame.display_name}",
                title="Abrir curadoria rápida",
                aria_expanded="true" if editor_open else "false",
                aria_controls=editor_id,
                data_quick_toggle="true",
            ),
            quick_editor(
                frame,
                state,
                error,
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
            data_editor_open="true" if editor_open else "false",
        )

    def gallery_fragment(folder: str, page: int):
        frames = index.list_frames(folder, page, PAGE_SIZE)
        cards = [photo_card(frame) for frame in frames]
        loaded = page * PAGE_SIZE
        total = index.count(folder)
        if loaded < total:
            cards.append(
                Div(
                    icon("refresh", cls="spinner"),
                    Span("Carregando mais fotografias", cls="sr-only"),
                    id=f"page-{page + 1}",
                    cls="page-sentinel",
                    role="status",
                    aria_label="Carregando mais fotografias",
                    hx_get=_query_url("/gallery", folder=folder, page=page + 1),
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
        path = f"/photo/{frame.id}/{field}/{value}"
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
            hx_swap="outerHTML",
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
        path = f"/card/{frame.id}/{field}/{value}"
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
        *,
        message: str | None = None,
        message_kind: str = "normal",
    ):
        disabled = not write_enabled or not frame.writable or state is None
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

        effective = state or EditorialState()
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
                    active=effective.flag is Flag.PICK,
                    css_class="flag-pick",
                    disabled=disabled,
                ),
                quick_action_form(
                    frame,
                    "flag",
                    "unflagged",
                    "Remover flag",
                    flag_icon(Flag.UNFLAGGED),
                    active=effective.flag is Flag.UNFLAGGED,
                    disabled=disabled,
                ),
                quick_action_form(
                    frame,
                    "flag",
                    "reject",
                    "Marcar como Reject",
                    flag_icon(Flag.REJECT),
                    active=effective.flag is Flag.REJECT,
                    css_class="flag-reject",
                    disabled=disabled,
                ),
                cls="quick-control-row quick-flags",
                role="group",
                aria_label="Flag",
            ),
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
        message: str | None = None,
        message_kind: str = "normal",
    ):
        state, state_error = read_state(frame)
        disabled = not write_enabled or not frame.writable or state is None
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

        effective = state or EditorialState()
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
                        active=effective.flag is Flag.PICK,
                        css_class="flag-pick",
                        shortcut="p",
                        disabled=disabled,
                    ),
                    action_form(
                        frame,
                        "flag",
                        "unflagged",
                        "Remover flag",
                        flag_icon(Flag.UNFLAGGED),
                        active=effective.flag is Flag.UNFLAGGED,
                        shortcut="u",
                        disabled=disabled,
                    ),
                    action_form(
                        frame,
                        "flag",
                        "reject",
                        "Marcar como Reject",
                        flag_icon(Flag.REJECT),
                        active=effective.flag is Flag.REJECT,
                        css_class="flag-reject",
                        shortcut="x",
                        disabled=disabled,
                    ),
                    cls="control-row flags",
                    role="group",
                    aria_label="Flag",
                ),
                cls="control-group",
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
                            active=effective.rating == rating,
                            shortcut=str(rating),
                            disabled=disabled,
                        )
                        for rating in range(6)
                    ],
                    cls="control-row ratings",
                    role="group",
                    aria_label="Estrelas",
                ),
                cls="control-group",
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
                    cls="control-row labels",
                    role="group",
                    aria_label="Cor",
                ),
                cls="control-group",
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
            cls="review-controls",
            aria_busy="false",
        )

    def navigation_control(target: PhotoFrame | None, icon_name: str, label: str):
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
            href=f"/photo/{target.id}",
            cls="nav-button",
            aria_label=label,
            title=label,
        )

    def review_panel(
        frame: PhotoFrame,
        message: str | None = None,
        message_kind: str = "normal",
    ):
        previous, following = index.neighbors(frame)
        previous_url = f"/photo/{previous.id}" if previous is not None else None
        following_url = f"/photo/{following.id}" if following is not None else None
        return Section(
            Div(
                navigation_control(previous, "chevron-left", "Fotografia anterior"),
                A(
                    H1(frame.display_name),
                    Small(f"{frame.folder} · {frame.authority_rel}"),
                    href=_query_url("/", folder=frame.folder),
                    cls="review-title",
                    aria_label=f"Voltar à galeria de {frame.folder}",
                    title="Voltar à galeria",
                ),
                navigation_control(following, "chevron-right", "Próxima fotografia"),
                cls="review-topbar",
            ),
            Div(
                Img(
                    src=f"/preview/{frame.id}?v={frame.preview_version}",
                    alt=f"Prévia de {frame.display_name}",
                    width=frame.preview_width,
                    height=frame.preview_height,
                ),
                cls="review-image",
            ),
            Div(
                review_controls(frame, message=message, message_kind=message_kind),
                _metadata_panel(frame),
                cls="review-sidebar",
            ),
            id="review",
            cls=f"review-panel state-{message_kind}",
            data_photo_review="true",
            data_previous_url=previous_url,
            data_next_url=following_url,
            data_metadata_status=frame.metadata.status,
        )

    def mutation_error(
        request: Request,
        frame: PhotoFrame,
        message: str,
        status_code: int,
        *,
        surface: str,
    ):
        if surface == "card":
            fragment = photo_card(
                frame,
                message=message,
                message_kind="error",
                editor_open=True,
            )
        else:
            fragment = review_controls(frame, message=message, message_kind="error")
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
                        A("Voltar à galeria", href=_query_url("/", folder=frame.folder)),
                        fragment,
                        cls="gallery-shell card-fallback",
                    )
                ),
                status_code=status_code,
            )
        return HTMLResponse(
            to_xml(review_panel(frame, message=message, message_kind="error")),
            status_code=status_code,
        )

    async def validate_form_request(request: Request) -> str | PlainTextResponse:
        content_length = request.headers.get("content-length")
        if content_length and (not content_length.isdigit() or int(content_length) > 4096):
            return PlainTextResponse("Request body is too large", status_code=413)
        chunks: list[bytes] = []
        body_size = 0
        async for chunk in request.stream():
            body_size += len(chunk)
            if body_size > 4096:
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
                max_num_fields=8,
            )
        except (UnicodeDecodeError, ValueError):
            return PlainTextResponse("Malformed form body", status_code=400)
        submitted_values = fields.get("csrf", [])
        if len(submitted_values) != 1 or not secrets.compare_digest(submitted_values[0], csrf):
            return PlainTextResponse("Invalid CSRF token", status_code=403)
        return submitted_values[0]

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
        if request.headers.get("HX-Request") == "true":
            if surface == "card":
                return photo_card(
                    frame,
                    message=f"Persistido no XMP: {_state_words(state)}.",
                    message_kind="success",
                )
            return review_controls(
                frame,
                message=f"Persistido no XMP: {_state_words(state)}.",
                message_kind="success",
            )
        if surface == "card":
            location = _query_url("/", folder=frame.folder)
            return RedirectResponse(f"{location}#photo-card-{frame.id}", status_code=303)
        return RedirectResponse(f"/photo/{frame.id}", status_code=303)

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

    def library_view(folders: list[tuple[str, int]], selected: str):
        toolbar = Div(
            _folder_form(folders, selected) if folders else None,
            cls="library-toolbar",
        )
        body = (
            (_empty_state(),)
            if not folders
            else (
                P(
                    f"{index.count(selected)} "
                    f"{'fotografia' if index.count(selected) == 1 else 'fotografias'} em {selected}",
                    cls="folder-summary",
                ),
                Div(*gallery_fragment(selected, 1), id="gallery", cls="gallery"),
            )
        )
        return Div(toolbar, *body, id="library-view")

    @app.get("/asset/htmx")
    def htmx_asset():
        return FileResponse(STATIC_DIRECTORY / "htmx.min.js", media_type="text/javascript")

    @app.get("/asset/app")
    def app_asset():
        return FileResponse(STATIC_DIRECTORY / "app.js", media_type="text/javascript")

    @app.get("/asset/style")
    def css_asset():
        return FileResponse(STATIC_DIRECTORY / "app.css", media_type="text/css")

    @app.get("/")
    def gallery_page(request: Request):
        folders = index.folders()
        selected = request.query_params.get("folder") or (folders[-1][0] if folders else ".")
        if folders and selected not in {folder for folder, _ in folders}:
            return PlainTextResponse("Folder not found", status_code=404)
        return (
            Title("PhotoTool · Curadoria"),
            _site_header("Curadoria", "/settings", "settings", "Abrir configurações"),
            Main(library_view(folders, selected), cls="gallery-shell"),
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
        folder = request.query_params.get("folder", "")
        try:
            page = int(request.query_params.get("page", "1"))
        except ValueError:
            return PlainTextResponse("Invalid page", status_code=400)
        if page < 1 or folder not in {name for name, _ in index.folders()}:
            return PlainTextResponse("Invalid gallery page", status_code=404)
        return tuple(gallery_fragment(folder, page))

    @app.get("/photo/{photo_id}")
    def photo_page(photo_id: str):
        frame = index.get(photo_id)
        if frame is None:
            return PlainTextResponse("Photo not found", status_code=404)
        return Title(f"{frame.display_name} · Curadoria"), Main(
            review_panel(frame), cls="review-page"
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
        if value not in {flag.value for flag in Flag}:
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

    @app.post("/card/{photo_id}/flag/{value}")
    async def set_card_flag(request: Request, photo_id: str, value: str):
        if value not in {flag.value for flag in Flag}:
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
