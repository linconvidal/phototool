from __future__ import annotations

from fasthtml.common import (
    H1,
    H2,
    A,
    Button,
    Div,
    Form,
    Input,
    Label,
    Option,
    P,
    Section,
    Select,
    Small,
    Span,
    ft,
)

from .batch import BatchOutcome, BatchResult
from .domain import Flag
from .fuji import DYNAMIC_RANGES, EXPOSURE_BIASES, FILM_SIMULATIONS, exposure_bias_to_decimal
from .icons import flag_icon, icon, label_swatch


def batch_mode_button(*, detail: bool = False):
    return Button(
        icon("check"),
        Span("Selecionar", cls="batch-mode-label"),
        Span("0", cls="batch-mode-count", data_batch_mode_count="true"),
        type="button",
        cls=f"batch-mode-toggle {'batch-mode-detail' if detail else 'batch-mode-gallery'}",
        aria_label="Entrar no modo de seleção em lote",
        aria_pressed="false",
        title="Selecionar fotografias em lote",
        data_batch_mode_toggle="true",
        data_pressable="true",
    )


def batch_select_button(photo_id: str, display_name: str, *, detail: bool = False):
    label = f"Selecionar {display_name} para curadoria em lote"
    return Button(
        icon("check"),
        Span(label, cls="sr-only"),
        type="button",
        cls=f"batch-select-toggle {'batch-select-detail' if detail else 'batch-select-card'}",
        aria_label=label,
        aria_pressed="false",
        title="Selecionar em lote",
        data_batch_toggle="true",
        data_batch_id=photo_id,
        data_batch_name=display_name,
        data_pressable="true",
        hidden=True,
    )


def _mode_choice(field: str, mode: str, label: str, *, checked: bool = False):
    return Label(
        Input(
            type="radio",
            name=f"{field}_mode",
            value=mode,
            checked=checked,
            data_batch_mode=field,
        ),
        Span(label),
        cls=f"batch-mode-choice {'is-active' if checked else ''}",
        data_selected="true" if checked else "false",
    )


def _value_choice(name: str, value: str, label: str, visual, *, checked: bool = False):
    return Label(
        Input(type="radio", name=name, value=value, checked=checked),
        Span(visual, cls="batch-value-mark"),
        Span(label, cls="batch-value-label"),
        cls=f"batch-value-choice {'is-active' if checked else ''}",
        data_selected="true" if checked else "false",
    )


def _field_shell(field: str, title: str, modes, values):
    return Section(
        Div(H2(title), Div(*modes, cls="batch-mode-rail"), cls="batch-field-heading"),
        Div(values, cls="batch-field-values", data_batch_values=field),
        cls=f"batch-field batch-field-{field}",
        data_batch_field=field,
    )


def _number_field(label: str, name: str, value: str, minimum: int | str, maximum: int | str):
    return Label(
        Span(label),
        Input(type="number", name=name, value=value, min=str(minimum), max=str(maximum)),
        cls="batch-number-field",
    )


def batch_workspace(action: str, csrf: str, *, write_enabled: bool):
    flag_values = Div(
        _value_choice("flag_value", Flag.PICK.value, "Pick", flag_icon(Flag.PICK), checked=True),
        _value_choice("flag_value", Flag.REJECT.value, "Reject", flag_icon(Flag.REJECT)),
        cls="batch-value-grid batch-flag-values",
        role="group",
        aria_label="Flag a definir",
    )
    rating_values = Div(
        *[
            _value_choice(
                "rating_value",
                str(rating),
                f"{rating} estrelas",
                Div(icon("star"), Span(str(rating))),
                checked=rating == 3,
            )
            for rating in range(1, 6)
        ],
        cls="batch-value-grid batch-rating-values",
        role="group",
        aria_label="Rating a definir",
    )
    label_values = Div(
        *[
            _value_choice(
                "label_value",
                value,
                label,
                label_swatch(value),
                checked=value == "Yellow",
            )
            for value, label in (("Red", "Vermelho"), ("Yellow", "Amarelo"), ("Green", "Verde"))
        ],
        cls="batch-value-grid batch-label-values",
        role="group",
        aria_label="Label a definir",
    )
    keyword_values = Div(
        Div(
            _value_choice("keyword_action", "add", "Adicionar", icon("tag"), checked=True),
            _value_choice("keyword_action", "remove", "Remover", icon("x")),
            cls="batch-value-grid batch-keyword-actions",
            role="group",
            aria_label="Operação de Keywords",
        ),
        Div(
            Label(
                Span("Keyword", cls="sr-only"),
                Input(
                    type="search",
                    name="keyword",
                    placeholder="old-cars",
                    autocomplete="off",
                    data_batch_keyword_input="true",
                    aria_label="Keyword do lote",
                ),
                cls="batch-keyword-input-shell",
            ),
            Button(
                icon("tag"),
                Span("Adicionar Keyword ao rascunho", cls="sr-only"),
                type="button",
                cls="batch-keyword-add",
                aria_label="Adicionar Keyword ao rascunho",
                data_batch_keyword_add="true",
            ),
            cls="batch-keyword-composer",
        ),
        Div(cls="batch-keyword-draft", data_batch_keyword_draft="true", aria_live="polite"),
        cls="batch-keyword-values",
    )
    exposure_labels = {
        value: (
            "0 EV"
            if exposure_bias_to_decimal(value) == 0
            else f"{exposure_bias_to_decimal(value):+.2f} EV".replace(".", ",")
        )
        for value in EXPOSURE_BIASES
    }
    fuji_values = Div(
        Label(
            Span("Simulação"),
            Select(
                *[
                    Option(
                        {"Classic": "Classic Chrome", "NEGAStd": "Pro Neg. Std", "Astia": "Astia"}[
                            value
                        ],
                        value=value,
                    )
                    for value in FILM_SIMULATIONS
                ],
                name="fuji_film_simulation",
            ),
        ),
        Label(
            Span("Exposição"),
            Select(
                *[
                    Option(exposure_labels[value], value=value, selected=value == "0")
                    for value in EXPOSURE_BIASES
                ],
                name="fuji_exposure_bias",
            ),
        ),
        Label(
            Span("Alcance dinâmico"),
            Select(
                *[Option(str(value), value=str(value)) for value in DYNAMIC_RANGES],
                name="fuji_dynamic_range",
            ),
        ),
        Small("RAF · FP2 editável", cls="batch-compatibility"),
        cls="batch-recipe-grid batch-fuji-values",
    )
    hdr_values = Div(
        _number_field("Limite HDR", "hdr_max_value", "4.00", 1, 4),
        _number_field("Brilho SDR", "sdr_brightness", "0", -100, 100),
        _number_field("Contraste SDR", "sdr_contrast", "0", -100, 100),
        _number_field("Claridade SDR", "sdr_clarity", "0", -100, 100),
        _number_field("Realces SDR", "sdr_highlights", "0", -100, 100),
        _number_field("Sombras SDR", "sdr_shadows", "0", -100, 100),
        _number_field("Brancos SDR", "sdr_whites", "0", -100, 100),
        _number_field("Mescla SDR", "sdr_blend", "0", -100, 100),
        Small("RAF · Lightroom XMP", cls="batch-compatibility"),
        cls="batch-recipe-grid batch-hdr-values",
    )
    return ft(
        "aside",
        Div(
            Div(
                Span("0", cls="batch-count", data_batch_count="true"),
                Span("selecionadas", cls="batch-count-label", data_batch_count_label="true"),
                cls="batch-count-block",
            ),
            Div(cls="batch-selected-list", data_batch_selected_list="true", aria_live="polite"),
            Button(
                icon("x"),
                Span("Limpar seleção", cls="sr-only"),
                type="button",
                cls="batch-clear-selection",
                aria_label="Limpar seleção em lote",
                title="Limpar seleção",
                data_batch_clear="true",
            ),
            cls="batch-selection-summary",
        ),
        ft(
            "details",
            ft(
                "summary",
                icon("adjustments"),
                Span("Editar lote"),
                icon("chevron-right", cls="batch-editor-chevron"),
                cls="batch-editor-summary",
                data_pressable="true",
            ),
            Form(
                Input(type="hidden", name="csrf", value=csrf),
                Input(type="hidden", name="photo_ids", value="[]", data_batch_photo_ids="true"),
                Div(
                    _field_shell(
                        "flag",
                        "Flag",
                        (
                            _mode_choice("flag", "keep", "Manter", checked=True),
                            _mode_choice("flag", "set", "Definir"),
                            _mode_choice("flag", "clear", "Limpar"),
                        ),
                        flag_values,
                    ),
                    _field_shell(
                        "rating",
                        "Rating",
                        (
                            _mode_choice("rating", "keep", "Manter", checked=True),
                            _mode_choice("rating", "set", "Definir"),
                            _mode_choice("rating", "clear", "Limpar"),
                        ),
                        rating_values,
                    ),
                    _field_shell(
                        "label",
                        "Label",
                        (
                            _mode_choice("label", "keep", "Manter", checked=True),
                            _mode_choice("label", "set", "Definir"),
                            _mode_choice("label", "clear", "Limpar"),
                        ),
                        label_values,
                    ),
                    _field_shell(
                        "keywords",
                        "Keywords",
                        (
                            _mode_choice("keywords", "keep", "Manter", checked=True),
                            _mode_choice("keywords", "set", "Definir"),
                            _mode_choice("keywords", "clear", "Limpar"),
                        ),
                        keyword_values,
                    ),
                    _field_shell(
                        "fuji",
                        "Fuji",
                        (
                            _mode_choice("fuji", "keep", "Manter", checked=True),
                            _mode_choice("fuji", "set", "Definir"),
                        ),
                        fuji_values,
                    ),
                    _field_shell(
                        "hdr",
                        "Lightroom HDR",
                        (
                            _mode_choice("hdr", "keep", "Manter", checked=True),
                            _mode_choice("hdr", "set", "Definir"),
                            _mode_choice("hdr", "clear", "Limpar"),
                        ),
                        hdr_values,
                    ),
                    cls="batch-fields",
                ),
                Div(
                    P("", cls="batch-form-message", data_batch_form_message="true", role="alert"),
                    Button(
                        icon("check"),
                        Span("Aplicar"),
                        type="submit",
                        cls="batch-apply",
                        disabled=not write_enabled,
                        data_vibrate="true",
                    ),
                    cls="batch-apply-row",
                ),
                method="post",
                action=action,
                enctype="application/x-www-form-urlencoded",
                cls="batch-form",
                data_batch_form="true",
                aria_label="Editor de curadoria em lote",
            ),
            cls="batch-editor",
            data_batch_editor="true",
        ),
        cls="batch-workspace",
        hidden=True,
        data_batch_workspace="true",
        aria_label="Curadoria em lote",
    )


def batch_result_panel(result: BatchResult, return_url: str):
    status_labels = {
        BatchOutcome.SUCCESS: "Concluída",
        BatchOutcome.PARTIAL: "Parcial",
        BatchOutcome.FAILED: "Falhou",
        BatchOutcome.SKIPPED: "Ignorada",
    }
    operation_label = status_labels[result.outcome]
    operation_icon = {
        BatchOutcome.SUCCESS: "check",
        BatchOutcome.PARTIAL: "refresh",
        BatchOutcome.FAILED: "x",
        BatchOutcome.SKIPPED: "x",
    }[result.outcome]
    summary = (
        f"Operação {operation_label.casefold()} · "
        f"{result.success_count} concluídas · {result.partial_count} parciais · "
        f"{result.failed_count} falhas · {result.skipped_count} ignoradas"
    )
    return Section(
        Div(
            Span(icon(operation_icon), cls="batch-result-icon"),
            Div(H1("Resultado do lote"), P(summary), cls="batch-result-heading-copy"),
            cls="batch-result-heading",
        ),
        Div(
            *[
                Section(
                    Div(
                        H2(item.display_name),
                        Span(status_labels[item.outcome], cls="batch-result-status"),
                        cls="batch-result-item-heading",
                    ),
                    *[
                        P(
                            Span(channel.channel, cls="sr-only"),
                            channel.message,
                            cls=f"batch-channel batch-channel-{channel.outcome.value}",
                        )
                        for channel in item.channels
                    ],
                    cls=f"batch-result-item batch-result-{item.outcome.value}",
                    data_batch_result_photo=item.photo_id,
                    data_batch_outcome=item.outcome.value,
                )
                for item in result.items
            ],
            cls="batch-result-list",
        ),
        Div(
            A(
                icon("chevron-left"),
                Span("Voltar à galeria"),
                href=return_url,
                cls="button batch-return",
            ),
            Button(
                icon("x"),
                Span("Limpar seleção"),
                type="button",
                cls="batch-result-clear",
                data_batch_clear="true",
            ),
            cls="batch-result-actions",
        ),
        cls=f"batch-result-panel batch-result-operation-{result.outcome.value}",
        data_batch_result="true",
        data_batch_outcome=result.outcome.value,
    )
