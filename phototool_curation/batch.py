from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .domain import Flag, PhotoFrame
from .fuji import (
    FujiProfileConflictError,
    FujiProfileError,
    FujiProfileStore,
    MalformedFujiProfileError,
    UnsupportedFujiProfileError,
)
from .library import CacheConfigurationError, CurationIndex, LibrarySecurityError
from .xmp import (
    MalformedXMPError,
    UnsupportedXMPError,
    XMPConflictError,
    XMPError,
    XMPStore,
    normalize_keyword,
)

MAX_BATCH_KEYWORDS = 16
_PHOTO_ID_PATTERN = re.compile(r"^[0-9a-f]{24}$")


class BatchMode(StrEnum):
    KEEP = "keep"
    SET = "set"
    CLEAR = "clear"


class KeywordAction(StrEnum):
    ADD = "add"
    REMOVE = "remove"


class BatchOutcome(StrEnum):
    SUCCESS = "success"
    PARTIAL = "partial"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class BatchPlan:
    flag_mode: BatchMode = BatchMode.KEEP
    flag_value: Flag | None = None
    rating_mode: BatchMode = BatchMode.KEEP
    rating_value: int | None = None
    label_mode: BatchMode = BatchMode.KEEP
    label_value: str | None = None
    keywords_mode: BatchMode = BatchMode.KEEP
    keyword_action: KeywordAction | None = None
    keywords: tuple[str, ...] = ()
    fuji_mode: BatchMode = BatchMode.KEEP
    fuji_updates: tuple[tuple[str, str], ...] = ()
    hdr_mode: BatchMode = BatchMode.KEEP
    hdr_updates: tuple[tuple[str, object | None], ...] = ()

    def __post_init__(self) -> None:
        if self.flag_mode is BatchMode.SET and self.flag_value not in {Flag.PICK, Flag.REJECT}:
            raise ValueError("Flag definida deve ser Pick ou Reject")
        if self.rating_mode is BatchMode.SET and self.rating_value not in range(1, 6):
            raise ValueError("Rating definido deve ficar entre 1 e 5")
        if self.label_mode is BatchMode.SET and self.label_value not in {"Red", "Yellow", "Green"}:
            raise ValueError("Label definida é inválida")
        if self.keywords_mode is BatchMode.SET and (
            self.keyword_action is None or not self.keywords
        ):
            raise ValueError("Defina a adição ou remoção de pelo menos uma Keyword")
        if self.keywords_mode is not BatchMode.SET and (self.keyword_action or self.keywords):
            raise ValueError("Keywords só aceitam valores no modo definir")
        if self.fuji_mode not in {BatchMode.KEEP, BatchMode.SET}:
            raise ValueError("Receita Fuji aceita somente manter ou definir")
        if self.fuji_mode is BatchMode.SET and not self.fuji_updates:
            raise ValueError("Defina os valores Fuji escolhidos")
        if self.fuji_mode is BatchMode.KEEP and self.fuji_updates:
            raise ValueError("Valores Fuji exigem escolha explícita")
        if self.hdr_mode is BatchMode.SET and not self.hdr_updates:
            raise ValueError("Defina os valores HDR escolhidos")
        if self.hdr_mode is not BatchMode.SET and self.hdr_updates:
            raise ValueError("Valores HDR exigem escolha explícita")
        if not self.has_changes:
            raise ValueError("Escolha pelo menos um campo para definir ou limpar")

    @property
    def has_editorial_changes(self) -> bool:
        return any(
            mode is not BatchMode.KEEP
            for mode in (self.flag_mode, self.rating_mode, self.label_mode, self.keywords_mode)
        )

    @property
    def has_changes(self) -> bool:
        return (
            self.has_editorial_changes
            or self.fuji_mode is BatchMode.SET
            or self.hdr_mode is not BatchMode.KEEP
        )

    def editorial_updates(self) -> tuple[tuple[str, object], ...]:
        updates: list[tuple[str, object]] = []
        if self.flag_mode is BatchMode.SET:
            updates.append(("flag", self.flag_value))
        elif self.flag_mode is BatchMode.CLEAR:
            updates.append(("flag", Flag.UNFLAGGED))
        if self.rating_mode is BatchMode.SET:
            updates.append(("rating", self.rating_value))
        elif self.rating_mode is BatchMode.CLEAR:
            updates.append(("rating", 0))
        if self.label_mode is BatchMode.SET:
            updates.append(("label", self.label_value))
        elif self.label_mode is BatchMode.CLEAR:
            updates.append(("label", None))
        if self.keywords_mode is BatchMode.SET:
            field = f"keyword_{self.keyword_action.value}"
            updates.extend((field, keyword) for keyword in self.keywords)
        elif self.keywords_mode is BatchMode.CLEAR:
            updates.append(("keyword_clear", None))
        return tuple(updates)

    def develop_updates(self) -> dict[str, object | None]:
        if self.hdr_mode is BatchMode.KEEP:
            return {}
        if self.hdr_mode is BatchMode.CLEAR:
            return {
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
        return dict(self.hdr_updates)


@dataclass(frozen=True, slots=True)
class BatchChannelResult:
    channel: str
    outcome: BatchOutcome
    message: str


@dataclass(frozen=True, slots=True)
class BatchPhotoResult:
    photo_id: str
    display_name: str
    outcome: BatchOutcome
    channels: tuple[BatchChannelResult, ...]

    @property
    def message(self) -> str:
        return " ".join(channel.message for channel in self.channels)


@dataclass(frozen=True, slots=True)
class BatchResult:
    items: tuple[BatchPhotoResult, ...]

    @property
    def outcome(self) -> BatchOutcome:
        outcomes = {item.outcome for item in self.items}
        if outcomes == {BatchOutcome.SUCCESS}:
            return BatchOutcome.SUCCESS
        if BatchOutcome.SUCCESS in outcomes or BatchOutcome.PARTIAL in outcomes:
            return BatchOutcome.PARTIAL
        return BatchOutcome.FAILED

    @property
    def success_count(self) -> int:
        return sum(item.outcome is BatchOutcome.SUCCESS for item in self.items)

    @property
    def partial_count(self) -> int:
        return sum(item.outcome is BatchOutcome.PARTIAL for item in self.items)

    @property
    def failed_count(self) -> int:
        return sum(item.outcome is BatchOutcome.FAILED for item in self.items)

    @property
    def skipped_count(self) -> int:
        return sum(item.outcome is BatchOutcome.SKIPPED for item in self.items)


class BatchCurator:
    def __init__(
        self,
        index: CurationIndex,
        xmp_store: XMPStore,
        fuji_store: FujiProfileStore,
    ):
        self.index = index
        self.xmp_store = xmp_store
        self.fuji_store = fuji_store

    @staticmethod
    def _raf_compatible(frame: PhotoFrame) -> bool:
        return frame.raw_rel is not None and Path(frame.raw_rel).suffix.casefold() == ".raf"

    @staticmethod
    def _outcome(channels: list[BatchChannelResult]) -> BatchOutcome:
        outcomes = {channel.outcome for channel in channels}
        if outcomes == {BatchOutcome.SUCCESS}:
            return BatchOutcome.SUCCESS
        if BatchOutcome.SUCCESS in outcomes or BatchOutcome.PARTIAL in outcomes:
            return BatchOutcome.PARTIAL
        return BatchOutcome.FAILED

    @staticmethod
    def _failure(channel: str, exc: BaseException) -> BatchChannelResult:
        return BatchChannelResult(channel, BatchOutcome.FAILED, f"{channel}: {exc}.")

    def _apply_xmp(self, frame: PhotoFrame, plan: BatchPlan) -> tuple[BatchChannelResult, ...]:
        editorial_updates = plan.editorial_updates()
        hdr_requested = plan.hdr_mode is not BatchMode.KEEP
        hdr_compatible = self._raf_compatible(frame)
        develop_updates = plan.develop_updates() if hdr_requested and hdr_compatible else {}
        skipped_hdr = (
            BatchChannelResult(
                "Lightroom HDR",
                BatchOutcome.SKIPPED,
                "Lightroom HDR: ignorado, a fotografia não é RAF compatível.",
            )
            if hdr_requested and not hdr_compatible
            else None
        )
        if not editorial_updates and not develop_updates:
            return (skipped_hdr,) if skipped_hdr is not None else ()
        try:
            mutation = self.xmp_store.mutate_batch(
                frame,
                editorial_updates=editorial_updates,
                develop_updates=develop_updates,
            )
        except (ValueError, XMPConflictError, MalformedXMPError, UnsupportedXMPError) as exc:
            failures = []
            if editorial_updates:
                failures.append(self._failure("XMP", exc))
            if develop_updates:
                failures.append(self._failure("Lightroom HDR", exc))
            if skipped_hdr is not None:
                failures.append(skipped_hdr)
            return tuple(failures)
        except (LibrarySecurityError, PermissionError, XMPError, OSError) as exc:
            failures = []
            if editorial_updates:
                failures.append(self._failure("XMP", exc))
            if develop_updates:
                failures.append(self._failure("Lightroom HDR", exc))
            if skipped_hdr is not None:
                failures.append(skipped_hdr)
            return tuple(failures)

        channels: list[BatchChannelResult] = []
        if editorial_updates and mutation.editorial is not None:
            try:
                self.index.update_editorial_state(frame.id, mutation.editorial)
            except (CacheConfigurationError, OSError, sqlite3.DatabaseError, RuntimeError) as exc:
                self.index.mark_sync_required(str(exc))
                channels.append(
                    BatchChannelResult(
                        "XMP",
                        BatchOutcome.PARTIAL,
                        (
                            "XMP: sidecar publicado, mas o índice SQLite exige sincronização."
                            if mutation.editorial_changed
                            else "XMP: a metadata editorial já estava satisfeita, mas o índice "
                            "SQLite exige sincronização."
                        ),
                    )
                )
            else:
                channels.append(
                    BatchChannelResult(
                        "XMP",
                        BatchOutcome.SUCCESS,
                        (
                            "XMP: metadata editorial publicada atomicamente."
                            if mutation.editorial_changed
                            else "XMP: o estado editorial já estava satisfeito; nenhuma alteração "
                            "foi necessária."
                        ),
                    )
                )
        if develop_updates:
            channels.append(
                BatchChannelResult(
                    "Lightroom HDR",
                    BatchOutcome.SUCCESS,
                    (
                        "Lightroom HDR: valores escolhidos publicados atomicamente no XMP."
                        if mutation.develop_changed
                        else "Lightroom HDR: os valores escolhidos já estavam satisfeitos; nenhuma "
                        "alteração foi necessária."
                    ),
                )
            )
        if skipped_hdr is not None:
            channels.append(skipped_hdr)
        return tuple(channels)

    def _apply_fuji(self, frame: PhotoFrame, plan: BatchPlan) -> BatchChannelResult | None:
        if plan.fuji_mode is BatchMode.KEEP:
            return None
        if not self._raf_compatible(frame):
            return BatchChannelResult(
                "Fuji",
                BatchOutcome.SKIPPED,
                "Fuji: ignorado, a fotografia não é RAF compatível.",
            )
        try:
            recipe = self.fuji_store.read(frame)
            if recipe is None or not recipe.editable:
                return BatchChannelResult(
                    "Fuji",
                    BatchOutcome.SKIPPED,
                    "Fuji: ignorado, não há FP2 editável compatível.",
                )
            self.fuji_store.mutate(frame, dict(plan.fuji_updates))
        except (
            ValueError,
            FujiProfileConflictError,
            MalformedFujiProfileError,
            UnsupportedFujiProfileError,
        ) as exc:
            return self._failure("Fuji", exc)
        except (LibrarySecurityError, PermissionError, FujiProfileError, OSError) as exc:
            return self._failure("Fuji", exc)
        return BatchChannelResult(
            "Fuji",
            BatchOutcome.SUCCESS,
            "Fuji: valores escolhidos publicados no FP2 editável.",
        )

    def apply(self, photo_ids: tuple[str, ...], plan: BatchPlan) -> BatchResult:
        if not photo_ids:
            raise ValueError("Selecione pelo menos uma fotografia")
        selected_frames = self.index.get_many(photo_ids)
        items: list[BatchPhotoResult] = []
        for photo_id in photo_ids:
            frame = selected_frames.get(photo_id)
            if frame is None:
                items.append(
                    BatchPhotoResult(
                        photo_id,
                        photo_id,
                        BatchOutcome.FAILED,
                        (
                            BatchChannelResult(
                                "Fotografia",
                                BatchOutcome.FAILED,
                                "Fotografia: não existe mais no snapshot.",
                            ),
                        ),
                    )
                )
                continue
            channels = list(self._apply_xmp(frame, plan))
            fuji_result = self._apply_fuji(frame, plan)
            if fuji_result is not None:
                channels.append(fuji_result)
            items.append(
                BatchPhotoResult(
                    frame.id,
                    frame.display_name,
                    self._outcome(channels),
                    tuple(channels),
                )
            )
        return BatchResult(tuple(items))


def parse_photo_ids(value: str) -> tuple[str, ...]:
    try:
        payload = json.loads(value)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError("Seleção em lote inválida") from exc
    if not isinstance(payload, list) or not payload:
        raise ValueError("Selecione pelo menos uma fotografia")
    result: list[str] = []
    seen: set[str] = set()
    for photo_id in payload:
        if not isinstance(photo_id, str) or not _PHOTO_ID_PATTERN.fullmatch(photo_id):
            raise ValueError("Seleção em lote contém uma fotografia inválida")
        if photo_id in seen:
            continue
        seen.add(photo_id)
        result.append(photo_id)
    if not result:
        raise ValueError("Selecione pelo menos uma fotografia")
    return tuple(result)


def normalize_batch_keywords(values: list[str], action: KeywordAction) -> tuple[str, ...]:
    if len(values) > MAX_BATCH_KEYWORDS:
        raise ValueError(f"A operação aceita no máximo {MAX_BATCH_KEYWORDS} Keywords")
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not value.strip():
            continue
        keyword = normalize_keyword(value)
        if action is KeywordAction.ADD and "|" in keyword:
            raise ValueError("A interface adiciona somente Keywords planas")
        key = keyword.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(keyword)
    if not result:
        raise ValueError("Defina pelo menos uma Keyword")
    return tuple(result)
