"""T02.2 / T02.3 / T02.7: authorization before anything else, command handling, URL handler.

Uses the REAL dispatcher, middleware, queue and DB with a recording fake Telegram session, so
"zero network extraction for unauthorized requests" is asserted on the actual wiring (AT12, AT22, AT25).
"""

from __future__ import annotations

import asyncio

import pytest
from aiogram.types import MessageEntity

from app.bot import messages
from app.core.contracts import DeliveryMode, JobState, Platform
from app.core.errors import BotError, ErrorCode
from tests.fakes import OWNER, FakeExtractor, callback_update, message_update
from tests.harness import build_app

GOOD = "https://x.com/someuser/status/1700000000000"


@pytest.fixture
async def app(tmp_path):
    a = await build_app(tmp_path, start_workers=False, allowed_user_ids=[OWNER, 222])
    yield a
    await a.shutdown()


# --- authorization (AT12) ----------------------------------------------------------------------------
@pytest.mark.parametrize(
    "update_kwargs",
    [
        dict(user_id=999),  # not on the allowlist
        dict(user_id=OWNER, chat_id=-100123, chat_type="supergroup"),  # allowed user, but in a group
        dict(user_id=OWNER, chat_id=-555, chat_type="group"),
        dict(user_id=OWNER, chat_id=777, chat_type="private"),  # claims private but chat != user id
        dict(user_id=OWNER, is_bot=True),
    ],
)
async def test_unauthorized_messages_cause_zero_work(app, update_kwargs):
    await app.feed(message_update(GOOD, **update_kwargs))
    assert app.session.calls == [], "no reply, no network activity of any kind"
    assert app.queue.waiting_count == 0 and app.db.active_jobs() == []
    assert app.extractor.discover_calls == 0


async def test_unauthorized_commands_are_ignored_too(app):
    for text in (
        "/start",
        "/help",
        "/settings",
        "/cancel",
        "/maxcap 5MB",
        "/enable ig",
        "/disable x",
        "/orig_" + "a" * 32,
    ):
        await app.feed(message_update(text, user_id=999))
    assert app.session.calls == []


async def test_non_message_updates_are_dropped(app):
    from aiogram.types import Update

    await app.feed(Update(update_id=900))
    assert app.session.calls == []


async def test_unauthorized_callback_is_dropped_before_any_lookup(app):
    await app.feed(callback_update("orig:" + "a" * 32, user_id=999))
    await app.feed(callback_update("orig:" + "a" * 32, user_id=OWNER, chat_id=-1, chat_type="group"))
    assert app.session.calls == []  # not even an "answer"


# --- commands ---------------------------------------------------------------------------------------------
async def test_start_and_help(app):
    await app.feed(message_update("/start"))
    await app.feed(message_update("/help"))
    texts = app.session.texts()
    assert texts[0] == messages.START_TEXT and texts[1] == messages.HELP_TEXT
    assert "TikTok" in texts[0] and "Instagram" in texts[0] and "X" in texts[0]
    assert "one link" in texts[0].lower()


async def test_settings_shows_default_media_and_buttons(app):
    await app.feed(message_update("/settings"))
    (call,) = app.session.of("SendMessage")
    assert "Media" in call.text
    labels = [b.text for row in call.reply_markup.inline_keyboard for b in row]
    assert labels == ["✓ Media", "Original files", "✓ Source only", "Inline photos"]


async def test_settings_choice_persists_and_applies_to_next_job(app):
    await app.feed(callback_update("set:original"))
    assert app.db.get_delivery_mode(OWNER, DeliveryMode.MEDIA) is DeliveryMode.ORIGINAL
    await app.feed(message_update(GOOD))
    (job,) = app.db.active_jobs()
    assert job.delivery_mode is DeliveryMode.ORIGINAL


async def test_settings_rejects_garbage_choice(app):
    await app.feed(callback_update("set:nonsense"))
    assert app.db.get_delivery_mode(OWNER, DeliveryMode.MEDIA) is DeliveryMode.MEDIA


async def test_settings_are_per_user(app):
    await app.feed(callback_update("set:original", user_id=222))
    assert app.db.get_delivery_mode(222, DeliveryMode.MEDIA) is DeliveryMode.ORIGINAL
    assert app.db.get_delivery_mode(OWNER, DeliveryMode.MEDIA) is DeliveryMode.MEDIA


async def test_button_commands_keep_the_x_shortcut_and_reject_invalid_platforms(app):
    await app.feed(message_update("/disable"))
    await app.feed(message_update("/enable Instagram"))
    await app.feed(message_update("/disable ig x"))
    assert app.session.texts()[-1] == messages.ORIGINAL_BUTTON_USAGE
    assert app.db.original_button_enabled(OWNER, Platform.INSTAGRAM)
    assert not app.db.original_button_enabled(OWNER, Platform.TIKTOK)
    assert not app.db.original_button_enabled(OWNER, Platform.X)
    assert app.db.original_button_enabled(222, Platform.X)
    assert app.db.active_jobs() == []


async def test_maxcap_is_per_user_and_snapshotted_for_new_batch_jobs(app):
    await app.feed(message_update("/maxcap 5MB"))
    await app.feed(message_update("/maxcap 2.5 MB", user_id=222))
    for invalid in ("/maxcap -5MB", "/maxcap 0", "/maxcap 9999MB", "/maxcap output.mp4"):
        await app.feed(message_update(invalid))
        assert app.session.texts()[-1] == messages.video_cap_usage(app.settings.file_cap_bytes)
    await app.feed(message_update("/maxcap"))
    assert app.session.texts()[-1] == messages.video_cap_text(5_000_000)
    urls = [GOOD, "https://www.instagram.com/reel/ABCdef12345/"]
    await app.feed(message_update("\n".join(urls), message_id=50))
    await app.feed(message_update("/maxcap off"))
    assert app.db.get_video_cap(OWNER) is None and app.db.get_video_cap(222) == 2_500_000
    assert [(job.original_url, job.video_cap_bytes) for job in app.db.active_jobs()] == [
        (url, 5_000_000) for url in urls
    ]


# --- the URL handler -------------------------------------------------------------------------------------------
async def test_valid_url_creates_a_job_and_acknowledges_without_downloading(app):
    await app.feed(message_update(GOOD, message_id=10))
    (job,) = app.db.active_jobs()
    assert job.state is JobState.QUEUED and job.original_url == GOOD and job.origin_message_id == 10
    assert job.delivery_mode is DeliveryMode.MEDIA  # default is Media mode
    assert app.notifier.acks == [job.id]  # prompt acknowledgement
    assert app.extractor.discover_calls == 0, "handler must not touch the network/extractor"


async def test_exact_submitted_url_is_preserved(app):
    url = "https://twitter.com/someuser/status/1700000000000?s=20&t=abc"
    await app.feed(message_update(f"look: {url}"))
    (job,) = app.db.active_jobs()
    assert job.original_url == url  # not the normalised extraction URL


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("hello there", "Please send a TikTok, Instagram, or X post link."),
        ("https://evil.example/video.mp4", "Please send a TikTok, Instagram, or X post link."),
        ("https://www.instagram.com/someuser/", "This link is not a supported individual post or Story."),
        ("https://www.instagram.com/stories/someuser/", "Story links must point to one specific Story"),
        ("https://www.instagram.com/stories/highlights/17800000000000000/", "Highlights are not supported"),
    ],
)
async def test_invalid_or_unsupported_links_get_a_readable_reply(app, text, expected):
    await app.feed(message_update(text))
    assert any(expected in t for t in app.session.texts()), app.session.texts()
    assert app.db.active_jobs() == []


@pytest.mark.parametrize("count", [20, 21])
async def test_batch_link_limit(app, count):
    links = [f"https://x.com/someuser/status/{1700000000000 + n}" for n in range(count)]
    await app.feed(message_update("\n".join(links)))
    if count == 20:
        assert [job.original_url for job in app.db.active_jobs()] == links
        assert app.session.texts()[0].startswith("Queued 20 links.")
    else:
        assert app.db.active_jobs() == []
        assert app.session.texts() == [messages.BATCH_TOO_LARGE]


async def test_batch_reports_invalid_and_failed_links_and_delivers_the_rest_in_order(tmp_path):
    hidden = "https://www.instagram.com/reel/hidden1/"
    last = "https://x.com/other/status/1700000000001"
    text = f"🎬 first\nhttps://invalid.example/post\n{GOOD}\n{last}"
    entity = MessageEntity(type="text_link", offset=3, length=5, url=hidden)
    extractor = FakeExtractor(plan=[1, BotError(ErrorCode.NOT_FOUND_OR_EXPIRED), 1])
    app = await build_app(tmp_path, real_notifier=True, extractor=extractor)
    try:
        await app.feed(message_update(text, entities=[entity]))
        await app.drain()
        assert [request.original_url for request in extractor.seen_requests] == [hidden, GOOD, last]
        assert [job.original_url for job, _, _ in app.deliverer.calls] == [hidden, last]
        texts = app.session.texts()
        assert any("Queued 3 of 4 links." in text and "Skipped link 2:" in text for text in texts)
        assert any(text.startswith("Link 3 of 4: This post or Story is unavailable") for text in texts)
        assert any(text.startswith("Processing 4 of 4:") for text in texts)
    finally:
        await app.shutdown()


async def test_batch_admission_is_all_or_nothing_and_replays_are_ignored(tmp_path):
    app = await build_app(tmp_path, start_workers=False, allowed_user_ids=[OWNER, 222], max_queue_size=3)
    try:
        text = f"{GOOD}\nhttps://x.com/other/status/1700000000001"
        update = message_update(text)
        await app.feed(update)
        jobs = app.db.active_jobs()
        assert len(jobs) == 2
        app.db.set_delivery_mode(OWNER, DeliveryMode.ORIGINAL)
        await app.feed(update)  # replay after changing settings must not create another batch
        assert len(app.session.texts()) == 1

        await app.feed(message_update(text, user_id=222))
        assert app.session.texts()[-1] == messages.QUEUE_FULL
        assert app.db.active_jobs() == jobs

        await app.feed(message_update("/cancel"))
        assert "Removed 2 queued links." in app.session.texts()[-1]
        assert all(app.db.get_job(job.id).state is JobState.CANCELLED for job in jobs)
        assert app.queue.waiting_count == 0
    finally:
        await app.shutdown()


async def test_batch_uses_one_worker_and_cancel_does_not_affect_another_chat(tmp_path):
    peer_started = asyncio.Event()

    class GatedExtractor(FakeExtractor):
        async def fetch(self, request, manifest, workspace, deadline):
            if request.owner_id == 222:
                peer_started.set()
            return await super().fetch(request, manifest, workspace, deadline)

    extractor = GatedExtractor(items=1)
    extractor.block = asyncio.Event()
    app = await build_app(tmp_path, extractor=extractor, allowed_user_ids=[OWNER, 222])
    try:
        links = [f"https://x.com/someuser/status/{1700000000000 + n}" for n in range(3)]
        await app.feed(message_update("\n".join(links)))
        await asyncio.wait_for(extractor.entered_fetch.wait(), 2)
        await app.feed(message_update(GOOD, user_id=222))
        await asyncio.wait_for(peer_started.wait(), 2)
        assert [(r.owner_id, r.original_url) for r in extractor.seen_requests] == [(OWNER, links[0]), (222, GOOD)]

        batch = app.db.active_jobs(OWNER)
        await app.feed(message_update("/cancel"))
        assert app.session.texts()[-1] == "Batch stopped. Removed 2 queued links."
        extractor.block.set()
        await app.drain()
        assert all(app.db.get_job(job.id).state is JobState.CANCELLED for job in batch)
        assert [job.owner_id for job, _, _ in app.deliverer.calls] == [222]
        assert len(extractor.seen_requests) == 2
    finally:
        await app.shutdown()


async def test_link_in_a_photo_caption_is_accepted(app):
    await app.feed(message_update(None, photo=True, caption=GOOD))
    assert len(app.db.active_jobs()) == 1


async def test_hidden_text_link_entity_is_used(app):
    entity = MessageEntity(type="text_link", offset=0, length=4, url=GOOD)
    await app.feed(message_update("tap!", entities=[entity]))
    (job,) = app.db.active_jobs()
    assert job.original_url == GOOD


async def test_photo_without_link_and_other_types_are_handled_gracefully(app):
    await app.feed(message_update(None, photo=True))
    assert app.session.texts() == [messages.UNSUPPORTED_MESSAGE_TYPE]
    assert app.db.active_jobs() == []


async def test_second_request_while_busy_is_refused(app):
    await app.feed(message_update(GOOD, message_id=1))
    await app.feed(message_update("https://x.com/b/status/1700000000009", message_id=2))
    assert messages.ALREADY_RUNNING in app.session.texts()
    assert len(app.db.active_jobs()) == 1


async def test_duplicate_telegram_update_makes_one_job_and_one_ack(app):  # AT22
    update = message_update(GOOD, message_id=55, update_id=4242)
    await app.feed(update)
    await app.feed(update)  # Telegram re-delivers the very same update
    assert len(app.db.active_jobs()) == 1 and len(app.notifier.acks) == 1
    assert app.session.calls == []  # and no "busy" noise for the duplicate


async def test_queue_full_is_reported(tmp_path):
    a = await build_app(
        tmp_path, start_workers=False, allowed_user_ids=[1, 2, 3], max_queue_size=2, max_active_jobs_per_user=1
    )
    try:
        for uid in (1, 2):
            await a.feed(message_update(GOOD, user_id=uid, message_id=1))
        await a.feed(message_update(GOOD, user_id=3, message_id=1))
        assert messages.QUEUE_FULL in a.session.texts()
        assert len(a.db.active_jobs()) == 2
    finally:
        await a.shutdown()


async def test_handler_crash_is_contained_and_reported(tmp_path):
    a = await build_app(tmp_path, start_workers=False)
    try:

        def boom(*args, **kwargs):
            raise RuntimeError("db exploded with https://secret.example/x")

        a.ctx.db.get_delivery_mode = boom  # type: ignore[method-assign]
        await a.feed(message_update(GOOD))
        assert messages.INTERNAL_ERROR in a.session.texts()
        assert all("secret.example" not in t for t in a.session.texts())  # internals never reach the user
    finally:
        await a.shutdown()


# --- /cancel ---------------------------------------------------------------------------------------------------------
async def test_cancel_with_nothing_active(app):
    await app.feed(message_update("/cancel"))
    assert app.session.texts() == [messages.NOTHING_TO_CANCEL]


@pytest.mark.parametrize("dequeued", [False, True], ids=["waiting", "dequeued"])
async def test_cancel_a_queued_job_marks_it_cancelled_and_frees_the_slot(app, dequeued):
    await app.feed(message_update(GOOD, message_id=1))
    (job,) = app.db.active_jobs()
    handle = await app.queue.next_job() if dequeued else None

    await app.feed(message_update("/cancel"))

    assert app.db.get_job(job.id).state is JobState.CANCELLED
    ((_, report),) = app.notifier.finals
    assert report.state is JobState.CANCELLED
    assert app.session.texts() == []
    if handle is not None:
        await app.runner.run(handle)
        app.queue.finish(handle)
        assert app.extractor.discover_calls == 0 and len(app.notifier.finals) == 1
    await app.feed(message_update("https://x.com/b/status/1700000000009", message_id=2))  # slot is free again
    assert len(app.db.active_jobs()) == 1


async def test_cancel_a_running_job_only_reports_the_final_status(tmp_path):
    ext = FakeExtractor()
    ext.block = asyncio.Event()
    a = await build_app(tmp_path, extractor=ext)
    try:
        await a.feed(message_update(GOOD))
        await asyncio.wait_for(ext.entered_fetch.wait(), 2)
        await a.feed(message_update("/cancel"))
        await a.drain()
        assert a.session.texts() == []
        ((_, report),) = a.notifier.finals
        assert report.state is JobState.CANCELLED
    finally:
        await a.shutdown()
