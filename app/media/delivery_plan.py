"""Delivery planning (T04.3, T04.5, T04.6; PRD sections 4 and 6; architecture section 10).

A PURE function: ordered assets in, an ordered send plan out. No I/O, so every rule is testable.

Rules encoded here
* Source-only photos are documents. Send inline photos when selected and they fit Telegram's limits.
* A video is native only if Telegram's own player will handle it (H.264/AAC in MP4/MOV,
  see media.quality); otherwise a document.
* A video above the user's explicit cap after preparation is rejected with VIDEO_CAP_EXCEEDED.
* A file that exceeds the upload cap even as a document is REJECTED with FILE_TOO_LARGE - it is reported,
  never shrunk.
* Source order is the send order. The sequence is cut into contiguous runs of one media type,
  each run into batches of at most 10;
  a batch of one is sent individually (albums need 2-10 items).
* Attribution uses the submitted URL without query parameters or fragments. TikTok photo carousels
  have one source-link message after their last batch. Photo results can show an optional
  `Original files` button. For albums the button goes on the final source-link message.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from itertools import batched, groupby
from typing import Protocol

from app.core.contracts import DeliveryMode, ItemKind, MediaAsset, Platform
from app.core.errors import ErrorCode
from app.media.quality import is_native_video

GROUP_MAX = 10
CAPTION_LIMIT = 1024  # Telegram: 0-1024 characters after entity parsing


class SendAs(StrEnum):
    VIDEO = "video"
    PHOTO = "photo"
    DOCUMENT = "document"


@dataclass(frozen=True)
class Caps:
    file_bytes: int
    native_hevc: bool = False
    video_bytes: int | None = None
    photo_bytes: int = 0  # zero uses documents for photos


@dataclass(frozen=True)
class PlannedItem:
    asset: MediaAsset
    send_as: SendAs
    reason: str | None = None  # why a document was chosen over a native send (for logs / explanations)


@dataclass(frozen=True)
class Step:
    """One Telegram send: a single item (`len == 1`) or an album (2..10 items of one family)."""

    items: tuple[PlannedItem, ...]
    caption: str | None

    @property
    def is_group(self) -> bool:
        return len(self.items) > 1

    @property
    def positions(self) -> list[int]:
        return [i.asset.position for i in self.items]


@dataclass(frozen=True)
class Rejected:
    position: int
    source_item_id: str
    code: ErrorCode
    reason: str


@dataclass(frozen=True)
class DeliveryPlan:
    steps: tuple[Step, ...]
    rejected: tuple[Rejected, ...]
    link_message: str | None  # text of the separate source-link message, or None when not needed
    button_on_media: bool  # 'Original files' button on the single media message itself
    button_on_link: bool  # ...or on the final link message


@dataclass(frozen=True)
class Attribution:
    captions: tuple[str | None, ...]
    link_message: str | None
    button_on_media: bool
    button_on_link: bool


def display_url(url: str) -> str:
    """Strip tracking query parameters and fragments (keep everything before `?` / `#`)."""
    return url.split("?", 1)[0].split("#", 1)[0]


def caption_for(url: str) -> str | None:
    clean = display_url(url)
    return clean if len(clean) <= CAPTION_LIMIT else None


def fits_inline_photo(size_bytes: int | None, width: int | None, height: int | None, cap: int) -> bool:
    if not cap or (size_bytes is not None and size_bytes > cap):
        return False
    return not (width and height) or (width + height <= 10_000 and max(width, height) <= 20 * min(width, height))


def plan_attribution(
    url: str,
    batch_sizes: Sequence[int],
    *,
    platform: Platform | None,
    mode: DeliveryMode,
    has_photo: bool,
    original_button_enabled: bool,
    expected_count: int | None = None,
) -> Attribution:
    """Choose the same captions and Original files placement for files, cached IDs and URLs."""
    if not batch_sizes:
        return Attribution((), None, False, False)
    link_text = display_url(url)
    button_allowed = mode is DeliveryMode.MEDIA and has_photo and original_button_enabled
    album = len(batch_sizes) > 1 or batch_sizes[0] > 1
    tiktok_carousel = platform is Platform.TIKTOK and has_photo and max(expected_count or 0, sum(batch_sizes)) > 1
    if tiktok_carousel or (button_allowed and album):
        # Telegram albums cannot carry the keyboard, so keep attribution on the closing message.
        return Attribution((None,) * len(batch_sizes), link_text, False, button_allowed)
    caption = caption_for(url)
    needs_link = len(batch_sizes) > 1 or caption is None
    return Attribution(
        (caption,) * len(batch_sizes),
        link_text if needs_link else None,
        button_allowed and not needs_link,
        button_allowed and needs_link,
    )


def decide(asset: MediaAsset, caps: Caps) -> PlannedItem | Rejected:
    """Choose a native video, an unmodified file, or a rejection."""

    def reject() -> Rejected:
        return Rejected(
            asset.position, asset.source_item_id, ErrorCode.FILE_TOO_LARGE,
            f"{asset.size_bytes} bytes exceeds the {caps.file_bytes}-byte upload limit",
        )  # fmt: skip

    if asset.kind is ItemKind.PHOTO:
        if fits_inline_photo(asset.size_bytes, asset.width, asset.height, min(caps.file_bytes, caps.photo_bytes)):
            return PlannedItem(asset, SendAs.PHOTO)
        return (
            PlannedItem(asset, SendAs.DOCUMENT, "preserve the downloaded photo")
            if asset.size_bytes <= caps.file_bytes
            else reject()
        )

    if caps.video_bytes is not None and asset.size_bytes > caps.video_bytes:
        return Rejected(
            asset.position, asset.source_item_id, ErrorCode.VIDEO_CAP_EXCEEDED,
            f"{asset.size_bytes} bytes exceeds the user's {caps.video_bytes}-byte video cap",
        )  # fmt: skip

    native = asset.size_bytes <= caps.file_bytes and is_native_video(
        container=asset.container, video_codec=asset.video_codec, audio_codec=asset.audio_codec,
        pix_fmt=asset.pix_fmt, native_hevc=caps.native_hevc,
    )  # fmt: skip
    if native:
        return PlannedItem(asset, SendAs.VIDEO)
    if asset.size_bytes > caps.file_bytes:
        return reject()
    return PlannedItem(
        asset, SendAs.DOCUMENT,
        f"{asset.video_codec or 'unknown video codec'}/{asset.audio_codec or 'no audio'} in "
        f"{asset.container or 'unknown container'} is not natively playable in Telegram; "
        "sent as a file to keep quality",
    )  # fmt: skip


class _HasSendType(Protocol):
    @property
    def send_as(self) -> str: ...


def chunk[T: _HasSendType](items: Sequence[T]) -> list[tuple[T, ...]]:
    """Split contiguous runs of one send type into batches of at most ten."""
    return [batch for _, run in groupby(items, key=lambda item: item.send_as) for batch in batched(run, GROUP_MAX)]


def plan_delivery(
    assets: list[MediaAsset],
    *,
    mode: DeliveryMode,
    caps: Caps,
    url: str,
    platform: Platform | None = None,
    original_button_enabled: bool = False,
    expected_count: int | None = None,
) -> DeliveryPlan:
    decisions = [decide(a, caps) for a in sorted(assets, key=lambda a: a.position)]
    planned = [d for d in decisions if isinstance(d, PlannedItem)]
    rejected = tuple(d for d in decisions if isinstance(d, Rejected))
    batches = chunk(planned)
    has_photo = any(i.asset.kind is ItemKind.PHOTO for i in planned)
    attribution = plan_attribution(
        url,
        [len(batch) for batch in batches],
        platform=platform,
        mode=mode,
        has_photo=has_photo,
        original_button_enabled=original_button_enabled,
        expected_count=expected_count,
    )
    return DeliveryPlan(
        steps=tuple(Step(batch, caption) for batch, caption in zip(batches, attribution.captions, strict=True)),
        rejected=rejected,
        link_message=attribution.link_message,
        button_on_media=attribution.button_on_media,
        button_on_link=attribution.button_on_link,
    )
