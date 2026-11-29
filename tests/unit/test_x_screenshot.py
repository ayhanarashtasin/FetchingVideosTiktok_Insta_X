from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.media import x_screenshot
from app.media.x_screenshot import _allowed_request, _post_username, _public_sensitive_caption, _render_caption
from app.services.subprocess_runner import ProcessResult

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
    page = SimpleNamespace(locator=Mock(return_value=card), set_content=AsyncMock())
    browser = SimpleNamespace(new_page=AsyncMock(return_value=page))
    output = tmp_path / "x-post.png"
    assert await _render_caption(browser, output, "some_user", "🎆\n<img src=x> & again")
    assert browser.new_page.call_args.kwargs["offline"] and not browser.new_page.call_args.kwargs["java_script_enabled"]
    (markup,) = page.set_content.call_args.args
    assert "@some_user" in markup and "X post caption" in markup
    assert "🎆\n&lt;img src=x&gt; &amp; again" in markup and "white-space: pre-wrap" in markup
    assert "<img" not in markup
    assert card.screenshot.call_args.kwargs["path"] == output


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
