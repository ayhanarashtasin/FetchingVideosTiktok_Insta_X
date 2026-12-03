"""END-TO-END against a fake Telegram HTTP server (T02.1, T04.4-T04.9, T05.6, T05.8, T06.3).

The REAL `app.main.run` (polling, middleware, queue, runner, notifier, deliverer, housekeeping, shutdown) and the
REAL aiogram client (HTTP, form/multipart serialisation) are used. Only two things are simulated: Telegram itself
and the external extractor tools (synthetic, see tests/fake_tools.py). So these tests show that a user message
becomes media arriving at the Bot API with the right bytes - but NOT that real Telegram or real platforms behave
the same; that needs a token and a corpus (see tests/live and scripts/telegram_smoke.py).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import uuid
from contextlib import closing
from pathlib import Path

import pytest

from app.bot import messages
from app.bot.keyboards import original_data
from app.core.contracts import DeliveryMode, ItemKind, JobState, Platform
from app.extractors.direct_download import DirectDownloadUnavailable
from app.extractors.local import LocalExtractionBackend
from app.media.probe import probe_audio_file, probe_file
from app.services.cleanup import WorkspaceManager
from app.services.health import evaluate_health, read_heartbeat
from app.storage.db import CachedMediaItem, CachedPost, Database
from tests.conftest import requires_ffmpeg
from tests.e2e import OWNER, start_e2e
from tests.fake_telegram import FakeTelegramServer
from tests.fake_tools import fixture as tool_fixture

pytestmark = requires_ffmpeg

IG_POST = "https://www.instagram.com/p/ABCdef12345/"
TT_VIDEO = "https://www.tiktok.com/@someuser/video/7300000000000000000"
TT_PHOTO = "https://www.tiktok.com/@someuser/photo/7300000000000000000"
X_POST = "https://x.com/someuser/status/1700000000000000000"
REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
async def app(tmp_path, media):
    e = await start_e2e(tmp_path)
    carousel = tool_fixture("gd_instagram_carousel_12")[:4]
    for record in carousel:
        record[-1]["count"] = 3
    e.tools.gd_dump(IG_POST, carousel)
    e.tools.gd_files(IG_POST, {1: media.jpg, 2: media.tall_jpg, 3: media.jpg})
    yield e
    await e.stop()


def media_group(server, index=-1):
    call = server.calls_of("sendMediaGroup")[index]
    items = call.json("media")
    uploads = [call.files[i["media"].removeprefix("attach://")] for i in items]
    return call, items, uploads


def _uploads_screenshot(call):
    return any(name == "x-post.png" for name, _ in call.files.values())


def screenshot_file_ids(server):
    """file_ids Telegram returned for uploaded X caption images."""
    ids = set()
    for call in server.calls:
        if call.reply and _uploads_screenshot(call):
            ids.update(m["file_id"] for m in call.reply.get("photo") or [call.reply.get("document")] if m)
    return ids


def is_screenshot(call, server=None):
    """An uploaded caption image, or (given the server) a resend of one by its stored file_id."""
    if _uploads_screenshot(call):
        return True
    if server is None or call.files:
        return False
    return (call.fields.get("photo") or call.fields.get("document")) in screenshot_file_ids(server)


def reused_screenshot(call, server):
    return not call.files and "caption" not in call.fields and is_screenshot(call, server)


@pytest.mark.parametrize("scenario", ["mp3", "cached", "aac", "silent", "bad_audio", "missing_slide", "send_failure"])
async def test_tiktok_soundtrack_is_optional_and_always_follows_a_verified_single_photo(tmp_path, media, scenario):
    music_url = "https://cdn.example.invalid/sound"
    source = media.audio_only_mp3
    if scenario == "aac":
        source = media.audio_only_m4a
    elif scenario == "bad_audio":
        source = media.mp4_h264_silent
    audio_requests = []

    class SoundtrackCDN:
        async def download_many(self, targets, workspace, deadline, *, max_file_bytes=None):
            if len(targets) != 1 or targets[0].url != music_url:
                raise DirectDownloadUnavailable("use the gallery-dl fixture for photos")
            (photo,) = e.server.calls_of("sendDocument")
            assert photo.reply and photo.reply["document"], "deliver the original photo before fetching its soundtrack"
            audio_requests.append(targets[0].url)
            target = targets[0]
            target.dest.write_bytes(source.read_bytes())
            return {target.key: target.dest}

        async def aclose(self):
            pass

    async def factory(settings, tools):
        return LocalExtractionBackend(settings, runner=tools, downloader=SoundtrackCDN())

    def seed_photo_cache(settings):
        if scenario == "cached":
            with closing(Database(settings.db_path)) as db:
                db.migrate()
                db.put_media_cache(
                    CachedPost(Platform.TIKTOK, TT_PHOTO.rsplit("/", 1)[-1], DeliveryMode.MEDIA, 1, [
                        CachedMediaItem(0, ItemKind.PHOTO, "document", "photo-document-id", 320, 240),
                    ]), ttl_seconds=60,
                )  # fmt: skip

    e = await start_e2e(tmp_path, before_start=seed_photo_cache, extractor_factory=factory)
    try:
        payload = tool_fixture("gd_tiktok_photo_1")
        directory = payload[0][1]
        if scenario != "silent":
            directory["music"] = {"playUrl": music_url}
        if scenario == "missing_slide":
            directory["imagePost"]["images"] *= 2
        if scenario == "send_failure":
            e.server.fail("sendAudio", 400, "Bad Request: unsupported audio")
        e.tools.gd_dump(TT_PHOTO, payload)
        e.tools.gd_files(TT_PHOTO, {1: media.jpg})

        await e.say(TT_PHOTO, message_id=50)
        await e.idle()
        (job,) = e.jobs()
        (photo,) = e.server.calls_of("sendDocument")
        assert "reply_markup" not in photo.fields
        assert (job["state"], job["delivered_count"], job["expected_count"]) == (
            ("PARTIAL", 1, 2) if scenario == "missing_slide" else ("COMPLETED", 1, 1)
        )
        if scenario == "cached":
            assert photo.fields["document"] == "photo-document-id" and not photo.files
        else:
            assert next(iter(photo.files.values()))[1] == media.jpg.read_bytes()

        sends = e.server.calls_of("sendAudio")
        if scenario in {"silent", "missing_slide", "bad_audio"}:
            assert sends == []
            assert audio_requests == ([music_url] if scenario == "bad_audio" else [])
            return
        assert audio_requests == [music_url]
        (audio,) = sends
        assert "caption" not in audio.fields
        name, data = next(iter(audio.files.values()))
        assert name == "tiktok_soundtrack.mp3"
        if scenario == "aac":
            path = tmp_path / name
            path.write_bytes(data)
            info = await probe_audio_file(path)
            assert info.format_name == info.codec == "mp3"
        else:
            assert data == media.audio_only_mp3.read_bytes()
        if scenario == "send_failure":
            assert audio.reply is None and json.loads(job["result_message_ids"]) == [photo.reply["message_id"]]
        else:
            assert json.loads(job["result_message_ids"]) == [photo.reply["message_id"], audio.reply["message_id"]]
    finally:
        await e.stop()


# ============================================================================== the happy path
async def test_a_photo_carousel_arrives_as_a_group_of_byte_exact_files(app, media):  # AT05 / AT14 / AT26
    await app.say(IG_POST, message_id=50)
    await app.idle()

    s = app.server
    order = [c.method for c in s.calls if c.method != "getMe"]
    assert order == [
        "sendMessage",
        "editMessageText",
        "sendMediaGroup",
        "deleteMessage",
    ]
    ack, send, _, _ = s.calls[-4:]
    assert ack.fields["text"] == "Fetching media..." and json.loads(ack.fields["reply_parameters"])["message_id"] == 50
    assert send.fields["text"] == "Sending..."

    (job,) = app.jobs()
    _, items, uploads = media_group(s)
    assert all(i["type"] == "document" and i["disable_content_type_detection"] for i in items)
    assert items[0]["caption"] == IG_POST
    assert all("caption" not in item for item in items[1:])
    # The bytes that crossed HTTP are the bytes that were downloaded (nothing recompressed or reordered):
    assert [u[1] for u in uploads] == [media.jpg.read_bytes(), media.tall_jpg.read_bytes(), media.jpg.read_bytes()]
    assert [u[0] for u in uploads] == ["instagram_01.jpg", "instagram_02.jpg", "instagram_03.jpg"]

    assert (job["state"], job["delivered_count"], job["expected_count"]) == ("COMPLETED", 3, 3)
    assert list(app.settings.work_dir.glob("*")) == [], "the job workspace must be gone"
    assert s.calls[-1].method == "deleteMessage"  # success removes the status message


async def test_inline_x_album_sends_only_photos_link_and_screenshot(app, media, monkeypatch, x_screenshot_stub):
    app.tools.gd_dump(X_POST, "gd_twitter_4_photos")
    app.tools.gd_files(X_POST, dict.fromkeys(range(1, 5), media.jpg))

    # Model the largest photo and a thumbnail to verify which file_id is reused.
    original_result = app.server._result

    async def result(method, call):
        response = await original_result(method, call)
        if method == "sendMediaGroup":
            for message, item in zip(response, call.json("media"), strict=True):
                ref = item["media"]
                file_id = f"photo-{message['message_id']}" if ref.startswith("attach://") else ref
                attachment = {"file_id": file_id, "file_unique_id": file_id}
                if item["type"] == "photo":
                    message["photo"] = [
                        {**attachment, "width": 256, "height": 192, "file_size": 6900},
                        {**attachment, "file_id": "thumb", "width": 80, "height": 60, "file_size": 450},
                    ]
                else:
                    message["document"] = attachment
        return response

    monkeypatch.setattr(app.server, "_result", result)
    await app.tap("set:photo:both", cq_id="legacy-settings-button")
    await app.server.wait_for(lambda: bool(app.server.calls_of("answerCallbackQuery")))
    await app.say(X_POST, message_id=70)
    await app.idle()

    uploaded, inline_items, inline_uploads = media_group(app.server)
    assert [item["type"] for item in inline_items] == ["photo"] * 4
    assert all("caption" not in item for item in inline_items)
    original = media.jpg.read_bytes()
    assert [data for _, data in inline_uploads] == [original] * 4
    (_, link) = app.server.calls_of("sendMessage")
    (screenshot,) = app.server.calls_of("sendPhoto")
    assert link.fields["text"] == X_POST
    assert _uploads_screenshot(screenshot) and "caption" not in screenshot.fields
    assert app.server.calls.index(uploaded) < app.server.calls.index(link) < app.server.calls.index(screenshot)

    await app.say(X_POST, message_id=71)
    await app.server.wait_for(lambda: len(app.server.calls_of("sendPhoto")) == 2)
    await app.idle()
    _, cached_inline = app.server.calls_of("sendMediaGroup")
    assert not cached_inline.files
    assert [item["media"] for item in cached_inline.json("media")] == [
        msg["photo"][0]["file_id"] for msg in uploaded.reply
    ]
    assert not app.server.calls_of("sendDocument")
    assert not app.server.calls_of("editMessageCaption")
    assert [(job["state"], job["delivered_count"]) for job in app.jobs()] == [("COMPLETED", 4)] * 2

    await app.tap("set:photo:source", cq_id="disable-inline")
    await app.server.wait_for(lambda: len(app.server.calls_of("answerCallbackQuery")) == 2)
    await app.say(X_POST, message_id=72)
    await app.server.wait_for(lambda: len(app.server.calls_of("sendMediaGroup")) == 3)
    await app.idle()
    _, source_only, source_uploads = media_group(app.server)
    assert [item["type"] for item in source_only] == ["document"] * 4
    assert [data for _, data in source_uploads] == [original] * 4


@pytest.mark.parametrize("reject_inline", [False, True])
async def test_single_inline_photo_has_only_link_and_falls_back_to_original(app, media, reject_inline):
    app.tools.gd_dump(IG_POST, "gd_instagram_photo")
    app.tools.gd_files(IG_POST, {1: media.jpg})
    await app.tap("set:photo:inline", cq_id="enable-inline")
    await app.server.wait_for(lambda: bool(app.server.calls_of("answerCallbackQuery")))
    if reject_inline:
        app.server.fail("sendPhoto", 400, "Bad Request: PHOTO_INVALID_DIMENSIONS")
    await app.say(IG_POST, message_id=73)
    await app.idle()

    (photo,) = app.server.calls_of("sendPhoto")
    assert photo.fields["caption"] == IG_POST
    assert next(iter(photo.files.values()))[1] == media.jpg.read_bytes()
    fallback = app.server.calls_of("sendDocument")
    if reject_inline:
        (source,) = fallback
        assert source.fields["caption"] == IG_POST
        assert next(iter(source.files.values()))[1] == media.jpg.read_bytes()
    else:
        assert not fallback
    assert not app.server.calls_of("editMessageCaption")
    (job,) = app.jobs()
    assert (job["state"], job["delivered_count"]) == ("COMPLETED", 1)


@pytest.mark.parametrize(
    ("platform", "target", "url", "fixture_name"),
    [
        (Platform.X, "x", X_POST, "gd_twitter_4_photos"),
        (Platform.INSTAGRAM, "ig", IG_POST, "gd_instagram_photo"),
        (Platform.TIKTOK, "tiktok", TT_PHOTO, "gd_tiktok_photo_1"),
    ],
)
async def test_platform_button_commands_control_fresh_and_cached_photo_results(
    tmp_path, media, platform, target, url, fixture_name, x_screenshot_stub
):
    e = await start_e2e(tmp_path)

    async def set_button(enabled, message_id):
        verb = "enable" if enabled else "disable"
        before = len(e.server.calls_of("sendMessage"))
        await e.say(f"/{verb} {target}", message_id=message_id)
        reply = messages.original_button_text(platform, enabled)
        await e.server.wait_for(
            lambda: any(call.fields["text"] == reply for call in e.server.calls_of("sendMessage")[before:])
        )

    try:
        payload = tool_fixture(fixture_name)
        if platform is Platform.X:
            payload = payload[:2]
            payload[0][-1]["count"] = payload[1][-1]["count"] = 1
        else:
            await set_button(True, message_id=49)
        e.tools.gd_dump(url, payload)
        e.tools.gd_files(url, {1: media.jpg})
        await e.say(url, message_id=50)
        await e.idle()
        (photo,) = e.server.calls_of("sendDocument")
        assert next(iter(photo.files.values()))[1] == media.jpg.read_bytes()
        data = json.loads(photo.fields["reply_markup"])["inline_keyboard"][0][0]["callback_data"]
        file_id = photo.reply["document"]["file_id"]
        extraction_calls = len(e.tools.calls_to("gallery_dl"))

        await e.tap(data, cq_id="cbq-1")
        await e.server.wait_for(lambda: len(e.server.calls_of("sendDocument")) == 2)
        await e.idle()

        _, doc = e.server.calls_of("sendDocument")
        assert not doc.files and doc.fields["document"] == file_id
        assert "reply_markup" not in doc.fields, "an Original-files job offers no Original-files button"
        assert e.server.calls_of("answerCallbackQuery")
        first, second = e.jobs()
        assert (
            second["parent_job_id"] == first["id"]
            and second["delivery_mode"] == "original"
            and second["state"] == "COMPLETED"
        )
        # The source was fetched again; the upload can reuse the original file after checking its bytes.
        assert len(e.tools.calls_to("gallery_dl")) == extraction_calls + 2

        for number, enabled in enumerate((False, True), start=2):
            await set_button(enabled, message_id=50 + number * 2)
            await e.say(url, message_id=51 + number * 2)
            await e.server.wait_for(lambda count=number + 1: len(e.server.calls_of("sendDocument")) == count)
            await e.idle()
            cached_photo = e.server.calls_of("sendDocument")[-1]
            assert not cached_photo.files and cached_photo.fields["document"] == file_id
            assert ("reply_markup" in cached_photo.fields) is enabled
        if platform is Platform.X:
            # Rendered once; every later job resends Telegram's stored copy instead of opening a browser again.
            assert x_screenshot_stub == [X_POST.rsplit("/", 1)[-1]]
            first, *later = e.server.calls_of("sendPhoto")
            assert len(later) == 3
            assert _uploads_screenshot(first) and all(reused_screenshot(c, e.server) for c in later)
            assert {c.fields["photo"] for c in later} == {first.reply["photo"][-1]["file_id"]}
        else:
            assert not x_screenshot_stub
    finally:
        await e.stop()


async def test_maxcap_compresses_x_video_and_keeps_capped_and_uncapped_cache_entries_separate(
    tmp_path, media, x_screenshot_stub
):
    limit = 5_000_000
    source = tmp_path / "source.mp4"
    clip = media.mp4_h264_aac.read_bytes()
    # A valid MP4 free-space box gives exact test sizes without generating a large fixture with FFmpeg.
    padding = limit + 1 - len(clip)
    source.write_bytes(clip + padding.to_bytes(4, "big") + b"free" + bytes(padding - 8))
    before = await probe_file(source)
    post_text = "The linked video 🚀\nRead <this> & follow the source."
    e = await start_e2e(tmp_path)
    try:
        payload = tool_fixture("gd_twitter_video")
        payload[0][-1]["content"] = post_text
        e.tools.gd_dump(X_POST, payload)
        e.tools.gd_files(X_POST, {1: source})

        async def send_video(number):
            await e.say(X_POST, message_id=100 + number)
            await e.server.wait_for(lambda: len(e.server.calls_of("sendVideo")) == number, timeout=15)
            await e.idle()
            return e.server.calls_of("sendVideo")[-1]

        uncapped = await send_video(1)
        assert next(iter(uncapped.files.values()))[1] == source.read_bytes()
        await e.say("/maxcap 5MB", message_id=120)
        await e.server.wait_for(
            lambda: any(
                call.fields["text"] == messages.video_cap_text(limit) for call in e.server.calls_of("sendMessage")
            )
        )
        capped = await send_video(2)
        ((_, data),) = capped.files.values()
        assert 0 < len(data) <= limit
        output = tmp_path / "received.mp4"
        output.write_bytes(data)
        after = await probe_file(output)
        assert (after.container, after.video_codec, after.audio_codec) == ("mp4", "h264", "aac")
        assert abs(after.duration_seconds - before.duration_seconds) <= 0.5

        cached = await send_video(3)
        assert not cached.files and cached.fields["video"] == capped.reply["video"]["file_id"]
        await e.say("/maxcap off", message_id=121)
        await e.server.wait_for(
            lambda: any(
                call.fields["text"] == messages.video_cap_text(None) for call in e.server.calls_of("sendMessage")
            )
        )
        normal = await send_video(4)
        assert not normal.files and normal.fields["video"] == uncapped.reply["video"]["file_id"]
        assert normal.fields["video"] != cached.fields["video"]
        assert [job["video_cap_bytes"] for job in e.jobs()] == [None, limit, limit, None]

        deliveries = [call for call in e.server.calls if call.method == "sendVideo" or is_screenshot(call, e.server)]
        assert [call.method for call in deliveries] == ["sendVideo", "sendPhoto"] * 4
        assert all(call.fields["caption"] == X_POST for call in deliveries[::2])
        first_shot, *later_shots = deliveries[1::2]
        assert next(iter(first_shot.files.values())) == ("x-post.png", media.png.read_bytes())
        assert "caption" not in first_shot.fields
        assert all(reused_screenshot(call, e.server) for call in later_shots)
        assert {call.fields["photo"] for call in later_shots} == {first_shot.reply["photo"][-1]["file_id"]}
        assert all(call.fields.get("text") != post_text for call in e.server.calls_of("sendMessage"))
        assert x_screenshot_stub == [X_POST.rsplit("/", 1)[-1]]  # rendered once for all four jobs
        assert all(job["delivered_count"] == 1 for job in e.jobs())
    finally:
        await e.stop()


async def test_x_screenshot_can_render_before_telegram_confirms_the_video(tmp_path, media, monkeypatch):
    e = await start_e2e(tmp_path)
    capture_ready = asyncio.Event()
    confirm_video = asyncio.Event()
    original_result = e.server._result

    async def capture(post_id, workspace, **kwargs):
        assert post_id == X_POST.rsplit("/", 1)[-1]
        image = media.png.read_bytes()
        capture_ready.set()
        return image

    async def result(method, call):
        if method == "sendVideo":
            await confirm_video.wait()
        return await original_result(method, call)

    monkeypatch.setattr("app.services.telegram_sender.capture_x_post", capture)
    monkeypatch.setattr(e.server, "_result", result)
    try:
        e.tools.gd_dump(X_POST, "gd_twitter_video")
        e.tools.gd_files(X_POST, {1: media.mp4_h264_aac})
        await e.say(X_POST, message_id=50)
        await e.server.wait_for(lambda: len(e.server.calls_of("sendVideo")) == 1)
        (video,) = e.server.calls_of("sendVideo")
        await asyncio.wait_for(capture_ready.wait(), timeout=5)
        assert video.reply is None
        assert not e.server.calls_of("sendPhoto")

        confirm_video.set()
        await e.idle()
        (screenshot,) = e.server.calls_of("sendPhoto")
        assert is_screenshot(screenshot)
        (job,) = e.jobs()
        assert job["delivered_count"] == 1
        assert json.loads(job["result_message_ids"]) == [video.reply["message_id"], screenshot.reply["message_id"]]
    finally:
        confirm_video.set()
        await e.stop()


async def test_x_album_button_is_on_the_final_link_and_refetches_the_originals(tmp_path, media):
    e = await start_e2e(tmp_path)
    try:
        e.tools.gd_dump(X_POST, "gd_twitter_mixed")
        e.tools.gd_files(X_POST, {1: media.jpg, 2: media.mp4_h264_aac, 3: media.png})
        await e.say(X_POST, message_id=50)
        await e.idle()
        deliveries = [c for c in e.server.calls if c.method in {"sendDocument", "sendVideo"}]
        assert [c.method for c in deliveries] == ["sendDocument", "sendVideo", "sendDocument"]
        assert all("caption" not in c.fields for c in deliveries)
        link = e.server.calls_of("sendMessage")[-1]
        assert link.fields["text"] == X_POST
        button = link.json("reply_markup")["inline_keyboard"][0][0]
        assert button["text"] == "Original files"
        await e.tap(button["callback_data"], cq_id="album-original")
        await e.server.wait_for(lambda: len(e.server.calls_of("sendDocument")) == 4)
        await e.idle()

        deliveries = [c for c in e.server.calls if c.method in {"sendDocument", "sendVideo"}]
        assert [c.method for c in deliveries] == ["sendDocument", "sendVideo", "sendDocument"] * 2
        expected = [media.jpg.read_bytes(), media.mp4_h264_aac.read_bytes(), media.png.read_bytes()]
        original, repeated = deliveries[:3], deliveries[3:]
        assert [next(iter(c.files.values()))[1] for c in original] == expected
        for upload, reuse in zip(original, repeated, strict=True):
            media_type = "video" if upload.method == "sendVideo" else "document"
            assert not reuse.files and reuse.fields[media_type] == upload.reply[media_type]["file_id"]
        assert len(e.tools.calls_to("gallery_dl")) == 4
        first, second = e.jobs()
        assert (
            second["parent_job_id"] == first["id"]
            and second["delivery_mode"] == "original"
            and second["state"] == "COMPLETED"
        )
    finally:
        await e.stop()


async def test_a_single_video_is_sent_with_sendvideo(tmp_path, media):  # AT01
    e = await start_e2e(tmp_path)
    try:
        from tests.fake_tools import fixture  # noqa: F401

        e.tools.yt_info(TT_VIDEO, "ytdlp_tiktok_video")
        e.tools.yt_file(TT_VIDEO, media.mp4_h264_aac)
        await e.say(f"look {TT_VIDEO}?is_from_webapp=1", message_id=9)
        await e.idle()
        (video,) = e.server.calls_of("sendVideo")
        assert video.fields["caption"] == TT_VIDEO
        assert (video.fields["width"], video.fields["height"], video.fields["supports_streaming"]) == (
            "160",
            "120",
            "true",
        )
        tag = video.fields["video"].removeprefix("attach://")  # aiogram references the multipart part by token
        assert video.files[tag][1] == media.mp4_h264_aac.read_bytes()
        assert "reply_markup" not in video.fields  # no Original files button for videos
        assert not e.server.calls_of("sendMediaGroup")

        await e.say(TT_VIDEO, message_id=10)
        await e.server.wait_for(lambda: len(e.server.calls_of("sendVideo")) == 2)
        await e.idle()
        resend = e.server.calls_of("sendVideo")[-1]
        assert resend.fields["video"] == video.reply["video"]["file_id"] and not resend.files
        assert resend.fields["caption"] == TT_VIDEO
        assert len(e.tools.calls_to("yt_dlp")) == 2  # repeat hit the pre-extraction file_id cache (no 2nd yt-dlp run)
    finally:
        await e.stop()


# ============================================================================== access control
async def test_strangers_and_groups_get_nothing_and_trigger_no_extraction(app):  # AT12
    await app.say(IG_POST, message_id=1, user_id=999)
    await app.say(IG_POST, message_id=2, user_id=OWNER, chat_type="supergroup")
    await app.say("/start", message_id=3, user_id=999)
    await asyncio.sleep(2.5)  # a few poll cycles
    assert [c.method for c in app.server.calls if c.method != "getMe"] == []
    assert app.tools.calls == [] and app.jobs() == []


async def test_public_access_delivers_to_unlisted_users_in_their_own_chats(tmp_path, media):
    e = await start_e2e(tmp_path, public_access=True)
    try:
        e.tools.gd_dump(IG_POST, "gd_instagram_photo")
        e.tools.gd_files(IG_POST, {1: media.jpg})
        await e.tap("set:original", cq_id="set-original", user_id=222)
        await e.server.wait_for(lambda: e.server.calls_of("answerCallbackQuery"))

        await e.say(IG_POST, message_id=1, user_id=444, chat_type="supergroup")
        await e.say(IG_POST, message_id=1, user_id=222)
        await e.say(IG_POST, message_id=1, user_id=333)
        await e.server.wait_for(lambda: len(e.jobs()) >= 2)
        await e.idle()

        jobs = {job["owner_id"]: job for job in e.jobs()}
        assert set(jobs) == {222, 333}
        assert all(job["state"] == "COMPLETED" and job["chat_id"] == uid for uid, job in jobs.items())
        assert (jobs[222]["delivery_mode"], jobs[333]["delivery_mode"]) == ("original", "media")
        assert sorted(call.chat_id for call in e.server.calls_of("sendDocument")) == [222, 333]

        await e.tap(original_data(jobs[333]["id"]), cq_id="other-users-job", user_id=222)
        await e.server.wait_for(lambda: len(e.server.calls_of("answerCallbackQuery")) == 2)
        assert e.server.calls_of("answerCallbackQuery")[-1].fields["text"] == messages.ACTION_NOT_ALLOWED
        assert len(e.jobs()) == 2
    finally:
        await e.stop()


async def test_batch_sends_each_posts_media_in_link_order(app, media):
    app.tools.yt_info(TT_VIDEO, "ytdlp_tiktok_video")
    app.tools.yt_file(TT_VIDEO, media.mp4_h264_aac)
    await app.say(f"{IG_POST}\n{TT_VIDEO}", message_id=4)
    await app.idle()

    sends = [call for call in app.server.calls if call.method in {"sendMediaGroup", "sendVideo"}]
    assert [call.method for call in sends] == ["sendMediaGroup", "sendVideo"]
    assert sends[0].json("media")[0]["caption"].startswith(IG_POST)
    assert sends[1].fields["caption"].startswith(TT_VIDEO)
    assert [(job["original_url"], job["state"]) for job in app.jobs()] == [
        (IG_POST, "COMPLETED"),
        (TT_VIDEO, "COMPLETED"),
    ]


async def test_a_redelivered_update_creates_one_job(app):  # AT22
    update = FakeTelegramServer.message_update(OWNER, IG_POST, 77)
    app.server.push(update)
    app.server.push(dict(update))  # the identical update delivered twice
    await app.idle()
    assert len(app.jobs()) == 1 and len(app.server.calls_of("sendMediaGroup")) == 1


# ============================================================================== Telegram-side failures
async def test_a_flood_wait_is_waited_out_and_the_album_is_not_duplicated(app):  # AT20
    app.server.fail("sendMediaGroup", 429, "Too Many Requests: retry after 1", retry_after=1)
    await app.say(IG_POST, message_id=50)
    await app.idle(timeout=15)
    groups = app.server.calls_of("sendMediaGroup")
    assert len(groups) == 2 and [g.reply is not None for g in groups] == [False, True]  # one rejected, one accepted
    assert app.jobs()[0]["state"] == "COMPLETED" and app.jobs()[0]["delivered_count"] == 3


async def test_an_ambiguous_server_error_is_reported_as_unknown_and_never_replayed(app):  # AT18 / AT21
    app.server.fail("sendMediaGroup", 500, "Internal Server Error", times=10)
    await app.say(IG_POST, message_id=50)
    await app.idle()
    assert len(app.server.calls_of("sendMediaGroup")) == 1, (
        "an uncertain delivery must never be sent again automatically"
    )
    (job,) = app.jobs()
    assert job["state"] == "DELIVERY_UNKNOWN"
    final = app.server.calls_of("editMessageText")[-1]
    assert "can't tell whether 3 items arrived" in final.fields["text"] and "did not resend" in final.fields["text"]
    (retry,) = json.loads(final.fields["reply_markup"])["inline_keyboard"][0]
    assert retry["text"] == "Retry" and retry["callback_data"] == f"retry:{job['id']}"


async def test_a_rejected_photo_file_album_never_falls_back_to_compressed_photos(app):
    app.server.fail("sendMediaGroup", 400, "Bad Request: wrong file identifier/HTTP URL specified")
    await app.say(IG_POST, message_id=50)
    await app.idle()
    (group,) = app.server.calls_of("sendMediaGroup")
    assert group.reply is None and [i["type"] for i in group.json("media")] == ["document"] * 3
    assert app.server.calls_of("sendPhoto") == []
    assert app.jobs()[0]["state"] == "FAILED"


# ============================================================================== cancellation / restart / shutdown
def slow_tools(e2e, seconds=30):
    original = e2e.tools.run
    started = asyncio.Event()

    async def slow(*args, **kwargs):
        if "gallery_dl" in args[0]:
            started.set()
            await asyncio.sleep(seconds)
        return await original(*args, **kwargs)

    e2e.tools.run = slow
    return started


async def test_cancel_stops_the_job_cleans_up_and_sends_no_media(app):  # AT19
    started = slow_tools(app)
    await app.say(IG_POST, message_id=50)
    await asyncio.wait_for(started.wait(), timeout=5)
    await app.server.wait_for(
        lambda: any(c.fields.get("text") == messages.FETCHING for c in app.server.calls_of("sendMessage"))
    )
    await app.say("/cancel", message_id=51)
    await app.server.wait_for(
        lambda: any(c.fields.get("text") == "Cancelled." for c in app.server.calls_of("editMessageText"))
    )
    await app.idle()
    (status,) = app.server.calls_of("sendMessage")
    (final,) = app.server.calls_of("editMessageText")
    assert status.fields["text"] == messages.FETCHING
    assert final.fields["message_id"] == str(status.reply["message_id"])
    assert final.fields["text"] == "Cancelled."
    assert app.jobs()[0]["state"] == "CANCELLED" and not app.server.calls_of("sendMediaGroup")
    assert list(app.settings.work_dir.glob("*")) == []


async def test_shutdown_interrupts_a_running_job_cleans_up_and_closes_cleanly(app):  # T05.6
    slow_tools(app)
    await app.say(IG_POST, message_id=50)
    await app.server.wait_for(
        lambda: any(c.fields.get("text") == "Fetching media..." for c in app.server.calls_of("sendMessage"))
    )
    await asyncio.sleep(0.3)
    assert list(app.settings.work_dir.glob("*")), "the job workspace exists while it runs"
    await asyncio.wait_for(app.stop(), 10)  # SIGTERM-equivalent
    assert app.jobs()[0]["state"] == "INTERRUPTED"
    assert list(app.settings.work_dir.glob("*")) == []
    # the owner was told, with a Retry button (message delivered before the HTTP session closed)
    assert any("restarted while this was running" in (c.fields.get("text") or "") for c in app.server.calls)


async def test_startup_recovery_marks_dead_jobs_removes_orphans_and_notifies(tmp_path):  # AT21 / AT24
    job_id = uuid.uuid4().hex
    seeded: dict[str, Path] = {}

    def seed(settings):
        db = Database(settings.db_path)
        db.migrate()
        rec = db.new_job_record(
            job_id=job_id, owner_id=OWNER, chat_id=OWNER, origin_message_id=33, original_url=IG_POST,
            platform=Platform.INSTAGRAM, delivery_mode=DeliveryMode.MEDIA, ttl_hours=24,
        )  # fmt: skip
        db.reserve_job(rec, max_active_per_user=1)
        db.transition(job_id, JobState.RUNNING)
        db.record_delivery(job_id, 0, [0, 1], "sent", [5, 6])  # two items made it out before the crash
        db.close()
        orphan = WorkspaceManager(settings.work_dir).path_for(job_id)
        orphan.mkdir(parents=True)
        (orphan / "half-downloaded.part").write_bytes(b"x" * 100)
        seeded["orphan"] = orphan

    e = await start_e2e(tmp_path, before_start=seed)
    try:
        await e.server.wait_for(lambda: e.server.calls_of("sendMessage"))
        assert not seeded["orphan"].exists(), "orphaned workspace must be swept at startup"
        (job,) = e.jobs()
        assert (job["state"], job["error_code"]) == ("INTERRUPTED", "INTERRUPTED")
        note = e.server.calls_of("sendMessage")[0]
        assert "restarted" in note.fields["text"] and "2 items had already been sent" in note.fields["text"]
        assert json.loads(note.fields["reply_parameters"])["message_id"] == 33
        (retry,) = json.loads(note.fields["reply_markup"])["inline_keyboard"][0]
        assert retry["callback_data"] == f"retry:{job_id}"
    finally:
        await e.stop()


# ============================================================================== operations
async def test_heartbeat_reports_healthy_polling_and_the_healthcheck_passes(app):  # T05.8
    hb_path = app.settings.heartbeat_file
    await app.server.wait_for(
        lambda: hb_path.exists() and (read_heartbeat(hb_path) or object()).__dict__.get("poll_age") is not None,
        timeout=10,
    )
    hb = read_heartbeat(hb_path)
    assert evaluate_health(hb, max_age=90, min_free_bytes=1_000_000) == []
    assert hb.db_ok and hb.worker_ok and hb.poll_age is not None
    env = {**os.environ, "DATA_DIR": str(app.settings.data_dir), "BOT_TOKEN": "x"}
    proc = subprocess.run(
        [sys.executable, "-m", "app.healthcheck"], cwd=REPO, env=env, capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, proc.stderr


async def test_the_healthcheck_fails_when_the_heartbeat_is_missing(tmp_path):
    env = {**os.environ, "DATA_DIR": str(tmp_path / "nothing-here"), "BOT_TOKEN": "x"}
    proc = subprocess.run(
        [sys.executable, "-m", "app.healthcheck"], cwd=REPO, env=env, capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 1 and "no heartbeat" in proc.stderr


async def test_tiktok_and_instagram_non_native_videos_transcode_and_send_inline(tmp_path, media):
    ig_reel = "https://www.instagram.com/reel/ABCdef12345/"
    e = await start_e2e(tmp_path)
    try:
        e.tools.yt_info(TT_VIDEO, "ytdlp_tiktok_video")
        e.tools.yt_file(TT_VIDEO, media.mp4_hevc_aac)
        e.tools.yt_info(ig_reel, "ytdlp_instagram_reel")
        e.tools.yt_file(ig_reel, media.webm_vp9_opus)

        await e.say(f"{TT_VIDEO}?is_from_webapp=1", message_id=11)
        await e.idle()
        await e.say(f"{ig_reel}?igsh=tracking", message_id=12)
        await e.server.wait_for(lambda: len(e.jobs()) >= 2)
        await e.idle()

        videos = e.server.calls_of("sendVideo")
        assert len(videos) == 2
        assert e.server.calls_of("sendDocument") == []
        assert videos[0].fields["caption"] == TT_VIDEO
        assert videos[1].fields["caption"] == ig_reel
        for call in videos:
            assert (call.fields["width"], call.fields["height"], call.fields["supports_streaming"]) == (
                "160",
                "120",
                "true",
            )
            assert "reply_markup" not in call.fields
    finally:
        await e.stop()


async def test_a_stored_caption_image_telegram_rejects_is_rendered_and_uploaded_again(
    tmp_path, media, x_screenshot_stub
):
    e = await start_e2e(tmp_path)
    try:
        e.tools.gd_dump(X_POST, "gd_twitter_video")
        e.tools.gd_files(X_POST, {1: media.mp4_h264_aac})
        await e.say(X_POST, message_id=60)
        await e.idle()
        # Telegram no longer accepts the stored file_id: the by-reference resend is refused with a 400.
        e.server.fail("sendPhoto", 400, "Bad Request: wrong file identifier/HTTP URL specified")
        await e.say(X_POST, message_id=61)
        await e.server.wait_for(lambda: len(e.server.calls_of("sendPhoto")) == 3)
        await e.idle()
        first, rejected, again = e.server.calls_of("sendPhoto")
        assert _uploads_screenshot(first) and not rejected.files and _uploads_screenshot(again)
        assert rejected.fields["photo"] == first.reply["photo"][-1]["file_id"]
        assert x_screenshot_stub == [X_POST.rsplit("/", 1)[-1]] * 2
        assert [job["state"] for job in e.jobs()] == ["COMPLETED", "COMPLETED"]
        second = e.jobs()[-1]
        assert json.loads(second["result_message_ids"])[-1] == again.reply["message_id"]
    finally:
        await e.stop()
