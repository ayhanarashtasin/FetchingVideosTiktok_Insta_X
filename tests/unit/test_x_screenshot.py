from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.media import x_screenshot
from app.media.x_screenshot import _allowed_request, _post_username, _public_sensitive_caption, _render_caption
from app.services.subprocess_runner import ProcessResult
from tests.conftest import fake_bot_token

POST_ID = "1700000000000000000"


def test_only_the_same_public_post_identity_is_accepted():
    user = {"screen_name": "some_user"}
    assert _post_username({"id_str": POST_ID, "user": user}, POST_ID) == "some_user"
    assert _post_username({"id_str": "12345", "user": user}, POST_ID) is None
    protected = {"id_str": POST_ID, "user": {**user, "protected": True}}
    assert _post_username(protected, POST_ID) is None


@pytest.fixture
def sensitive_post():
    return {
        "id": POST_ID,
        "author": {"screen_name": "some_user", "protected": False},
        "possibly_sensitive": True,
        "text": "First line 🛟\n<second> & last",
        "media": {"all": [{"type": "photo", "url": "https://pbs.twimg.com/media/picture.jpg"}]},
    }


def test_caption_preserves_text_from_the_exact_public_sensitive_post(sensitive_post):
    assert _public_sensitive_caption({"code": 200, "tweet": sensitive_post}, POST_ID) == (
        "some_user",
        sensitive_post["text"],
    )


@pytest.mark.parametrize(
    "change",
    [
        {"id": "12345"},
        {"author": {"screen_name": "some_user", "protected": True}},
        {"author": {"screen_name": "some_user"}},
        {"author": {"screen_name": "some_user", "protected": False, "withheld_in_countries": ["US"]}},
        {"withheld": {"country_codes": ["US"]}},
        {"possibly_sensitive": False},
        {"retweeted": True},
        {"media": {}},
        {"text": " \n "},
    ],
)
def test_caption_requires_an_exact_public_sensitive_media_post(sensitive_post, change):
    assert _public_sensitive_caption({"code": 200, "tweet": {**sensitive_post, **change}}, POST_ID) is None


async def test_caption_escapes_markup_and_preserves_line_breaks_in_an_offline_page(tmp_path):
    card = SimpleNamespace(bounding_box=AsyncMock(return_value={"height": 100}), screenshot=AsyncMock())
    page = SimpleNamespace(locator=Mock(return_value=card), set_content=AsyncMock(), close=AsyncMock())
    browser = SimpleNamespace(new_page=AsyncMock(return_value=page))
    output = tmp_path / "x-post.png"
    assert await _render_caption(browser, output, "some_user", "🎆\n<img src=x> & again")
    assert browser.new_page.call_args.kwargs["offline"] and not browser.new_page.call_args.kwargs["java_script_enabled"]
    (markup,) = page.set_content.call_args.args
    assert "@some_user" in markup and "X post caption" in markup
    assert "🎆\n&lt;img src=x&gt; &amp; again" in markup and "white-space: pre-wrap" in markup
    assert "<img" not in markup
    assert card.screenshot.call_args.kwargs["path"] == output
    page.close.assert_awaited_once()  # its own context goes too: a shared browser keeps nothing between posts


@pytest.mark.parametrize(
    ("url", "method", "resource", "allowed"),
    [
        (f"https://platform.twitter.com/embed/Tweet.html?id={POST_ID}", "GET", "document", True),
        ("https://platform.twitter.com/embed/asset.js", "GET", "script", True),
        (f"https://cdn.syndication.twimg.com/tweet-result?id={POST_ID}", "GET", "xhr", True),
        ("https://cdn.syndication.twimg.com/tweet-result?id=12345", "GET", "xhr", False),
        (f"https://cdn.syndication.twimg.com/tweet-result?id={POST_ID}&id=12345", "GET", "xhr", False),
        (f"https://api.fxtwitter.com/i/status/{POST_ID}", "GET", "xhr", False),
        ("https://pbs.twimg.com/profile_images/1/avatar.jpg", "GET", "image", True),
        ("https://pbs.twimg.com/media/1.jpg", "GET", "image", False),
        ("https://video.twimg.com/1.mp4", "GET", "media", False),
        ("https://abs-0.twimg.com/emoji/v2/svg/1f680.svg", "GET", "image", True),
        ("https://platform.twitter.com/example.js", "GET", "script", False),
        ("https://platform.twitter.com:8443/embed/asset.js", "GET", "script", False),
        ("https://platform.twitter.com.example.org/embed/asset.js", "GET", "script", False),
        ("https://platform.twitter.com/embed/asset.js", "POST", "script", False),
        ("https://127.0.0.1:8081/my-file", "GET", "document", False),
    ],
)
def test_embed_requests_are_limited_to_official_assets(url, method, resource, allowed):
    assert _allowed_request(url, method, resource, POST_ID) is allowed


@pytest.mark.skipif(os.name != "posix", reason="Unix socket path limit")
async def test_capture_uses_a_short_private_browser_profile_and_cleans_up(tmp_path, monkeypatch):
    workspace = tmp_path / ("a" * 32)
    workspace.mkdir()
    profiles = []

    class Browser:
        async def run(self, args, *, cwd, env, **kwargs):
            profiles.append(cwd)
            assert cwd.stat().st_mode & 0o077 == 0
            socket_path = os.path.join(env["TMPDIR"], "com.google.Chrome.abcdef", "SingletonSocket")
            assert len(os.fsencode(socket_path)) < 108
            (cwd / "x-post.png").write_bytes(b"screenshot")
            return ProcessResult(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(x_screenshot, "SubprocessRunner", Browser)
    assert await x_screenshot.capture_x_post(POST_ID, workspace, max_bytes=100, min_free_bytes=0, proxy=None) == (
        b"screenshot"
    )
    (profile,) = profiles
    assert not profile.exists()


# --- warm worker -------------------------------------------------------------------------------------------------
# A stand-in for `python -m app.media.x_screenshot --serve` that speaks the same line protocol, so the bot side can be
# tested without a browser or network. Behaviour is chosen by the last three digits of the post id.
FAKE_WORKER = r"""
import json, os, sys, threading, time

mode = sys.argv[1]
lock = threading.Lock()
state = {"active": 0, "max": 0}

def reply(message):
    with lock:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()

if mode == "fail":
    reply({"ready": False})
    sys.exit(1)
if mode == "silent":
    time.sleep(60)
reply({"ready": True})

def handle(request):
    rid, post, out = request["id"], request["post_id"], request["out"]
    kind = post[-3:]
    if kind == "001":
        open(out, "wb").write(b"\x89PNG" + str(os.getpid()).encode())
    elif kind == "002":
        return reply({"id": rid, "status": "unavailable"})
    elif kind == "003":
        return reply({"id": rid, "status": "error"})
    elif kind == "004":
        return time.sleep(60)
    elif kind == "005":
        os._exit(5)
    elif kind == "006":
        open("secret.txt", "wb").write(b"secret")
        os.symlink("secret.txt", out)
    elif kind == "007":
        open(out, "wb").write(b"x" * 5000)
    elif kind == "008":
        with lock:
            sys.stdout.write("this is not json\n")
            sys.stdout.flush()
        open(out, "wb").write(b"\x89PNG-after-garbage")
    elif kind == "009":
        report = {"keys": sorted(os.environ), "home": os.environ.get("HOME"), "cwd": os.getcwd()}
        open(out, "w").write(json.dumps(report))
    elif kind == "010":
        with lock:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
        time.sleep(0.3)
        with lock:
            state["active"] -= 1
        open(out, "wb").write(b"\x89PNG-slow")
    elif kind == "011":
        open(out, "w").write(str(state["max"]))
    reply({"id": rid, "status": "ok"})

threads = []
for line in sys.stdin:
    thread = threading.Thread(target=handle, args=(json.loads(line),), daemon=True)
    thread.start()
    threads.append(thread)
for thread in threads:
    thread.join(timeout=1)
"""


def _post(kind: str) -> str:
    return "1700000000000000" + kind


@pytest.fixture
def make_worker(tmp_path):
    script = tmp_path / "fake_worker.py"
    script.write_text(FAKE_WORKER)

    def make(mode="normal", **options):
        options.setdefault("proxy", None)
        options.setdefault("min_free_bytes", 0)
        options.setdefault("temp_root", str(tmp_path))
        return x_screenshot.XScreenshotWorker(argv=[sys.executable, "-I", str(script), mode], **options)

    return make


posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")


@posix_only
async def test_warm_worker_renders_in_one_long_lived_process(make_worker):
    shots = make_worker()
    try:
        first = await shots.capture(_post("001"), max_bytes=1000)
        second = await shots.capture(_post("001"), max_bytes=1000)
        assert first is not None and first.startswith(b"\x89PNG") and first == second  # same pid: reused process
        assert (
            await x_screenshot.capture_x_post(
                _post("001"), Path("."), max_bytes=1000, min_free_bytes=0, proxy=None, worker=shots
            )
            == first
        )
        assert not list(shots._worker.path.glob("*.png")), "delivered images are removed from the worker home"
    finally:
        await shots.aclose()


@posix_only
async def test_warm_worker_reports_misses_without_restarting(make_worker):
    shots = make_worker()
    try:
        pid = (await shots.capture(_post("001"), max_bytes=1000))[4:]
        assert await shots.capture(_post("002"), max_bytes=1000) is None  # unavailable
        assert await shots.capture(_post("003"), max_bytes=1000) is None  # error
        assert await shots.capture(_post("008"), max_bytes=1000) == b"\x89PNG-after-garbage"  # junk line ignored
        assert (await shots.capture(_post("001"), max_bytes=1000))[4:] == pid
    finally:
        await shots.aclose()


@posix_only
@pytest.mark.parametrize("kind", ["004", "005"], ids=["hung", "crashed"])
async def test_a_hung_or_crashed_worker_is_replaced(make_worker, kind):
    shots = make_worker(request_timeout=0.5)
    try:
        before = await shots.capture(_post("001"), max_bytes=1000)
        old = shots._worker
        assert await shots.capture(_post(kind), max_bytes=1000) is None
        await asyncio.wait_for(old.proc.wait(), 5)
        assert old.proc.returncode is not None and not old.path.exists()
        after = await shots.capture(_post("001"), max_bytes=1000)
        assert after is not None and after != before  # a fresh process (new pid) took over
    finally:
        await shots.aclose()


@posix_only
async def test_worker_is_recycled_after_a_number_of_renders(make_worker):
    shots = make_worker(max_renders=2)
    try:
        a = await shots.capture(_post("001"), max_bytes=1000)
        first = shots._worker
        b = await shots.capture(_post("001"), max_bytes=1000)
        c = await shots.capture(_post("001"), max_bytes=1000)
        assert a == b != c
        assert first.proc.returncode == 0, "a recycled worker exits on its own once stdin closes"
    finally:
        await shots.aclose()


@posix_only
async def test_idle_worker_is_stopped_and_cleaned_up(make_worker, monkeypatch):
    monkeypatch.setattr(x_screenshot, "_JANITOR_INTERVAL", 0.05)
    shots = make_worker(idle_seconds=0.2)
    try:
        assert await shots.capture(_post("001"), max_bytes=1000)
        worker = shots._worker
        for _ in range(100):
            if shots._worker is None:
                break
            await asyncio.sleep(0.05)
        assert shots._worker is None and worker.proc.returncode == 0 and not worker.path.exists()
        assert await shots.capture(_post("001"), max_bytes=1000), "the next X post starts a fresh worker"
    finally:
        await shots.aclose()


@posix_only
async def test_closing_the_worker_ends_the_process_and_removes_its_home(make_worker):
    shots = make_worker()
    assert await shots.capture(_post("001"), max_bytes=1000)
    worker = shots._worker
    await shots.aclose()
    assert worker.proc.returncode == 0 and not worker.path.exists()
    assert await shots.capture(_post("001"), max_bytes=1000) is None  # closed for good


@posix_only
@pytest.mark.parametrize("kind", ["006", "007"], ids=["symlink", "oversized"])
async def test_unsafe_or_oversized_output_is_rejected(make_worker, kind):
    shots = make_worker()
    try:
        assert await shots.capture(_post(kind), max_bytes=1000) is None
    finally:
        await shots.aclose()


@posix_only
async def test_worker_gets_no_bot_secrets_and_a_private_home(make_worker, monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", fake_bot_token())
    monkeypatch.setenv("WORKER_SECRET", "s" * 32)
    shots = make_worker()
    try:
        report = json.loads(await shots.capture(_post("009"), max_bytes=100_000))
        assert "BOT_TOKEN" not in report["keys"] and "WORKER_SECRET" not in report["keys"]
        assert report["home"] == report["cwd"] == str(shots._worker.path)
        assert shots._worker.path.stat().st_mode & 0o077 == 0
    finally:
        await shots.aclose()


@posix_only
async def test_parallel_renders_are_bounded_by_the_configured_concurrency(make_worker):
    shots = make_worker(concurrency=2)
    try:
        results = await asyncio.gather(*(shots.capture(_post("010"), max_bytes=1000) for _ in range(5)))
        assert results == [b"\x89PNG-slow"] * 5
        assert await shots.capture(_post("011"), max_bytes=1000) == b"2"
    finally:
        await shots.aclose()


@posix_only
async def test_a_cancelled_capture_leaves_no_image_behind(make_worker):
    shots = make_worker()
    try:
        await shots.capture(_post("001"), max_bytes=1000)
        task = asyncio.create_task(shots.capture(_post("010"), max_bytes=1000))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.6)  # the render finishes after the job gave up
        assert not list(shots._worker.path.glob("*.png"))
    finally:
        await shots.aclose()


@posix_only
@pytest.mark.parametrize(("mode", "options"), [("fail", {}), ("silent", {"start_timeout": 0.5})])
async def test_a_worker_that_cannot_start_backs_off(make_worker, mode, options):
    shots = make_worker(mode, **options)
    try:
        assert await shots.capture(_post("001"), max_bytes=1000) is None
        assert shots._worker is None and shots._retry_after > 0
        started = time.monotonic()
        assert await shots.capture(_post("001"), max_bytes=1000) is None
        assert time.monotonic() - started < 0.2, "no new start attempt on every X post"
    finally:
        await shots.aclose()


@pytest.mark.parametrize(
    ("line", "parsed"),
    [
        (b'{"id": 3, "post_id": "1700000000000000001", "out": "3.png"}', (3, "1700000000000000001", "3.png")),
        (b'{"id": true, "post_id": "1700000000000000001", "out": "3.png"}', None),
        (b'{"id": 3, "post_id": "../etc", "out": "3.png"}', None),
        (b'{"id": 3, "post_id": "1700000000000000001", "out": "../3.png"}', None),
        (b'{"id": 3, "post_id": "1700000000000000001", "out": "/tmp/3.png"}', None),
        (b'{"id": -1, "post_id": "1700000000000000001", "out": "3.png"}', None),
        (b"[1, 2]", None),
        (b"not json", None),
    ],
)
def test_worker_accepts_only_well_formed_requests(line, parsed):
    assert x_screenshot._parse_request(line) == parsed


@pytest.mark.parametrize(
    ("url", "cacheable"),
    [
        ("https://platform.twitter.com/embed/embed.runtime.3b19346e5d08b0b5.js", True),
        ("https://platform.twitter.com/embed/embed.Tweet.70198ef24afe05adbe.js", True),
        ("https://platform.twitter.com/embed/asset.js", False),
        ("https://platform.twitter.com/embed/embed.runtime.3b19346e5d08b0b5.js?v=2", False),
        ("https://platform.twitter.com:8443/embed/embed.runtime.3b19346e5d08b0b5.js", False),
        ("https://cdn.syndication.twimg.com/embed/embed.runtime.3b19346e5d08b0b5.js", False),
        (f"https://platform.twitter.com/embed/Tweet.html?id={POST_ID}", False),
    ],
)
def test_only_content_hashed_embed_scripts_are_reused(url, cacheable):
    assert x_screenshot._cacheable_script(url) is cacheable


async def test_script_cache_fetches_each_hashed_script_once_and_stays_bounded():
    calls = []

    async def fetch(url):
        calls.append(url)
        return b"x" * 400, "text/javascript", {}

    cache = x_screenshot._ScriptCache(max_entries=2, max_bytes=1000)
    hashed = [f"https://platform.twitter.com/embed/embed.{n}.{'ab' * 8}.js" for n in "abc"]
    plain = "https://platform.twitter.com/embed/asset.js"
    for _ in range(2):
        await x_screenshot._cached_script(cache, hashed[0], fetch)
        await x_screenshot._cached_script(cache, plain, fetch)
    assert calls == [hashed[0], plain, plain]  # the hashed file was reused, the unhashed one never cached
    for url in hashed:
        await x_screenshot._cached_script(cache, url, fetch)
    assert cache.get(hashed[0]) is None and cache.get(hashed[2]) is not None  # LRU within entry/byte limits
    assert await x_screenshot._cached_script(None, hashed[0], fetch) is not None  # one-shot mode: no cache
