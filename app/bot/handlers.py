"""Message handlers (T02.3): bot commands and the URL handler.

Handlers never touch the network and never download anything: they validate, reserve a queue
slot and acknowledge. All real work happens in the job runner, so incoming updates are never
blocked by a slow platform.
"""

from __future__ import annotations

import logging
import re
from decimal import Decimal

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import Message

from app.bot import messages
from app.bot.callbacks import trigger_follow_up
from app.bot.context import AppContext
from app.bot.keyboards import ORIG_CMD_PREFIX, parse_job_callback, settings_keyboard
from app.bot.messages import FinalReport
from app.core.contracts import JobState, Platform
from app.core.errors import BotError, ErrorCode
from app.core.job_queue import MAX_BATCH_LINKS, CancelKind, SubmitStatus
from app.core.url_validator import ValidatedUrl, find_urls, validate_url
from app.logging_setup import log_event

log = logging.getLogger(__name__)
_CAP_MB = re.compile(r"([0-9]{1,4}(?:\.[0-9]{1,6})?)(?:\s*mb)?")


def _message_urls(message: Message) -> list[str]:
    text = message.text or message.caption or ""
    entities = message.entities or message.caption_entities or []
    return find_urls(text, text_links=((e.offset, e.url) for e in entities if e.type == "text_link" and e.url))


async def cmd_start(message: Message) -> None:
    await message.answer(messages.START_TEXT)


async def cmd_help(message: Message) -> None:
    await message.answer(messages.HELP_TEXT)


async def cmd_settings(message: Message, ctx: AppContext, owner_id: int) -> None:
    mode = ctx.db.get_delivery_mode(owner_id, ctx.settings.default_delivery_mode)
    inline_photos = ctx.db.inline_photos_enabled(owner_id)
    await message.answer(
        messages.settings_text(mode, inline_photos), reply_markup=settings_keyboard(mode, inline_photos)
    )


async def cmd_original_button(message: Message, command: CommandObject, ctx: AppContext, owner_id: int) -> None:
    name = (command.args or "x").strip().lower()
    try:
        platform = Platform.INSTAGRAM if name == "ig" else Platform(name)
    except ValueError:
        await message.answer(messages.ORIGINAL_BUTTON_USAGE)
        return
    enabled = command.command.lower() == "enable"
    ctx.db.set_original_button_enabled(owner_id, platform, enabled)
    await message.answer(messages.original_button_text(platform, enabled))


async def cmd_maxcap(message: Message, command: CommandObject, ctx: AppContext, owner_id: int) -> None:
    arg = (command.args or "").strip().lower()
    if not arg:
        await message.answer(messages.video_cap_text(ctx.db.get_video_cap(owner_id)))
        return
    max_bytes = None
    if arg != "off":
        match = _CAP_MB.fullmatch(arg)
        max_bytes = int(Decimal(match[1]) * 1_000_000) if match else 0
        if not 0 < max_bytes <= ctx.settings.file_cap_bytes:
            await message.answer(messages.video_cap_usage(ctx.settings.file_cap_bytes))
            return
    ctx.db.set_video_cap(owner_id, max_bytes)
    await message.answer(messages.video_cap_text(max_bytes))


async def cmd_cancel(message: Message, ctx: AppContext, owner_id: int) -> None:
    result = ctx.queue.cancel_for_owner(owner_id)
    if result.kind is CancelKind.NOTHING or result.handle is None:
        await message.answer(messages.NOTHING_TO_CANCEL)
    elif result.handle.batch is not None:
        if result.queued_cancelled:
            await message.answer(messages.batch_cancelled(queued=result.queued_cancelled))
    elif result.kind is CancelKind.QUEUED:
        job = ctx.db.get_job(result.handle.job.id) or result.handle.job
        await ctx.notifier.finish(job, FinalReport(state=JobState.CANCELLED, original_url=job.original_url))
    # The runner updates the existing status when a running download finishes cancelling.


async def cmd_original(message: Message, ctx: AppContext, owner_id: int) -> None:
    raw = (message.text or "").strip().split(maxsplit=1)[0]
    job_id = parse_job_callback(raw.split("@", 1)[0], ORIG_CMD_PREFIX)
    outcome = trigger_follow_up(
        ctx,
        job_id=job_id,
        user_id=owner_id,
        chat_id=message.chat.id,
        request_key=f"cmd:{message.message_id}",
        original=True,
    )
    if outcome.error_text is not None or outcome.result is None:
        await message.answer(outcome.error_text or messages.ACTION_EXPIRED)
        return
    res = outcome.result
    if res.status is SubmitStatus.ACCEPTED and res.handle is not None:
        await ctx.notifier.ack(res.handle.job)
    elif res.status is SubmitStatus.DUPLICATE:
        log_event(log, logging.INFO, "duplicate telegram event ignored", message_id=message.message_id)
    elif res.status is SubmitStatus.USER_BUSY:
        await message.answer(messages.ALREADY_RUNNING)
    else:
        await message.answer(messages.QUEUE_FULL)


async def on_text(message: Message, ctx: AppContext, owner_id: int) -> None:
    urls = _message_urls(message)
    if not urls:
        raise BotError(ErrorCode.INVALID_URL, reason="no_url")
    if len(urls) > 1:
        await _submit_batch(message, ctx, owner_id, urls)
        return
    validated = validate_url(urls[0], extra_hosts=ctx.extra_hosts)
    mode = ctx.db.get_delivery_mode(owner_id, ctx.settings.default_delivery_mode)
    result = ctx.enqueue(
        owner_id=owner_id,
        chat_id=message.chat.id,
        origin_message_id=message.message_id,
        validated=validated,
        mode=mode,
        video_cap_bytes=ctx.db.get_video_cap(owner_id),
    )
    if result.status is SubmitStatus.ACCEPTED and result.handle is not None:
        await ctx.notifier.ack(result.handle.job)  # prompt acknowledgement, before any download
        log_event(
            log,
            logging.INFO,
            "job accepted",
            job_id=result.handle.job.id,
            platform=validated.platform.value,
            mode=mode.value,
        )
    elif result.status is SubmitStatus.DUPLICATE:
        log_event(log, logging.INFO, "duplicate telegram event ignored", message_id=message.message_id)
    elif result.status is SubmitStatus.USER_BUSY:
        await message.answer(messages.ALREADY_RUNNING)
    else:
        await message.answer(messages.QUEUE_FULL)


async def _submit_batch(message: Message, ctx: AppContext, owner_id: int, urls: list[str]) -> None:
    total = len(urls)
    if total > MAX_BATCH_LINKS:
        await message.reply(messages.BATCH_TOO_LARGE)
        return

    links: list[tuple[int, ValidatedUrl]] = []
    skipped: list[tuple[int, BotError]] = []
    for number, url in enumerate(urls, start=1):
        try:
            validated = validate_url(url, extra_hosts=ctx.extra_hosts)
        except BotError as error:
            skipped.append((number, error))
        else:
            links.append((number, validated))

    if not links:
        await message.reply(messages.batch_receipt(queued=0, total=total, skipped=skipped))
        return
    mode = ctx.db.get_delivery_mode(owner_id, ctx.settings.default_delivery_mode)
    result = ctx.enqueue_batch(
        owner_id=owner_id,
        chat_id=message.chat.id,
        origin_message_id=message.message_id,
        links=links,
        total=total,
        mode=mode,
        video_cap_bytes=ctx.db.get_video_cap(owner_id),
    )
    if result.status is SubmitStatus.ACCEPTED:
        log_event(log, logging.INFO, "link batch accepted", queued=len(links), skipped=len(skipped), mode=mode.value)
        await message.reply(messages.batch_receipt(queued=len(links), total=total, skipped=skipped))
    elif result.status is SubmitStatus.USER_BUSY:
        await message.reply(messages.ALREADY_RUNNING)
    elif result.status is SubmitStatus.QUEUE_FULL:
        await message.reply(messages.QUEUE_FULL)


async def on_other(message: Message) -> None:
    """Photos, stickers, voice notes, ... : answer politely, never process."""
    await message.answer(messages.UNSUPPORTED_MESSAGE_TYPE)


def create_router() -> Router:
    """A fresh router per dispatcher (an aiogram Router can only be attached once)."""
    r = Router(name="user-messages")
    r.message.register(cmd_start, CommandStart())
    r.message.register(cmd_help, Command("help"))
    r.message.register(cmd_settings, Command("settings"))
    r.message.register(cmd_maxcap, Command("maxcap", ignore_case=True))
    r.message.register(cmd_original_button, Command("enable", "disable", ignore_case=True))
    r.message.register(cmd_cancel, Command("cancel"))
    r.message.register(cmd_original, F.text.regexp(r"^/orig(?:_|@|$)"))
    r.message.register(on_text, F.text | F.caption)
    r.message.register(on_other)  # catch-all: must stay last
    return r
