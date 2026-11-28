from __future__ import annotations

import json
from dataclasses import replace

import pytest
from fasthtml.common import to_xml
from lxml import html as lxml_html

from phototool_curation.batch import (
    BatchCurator,
    BatchMode,
    BatchOutcome,
    BatchPlan,
    parse_photo_ids,
)
from phototool_curation.domain import EditorialState, PhotoFrame
from phototool_curation.xmp import DevelopSettings, XMPBatchMutation, XMPError


class _Index:
    def __init__(self, *frames: PhotoFrame):
        self.frames = {frame.id: frame for frame in frames}
        self.updated: list[EditorialState] = []
        self.sync_required: list[str] = []

    def get(self, photo_id: str) -> PhotoFrame | None:
        return self.frames.get(photo_id)

    def get_many(self, photo_ids: tuple[str, ...]) -> dict[str, PhotoFrame]:
        return {
            photo_id: frame for photo_id, frame in self.frames.items() if photo_id in photo_ids
        }

    def update_editorial_state(self, _photo_id: str, state: EditorialState) -> None:
        self.updated.append(state)

    def mark_sync_required(self, reason: str) -> None:
        self.sync_required.append(reason)


class _XMPStore:
    def __init__(self, *, error: XMPError | None = None):
        self.error = error
        self.calls: list[tuple[tuple[tuple[str, object], ...], dict[str, object | None]]] = []

    def mutate_batch(
        self,
        _frame: PhotoFrame,
        *,
        editorial_updates: tuple[tuple[str, object], ...] = (),
        develop_updates: dict[str, object | None] | None = None,
    ) -> XMPBatchMutation:
        develop_updates = develop_updates or {}
        self.calls.append((editorial_updates, develop_updates))
        if self.error is not None:
            raise self.error
        return XMPBatchMutation(
            EditorialState(rating=5) if editorial_updates else None,
            DevelopSettings(hdr_enabled=True) if develop_updates else None,
            editorial_changed=bool(editorial_updates),
            develop_changed=bool(develop_updates),
        )


class _FujiStore:
    def __init__(self, recipe=None):
        self.recipe = recipe
        self.mutations: list[dict[str, str]] = []

    def read(self, _frame: PhotoFrame):
        return self.recipe

    def mutate(self, _frame: PhotoFrame, updates: dict[str, str]):
        self.mutations.append(updates)


def _frame(*, raw_rel: str | None = None) -> PhotoFrame:
    jpeg_rel = "2026.08/PHOTO.JPG"
    return PhotoFrame(
        id="a" * 24,
        folder="2026.08",
        stem="PHOTO",
        authority_rel="2026.08/PHOTO.xmp",
        raw_rel=raw_rel,
        jpeg_rel=jpeg_rel,
        source_device=1,
        source_inode=1,
        source_version="1" * 16,
        preview_device=1,
        preview_inode=1,
        preview_version="1" * 16,
    )


def _hdr_updates() -> tuple[tuple[str, object | None], ...]:
    return (("HDREditMode", "1"), ("HDRMaxValue", "4.00"))


def _frames(count: int) -> tuple[PhotoFrame, ...]:
    return tuple(replace(_frame(), id=f"{index:024x}") for index in range(count))


def test_parse_photo_ids_keeps_a_selection_above_the_removed_hundred_photo_ceiling():
    photo_ids = tuple(f"{index:024x}" for index in range(250))
    payload = json.dumps(list(photo_ids))

    assert len(payload) > 4096
    assert parse_photo_ids(payload) == photo_ids


def test_batch_apply_accepts_a_selection_above_the_removed_hundred_photo_ceiling():
    frames = _frames(250)
    xmp_store = _XMPStore()
    curator = BatchCurator(_Index(*frames), xmp_store, _FujiStore())

    result = curator.apply(
        tuple(frame.id for frame in frames),
        BatchPlan(rating_mode=BatchMode.SET, rating_value=5),
    )

    assert len(result.items) == 250
    assert [item.photo_id for item in result.items] == [frame.id for frame in frames]
    assert {item.outcome for item in result.items} == {BatchOutcome.SUCCESS}
    assert len(xmp_store.calls) == 250


def test_incompatible_hdr_is_explicit_and_makes_editorial_success_partial():
    frame = _frame()
    curator = BatchCurator(_Index(frame), _XMPStore(), _FujiStore())
    plan = BatchPlan(
        rating_mode=BatchMode.SET,
        rating_value=5,
        hdr_mode=BatchMode.SET,
        hdr_updates=_hdr_updates(),
    )

    result = curator.apply((frame.id,), plan)

    item = result.items[0]
    assert item.outcome is BatchOutcome.PARTIAL
    assert [(channel.channel, channel.outcome) for channel in item.channels] == [
        ("XMP", BatchOutcome.SUCCESS),
        ("Lightroom HDR", BatchOutcome.SKIPPED),
    ]
    assert result.success_count == 0
    assert result.partial_count == 1
    assert result.outcome is BatchOutcome.PARTIAL


def test_incompatible_fuji_is_explicit_and_makes_editorial_success_partial():
    frame = _frame()
    curator = BatchCurator(_Index(frame), _XMPStore(), _FujiStore())
    plan = BatchPlan(
        rating_mode=BatchMode.SET,
        rating_value=5,
        fuji_mode=BatchMode.SET,
        fuji_updates=(("FilmSimulation", "Classic"),),
    )

    result = curator.apply((frame.id,), plan)

    item = result.items[0]
    assert item.outcome is BatchOutcome.PARTIAL
    assert [(channel.channel, channel.outcome) for channel in item.channels] == [
        ("XMP", BatchOutcome.SUCCESS),
        ("Fuji", BatchOutcome.SKIPPED),
    ]
    assert result.success_count == 0
    assert result.partial_count == 1
    assert result.outcome is BatchOutcome.PARTIAL


@pytest.mark.parametrize("channel", ["hdr", "fuji"])
def test_only_requested_incompatible_recipe_is_a_failed_photo(channel: str):
    frame = _frame()
    curator = BatchCurator(_Index(frame), _XMPStore(), _FujiStore())
    plan = (
        BatchPlan(hdr_mode=BatchMode.SET, hdr_updates=_hdr_updates())
        if channel == "hdr"
        else BatchPlan(
            fuji_mode=BatchMode.SET,
            fuji_updates=(("FilmSimulation", "Classic"),),
        )
    )

    result = curator.apply((frame.id,), plan)

    item = result.items[0]
    expected_channel = "Lightroom HDR" if channel == "hdr" else "Fuji"
    assert item.outcome is BatchOutcome.FAILED
    assert [(entry.channel, entry.outcome) for entry in item.channels] == [
        (expected_channel, BatchOutcome.SKIPPED)
    ]
    assert result.success_count == 0
    assert result.failed_count == 1
    assert result.outcome is BatchOutcome.FAILED


def test_compatible_hdr_failure_is_reported_on_the_requested_hdr_channel():
    frame = replace(_frame(raw_rel="2026.08/PHOTO.RAF"), jpeg_rel=None)
    curator = BatchCurator(
        _Index(frame),
        _XMPStore(error=XMPError("sidecar publication failed")),
        _FujiStore(),
    )
    plan = BatchPlan(hdr_mode=BatchMode.SET, hdr_updates=_hdr_updates())

    result = curator.apply((frame.id,), plan)

    item = result.items[0]
    assert item.outcome is BatchOutcome.FAILED
    assert [(channel.channel, channel.outcome) for channel in item.channels] == [
        ("Lightroom HDR", BatchOutcome.FAILED)
    ]
    assert "sidecar publication failed" in item.channels[0].message
    assert result.outcome is BatchOutcome.FAILED


def test_batch_result_panel_exposes_operation_photo_and_channel_outcomes():
    frame = _frame()
    result = BatchCurator(_Index(frame), _XMPStore(), _FujiStore()).apply(
        (frame.id,),
        BatchPlan(
            rating_mode=BatchMode.SET,
            rating_value=5,
            hdr_mode=BatchMode.SET,
            hdr_updates=_hdr_updates(),
        ),
    )

    from phototool_curation.batch_ui import batch_result_panel

    document = lxml_html.fromstring(to_xml(batch_result_panel(result, "/")))

    panel = document.xpath("//*[@data-batch-result='true']")[0]
    item = document.xpath("//*[@data-batch-result-photo]")[0]
    channels = document.xpath("//*[contains(@class, 'batch-channel')]")
    assert panel.get("data-batch-outcome") == "partial"
    assert "Operação parcial" in panel.text_content()
    assert item.get("data-batch-outcome") == "partial"
    assert [(node.text_content().strip(), node.get("class")) for node in channels] == [
        (
            "XMPXMP: metadata editorial publicada atomicamente.",
            "batch-channel batch-channel-success",
        ),
        (
            "Lightroom HDRLightroom HDR: ignorado, a fotografia não é RAF compatível.",
            "batch-channel batch-channel-skipped",
        ),
    ]
