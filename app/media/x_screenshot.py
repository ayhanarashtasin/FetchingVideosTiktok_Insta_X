"""Capture X's public embed or render a caption image for eligible sensitive posts."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
from contextlib import suppress
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urljoin, urlsplit

import aiohttp

from app.core.errors import BotError
from app.core.net_guard import PinnedResolver
from app.logging_setup import log_event
from app.services.subprocess_runner import SubprocessRunner, sanitized_env

if TYPE_CHECKING:
    from playwright.async_api import Browser, Route

log = logging.getLogger(__name__)
_ROOT = Path(__file__).resolve().parents[2]
_POST_ID = re.compile(r"[0-9]{5,25}")
_USERNAME = re.compile(r"[A-Za-z0-9_]{1,15}")
_EMBED_HOST = "platform.twitter.com"
_EMBED_ORIGIN = f"https://{_EMBED_HOST}"
_EMBED_PATH = "/embed/Tweet.html"
_DATA_HOST = "cdn.syndication.twimg.com"
_DATA_PATH = "/tweet-result"
_MAX_RESOURCE_BYTES = 4_000_000
_MAX_SCREENSHOT_BYTES = 8_000_000
_MAX_HEIGHT = 24_000
_MAX_CAPTION_CHARS = 25_000
_VIEWPORT = {"width": 550, "height": 768}
_FILE_NAME = "x-post.png"

type _Resource = tuple[bytes, str | None, dict[str, str]]


class _EmbedScripts(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.sources: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script" and len(self.sources) < 6 and (src := dict(attrs).get("src")):
            self.sources.append(src)


async def capture_x_post(
    post_id: str, workspace: Path, *, max_bytes: int, min_free_bytes: int, proxy: str | None
) -> bytes | None:
    """Run the browser outside the bot process, with no bot secrets or reusable profile."""
    if not _POST_ID.fullmatch(post_id) or max_bytes <= 0:
        return None
    # Chromium's Unix socket has a short path limit; job workspaces include a full UUID.
    temp_root = "/tmp" if os.name == "posix" else workspace  # noqa: S108 - creates a private child below.
    with TemporaryDirectory(dir=temp_root, prefix="tmd-x-") as temp:
        home = Path(temp)
        result = await SubprocessRunner().run(
            [sys.executable, "-m", "app.media.x_screenshot", post_id],
            cwd=home,
            env=sanitized_env(home, proxy=proxy, extra={"PYTHONPATH": str(_ROOT)}),
            timeout=22,
            watch_dir=home,
            max_dir_bytes=64_000_000,
            min_free_bytes=min_free_bytes,
            max_stdout=4096,
            max_stderr=4096,
        )
        output = home / _FILE_NAME
        if result.returncode != 0 or result.timed_out or result.killed_for_budget or not output.is_file():
            log_event(log, logging.INFO, "X screenshot unavailable", timed_out=result.timed_out)
            return None
        if not 0 < output.stat().st_size <= min(max_bytes, _MAX_SCREENSHOT_BYTES):
            return None
        return output.read_bytes()


def _allowed_request(url: str, method: str, resource: str, post_id: str) -> bool:
    parts = urlsplit(url)
    if method != "GET" or parts.scheme != "https" or parts.username is not None or parts.port not in (None, 443):
        return False
    host, path = parts.hostname, parts.path
    if host == _EMBED_HOST and resource == "script":
        return path.startswith("/embed/") and path.endswith(".js")
    if (host, path, resource) == (_EMBED_HOST, _EMBED_PATH, "document") or (
        (host, path) == (_DATA_HOST, _DATA_PATH) and resource in {"xhr", "fetch"}
    ):
        return parse_qs(parts.query).get("id") == [post_id]
    if resource == "image":
        return (host == "pbs.twimg.com" and path.startswith("/profile_images/")) or (
            host in {"abs.twimg.com", "abs-0.twimg.com"} and path.startswith("/emoji/")
        )
    return False


def _post_username(payload: object, post_id: str) -> str | None:
    if not isinstance(payload, dict) or payload.get("id_str") != post_id:
        return None
    user = payload.get("user")
    if not isinstance(user, dict) or user.get("protected"):
        return None
    handle = user.get("screen_name")
    return handle if isinstance(handle, str) and _USERNAME.fullmatch(handle) else None


def _public_sensitive_caption(payload: object, post_id: str) -> tuple[str, str] | None:
    from app.extractors.fast_api import parse_fxtwitter

    if not isinstance(payload, dict):
        return None
    post = payload.get("tweet")
    if not isinstance(post, dict) or post.get("possibly_sensitive") is not True:
        return None
    author = post.get("author")
    if not isinstance(author, dict) or author.get("protected") is not False:
        return None
    if any(entry.get("withheld") or entry.get("withheld_in_countries") for entry in (post, author)):
        return None
    handle, text = author.get("screen_name"), post.get("text")
    if not isinstance(handle, str) or not _USERNAME.fullmatch(handle):
        return None
    if not isinstance(text, str) or len(text) > _MAX_CAPTION_CHARS or not text.strip():
        return None
    verified = parse_fxtwitter(payload, post_id)
    return (handle, text) if verified and verified.items else None


async def _render_caption(browser: Browser, output: Path, handle: str, text: str) -> bool:
    page = await browser.new_page(viewport=_VIEWPORT, offline=True, java_script_enabled=False, accept_downloads=False)
    await page.set_content(
        f"""<!doctype html>
        <meta charset="utf-8">
        <style>
            body {{ margin: 0; font: 20px/1.4 Arial, sans-serif; }}
            main {{ padding: 16px; background: #15202b; color: #f7f9f9; }}
            header {{ margin-bottom: 10px; font-weight: bold; overflow-wrap: anywhere; }}
            small {{ font-weight: normal; color: #a8b7c4; }}
            p {{ margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; }}
        </style>
        <main>
            <header>@{escape(handle)} <small>· X post caption</small></header>
            <p dir="auto">{escape(text)}</p>
        </main>""",
        timeout=4000,
    )
    card = page.locator("main")
    bounds = await card.bounding_box(timeout=4000)
    if bounds is None or not 0 < bounds["height"] <= _MAX_HEIGHT:
        return False
    await card.screenshot(path=output, scale="css", timeout=4000)
    return True


async def _render(post_id: str, output: Path) -> bool:
    from playwright.async_api import Error, TimeoutError, async_playwright

    if not _POST_ID.fullmatch(post_id):
        return False
    embed_url = f"{_EMBED_ORIGIN}{_EMBED_PATH}?id={post_id}&hideCard=true&hideThread=true&dnt=true&lang=en&theme=dark"
    embed_author: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
    proxy = os.environ.get("HTTPS_PROXY")
    connector = aiohttp.TCPConnector(resolver=None if proxy else PinnedResolver(), limit=12)
    async with (
        aiohttp.ClientSession(
            connector=connector, cookie_jar=aiohttp.DummyCookieJar(), timeout=aiohttp.ClientTimeout(total=5)
        ) as http,
        asyncio.TaskGroup() as prefetch,
    ):

        async def fetch(url: str, *, headers: dict[str, str] | None = None) -> _Resource | None:
            try:
                async with http.get(
                    url,
                    headers=headers if headers is not None else {"Origin": _EMBED_ORIGIN},
                    proxy=proxy,
                    allow_redirects=False,
                ) as response:
                    if response.status != 200:
                        return None
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        if len(data) + len(chunk) > _MAX_RESOURCE_BYTES:
                            return None
                        data.extend(chunk)
                    cors = {
                        header: response.headers[header]
                        for header in ("Access-Control-Allow-Origin", "Access-Control-Allow-Credentials")
                        if header in response.headers
                    }
                    return bytes(data), response.headers.get("Content-Type"), cors
            except (aiohttp.ClientError, OSError, ValueError, BotError):
                return None

        prefetched: dict[str, asyncio.Task[_Resource | None]] = {}

        async def fetch_embed() -> _Resource | None:
            resource = await fetch(embed_url)
            if resource is not None:
                scripts = _EmbedScripts()
                with suppress(AssertionError):  # An unparseable head still works through Chrome's requests.
                    scripts.feed(resource[0][:65536].decode("utf-8", errors="replace"))
                for src in scripts.sources:
                    with suppress(ValueError):
                        url = urljoin(embed_url, src)
                        if url not in prefetched and _allowed_request(url, "GET", "script", post_id):
                            prefetched[url] = prefetch.create_task(fetch(url))
            return resource

        # Fetch the embed and its entry scripts through the restricted client while Chrome starts.
        prefetched[embed_url] = prefetch.create_task(fetch_embed())

        async def respond(route: Route) -> None:
            request = route.request
            try:
                if _allowed_request(request.url, request.method, request.resource_type, post_id):
                    pending = prefetched.get(request.url)
                    resource = await pending if pending is not None else await fetch(request.url)
                    if resource is not None:
                        body, content_type, cors = resource
                        if request.resource_type in {"xhr", "fetch"}:
                            payload = json.loads(body)
                            username = _post_username(payload, post_id)
                            # An empty unavailable-post response carries no caption or specific restriction reason.
                            if not embed_author.done() and (
                                username is not None or payload == {"__typename": "TweetTombstone", "tombstone": {}}
                            ):
                                embed_author.set_result(username)
                            if username is None:
                                await route.abort()
                                return
                        await route.fulfill(status=200, body=body, content_type=content_type, headers=cors)
                        return
            except (ValueError, Error):
                pass
            with suppress(Error):
                await route.abort()

        async with async_playwright() as playwright:
            # Route all network requests through the restricted HTTP client. The browser itself has no DNS.
            browser = await playwright.chromium.launch(
                channel="chrome", chromium_sandbox=True,
                args=["--host-resolver-rules=MAP * ~NOTFOUND"], timeout=8000,
            )  # fmt: skip
            try:
                page = await browser.new_page(
                    viewport=_VIEWPORT,
                    color_scheme="dark",
                    service_workers="block",
                    accept_downloads=False,
                )
                await page.route("**/*", respond)
                await page.route_web_socket("**/*", lambda ws: ws.close())
                await page.goto(embed_url, wait_until="domcontentloaded", timeout=8000)
                article = page.locator("#app article").first
                async with asyncio.timeout(6):
                    username = await embed_author
                    if username is not None:
                        await article.wait_for(state="visible")
                if username is None:
                    from app.extractors.fast_api import FXTWITTER_BASE

                    # The public media lookup is separate from the embed and never runs in the browser.
                    resource = await fetch(
                        f"{FXTWITTER_BASE}/i/status/{post_id}", headers={"Accept": "application/json"}
                    )
                    caption = _public_sensitive_caption(json.loads(resource[0]), post_id) if resource else None
                    return await _render_caption(browser, output, *caption) if caption else False
                if not await article.get_by_text(f"@{username}", exact=True).first.is_visible():
                    return False
                # Let the header avatar and emoji finish painting, independently of blocked embeds or analytics.
                with suppress(TimeoutError):
                    await page.wait_for_function("Array.from(document.images).every(img => img.complete)", timeout=1500)
                clip = await article.evaluate(
                    """el => {
                        const box = el.getBoundingClientRect();
                        const header = el.querySelector('[data-testid^="UserAvatar-Container-"]');
                        const text = el.querySelector('[data-testid="tweetText"]');
                        if (!header) return null;
                        const bottom = Math.max(header.getBoundingClientRect().bottom,
                            text ? text.getBoundingClientRect().bottom : 0);
                        const x = Math.max(0, Math.floor(box.left) - 1);
                        const y = Math.max(0, Math.floor(box.top) - 1);
                        return {x, y, width: Math.ceil(box.right) + 1 - x, height: Math.ceil(bottom) + 6 - y};
                    }"""
                )
                if clip is None or not 0 < clip["height"] <= _MAX_HEIGHT:
                    return False
                await page.screenshot(path=output, clip=clip, full_page=True, scale="css", timeout=4000)
                return True
            finally:
                for pending in prefetched.values():
                    pending.cancel()
                await browser.close()


if __name__ == "__main__":
    try:
        captured = asyncio.run(_render(sys.argv[1], Path.cwd() / _FILE_NAME))
    except Exception as exc:
        print(type(exc).__name__, file=sys.stderr)
        captured = False
    raise SystemExit(0 if captured else 1)
